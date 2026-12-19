from __future__ import annotations

import html
import http.client
import ipaddress
import socket
import ssl
import threading
import urllib.parse
import zlib

from ...config.schema import NetworkConfig
from ...platform import create_default_ssl_context, is_windows
from .constants import _CMWAP_GATEWAYS, _DEAD_RELAY_HOSTS
from .transcoder import (
    _XHTML_MP_HEADER,
    ImageTooLargeError,
    _transcode_html_if_needed,
    _transcode_image,
)

_MODERN_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 10; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)

_DEFAULT_MAX_HEADER_BYTES = 262_144
_DEFAULT_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_DEFAULT_MAX_RESPONSE_BODY_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_DECOMPRESSED_BYTES = 16 * 1024 * 1024
_MAX_HTTPS_HOST_CACHE = 1024
_MAX_SINGLE_COOKIE_BYTES = 512
_MAX_TOTAL_COOKIE_BYTES = 1024
_MAX_PASSTHROUGH_HEADER_BYTES = 256
_PASSTHROUGH_RESPONSE_HEADERS = frozenset(
    {
        "date",
        "server",
        "location",
        "cache-control",
        "expires",
        "last-modified",
        "www-authenticate",
    }
)


def _is_ip_literal(host: str) -> bool:
    clean = host.strip().strip("[]")
    if not clean:
        return False
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        return False


class _HttpProxyError(Exception):
    """Structured HTTP error returned cleanly to the guest browser as XHTML-MP."""

    def __init__(self, status: int, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.reason = reason
        self.detail = detail


def _is_local_host(host: str) -> bool:
    clean = host.strip().lower().strip("[]")
    if not clean or clean == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(clean)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def _build_xhtml_error_response(status: int, reason: str, detail: str) -> bytes:
    title = html.escape(f"{status} {reason}", quote=False)
    msg = html.escape(detail, quote=False)
    body = (
        f"{_XHTML_MP_HEADER}"
        f"<head><title>{title}</title></head>\n"
        f"<body><h3>{title}</h3><p>{msg}</p></body>\n"
        f"</html>\n"
    ).encode("utf-8", errors="replace")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/vnd.wap.xhtml+xml; charset=utf-8\r\n"
        f"Connection: close\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode("ascii")
    return head + body


def _decode_chunked(data: bytes, *, max_bytes: int = _DEFAULT_MAX_REQUEST_BODY_BYTES) -> bytes:
    out = bytearray()
    pos = 0
    while pos < len(data):
        nl = data.find(b"\r\n", pos)
        if nl < 0:
            break
        size_token = data[pos:nl].split(b";", 1)[0].strip()
        if not size_token:
            break
        try:
            chunk_len = int(size_token, 16)
        except ValueError as exc:
            raise _HttpProxyError(400, "Bad Request", "Invalid chunked transfer size") from exc
        if chunk_len < 0:
            raise _HttpProxyError(400, "Bad Request", "Negative chunked transfer size")
        pos = nl + 2
        if chunk_len == 0:
            break
        if len(out) + chunk_len > max_bytes:
            raise _HttpProxyError(
                413,
                "Payload Too Large",
                f"Chunked request body exceeds {max_bytes} bytes limit",
            )
        out.extend(data[pos : pos + chunk_len])
        pos += chunk_len + 2
    return bytes(out)


def _decompress_bounded(data: bytes, wbits: int, max_bytes: int) -> bytes:
    decomp = zlib.decompressobj(wbits)
    out = bytearray()
    chunk = decomp.decompress(data, max_length=max_bytes + 1)
    out.extend(chunk)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise _HttpProxyError(
            502,
            "Bad Gateway",
            f"Decompressed response body exceeds {max_bytes} bytes limit",
        )
    tail = decomp.flush()
    out.extend(tail)
    if len(out) > max_bytes:
        raise _HttpProxyError(
            502,
            "Bad Gateway",
            f"Decompressed response body exceeds {max_bytes} bytes limit",
        )
    return bytes(out)


def _decompress_body(
    body: bytes,
    encoding: str,
    *,
    max_decompressed_bytes: int = _DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> bytes:
    enc = encoding.lower()
    if "gzip" in enc or body.startswith(b"\x1f\x8b\x08"):
        try:
            return _decompress_bounded(body, 16 + zlib.MAX_WBITS, max_decompressed_bytes)
        except _HttpProxyError:
            raise
        except zlib.error:
            return body
    if "deflate" in enc:
        try:
            return _decompress_bounded(body, zlib.MAX_WBITS, max_decompressed_bytes)
        except _HttpProxyError:
            raise
        except zlib.error:
            try:
                return _decompress_bounded(body, -zlib.MAX_WBITS, max_decompressed_bytes)
            except _HttpProxyError:
                raise
            except zlib.error:
                return body
    return body


def _read_http_request(
    conn: socket.socket,
    *,
    max_header_bytes: int = _DEFAULT_MAX_HEADER_BYTES,
    max_body_bytes: int = _DEFAULT_MAX_REQUEST_BODY_BYTES,
) -> tuple[str, dict[str, str], bytes] | None:
    """Read an HTTP/1.x request line, headers, and bounded request body from a client socket."""
    buf = bytearray()
    conn.settimeout(10.0)
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > max_header_bytes:
            raise _HttpProxyError(413, "Payload Too Large", "HTTP request headers too large")
    head_end = buf.index(b"\r\n\r\n")
    head_bytes = bytes(buf[:head_end])
    rest = bytearray(buf[head_end + 4 :])

    lines = head_bytes.split(b"\r\n")
    req_line = lines[0].decode("latin-1", errors="replace").strip()
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if b":" not in line:
            continue
        k, v = line.split(b":", 1)
        headers[k.decode("latin-1").strip()] = v.decode("latin-1").strip()

    lower_hdr = {k.lower(): v for k, v in headers.items()}
    if "chunked" in lower_hdr.get("transfer-encoding", "").lower():
        raw_limit = max_body_bytes + 65_536
        if len(rest) > raw_limit:
            raise _HttpProxyError(
                413,
                "Payload Too Large",
                f"Chunked request body exceeds {max_body_bytes} bytes limit",
            )
        while b"\r\n0\r\n\r\n" not in rest and not rest.startswith(b"0\r\n\r\n"):
            more = conn.recv(min(4096, raw_limit - len(rest) + 1))
            if not more:
                break
            rest.extend(more)
            if len(rest) > raw_limit:
                raise _HttpProxyError(
                    413,
                    "Payload Too Large",
                    f"Chunked request body exceeds {max_body_bytes} bytes limit",
                )
        body = _decode_chunked(bytes(rest), max_bytes=max_body_bytes)
    else:
        cl_raw = lower_hdr.get("content-length", "0").strip() or "0"
        try:
            cl = int(cl_raw)
        except ValueError as exc:
            raise _HttpProxyError(400, "Bad Request", f"Invalid Content-Length: {cl_raw!r}") from exc
        if cl < 0:
            raise _HttpProxyError(400, "Bad Request", f"Negative Content-Length: {cl}")
        if cl > max_body_bytes:
            raise _HttpProxyError(
                413,
                "Payload Too Large",
                f"Request Content-Length ({cl} bytes) exceeds limit ({max_body_bytes} bytes)",
            )
        while len(rest) < cl:
            more = conn.recv(min(65536, cl - len(rest)))
            if not more:
                break
            rest.extend(more)
        body = bytes(rest[:cl])
    return req_line, headers, body


class HttpForwardingProxy:
    """Local HTTP/1.1 proxy supporting CMWAP/direct HTTP->HTTPS upgrades and CONNECT tunnels."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
        max_request_body_bytes: int | None = None,
        max_response_body_bytes: int | None = None,
        max_decompressed_bytes: int | None = None,
        max_image_pixels: int | None = None,
        max_html_body_bytes: int | None = None,
        max_image_dim: int | None = None,
        dead_relay_hosts: set[str] | tuple[str, ...] | None = None,
        config: NetworkConfig | None = None,
    ) -> None:
        cfg = config or NetworkConfig()
        self.host = cfg.proxy_host if host is None else host
        bind_port = cfg.proxy_port if port is None else port
        self.timeout = cfg.timeout if timeout is None else timeout
        self.ssl_context = ssl_context or create_default_ssl_context()
        self.max_request_body_bytes = (
            cfg.max_request_body_bytes if max_request_body_bytes is None else max_request_body_bytes
        )
        self.max_response_body_bytes = (
            cfg.max_response_body_bytes if max_response_body_bytes is None else max_response_body_bytes
        )
        self.max_decompressed_bytes = (
            cfg.max_decompressed_bytes if max_decompressed_bytes is None else max_decompressed_bytes
        )
        self.max_image_pixels = cfg.max_image_pixels if max_image_pixels is None else max_image_pixels
        self.max_html_body_bytes = (
            cfg.max_html_body_bytes if max_html_body_bytes is None else max_html_body_bytes
        )
        self.max_image_dim = cfg.max_image_dim if max_image_dim is None else max_image_dim
        self.dead_relay_hosts = (
            {h.lower() for h in dead_relay_hosts}
            if dead_relay_hosts is not None
            else ({h.lower() for h in cfg.dead_relay_hosts} or set(_DEAD_RELAY_HOSTS))
        )
        gateways = cfg.cmwap_gateways if cfg.cmwap_gateways else _CMWAP_GATEWAYS
        self.cmwap_hosts: set[str] = {str(ip).strip().lower() for ip, _port in gateways}
        self._https_hosts_lock = threading.Lock()
        self._https_hosts: set[tuple[str, int]] = set()

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if is_windows():
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, bind_port))
        self._srv.listen(32)
        self._srv.settimeout(0.2)
        self.port: int = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._threads_lock = threading.Lock()
        self._active_threads: set[threading.Thread] = set()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="http-fwd-proxy", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            th = threading.Thread(target=self._serve_client, args=(client,), daemon=True)
            with self._threads_lock:
                self._active_threads.add(th)
            th.start()

    def _serve_client(self, client: socket.socket) -> None:
        try:
            parsed = _read_http_request(client, max_body_bytes=self.max_request_body_bytes)
            if parsed is None:
                return
            req_line, headers, body = parsed
            parts = req_line.split(" ", 2)
            if len(parts) < 2:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return
            method, target = parts[0].upper(), parts[1]

            if method == "CONNECT":
                host_only = target.partition(":")[0].lower()
                if host_only in self.dead_relay_hosts:
                    client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Relay disabled: {host_only}"))
                    return
                self._handle_connect(client, target)
                return

            url = self._resolve_target_url(target, headers, self.cmwap_hosts)
            if not url:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return

            u_host = (urllib.parse.urlsplit(url).hostname or "").lower()
            if u_host == "conf.3g.qq.com":
                # Why: QQ2010 后台配置轮询 `POST /newConf/n` 指向已下线的 conf.3g.qq.com；
                # 若返回 502，固件 COMMSOCKET 会连续重试 5 次且不释放每个 10 KiB 缓冲，耗尽
                # QMEMMGR 仅余的 ~54 KiB 空闲堆导致 QImage_Create 返回 NULL 并在 0x00fea8c0 崩溃。
                # 返回 200 空响应可立即触发 QQ2010 正常关闭 socket 并释放全部内存。
                client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            if u_host in self.dead_relay_hosts:
                client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Relay disabled: {u_host}"))
                return

            raw_resp = self._fetch_with_redirects(method, url, headers, body)
            client.sendall(raw_resp)
        except _HttpProxyError as exc:
            try:
                client.sendall(_build_xhtml_error_response(exc.status, exc.reason, exc.detail))
            except OSError:
                pass
        except Exception as exc:
            try:
                client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Proxy error: {exc}"))
            except OSError:
                pass
        finally:
            with self._threads_lock:
                self._active_threads.discard(threading.current_thread())
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _resolve_target_url(
        target: str,
        headers: dict[str, str],
        cmwap_hosts: set[str] | frozenset[str] = frozenset({"10.0.0.172", "10.0.0.200"}),
    ) -> str | None:
        low_hdrs = {k.lower(): v.strip() for k, v in headers.items()}
        lower = target.lower()
        if lower.startswith(("http://", "https://")):
            u = urllib.parse.urlsplit(target)
            if (u.hostname or "").lower() in cmwap_hosts:
                xoh = low_hdrs.get("x-online-host", "")
                xoh_host = xoh.split(":", 1)[0].strip("[]").lower()
                if xoh and xoh_host not in cmwap_hosts:
                    return urllib.parse.urlunsplit(("http", xoh, u.path or "/", u.query, u.fragment))
            return target
        host = low_hdrs.get("x-online-host") or low_hdrs.get("host")
        if not host:
            return None
        path = target if target.startswith("/") else f"/{target}"
        return f"http://{host}{path}"

    def _handle_connect(self, client: socket.socket, target: str) -> None:
        host, _, port_s = target.partition(":")
        port = int(port_s) if port_s.isdigit() else 443
        upstream = socket.create_connection((host, port), timeout=self.timeout)
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._relay_bidirectional(client, upstream)
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    @staticmethod
    def _relay_bidirectional(a: socket.socket, b: socket.socket) -> None:
        a.settimeout(30.0)
        b.settimeout(30.0)

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    chunk = src.recv(8192)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t1 = threading.Thread(target=pump, args=(a, b), daemon=True)
        t2 = threading.Thread(target=pump, args=(b, a), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    @staticmethod
    def _replace_scheme_https(url: str) -> str | None:
        u = urllib.parse.urlsplit(url)
        if u.scheme.lower() != "http" or not u.hostname:
            return None
        host_fmt = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
        if u.port and u.port != 80:
            netloc = f"{host_fmt}:{u.port}"
        else:
            netloc = host_fmt
        return urllib.parse.urlunsplit(("https", netloc, u.path or "/", u.query, u.fragment))

    @classmethod
    def _upgrade_http_to_https(cls, url: str) -> str | None:
        u = urllib.parse.urlsplit(url)
        if u.scheme.lower() != "http" or not u.hostname or _is_ip_literal(u.hostname):
            return None
        return cls._replace_scheme_https(url)

    @staticmethod
    def _host_cache_key(url: str) -> tuple[str, int] | None:
        u = urllib.parse.urlsplit(url)
        if not u.hostname:
            return None
        port = u.port or (443 if u.scheme.lower() == "https" else 80)
        return u.hostname.lower(), port

    def _remember_https_host(self, key: tuple[str, int] | None) -> None:
        if key is None:
            return
        with self._https_hosts_lock:
            if len(self._https_hosts) >= _MAX_HTTPS_HOST_CACHE:
                self._https_hosts.clear()
            self._https_hosts.add(key)

    def _forget_https_host(self, key: tuple[str, int] | None) -> None:
        if key is None:
            return
        with self._https_hosts_lock:
            self._https_hosts.discard(key)

    def _is_cached_https_host(self, key: tuple[str, int] | None) -> bool:
        if key is None:
            return False
        with self._https_hosts_lock:
            return key in self._https_hosts

    def _read_bounded_response(self, resp: http.client.HTTPResponse) -> bytes:
        cl_hdr = resp.getheader("Content-Length")
        if cl_hdr:
            try:
                declared = int(cl_hdr.strip())
            except ValueError:
                declared = -1
            if declared > self.max_response_body_bytes:
                raise _HttpProxyError(
                    502,
                    "Bad Gateway",
                    f"Upstream Content-Length ({declared} bytes) exceeds limit ({self.max_response_body_bytes} bytes)",
                )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self.max_response_body_bytes:
                raise _HttpProxyError(
                    502,
                    "Bad Gateway",
                    f"Upstream response body exceeds {self.max_response_body_bytes} bytes limit",
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _fetch_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        *,
        ua_override: str | None = None,
    ) -> tuple[int, str, list[tuple[str, str]], bytes]:
        u = urllib.parse.urlsplit(url)
        scheme = u.scheme.lower()
        hostname = u.hostname or ""
        port = u.port or (443 if scheme == "https" else 80)
        path = u.path or "/"
        if u.query:
            path = f"{path}?{u.query}"

        out_headers: dict[str, str] = {}
        for k, v in headers.items():
            kl = k.lower()
            if kl in (
                "proxy-connection",
                "connection",
                "host",
                "x-online-host",
                "accept-encoding",
                "content-length",
                "expect",
            ):
                continue
            if kl == "user-agent" and ua_override is not None:
                continue
            out_headers[k] = v
        if ua_override is not None:
            out_headers["User-Agent"] = ua_override
        out_headers["Host"] = u.netloc
        out_headers["Accept-Encoding"] = "gzip, deflate"
        out_headers["Connection"] = "close"
        if body:
            out_headers["Content-Length"] = str(len(body))

        conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        kwargs: dict[str, object] = {"timeout": self.timeout}
        if scheme == "https":
            kwargs["context"] = self.ssl_context
        conn = conn_cls(hostname, port, **kwargs)  # type: ignore[arg-type]
        try:
            conn.request(method, path, body=body if body else None, headers=out_headers)
            resp = conn.getresponse()
            resp_headers = resp.getheaders()
            resp_body = self._read_bounded_response(resp)
            return resp.status, resp.reason or "OK", resp_headers, resp_body
        finally:
            conn.close()

    @staticmethod
    def _filter_response_headers(
        resp_headers: list[tuple[str, str]],
    ) -> tuple[str, str, list[tuple[str, str]]]:
        """Keep compact HTTP headers safe for 2009 feature-phone browsers and drop bloat/tracking."""
        content_enc = ""
        content_type = ""
        filtered: list[tuple[str, str]] = []
        cookie_bytes = 0
        for k, v in resp_headers:
            kl = k.lower()
            if kl == "content-encoding":
                content_enc = v
                continue
            if kl == "content-type":
                content_type = v
                continue
            if kl == "set-cookie":
                entry_len = len(k) + len(v) + 4
                if len(v) <= _MAX_SINGLE_COOKIE_BYTES and (cookie_bytes + entry_len) <= _MAX_TOTAL_COOKIE_BYTES:
                    filtered.append((k, v))
                    cookie_bytes += entry_len
                continue
            if kl not in _PASSTHROUGH_RESPONSE_HEADERS:
                continue
            if kl == "location" and v.lower().startswith("https://"):
                v = "http://" + v[8:]
            if kl != "location" and len(v) > _MAX_PASSTHROUGH_HEADER_BYTES:
                continue
            filtered.append((k, v))
        return content_enc, content_type, filtered

    def _fetch_with_redirects(self, method: str, url: str, headers: dict[str, str], body: bytes) -> bytes:
        cur_method = method
        cur_url = url
        cur_body = body
        ua_override: str | None = None
        status = 502
        reason = "Bad Gateway"
        resp_headers: list[tuple[str, str]] = []
        resp_body = b""

        for _ in range(6):
            orig_url = cur_url
            orig_key = self._host_cache_key(orig_url)
            used_cached_https = False
            if cur_url.lower().startswith("http://") and self._is_cached_https_host(orig_key):
                cached_https = self._replace_scheme_https(cur_url)
                if cached_https:
                    cur_url = cached_https
                    used_cached_https = True

            host_now = urllib.parse.urlsplit(cur_url).hostname or ""
            external = not _is_local_host(host_now)
            try:
                status, reason, resp_headers, resp_body = self._fetch_once(
                    cur_method, cur_url, headers, cur_body, ua_override=ua_override
                )
            except _HttpProxyError:
                raise
            except (OSError, http.client.HTTPException, TimeoutError):
                if used_cached_https:
                    self._forget_https_host(orig_key)
                    cur_url = orig_url
                    status, reason, resp_headers, resp_body = self._fetch_once(
                        cur_method, cur_url, headers, cur_body, ua_override=ua_override
                    )
                elif external:
                    https_url = self._upgrade_http_to_https(cur_url)
                    if https_url:
                        cur_url = https_url
                        ua_override = _MODERN_MOBILE_UA
                        status, reason, resp_headers, resp_body = self._fetch_once(
                            cur_method, cur_url, headers, cur_body, ua_override=ua_override
                        )
                        self._remember_https_host(orig_key)
                    else:
                        raise
                else:
                    raise

            if external and status in (400, 403, 406, 502, 503, 520, 521, 522, 525):
                https_url = self._upgrade_http_to_https(cur_url)
                if https_url:
                    cur_url = https_url
                    ua_override = _MODERN_MOBILE_UA
                    status, reason, resp_headers, resp_body = self._fetch_once(
                        cur_method, cur_url, headers, cur_body, ua_override=ua_override
                    )
                    if status < 400:
                        self._remember_https_host(orig_key)
            if external and status in (403, 406, 429, 503) and ua_override is None:
                ua_override = _MODERN_MOBILE_UA
                status, reason, resp_headers, resp_body = self._fetch_once(
                    cur_method, cur_url, headers, cur_body, ua_override=ua_override
                )

            if status in (301, 302, 303, 307, 308):
                loc = next((v for k, v in resp_headers if k.lower() == "location"), None)
                if loc:
                    next_url = urllib.parse.urljoin(cur_url, loc)
                    cur_u = urllib.parse.urlsplit(cur_url)
                    nxt_u = urllib.parse.urlsplit(next_url)
                    if (
                        cur_u.scheme.lower() == "http"
                        and nxt_u.scheme.lower() == "https"
                        and (nxt_u.hostname or "").lower() == (cur_u.hostname or "").lower()
                    ):
                        self._remember_https_host(orig_key)
                    cur_url = next_url
                    if status in (301, 302, 303) and cur_method != "HEAD":
                        cur_method = "GET"
                        cur_body = b""
                    continue
            break

        content_enc, content_type, filtered_headers = self._filter_response_headers(resp_headers)

        resp_body = _decompress_body(
            resp_body, content_enc, max_decompressed_bytes=self.max_decompressed_bytes
        )
        ct_low = content_type.lower()
        if "html" in ct_low or "wap.wml" in ct_low:
            resp_body, content_type = _transcode_html_if_needed(
                resp_body,
                content_type,
                cur_url,
                max_body_bytes=self.max_html_body_bytes,
            )
        elif ct_low.startswith("image/"):
            try:
                resp_body, content_type = _transcode_image(
                    resp_body,
                    content_type,
                    max_width=self.max_image_dim,
                    max_height=self.max_image_dim,
                    max_pixels=self.max_image_pixels,
                )
            except ImageTooLargeError as exc:
                raise _HttpProxyError(502, "Bad Gateway", str(exc)) from exc
        if content_type:
            filtered_headers.append(("Content-Type", content_type))
        filtered_headers.append(("Connection", "close"))
        filtered_headers.append(("Content-Length", str(len(resp_body))))

        head = [f"HTTP/1.1 {status} {reason}"]
        head.extend(f"{k}: {v}" for k, v in filtered_headers)
        return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1", errors="replace") + resp_body

    def shutdown(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        if self._accept_thread.is_alive():
            self._accept_thread.join(timeout=1.0)
        with self._threads_lock:
            threads = list(self._active_threads)
        cur = threading.current_thread()
        for th in threads:
            if th is not cur and th.is_alive():
                th.join(timeout=0.5)

from __future__ import annotations

import gzip
import html
import html.parser
import http.client
import io
import ipaddress
import re
import socket
import ssl
import threading
import urllib.parse
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import struct
from PIL import Image
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_SP

from ..symbols import SymbolTable
from .hooks import HookManager
from .ilm import GuestIlmInjector

if TYPE_CHECKING:
    from unicorn import Uc

# Nucleus module / SAP / ILM constants verified from firmware disassembly
MOD_L4C = 10
MOD_ABM = 75
MOD_SOC = 78

ABM_L4C_SAP = 81
SOC_APP_SAP = 90

MSG_ID_L4C_PS_ABM_SETUP_RSP = 0x1815
MSG_ID_L4C_PS_ABM_DISC_RSP = 0x1816
MSG_ID_APP_SOC_NOTIFY_IND = 0x1882
MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND = 0x1883

# SOC API return codes (mtk soc_consts.h / firmware disassembly)
SOC_SUCCESS = 0
SOC_ERROR = -1
SOC_WOULDBLOCK = -2
SOC_LIMIT_RESOURCE = -3
SOC_INVALID_SOCKET = -4
SOC_INVALID_ACCOUNT = -5
SOC_NAMETOOLONG = -6
SOC_ALREADY = -7
SOC_INVAL = -10
SOC_PIPE = -11
SOC_NOTCONN = -12
SOC_CONNRESET = -15

# SOC event bitmask
SOC_READ = 0x01
SOC_WRITE = 0x02
SOC_ACCEPT = 0x04
SOC_CONNECT = 0x08
SOC_CLOSE = 0x10

# SOC socket types
SOC_SOCK_STREAM = 0
SOC_SOCK_DGRAM = 1
SOC_SOCK_SMS = 2
SOC_SOCK_RAW = 3

# SOC socket options
SOC_OOBINLINE = 0x01
SOC_LINGER = 0x02
SOC_NBIO = 0x04
SOC_ASYNC = 0x08
SOC_NODELAY = 0x10
SOC_KEEPALIVE = 0x20
SOC_RCVBUF = 0x40
SOC_SENDBUF = 0x80
SOC_NREAD = 0x0200
SOC_NREAD_ALT = 0x0100
SOC_ERROR_OPT = 0x1000

_VIRTUAL_LOCAL_IP = bytes((10, 0, 2, 15))
_VIRTUAL_DNS_PRI = bytes((8, 8, 8, 8))
_VIRTUAL_DNS_SEC = bytes((8, 8, 4, 4))
_CMWAP_GATEWAYS = {("10.0.0.172", 80), ("10.0.0.200", 80)}

_RE_HTML_HTTPS_ATTR = re.compile(
    rb"""((?:href|src|action)\s*=\s*["']?)https://""",
    re.IGNORECASE,
)
_RE_CT_CHARSET = re.compile(r"""charset\s*=\s*["']?([A-Za-z0-9._-]+)""", re.IGNORECASE)
_RE_META_CHARSET = re.compile(
    r"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)

_DEAD_RELAY_HOSTS = {"mttbro.3g.qq.com", "mtt.3g.qq.com"}
_MODERN_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 10; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)

_XHTML_MP_HEADER = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<!DOCTYPE html PUBLIC "-//WAPFORUM//DTD XHTML Mobile 1.0//EN" '
    '"http://www.wapforum.org/DTD/xhtml-mobile10.dtd">\n'
    '<html xmlns="http://www.w3.org/1999/xhtml">\n'
)
_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "canvas",
    "iframe",
    "template",
    "video",
    "audio",
    "object",
    "embed",
}
_VOID_TAGS = {"br", "hr", "img", "input"}
_ALLOWED_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "div",
    "br",
    "hr",
    "a",
    "img",
    "form",
    "input",
    "select",
    "option",
    "button",
    "ul",
    "ol",
    "li",
    "table",
    "tr",
    "td",
    "th",
    "b",
    "strong",
    "i",
    "em",
    "span",
}
_ALLOWED_ATTRS: dict[str, set[str]] = {
    "a": {"href"},
    "img": {"src", "alt"},
    "form": {"action", "method"},
    "input": {"type", "name", "value", "size"},
    "select": {"name"},
    "option": {"value"},
    "button": {"name"},
}


def _normalize_charset(name: str) -> str:
    low = name.strip().lower()
    if low in ("gb2312", "gbk", "x-gbk", "cp936"):
        return "gb18030"
    if low in ("utf8", "utf-8"):
        return "utf-8"
    return low


def _decode_html_bytes(raw: bytes, content_type: str) -> str:
    """Decode raw HTML/XHTML bytes honoring HTTP/meta charset or UTF-8/GB18030 fallbacks."""
    m = _RE_CT_CHARSET.search(content_type)
    candidates: list[str] = []
    if m:
        candidates.append(_normalize_charset(m.group(1)))
    sniff = raw[:2048].decode("ascii", errors="ignore")
    mm = _RE_META_CHARSET.search(sniff)
    if mm:
        cs = _normalize_charset(mm.group(1))
        if cs not in candidates:
            candidates.append(cs)
    for fallback in ("utf-8", "gb18030"):
        if fallback not in candidates:
            candidates.append(fallback)

    for enc in candidates:
        try:
            return raw.decode(enc, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode(candidates[0], errors="replace")


def _sanitize_url_attr(val: str, base_url: str) -> str | None:
    """Resolve relative/protocol URLs and downgrade https:// -> http:// for 2009 browsers."""
    clean = val.strip()
    if not clean:
        return None
    low = clean.lower()
    if low.startswith(("javascript:", "vbscript:", "data:")):
        return None
    if base_url:
        try:
            clean = urllib.parse.urljoin(base_url, clean)
        except ValueError:
            pass
    elif clean.startswith("//"):
        clean = "http:" + clean
    if clean.lower().startswith("https://"):
        clean = "http://" + clean[8:]
    return clean


class _FeaturePhoneHtmlTranscoder(html.parser.HTMLParser):
    """Stream HTML5 into compact, well-formed XHTML Mobile 1.0 safe for 2009 feature-phone browsers."""

    MAX_BODY_BYTES = 40_000
    MAX_IMAGES = 12

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False
        self._title_parts: list[str] = []
        self._body_chunks: list[str] = []
        self._body_bytes = 0
        self._open_tags: list[str] = []
        self._img_count = 0
        self._budget_full = False

    def _emit_raw(self, text: str) -> bool:
        b = len(text.encode("utf-8"))
        if self._body_bytes + b > self.MAX_BODY_BYTES:
            self._budget_full = True
            return False
        self._body_chunks.append(text)
        self._body_bytes += b
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if self._skip_depth > 0:
            if tl in _SKIP_TAGS:
                self._skip_depth += 1
            return
        if tl in _SKIP_TAGS:
            self._skip_depth = 1
            return
        if tl == "head":
            self._in_head = True
            return
        if tl == "body":
            self._in_head = False
            return
        if tl == "title":
            self._in_title = True
            return
        if self._budget_full or tl not in _ALLOWED_TAGS:
            return
        if tl == "img":
            if self._img_count >= self.MAX_IMAGES:
                return
            self._img_count += 1

        allowed = _ALLOWED_ATTRS.get(tl, set())
        attr_parts: list[str] = []
        seen_type = False
        for k, v in attrs:
            kl = k.lower()
            if kl not in allowed:
                continue
            val = v or ""
            if kl in ("href", "src", "action"):
                resolved = _sanitize_url_attr(val, self.base_url)
                if resolved is None:
                    if tl == "img":
                        self._img_count -= 1
                        return
                    if kl == "href":
                        resolved = "#"
                    else:
                        continue
                val = resolved
            if tl == "input" and kl == "type":
                seen_type = True
            attr_parts.append(f' {kl}="{html.escape(val, quote=True)}"')
        if tl == "input" and not seen_type:
            attr_parts.append(' type="text"')

        attr_str = "".join(attr_parts)
        if tl in _VOID_TAGS:
            self._emit_raw(f"<{tl}{attr_str} />")
        else:
            if self._emit_raw(f"<{tl}{attr_str}>"):
                self._open_tags.append(tl)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if tl in _VOID_TAGS:
            self.handle_starttag(tl, attrs)
        else:
            self.handle_starttag(tl, attrs)
            self.handle_endtag(tl)

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if self._skip_depth > 0:
            if tl in _SKIP_TAGS:
                self._skip_depth -= 1
            return
        if tl == "head":
            self._in_head = False
            return
        if tl == "title":
            self._in_title = False
            return
        if tl in _VOID_TAGS or tl not in self._open_tags:
            return
        while self._open_tags:
            top = self._open_tags.pop()
            self._body_chunks.append(f"</{top}>")
            self._body_bytes += len(top) + 3
            if top == tl:
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._in_head or self._budget_full:
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", data)
        if not collapsed:
            return
        escaped = html.escape(collapsed, quote=False)
        if not self._emit_raw(escaped):
            avail = self.MAX_BODY_BYTES - self._body_bytes
            if avail > 16:
                prefix = collapsed[: max(0, avail // 3 - 4)]
                if prefix:
                    self._body_chunks.append(html.escape(prefix, quote=False))
                    self._body_bytes += len(prefix.encode("utf-8"))

    def finish(self) -> bytes:
        while self._open_tags:
            top = self._open_tags.pop()
            self._body_chunks.append(f"</{top}>")
        title_txt = html.escape("".join(self._title_parts).strip() or "Web", quote=False)[:120]
        doc = (
            f"{_XHTML_MP_HEADER}"
            f"<head><title>{title_txt}</title></head>\n"
            f"<body>{''.join(self._body_chunks)}</body>\n"
            f"</html>\n"
        )
        return doc.encode("utf-8", errors="replace")


def _transcode_html_if_needed(body: bytes, content_type: str, base_url: str = "") -> tuple[bytes, str]:
    """Transcode HTML/XHTML documents to compact XHTML Mobile 1.0 with http:// links."""
    ct_low = content_type.lower()
    if "html" not in ct_low:
        if "wap.wml" in ct_low:
            return _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body), content_type
        return body, content_type
    low_body = body.lower()
    if (
        "vnd.wap.xhtml+xml" in ct_low
        and len(body) <= 32_768
        and b"<script" not in low_body
        and b"<svg" not in low_body
    ):
        return _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body), content_type
    text = _decode_html_bytes(body, content_type)
    parser = _FeaturePhoneHtmlTranscoder(base_url=base_url)
    try:
        parser.feed(text)
        parser.close()
        return parser.finish(), "application/vnd.wap.xhtml+xml; charset=utf-8"
    except Exception:
        rewritten = _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body)
        return rewritten, content_type


def _transcode_image(
    body: bytes,
    content_type: str,
    max_width: int = 220,
    max_height: int = 220,
) -> tuple[bytes, str]:
    """Convert WebP/AVIF or oversized images into compact baseline JPEG for feature-phone browsers."""
    ct_low = content_type.lower()
    if not ct_low.startswith("image/"):
        return body, content_type
    try:
        with Image.open(io.BytesIO(body)) as im:
            fmt = (im.format or "").upper()
            needs_convert = (
                fmt in ("WEBP", "AVIF")
                or "webp" in ct_low
                or "avif" in ct_low
                or len(body) > 32_768
                or im.width > max_width
                or im.height > max_height
            )
            if not needs_convert:
                return body, content_type
            if getattr(im, "is_animated", False):
                im.seek(0)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                out_im = bg
            else:
                out_im = im.convert("RGB")
            if out_im.width > max_width or out_im.height > max_height:
                out_im.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out_im.save(buf, format="JPEG", quality=70, progressive=False, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return body, content_type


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


def _decode_chunked(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    while pos < len(data):
        nl = data.find(b"\r\n", pos)
        if nl < 0:
            break
        size_token = data[pos:nl].split(b";", 1)[0].strip()
        if not size_token:
            break
        chunk_len = int(size_token, 16)
        pos = nl + 2
        if chunk_len == 0:
            break
        out.extend(data[pos : pos + chunk_len])
        pos += chunk_len + 2
    return bytes(out)


def _decompress_body(body: bytes, encoding: str) -> bytes:
    enc = encoding.lower()
    if "gzip" in enc or body.startswith(b"\x1f\x8b\x08"):
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    if "deflate" in enc:
        try:
            return zlib.decompress(body)
        except zlib.error:
            try:
                return zlib.decompress(body, -zlib.MAX_WBITS)
            except zlib.error:
                return body
    return body


def _rewrite_html_https_links(body: bytes, content_type: str) -> bytes:
    ct = content_type.lower()
    if any(kind in ct for kind in ("text/html", "xhtml", "wap.wml")):
        return _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body)
    return body


def _read_http_request(conn: socket.socket) -> tuple[str, dict[str, str], bytes] | None:
    """Read an HTTP/1.x request line, headers, and optional request body from a client socket."""
    buf = bytearray()
    conn.settimeout(10.0)
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > 262_144:
            raise ValueError("HTTP request headers too large")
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
        while b"\r\n0\r\n\r\n" not in rest and not rest.startswith(b"0\r\n\r\n"):
            more = conn.recv(4096)
            if not more:
                break
            rest.extend(more)
        body = _decode_chunked(bytes(rest))
    else:
        cl = int(lower_hdr.get("content-length", "0") or "0")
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
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 8.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.host = host
        self.timeout = timeout
        self.ssl_context = ssl_context or ssl.create_default_context()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(32)
        self._srv.settimeout(0.2)
        self.port: int = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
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
            self._threads.append(th)
            th.start()

    def _serve_client(self, client: socket.socket) -> None:
        try:
            parsed = _read_http_request(client)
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
                if host_only in _DEAD_RELAY_HOSTS:
                    client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Relay disabled: {host_only}"))
                    return
                self._handle_connect(client, target)
                return

            url = self._resolve_target_url(target, headers)
            if not url:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return

            u_host = (urllib.parse.urlsplit(url).hostname or "").lower()
            if u_host in _DEAD_RELAY_HOSTS:
                client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Relay disabled: {u_host}"))
                return

            raw_resp = self._fetch_with_redirects(method, url, headers, body)
            client.sendall(raw_resp)
        except Exception as exc:
            try:
                client.sendall(_build_xhtml_error_response(502, "Bad Gateway", f"Proxy error: {exc}"))
            except OSError:
                pass
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _resolve_target_url(target: str, headers: dict[str, str]) -> str | None:
        lower = target.lower()
        if lower.startswith(("http://", "https://")):
            return target
        low_hdrs = {k.lower(): v for k, v in headers.items()}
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
    def _upgrade_http_to_https(url: str) -> str | None:
        u = urllib.parse.urlsplit(url)
        if u.scheme.lower() != "http" or not u.hostname:
            return None
        host_fmt = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
        if u.port and u.port != 80:
            netloc = f"{host_fmt}:{u.port}"
        else:
            netloc = host_fmt
        return urllib.parse.urlunsplit(("https", netloc, u.path or "/", u.query, u.fragment))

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
        out_headers["Accept-Encoding"] = "identity"
        out_headers["Connection"] = "close"
        if body:
            out_headers["Content-Length"] = str(len(body))

        conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        kwargs = {"timeout": self.timeout}
        if scheme == "https":
            kwargs["context"] = self.ssl_context
        conn = conn_cls(hostname, port, **kwargs)  # type: ignore[arg-type]
        try:
            conn.request(method, path, body=body if body else None, headers=out_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = resp.getheaders()
            return resp.status, resp.reason or "OK", resp_headers, resp_body
        finally:
            conn.close()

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
            host_now = urllib.parse.urlsplit(cur_url).hostname or ""
            external = not _is_local_host(host_now)
            try:
                status, reason, resp_headers, resp_body = self._fetch_once(
                    cur_method, cur_url, headers, cur_body, ua_override=ua_override
                )
            except (OSError, http.client.HTTPException, TimeoutError):
                if external:
                    https_url = self._upgrade_http_to_https(cur_url)
                    if https_url:
                        cur_url = https_url
                        ua_override = _MODERN_MOBILE_UA
                        status, reason, resp_headers, resp_body = self._fetch_once(
                            cur_method, cur_url, headers, cur_body, ua_override=ua_override
                        )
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
            if external and status in (403, 406, 429, 503) and ua_override is None:
                ua_override = _MODERN_MOBILE_UA
                status, reason, resp_headers, resp_body = self._fetch_once(
                    cur_method, cur_url, headers, cur_body, ua_override=ua_override
                )

            if status in (301, 302, 303, 307, 308):
                loc = next((v for k, v in resp_headers if k.lower() == "location"), None)
                if loc:
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    if status in (301, 302, 303) and cur_method != "HEAD":
                        cur_method = "GET"
                        cur_body = b""
                    continue
            break

        content_enc = ""
        content_type = ""
        filtered_headers: list[tuple[str, str]] = []
        for k, v in resp_headers:
            kl = k.lower()
            if kl == "content-encoding":
                content_enc = v
                continue
            if kl == "content-type":
                content_type = v
                continue
            if kl in (
                "transfer-encoding",
                "content-length",
                "connection",
                "keep-alive",
                "strict-transport-security",
                "public-key-pins",
                "content-security-policy",
                "x-frame-options",
                "alt-svc",
            ):
                continue
            if kl == "location" and v.lower().startswith("https://"):
                v = "http://" + v[8:]
            filtered_headers.append((k, v))

        resp_body = _decompress_body(resp_body, content_enc)
        ct_low = content_type.lower()
        if "html" in ct_low or "wap.wml" in ct_low:
            resp_body, content_type = _transcode_html_if_needed(resp_body, content_type, cur_url)
        elif ct_low.startswith("image/"):
            resp_body, content_type = _transcode_image(resp_body, content_type)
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


@dataclass
class _VirtualSocket:
    sid: int
    domain: int
    sock_type: int
    protocol: int
    mod_id: int
    nwk_account_id: int
    host_sock: socket.socket | None = None
    nbio: bool = False
    async_events: int = 0
    connected: bool = False
    connecting: bool = False
    connect_notified: bool = False
    closed: bool = False
    eof: bool = False
    close_notified: bool = False
    last_error: int = 0
    peer_ip: bytes = b"\x00\x00\x00\x00"
    peer_port: int = 0
    last_read_notify_tick: int = 0
    recv_buf: bytearray = field(default_factory=bytearray)
    udp_queue: deque[tuple[bytes, bytes, int]] = field(default_factory=deque)
    lock: threading.Lock = field(default_factory=threading.Lock)


class HostNetworkBridge:
    """Host-backed implementation of MTK ABM GPRS PDP setup and SOC BSD socket APIs."""

    MAX_SOCKETS = 32

    def __init__(
        self,
        uc: Uc,
        ilm_injector: GuestIlmInjector,
        *,
        enable_net: bool = False,
        enable_https_proxy: bool = True,
        proxy_ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.uc = uc
        self.ilm_injector = ilm_injector
        self.enabled = enable_net
        self.enable_https_proxy = enable_https_proxy
        self._lock = threading.Lock()
        self._pending_ilms: deque[tuple[int, int, int, int, bytes]] = deque()
        self._sockets: dict[int, _VirtualSocket] = {}
        self._aborted_dns: set[tuple[int, int]] = set()
        self._shutting_down = False
        self._tick_count = 0

        self.abm_setup_count = 0
        self.connect_count = 0
        self.dns_query_count = 0
        self.bytes_sent = 0
        self.bytes_received = 0

        self.proxy: HttpForwardingProxy | None = (
            HttpForwardingProxy(ssl_context=proxy_ssl_context) if (enable_net and enable_https_proxy) else None
        )

    def _enqueue_ilm(self, src_mod: int, dest_mod: int, sap_id: int, msg_id: int, payload: bytes) -> None:
        with self._lock:
            if not self._shutting_down:
                self._pending_ilms.append((src_mod, dest_mod, sap_id, msg_id, payload))

    def _notify_socket(
        self, vsock: _VirtualSocket, event_type: int, *, result: int = 1, error_cause: int = 0
    ) -> None:
        if not (vsock.async_events & event_type):
            return
        if event_type == SOC_CONNECT:
            vsock.connect_notified = True
        payload = struct.pack("<bBBbi", vsock.sid, event_type, result & 0xFF, error_cause, 0)
        self._enqueue_ilm(MOD_SOC, vsock.mod_id, SOC_APP_SAP, MSG_ID_APP_SOC_NOTIFY_IND, payload)

    def _alloc_slot(self) -> int | None:
        for sid in range(self.MAX_SOCKETS):
            if sid not in self._sockets:
                return sid
        return None

    def _get_sock(self, sid: int) -> _VirtualSocket | None:
        with self._lock:
            return self._sockets.get(sid)

    @staticmethod
    def _parse_sockaddr(uc: Uc, addr_ptr: int) -> tuple[bytes, int]:
        raw = bytes(uc.mem_read(addr_ptr, 10))
        port = struct.unpack_from("<H", raw, 4)[0]
        ip_bytes = raw[6:10]
        return ip_bytes, port

    @staticmethod
    def _write_sockaddr(uc: Uc, addr_ptr: int, ip_bytes: bytes, port: int, sock_type: int) -> None:
        buf = struct.pack("<BbHH4s", sock_type & 0xFF, 0, 4, port & 0xFFFF, ip_bytes[:4].ljust(4, b"\x00"))
        uc.mem_write(addr_ptr, buf + b"\x00" * 16)

    def handle_abm_setup_req(self, local_para_ptr: int) -> int:
        profile_id = self.uc.mem_read(local_para_ptr + 4, 1)[0] if local_para_ptr else 0
        self.abm_setup_count += 1
        payload = struct.pack(
            "<BBBBBBBB4s4s4sI",
            1, 0, 0, 0,
            profile_id & 0xFF, 0, 0, 0,
            _VIRTUAL_LOCAL_IP, _VIRTUAL_DNS_PRI, _VIRTUAL_DNS_SEC, 0,
        )
        self._enqueue_ilm(MOD_L4C, MOD_ABM, ABM_L4C_SAP, MSG_ID_L4C_PS_ABM_SETUP_RSP, payload)
        return 0

    def handle_abm_disc_req(self, local_para_ptr: int) -> int:
        profile_id = self.uc.mem_read(local_para_ptr + 4, 1)[0] if local_para_ptr else 0
        payload = struct.pack("<BBBBBBBB", 1, 0, 0, 0, profile_id & 0xFF, 0, 0, 0)
        self._enqueue_ilm(MOD_L4C, MOD_ABM, ABM_L4C_SAP, MSG_ID_L4C_PS_ABM_DISC_RSP, payload)
        return 0

    def create(self, domain: int, sock_type: int, protocol: int, mod_id: int, nwk_account_id: int) -> int:
        with self._lock:
            sid = self._alloc_slot()
            if sid is None:
                return SOC_LIMIT_RESOURCE
            host_sock: socket.socket | None = None
            if sock_type == SOC_SOCK_STREAM:
                host_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            elif sock_type == SOC_SOCK_DGRAM:
                host_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            vsock = _VirtualSocket(
                sid=sid,
                domain=domain,
                sock_type=sock_type,
                protocol=protocol,
                mod_id=mod_id,
                nwk_account_id=nwk_account_id,
                host_sock=host_sock,
            )
            self._sockets[sid] = vsock
            return sid

    def connect(self, sid: int, ip_bytes: bytes, port: int) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.sock_type == SOC_SOCK_SMS:
            vsock.connected = True
            return SOC_SUCCESS
        if vsock.host_sock is None:
            return SOC_ERROR

        dst_ip = ".".join(str(b) for b in ip_bytes)
        if vsock.sock_type == SOC_SOCK_DGRAM:
            try:
                vsock.host_sock.connect((dst_ip, port))
                vsock.peer_ip = ip_bytes
                vsock.peer_port = port
                vsock.connected = True
                return SOC_SUCCESS
            except OSError:
                return SOC_ERROR

        if vsock.connected:
            return SOC_ALREADY
        if vsock.connecting:
            return SOC_WOULDBLOCK

        target_host, target_port = dst_ip, port
        if self.proxy is not None and ((dst_ip, port) in _CMWAP_GATEWAYS or port == 80):
            target_host, target_port = self.proxy.host, self.proxy.port

        vsock.peer_ip = ip_bytes
        vsock.peer_port = port
        vsock.connecting = True
        self.connect_count += 1

        def _do_connect() -> None:
            try:
                sock = vsock.host_sock
                if sock is None or vsock.closed:
                    return
                sock.settimeout(6.0)
                sock.connect((target_host, target_port))
                sock.settimeout(None)
                with vsock.lock:
                    if vsock.closed:
                        return
                    vsock.connected = True
                    vsock.connecting = False
                self._notify_socket(vsock, SOC_CONNECT, result=1, error_cause=0)
                self._notify_socket(vsock, SOC_WRITE, result=1, error_cause=0)
                self._start_tcp_reader(vsock)
            except OSError:
                with vsock.lock:
                    vsock.connecting = False
                    vsock.last_error = SOC_CONNRESET
                self._notify_socket(vsock, SOC_CONNECT, result=0, error_cause=SOC_CONNRESET)

        threading.Thread(target=_do_connect, name=f"soc-conn-{sid}", daemon=True).start()
        return SOC_WOULDBLOCK if vsock.nbio or (vsock.async_events & SOC_CONNECT) else SOC_WOULDBLOCK

    def _start_tcp_reader(self, vsock: _VirtualSocket) -> None:
        def _reader() -> None:
            sock = vsock.host_sock
            if sock is None:
                return
            while True:
                if vsock.closed or self._shutting_down:
                    break
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    with vsock.lock:
                        vsock.eof = True
                        buf_empty = len(vsock.recv_buf) == 0
                        should_close = buf_empty and not vsock.close_notified
                        if should_close:
                            vsock.close_notified = True
                    if should_close:
                        self._notify_socket(vsock, SOC_CLOSE, result=0, error_cause=SOC_CONNRESET)
                    break

                if not chunk:
                    with vsock.lock:
                        vsock.eof = True
                        buf_empty = len(vsock.recv_buf) == 0
                        should_close = buf_empty and not vsock.close_notified
                        if should_close:
                            vsock.close_notified = True
                    if should_close:
                        self._notify_socket(vsock, SOC_CLOSE, result=1, error_cause=0)
                    break

                with vsock.lock:
                    was_empty = len(vsock.recv_buf) == 0
                    vsock.recv_buf.extend(chunk)
                    self.bytes_received += len(chunk)
                    if was_empty:
                        vsock.last_read_notify_tick = self._tick_count
                if was_empty:
                    self._notify_socket(vsock, SOC_READ, result=1, error_cause=0)

        threading.Thread(target=_reader, name=f"soc-rx-{vsock.sid}", daemon=True).start()

    def _start_udp_reader(self, vsock: _VirtualSocket) -> None:
        if getattr(vsock, "_udp_rx_started", False):
            return
        setattr(vsock, "_udp_rx_started", True)

        def _udp_reader() -> None:
            sock = vsock.host_sock
            if sock is None:
                return
            while not vsock.closed and not self._shutting_down:
                try:
                    data, addr = sock.recvfrom(8192)
                except OSError:
                    break
                ip_b = socket.inet_aton(addr[0])
                with vsock.lock:
                    was_empty = len(vsock.udp_queue) == 0
                    vsock.udp_queue.append((data, ip_b, addr[1]))
                    self.bytes_received += len(data)
                    if was_empty:
                        vsock.last_read_notify_tick = self._tick_count
                if was_empty:
                    self._notify_socket(vsock, SOC_READ, result=1, error_cause=0)

        threading.Thread(target=_udp_reader, name=f"soc-udp-{vsock.sid}", daemon=True).start()

    def send(self, sid: int, data: bytes) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.sock_type == SOC_SOCK_SMS:
            return len(data)
        if vsock.connecting:
            return SOC_WOULDBLOCK
        if vsock.host_sock is None or not vsock.connected:
            return SOC_NOTCONN
        try:
            vsock.host_sock.sendall(data)
            self.bytes_sent += len(data)
            return len(data)
        except OSError:
            return SOC_PIPE

    def sendto(self, sid: int, data: bytes, ip_bytes: bytes, port: int) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.sock_type != SOC_SOCK_DGRAM or vsock.host_sock is None:
            return self.send(sid, data)
        try:
            dst = (".".join(str(b) for b in ip_bytes), port)
            sent = vsock.host_sock.sendto(data, dst)
            self.bytes_sent += sent
            self._start_udp_reader(vsock)
            return sent
        except OSError:
            return SOC_ERROR

    def recv(self, sid: int, max_len: int) -> bytes | int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.sock_type == SOC_SOCK_SMS:
            return SOC_WOULDBLOCK
        if vsock.sock_type == SOC_SOCK_DGRAM:
            res = self.recvfrom(sid, max_len)
            return res[0] if isinstance(res, tuple) else res

        emit_close = False
        with vsock.lock:
            if vsock.recv_buf:
                n = min(max_len, len(vsock.recv_buf))
                out = bytes(vsock.recv_buf[:n])
                del vsock.recv_buf[:n]
                if len(vsock.recv_buf) == 0 and vsock.eof and not vsock.close_notified:
                    vsock.close_notified = True
                    emit_close = True
            elif vsock.eof:
                if not vsock.close_notified:
                    vsock.close_notified = True
                    emit_close = True
                out = b""
            else:
                return SOC_WOULDBLOCK
        if emit_close:
            self._notify_socket(vsock, SOC_CLOSE, result=1, error_cause=0)
        return out

    def recvfrom(self, sid: int, max_len: int) -> tuple[bytes, bytes, int] | int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.sock_type != SOC_SOCK_DGRAM:
            res = self.recv(sid, max_len)
            return (res, vsock.peer_ip, vsock.peer_port) if isinstance(res, bytes) else res
        with vsock.lock:
            if not vsock.udp_queue:
                return SOC_WOULDBLOCK
            pkt, ip_b, port = vsock.udp_queue.popleft()
            return pkt[:max_len], ip_b, port

    def close(self, sid: int) -> int:
        with self._lock:
            vsock = self._sockets.pop(sid, None)
        if vsock is None:
            return SOC_INVALID_SOCKET
        vsock.closed = True
        if vsock.host_sock is not None:
            try:
                vsock.host_sock.close()
            except OSError:
                pass
        return SOC_SUCCESS

    def shutdown_sock(self, sid: int, how: int) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.host_sock is not None:
            py_how = {0: socket.SHUT_RD, 1: socket.SHUT_WR, 2: socket.SHUT_RDWR}.get(how, socket.SHUT_RDWR)
            try:
                vsock.host_sock.shutdown(py_how)
            except OSError:
                pass
        return SOC_SUCCESS

    def setsockopt(self, sid: int, option: int, val_bytes: bytes) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        val = int.from_bytes(val_bytes, "little") if val_bytes else 0
        if option == SOC_NBIO:
            vsock.nbio = bool(val)
        elif option == SOC_ASYNC:
            emit_conn = False
            emit_write = False
            emit_read = False
            with vsock.lock:
                vsock.async_events = val
                if (val & SOC_CONNECT) and vsock.connected and not vsock.connect_notified:
                    emit_conn = True
                if (val & SOC_WRITE) and vsock.connected:
                    emit_write = True
                if (val & SOC_READ) and (len(vsock.recv_buf) > 0 or len(vsock.udp_queue) > 0):
                    vsock.last_read_notify_tick = self._tick_count
                    emit_read = True
            if emit_conn:
                self._notify_socket(vsock, SOC_CONNECT, result=1, error_cause=0)
            if emit_write:
                self._notify_socket(vsock, SOC_WRITE, result=1, error_cause=0)
            if emit_read:
                self._notify_socket(vsock, SOC_READ, result=1, error_cause=0)
        elif option == SOC_NODELAY and vsock.host_sock is not None and vsock.sock_type == SOC_SOCK_STREAM:
            try:
                vsock.host_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if val else 0)
            except OSError:
                pass
        return SOC_SUCCESS

    def getsockopt(self, sid: int, option: int, val_size: int) -> bytes | int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        size = val_size if val_size in (1, 2, 4) else 4
        if option == SOC_NBIO:
            v = 1 if vsock.nbio else 0
        elif option == SOC_ASYNC:
            v = vsock.async_events
        elif option in (SOC_NREAD, SOC_NREAD_ALT):
            with vsock.lock:
                if vsock.sock_type == SOC_SOCK_DGRAM:
                    v = len(vsock.udp_queue[0][0]) if vsock.udp_queue else 0
                else:
                    v = len(vsock.recv_buf)
        elif option in (SOC_RCVBUF, SOC_SENDBUF):
            v = 65536
        elif option == SOC_ERROR_OPT:
            v = vsock.last_error
        else:
            v = 0
        return (v & ((1 << (size * 8)) - 1)).to_bytes(size, "little", signed=False)

    def gethostbyname(
        self,
        mod_id: int,
        request_id: int,
        domain: str,
        addr_ptr: int,
        addr_len_ptr: int,
        access_id: int,
        nwk_account_id: int,
    ) -> int:
        self.dns_query_count += 1
        try:
            ip_obj = ipaddress.IPv4Address(domain.strip())
            self.uc.mem_write(addr_ptr, ip_obj.packed)
            self.uc.mem_write(addr_len_ptr, b"\x04")
            return SOC_SUCCESS
        except ValueError:
            pass

        def _resolve() -> None:
            resolved: bytes | None = None
            try:
                infos = socket.getaddrinfo(domain, None, socket.AF_INET, socket.SOCK_STREAM)
                if infos:
                    resolved = socket.inet_aton(infos[0][4][0])
            except OSError:
                resolved = None

            with self._lock:
                if (mod_id, request_id) in self._aborted_dns:
                    self._aborted_dns.discard((mod_id, request_id))
                    return

            if resolved is not None:
                payload = struct.pack(
                    "<B3xiB3xIB16sB20sbxi",
                    1, request_id, access_id & 0xFF, nwk_account_id,
                    4, resolved.ljust(16, b"\x00"), 1, resolved.ljust(20, b"\x00"), 0, 0,
                )
            else:
                payload = struct.pack(
                    "<B3xiB3xIB16sB20sbxi",
                    0, request_id, access_id & 0xFF, nwk_account_id,
                    0, b"\x00" * 16, 0, b"\x00" * 20, -14, 0,
                )
            self._enqueue_ilm(MOD_SOC, mod_id, SOC_APP_SAP, MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND, payload)

        threading.Thread(target=_resolve, name=f"soc-dns-{request_id}", daemon=True).start()
        return SOC_WOULDBLOCK

    def ready_for_read(self, sid: int) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return 0
        with vsock.lock:
            if vsock.sock_type == SOC_SOCK_DGRAM:
                return 1 if vsock.udp_queue else 0
            return 1 if (vsock.recv_buf or vsock.eof) else 0

    def bind_sock(self, sid: int, port: int) -> int:
        vsock = self._get_sock(sid)
        if vsock is None:
            return SOC_INVALID_SOCKET
        if vsock.host_sock is not None:
            try:
                vsock.host_sock.bind(("0.0.0.0", port))
            except OSError:
                return SOC_ERROR
        return SOC_SUCCESS

    def on_frame_tick(self) -> None:
        if not self.enabled or self._shutting_down:
            return
        self._tick_count += 1
        if self._tick_count % 15 == 0:
            with self._lock:
                socks = list(self._sockets.values())
            for vsock in socks:
                should_renotify = False
                with vsock.lock:
                    has_data = len(vsock.recv_buf) > 0 or len(vsock.udp_queue) > 0
                    if (
                        not vsock.closed
                        and has_data
                        and (vsock.async_events & SOC_READ)
                        and (self._tick_count - vsock.last_read_notify_tick) >= 15
                    ):
                        vsock.last_read_notify_tick = self._tick_count
                        should_renotify = True
                if should_renotify:
                    self._notify_socket(vsock, SOC_READ, result=1, error_cause=0)
        with self._lock:
            batch = list(self._pending_ilms)
            self._pending_ilms.clear()
        for src, dst, sap, msg_id, payload in batch:
            self.ilm_injector.enqueue(src, dst, sap, msg_id, payload)

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._lock:
            sids = list(self._sockets.keys())
            self._pending_ilms.clear()
        for sid in sids:
            self.close(sid)
        if self.proxy is not None:
            self.proxy.shutdown()


def install_network_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    uc: Uc,
    ilm_injector: GuestIlmInjector,
    *,
    enable_net: bool = False,
    enable_https_proxy: bool = True,
) -> HostNetworkBridge:
    """Install HLE hooks bridging MTK ABM/SOC APIs to host networking when enabled."""
    bridge = HostNetworkBridge(
        uc,
        ilm_injector,
        enable_net=enable_net,
        enable_https_proxy=enable_https_proxy,
    )
    if not enable_net:
        return bridge

    def _sp_u32(offset: int) -> int:
        sp = uc.reg_read(UC_ARM_REG_SP)
        return struct.unpack("<I", bytes(uc.mem_read(sp + offset, 4)))[0]

    def _read_cstr(ptr: int, limit: int = 256) -> str:
        if ptr == 0:
            return ""
        raw = bytes(uc.mem_read(ptr, limit))
        return raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")

    def _u8(v: int) -> int:
        return v & 0xFF

    def _i8(v: int) -> int:
        v &= 0xFF
        return v - 256 if v >= 128 else v

    def _i32(v: int) -> int:
        v &= 0xFFFFFFFF
        return v - 0x100000000 if v >= 0x80000000 else v

    def _on_abm_setup(_uc: Uc, _a: int) -> int:
        lp_ptr, *_ = hooks.read_args4(uc)
        return bridge.handle_abm_setup_req(lp_ptr)

    def _on_abm_disc(_uc: Uc, _a: int) -> int:
        lp_ptr, *_ = hooks.read_args4(uc)
        return bridge.handle_abm_disc_req(lp_ptr)

    def _on_soc_create(_uc: Uc, _a: int) -> int:
        domain, stype, proto, mod_id = hooks.read_args4(uc)
        nwk_acct = _sp_u32(0)
        return bridge.create(_u8(domain), _u8(stype), _u8(proto), mod_id, nwk_acct) & 0xFFFFFFFF

    def _on_soc_connect(_uc: Uc, _a: int) -> int:
        sid, addr_ptr, *_ = hooks.read_args4(uc)
        ip_b, port = bridge._parse_sockaddr(uc, addr_ptr)
        return bridge.connect(_i8(sid), ip_b, port) & 0xFFFFFFFF

    def _on_soc_send(_uc: Uc, _a: int) -> int:
        sid, buf_ptr, length, _flags = hooks.read_args4(uc)
        n = max(0, _i32(length))
        data = bytes(uc.mem_read(buf_ptr, n)) if (buf_ptr and n > 0) else b""
        return bridge.send(_i8(sid), data) & 0xFFFFFFFF

    def _on_soc_sendto(_uc: Uc, _a: int) -> int:
        sid, buf_ptr, length, _flags = hooks.read_args4(uc)
        addr_ptr = _sp_u32(0)
        n = max(0, _i32(length))
        data = bytes(uc.mem_read(buf_ptr, n)) if (buf_ptr and n > 0) else b""
        if addr_ptr == 0:
            return bridge.send(_i8(sid), data) & 0xFFFFFFFF
        ip_b, port = bridge._parse_sockaddr(uc, addr_ptr)
        return bridge.sendto(_i8(sid), data, ip_b, port) & 0xFFFFFFFF

    def _on_soc_recv(_uc: Uc, _a: int) -> int:
        sid, buf_ptr, length, _flags = hooks.read_args4(uc)
        n = _i32(length)
        if buf_ptr == 0 or n <= 0:
            return SOC_INVAL & 0xFFFFFFFF
        res = bridge.recv(_i8(sid), n)
        if isinstance(res, int):
            return res & 0xFFFFFFFF
        if res:
            uc.mem_write(buf_ptr, res)
        return len(res) & 0xFFFFFFFF

    def _on_soc_recvfrom(_uc: Uc, _a: int) -> int:
        sid, buf_ptr, length, _flags = hooks.read_args4(uc)
        fromaddr_ptr = _sp_u32(0)
        n = _i32(length)
        if buf_ptr == 0 or n <= 0:
            return SOC_INVAL & 0xFFFFFFFF
        res = bridge.recvfrom(_i8(sid), n)
        if isinstance(res, int):
            return res & 0xFFFFFFFF
        data, ip_b, port = res
        if data:
            uc.mem_write(buf_ptr, data)
        if fromaddr_ptr != 0:
            bridge._write_sockaddr(uc, fromaddr_ptr, ip_b, port, SOC_SOCK_DGRAM)
        return len(data) & 0xFFFFFFFF

    def _on_soc_close(_uc: Uc, _a: int) -> int:
        sid, *_ = hooks.read_args4(uc)
        return bridge.close(_i8(sid)) & 0xFFFFFFFF

    def _on_soc_shutdown(_uc: Uc, _a: int) -> int:
        sid, how, *_ = hooks.read_args4(uc)
        return bridge.shutdown_sock(_i8(sid), _u8(how)) & 0xFFFFFFFF

    def _on_soc_setsockopt(_uc: Uc, _a: int) -> int:
        sid, option, val_ptr, val_size = hooks.read_args4(uc)
        sz = max(0, min(16, _u8(val_size)))
        raw = bytes(uc.mem_read(val_ptr, sz)) if (val_ptr and sz > 0) else b""
        return bridge.setsockopt(_i8(sid), option, raw) & 0xFFFFFFFF

    def _on_soc_getsockopt(_uc: Uc, _a: int) -> int:
        sid, option, val_ptr, val_size = hooks.read_args4(uc)
        if val_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        res = bridge.getsockopt(_i8(sid), option, _u8(val_size))
        if isinstance(res, int):
            return res & 0xFFFFFFFF
        uc.mem_write(val_ptr, res)
        return SOC_SUCCESS

    def _on_soc_gethostbyname(_uc: Uc, _a: int) -> int:
        _is_blk, mod_id, req_id, dom_ptr = hooks.read_args4(uc)
        addr_ptr = _sp_u32(0)
        addr_len_ptr = _sp_u32(4)
        access_id = _u8(_sp_u32(8))
        nwk_acct = _sp_u32(12)
        if not dom_ptr or not addr_ptr or not addr_len_ptr:
            return SOC_INVAL & 0xFFFFFFFF
        dom = _read_cstr(dom_ptr)
        if not dom:
            return SOC_INVAL & 0xFFFFFFFF
        return bridge.gethostbyname(
            mod_id, _i32(req_id), dom, addr_ptr, addr_len_ptr, access_id, nwk_acct
        ) & 0xFFFFFFFF

    def _on_soc_abort_dns(_uc: Uc, _a: int) -> int:
        _by_mod, mod_id, by_req, req_id = hooks.read_args4(uc)
        if _u8(by_req):
            with bridge._lock:
                bridge._aborted_dns.add((mod_id, _i32(req_id)))
        return SOC_SUCCESS

    def _on_soc_getlocalip(_uc: Uc, _a: int) -> int:
        ip_ptr, *_ = hooks.read_args4(uc)
        if ip_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        uc.mem_write(ip_ptr, _VIRTUAL_LOCAL_IP)
        return SOC_SUCCESS

    def _on_soc_get_acct_localip(_uc: Uc, _a: int) -> int:
        sid, ip_ptr, *_ = hooks.read_args4(uc)
        if ip_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        if bridge._get_sock(_i8(sid)) is None:
            return SOC_INVALID_SOCKET & 0xFFFFFFFF
        uc.mem_write(ip_ptr, _VIRTUAL_LOCAL_IP)
        return SOC_SUCCESS

    def _on_soc_getsockaddr(_uc: Uc, _a: int) -> int:
        sid, is_local, addr_ptr, *_ = hooks.read_args4(uc)
        if addr_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        vsock = bridge._get_sock(_i8(sid))
        if vsock is None:
            return SOC_INVALID_SOCKET & 0xFFFFFFFF
        if _u8(is_local):
            bridge._write_sockaddr(uc, addr_ptr, _VIRTUAL_LOCAL_IP, 1024 + vsock.sid, vsock.sock_type)
            return SOC_SUCCESS
        if not vsock.connected:
            return SOC_NOTCONN & 0xFFFFFFFF
        bridge._write_sockaddr(uc, addr_ptr, vsock.peer_ip, vsock.peer_port, vsock.sock_type)
        return SOC_SUCCESS

    def _on_soc_ready_for_read(_uc: Uc, _a: int) -> int:
        sid, *_ = hooks.read_args4(uc)
        return bridge.ready_for_read(_i8(sid))

    def _on_soc_bind(_uc: Uc, _a: int) -> int:
        sid, addr_ptr, *_ = hooks.read_args4(uc)
        if addr_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        _ip, port = bridge._parse_sockaddr(uc, addr_ptr)
        return bridge.bind_sock(_i8(sid), port) & 0xFFFFFFFF

    def _reg(name: str, cb) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.register(name, sym.addr, cb, return_to_lr=True, thumb=(sym.kind == "T"))

    _reg("l4c_ps_exe_abm_setup_req_hdlr", _on_abm_setup)
    _reg("l4c_ps_exe_abm_disc_req_hdlr", _on_abm_disc)
    _reg("soc_create", _on_soc_create)
    _reg("soc_connect", _on_soc_connect)
    _reg("soc_send", _on_soc_send)
    _reg("soc_sendto", _on_soc_sendto)
    _reg("soc_recv", _on_soc_recv)
    _reg("soc_recvfrom", _on_soc_recvfrom)
    _reg("soc_close", _on_soc_close)
    _reg("soc_shutdown", _on_soc_shutdown)
    _reg("soc_setsockopt", _on_soc_setsockopt)
    _reg("soc_getsockopt", _on_soc_getsockopt)
    _reg("soc_gethostbyname", _on_soc_gethostbyname)
    _reg("soc_abort_dns_query", _on_soc_abort_dns)
    _reg("soc_getlocalip", _on_soc_getlocalip)
    _reg("soc_get_account_localip", _on_soc_get_acct_localip)
    _reg("soc_getsockaddr", _on_soc_getsockaddr)
    _reg("soc_ready_for_read", _on_soc_ready_for_read)
    _reg("soc_bind", _on_soc_bind)

    if enable_net and enable_https_proxy:
        _reg("QQBIsLocalWWW", lambda _uc, _a: 0)

        def _clear_qqb_force_proxy(uc_inst: Uc, _a: int) -> None:
            ctx = uc_inst.reg_read(UC_ARM_REG_R0)
            if (0x00001000 <= ctx < 0x02000000) or (0xF0000000 <= ctx < 0xF2000000):
                uc_inst.mem_write(ctx + 0x72, b"\x00")

        for qqb_fn in ("BrowserApp_HttpGet", "BrowserApp_HttpGetThroughDirectWap"):
            sym = syms.get_symbol(qqb_fn)
            if sym is not None and not hooks.is_handled(sym.addr):
                hooks.register(
                    qqb_fn,
                    sym.addr,
                    _clear_qqb_force_proxy,
                    passthrough=True,
                    thumb=(sym.kind == "T"),
                )

    return bridge

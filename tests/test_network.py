from __future__ import annotations

import base64
import datetime
import gzip
import hashlib
import http.server
import io
import ipaddress
import secrets
import shutil
import socket
import socketserver
import ssl
import struct
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image
from unicorn import UC_ARCH_ARM, UC_MODE_ARM, Uc

from mtk6235.hle.boot_mmu import install_boot_mmu_hooks
from mtk6235.hle.hooks import HookManager
from mtk6235.hle.network import (
    ABM_L4C_SAP,
    MOD_ABM,
    MOD_L4C,
    MOD_SOC,
    MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND,
    MSG_ID_APP_SOC_NOTIFY_IND,
    MSG_ID_L4C_PS_ABM_DISC_RSP,
    MSG_ID_L4C_PS_ABM_SETUP_RSP,
    SOC_APP_SAP,
    SOC_ASYNC,
    SOC_CLOSE,
    SOC_CONNECT,
    SOC_LIMIT_RESOURCE,
    SOC_NBIO,
    SOC_NREAD,
    SOC_READ,
    SOC_SOCK_DGRAM,
    SOC_SOCK_SMS,
    SOC_SOCK_STREAM,
    SOC_SUCCESS,
    SOC_WOULDBLOCK,
    SOC_WRITE,
    HostNetworkBridge,
    HttpForwardingProxy,
    ImageTooLargeError,
    _FeaturePhoneHtmlTranscoder,
    _transcode_html_if_needed,
    _transcode_image,
)
from mtk6235.machine import MT6235Machine
from mtk6235.symbols import Symbol, SymbolTable
from run import BootAnimSkipper


class _FakeUc:
    def __init__(self, base: int = 0x1000, size: int = 0x2000) -> None:
        self.base = base
        self.mem = bytearray(size)

    def mem_read(self, addr: int, size: int) -> bytes:
        off = addr - self.base
        return bytes(self.mem[off : off + size])

    def mem_write(self, addr: int, data: bytes) -> None:
        off = addr - self.base
        self.mem[off : off + len(data)] = data


class _FakeIlmInjector:
    def __init__(self) -> None:
        self.events: list[tuple[int, int, int, int, bytes]] = []

    def enqueue(self, src_mod: int, dest_mod: int, sap_id: int, msg_id: int, payload: bytes = b"") -> None:
        self.events.append((src_mod, dest_mod, sap_id, msg_id, payload))


def _recv_all(sock: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def test_http_forwarding_proxy_direct_and_cmwap_and_gzip() -> None:
    html_payload = b'<html><body><a href="https://example.test/next">Next</a></body></html>'
    gz_payload = gzip.compress(html_payload)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/gz":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz_payload)))
                self.end_headers()
                self.wfile.write(gz_payload)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"hello")

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    srv_th = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_th.start()
    proxy = HttpForwardingProxy(timeout=5.0)
    try:
        # 1. CMWAP full-URL proxy request with gzip + https:// HTML link rewrite
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"GET http://127.0.0.1:{port}/gz HTTP/1.1\r\n"
                f"Host: 10.0.0.172\r\nX-Online-Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            resp = _recv_all(s)
        head, _, body = resp.partition(b"\r\n\r\n")
        assert b"200 OK" in head
        assert b"Content-Encoding" not in head
        assert b'href="http://example.test/next"' in body

        # 2. Direct port-80-style relative path + X-Online-Host
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"GET /plain HTTP/1.1\r\nHost: 10.0.0.172\r\nX-Online-Host: 127.0.0.1:{port}\r\n\r\n".encode("ascii")
            )
            resp2 = _recv_all(s)
        assert resp2.endswith(b"\r\n\r\nhello")
    finally:
        proxy.shutdown()
        srv.shutdown()
        srv.server_close()


def _generate_self_signed_localhost_cert(key_pem: Path, cert_pem: Path) -> None:
    """Generate an ephemeral ECDSA P-256 self-signed X.509 v3 cert for 127.0.0.1 in pure Python."""
    p = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
    a = p - 3
    n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
    g = (
        0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
        0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
    )

    def _ec_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
        if p1 is None:
            return p2
        if p2 is None:
            return p1
        x1, y1 = p1
        x2, y2 = p2
        if x1 == x2:
            if (y1 + y2) % p == 0:
                return None
            lam = ((3 * x1 * x1 + a) * pow(2 * y1, -1, p)) % p
        else:
            lam = ((y2 - y1) * pow(x2 - x1, -1, p)) % p
        x3 = (lam * lam - x1 - x2) % p
        y3 = (lam * (x1 - x3) - y1) % p
        return (x3, y3)

    def _ec_mul(k: int, point: tuple[int, int]) -> tuple[int, int]:
        res: tuple[int, int] | None = None
        cur: tuple[int, int] | None = point
        while k > 0:
            if k & 1:
                res = _ec_add(res, cur)
            cur = _ec_add(cur, cur)
            k >>= 1
        assert res is not None
        return res

    def _der_len(length: int) -> bytes:
        if length < 0x80:
            return bytes([length])
        raw_len = length.to_bytes((length.bit_length() + 7) // 8, "big")
        return bytes([0x80 | len(raw_len)]) + raw_len

    def _tlv(tag: int, content: bytes) -> bytes:
        return bytes([tag]) + _der_len(len(content)) + content

    def _der_int(val: int) -> bytes:
        if val == 0:
            return b"\x02\x01\x00"
        raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
        if raw[0] & 0x80:
            raw = b"\x00" + raw
        return _tlv(0x02, raw)

    def _der_oid(arcs: tuple[int, ...]) -> bytes:
        out = bytearray([arcs[0] * 40 + arcs[1]])
        for arc in arcs[2:]:
            chunks = [arc & 0x7F]
            arc >>= 7
            while arc:
                chunks.append((arc & 0x7F) | 0x80)
                arc >>= 7
            out.extend(reversed(chunks))
        return _tlv(0x06, bytes(out))

    def _to_pem(label: str, der_bytes: bytes) -> str:
        b64 = base64.encodebytes(der_bytes).decode("ascii")
        return f"-----BEGIN {label}-----\n{b64}-----END {label}-----\n"

    d = secrets.randbelow(n - 1) + 1
    qx, qy = _ec_mul(d, g)
    pub_point = b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")

    oid_ec_pubkey = _der_oid((1, 2, 840, 10045, 2, 1))
    oid_prime256v1 = _der_oid((1, 2, 840, 10045, 3, 1, 7))
    oid_ecdsa_sha256 = _der_oid((1, 2, 840, 10045, 4, 3, 2))
    oid_cn = _der_oid((2, 5, 4, 3))
    oid_bc = _der_oid((2, 5, 29, 19))
    oid_san = _der_oid((2, 5, 29, 17))

    ec_priv_der = _tlv(
        0x30,
        _der_int(1)
        + _tlv(0x04, d.to_bytes(32, "big"))
        + _tlv(0xA1, _tlv(0x03, b"\x00" + pub_point)),
    )
    pkcs8_der = _tlv(
        0x30,
        _der_int(0) + _tlv(0x30, oid_ec_pubkey + oid_prime256v1) + _tlv(0x04, ec_priv_der),
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    not_before = (now - datetime.timedelta(days=1)).strftime("%y%m%d%H%M%SZ").encode("ascii")
    not_after = (now + datetime.timedelta(days=7)).strftime("%y%m%d%H%M%SZ").encode("ascii")
    name_der = _tlv(0x30, _tlv(0x31, _tlv(0x30, oid_cn + _tlv(0x0C, b"127.0.0.1"))))

    ext_bc = _tlv(0x30, oid_bc + b"\x01\x01\xff" + _tlv(0x04, _tlv(0x30, b"\x01\x01\xff")))
    ext_san = _tlv(
        0x30,
        oid_san + _tlv(0x04, _tlv(0x30, _tlv(0x87, ipaddress.IPv4Address("127.0.0.1").packed))),
    )

    tbs_cert = _tlv(
        0x30,
        _tlv(0xA0, _der_int(2))
        + _der_int(secrets.randbits(63) | 1)
        + _tlv(0x30, oid_ecdsa_sha256)
        + name_der
        + _tlv(0x30, _tlv(0x17, not_before) + _tlv(0x17, not_after))
        + name_der
        + _tlv(0x30, _tlv(0x30, oid_ec_pubkey + oid_prime256v1) + _tlv(0x03, b"\x00" + pub_point))
        + _tlv(0xA3, _tlv(0x30, ext_bc + ext_san)),
    )

    z = int.from_bytes(hashlib.sha256(tbs_cert).digest(), "big")
    while True:
        k = secrets.randbelow(n - 1) + 1
        rx, _ = _ec_mul(k, g)
        r = rx % n
        if r == 0:
            continue
        s = (pow(k, -1, n) * (z + r * d)) % n
        if s != 0:
            break
    sig_der = _tlv(0x30, _der_int(r) + _der_int(s))
    cert_der = _tlv(0x30, tbs_cert + _tlv(0x30, oid_ecdsa_sha256) + _tlv(0x03, b"\x00" + sig_der))

    key_pem.write_text(_to_pem("PRIVATE KEY", pkcs8_der), encoding="ascii")
    cert_pem.write_text(_to_pem("CERTIFICATE", cert_der), encoding="ascii")


def test_http_forwarding_proxy_http_to_https_redirect_and_connect(tmp_path: Path) -> None:
    key_pem = tmp_path / "key.pem"
    cert_pem = tmp_path / "cert.pem"
    _generate_self_signed_localhost_cert(key_pem, cert_pem)

    class _TlsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'<html><a href="https://127.0.0.1/ok">TLS_DOWNGRADE_OK</a></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Strict-Transport-Security", "max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    tls_srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _TlsHandler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    tls_srv.socket = srv_ctx.wrap_socket(tls_srv.socket, server_side=True)
    tls_port = tls_srv.server_address[1]
    threading.Thread(target=tls_srv.serve_forever, daemon=True).start()

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(301)
            self.send_header("Location", f"https://127.0.0.1:{tls_port}/secure")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    http_srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _RedirectHandler)
    http_port = http_srv.server_address[1]
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()

    # Raw TCP echo server for CONNECT tunnel check
    echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo_srv.bind(("127.0.0.1", 0))
    echo_srv.listen(4)
    echo_port = echo_srv.getsockname()[1]

    def _echo_once() -> None:
        conn, _ = echo_srv.accept()
        with conn:
            data = conn.recv(1024)
            conn.sendall(b"ECHO:" + data)

    threading.Thread(target=_echo_once, daemon=True).start()

    cli_ctx = ssl.create_default_context(cafile=str(cert_pem))
    proxy = HttpForwardingProxy(timeout=5.0, ssl_context=cli_ctx)
    try:
        # 1. Plain HTTP -> 301 -> HTTPS -> downgraded HTTP/1.1 200 OK
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(f"GET http://127.0.0.1:{http_port}/start HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii"))
            resp = _recv_all(s)
        head, _, body = resp.partition(b"\r\n\r\n")
        assert b"200 OK" in head
        assert b"Strict-Transport-Security" not in head
        assert b"TLS_DOWNGRADE_OK" in body
        assert b'href="http://127.0.0.1/ok"' in body

        # 2. HTTP CONNECT tunnel
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii"))
            established = s.recv(1024)
            assert b"200 Connection Established" in established
            s.sendall(b"ping")
            assert s.recv(1024) == b"ECHO:ping"
    finally:
        proxy.shutdown()
        tls_srv.shutdown()
        tls_srv.server_close()
        http_srv.shutdown()
        http_srv.server_close()
        echo_srv.close()


def test_host_network_bridge_tcp_udp_dns_sms_and_abm() -> None:
    uc = _FakeUc()
    ilm = _FakeIlmInjector()
    bridge = HostNetworkBridge(uc, ilm, enable_net=True, enable_https_proxy=False)  # type: ignore[arg-type]

    # TCP echo server
    tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_srv.bind(("127.0.0.1", 0))
    tcp_srv.listen(4)
    tcp_port = tcp_srv.getsockname()[1]

    def _tcp_worker() -> None:
        conn, _ = tcp_srv.accept()
        with conn:
            msg = conn.recv(1024)
            conn.sendall(b"SRV:" + msg)

    threading.Thread(target=_tcp_worker, daemon=True).start()

    # UDP echo server
    udp_srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_srv.bind(("127.0.0.1", 0))
    udp_port = udp_srv.getsockname()[1]

    def _udp_worker() -> None:
        data, addr = udp_srv.recvfrom(1024)
        udp_srv.sendto(b"UDP:" + data, addr)

    threading.Thread(target=_udp_worker, daemon=True).start()

    try:
        # 1. TCP socket lifecycle
        sid = bridge.create(0, SOC_SOCK_STREAM, 0, 120, 1)
        assert sid >= 0
        assert bridge.setsockopt(sid, SOC_NBIO, b"\x01") == SOC_SUCCESS
        assert bridge.setsockopt(sid, SOC_ASYNC, bytes([SOC_READ | SOC_CONNECT | SOC_CLOSE])) == SOC_SUCCESS
        assert bridge.connect(sid, socket.inet_aton("127.0.0.1"), tcp_port) == SOC_WOULDBLOCK

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            bridge.on_frame_tick()
            if any(e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][1] == SOC_CONNECT for e in ilm.events):
                break
            time.sleep(0.01)
        assert any(e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][:3] == struct.pack("<bBB", sid, SOC_CONNECT, 1) for e in ilm.events)

        assert bridge.send(sid, b"hello") == 5
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            bridge.on_frame_tick()
            if bridge.ready_for_read(sid):
                nread = struct.unpack("<I", bridge.getsockopt(sid, SOC_NREAD, 4))[0]  # type: ignore[arg-type]
                if nread >= 9:
                    break
            time.sleep(0.01)

        assert bridge.recv(sid, 64) == b"SRV:hello"
        # Wait briefly for EOF -> SOC_CLOSE only after buffer drained
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            bridge.on_frame_tick()
            if any(e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][1] == SOC_CLOSE for e in ilm.events):
                break
            time.sleep(0.01)
        assert bridge.close(sid) == SOC_SUCCESS

        # 2. UDP sendto/recvfrom
        usid = bridge.create(0, SOC_SOCK_DGRAM, 0, 120, 1)
        assert usid >= 0
        assert bridge.sendto(usid, b"hi", socket.inet_aton("127.0.0.1"), udp_port) == 2
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if bridge.ready_for_read(usid):
                break
            time.sleep(0.01)
        pkt = bridge.recvfrom(usid, 64)
        assert isinstance(pkt, tuple) and pkt[0] == b"UDP:hi" and pkt[2] == udp_port
        assert bridge.close(usid) == SOC_SUCCESS

        # 3. DNS IPv4 literal (sync) & localhost (async ILM 0x1883)
        addr_ptr, len_ptr = 0x1200, 0x1220
        assert bridge.gethostbyname(120, 11, "93.184.216.34", addr_ptr, len_ptr, 1, 5) == SOC_SUCCESS
        assert uc.mem_read(addr_ptr, 4) == bytes((93, 184, 216, 34))
        assert uc.mem_read(len_ptr, 1) == b"\x04"

        ilm.events.clear()
        assert bridge.gethostbyname(120, 42, "localhost", addr_ptr, len_ptr, 7, 9) == SOC_WOULDBLOCK
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            bridge.on_frame_tick()
            if any(e[3] == MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND for e in ilm.events):
                break
            time.sleep(0.01)
        dns_ev = next(e for e in ilm.events if e[3] == MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND)
        assert dns_ev[:3] == (MOD_SOC, 120, SOC_APP_SAP)
        assert dns_ev[4][0] == 1
        assert struct.unpack_from("<i", dns_ev[4], 4)[0] == 42
        assert dns_ev[4][8] == 7
        assert dns_ev[4][16] == 4
        assert dns_ev[4][17:21] == bytes((127, 0, 0, 1))

        # 4. SOCK_SMS virtual stub + ABM setup/disc
        ssid = bridge.create(0, SOC_SOCK_SMS, 0, 79, 0)
        assert ssid >= 0
        assert bridge.recv(ssid, 32) == SOC_WOULDBLOCK
        assert bridge.close(ssid) == SOC_SUCCESS

        ilm.events.clear()
        uc.mem_write(0x1300, b"\x00\x00\x00\x00\x03\x00\x00\x00")
        bridge.handle_abm_setup_req(0x1300)
        bridge.handle_abm_disc_req(0x1300)
        bridge.on_frame_tick()
        setup_ev = next(e for e in ilm.events if e[3] == MSG_ID_L4C_PS_ABM_SETUP_RSP)
        disc_ev = next(e for e in ilm.events if e[3] == MSG_ID_L4C_PS_ABM_DISC_RSP)
        assert setup_ev[:3] == (MOD_L4C, MOD_ABM, ABM_L4C_SAP)
        assert setup_ev[4][0] == 1 and setup_ev[4][4] == 3 and setup_ev[4][8:12] == bytes((10, 0, 2, 15))
        assert disc_ev[:3] == (MOD_L4C, MOD_ABM, ABM_L4C_SAP)
        assert disc_ev[4][0] == 1 and disc_ev[4][4] == 3
    finally:
        bridge.shutdown()
        tcp_srv.close()
        udp_srv.close()


def test_net_flag_auto_enables_virtual_sim_and_cli(
    tmp_path: Path, monkeypatch, firmware_dir: Path
) -> None:
    monkeypatch.setenv("MTK6235_CONFIG", "")
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "net_vsim.img", enable_sd=False, enable_net=True) as m:
        assert m.network.enabled is True
        assert m.network.proxy is not None
        assert m.virtual_sim is not None  # --net auto-enables virtual SIM

    import run as run_mod

    captured: dict[str, object] = {}

    class _DummyAudio:
        def shutdown(self) -> None:
            pass

    class _DummyDisk:
        def flush(self) -> None:
            pass

    class _DummyLcd:
        frame_count = 0
        saved_count = 0

    class _DummyDiag:
        fatal_error = None

    class _FakeMachine:
        def __init__(self, *args, **kwargs) -> None:
            del args
            captured["kwargs"] = kwargs
            self.syms = {}
            self.lcd = _DummyLcd()
            self.diag = _DummyDiag()
            self.audio = _DummyAudio()
            self.disk = _DummyDisk()
            self.sd_disk = None
            self.total_steps = 0
            self.irq_injected_count = 0

        def run(self, max_steps: int = 0, slice_size: int = 250_000) -> None:
            del max_steps, slice_size

        def status_summary(self) -> str:
            return "ok"

    monkeypatch.setattr(run_mod, "MT6235Machine", _FakeMachine)
    monkeypatch.setattr(
        sys, "argv", ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10", "--net"]
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_net"] is True
    assert captured["kwargs"]["enable_https_proxy"] is True
    assert captured["kwargs"]["enable_virtual_sim"] is True

    captured.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10", "--net", "--no-https-proxy"],
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_net"] is True
    assert captured["kwargs"]["enable_https_proxy"] is False


def test_firmware_boot_with_network_bridge_and_live_socket_flow(
    tmp_path: Path, firmware_dir: Path, base_nand_image: Path, base_sd_image: Path
) -> None:
    nand_img = tmp_path / "net_nand.img"
    sd_img = tmp_path / "net_sd.img"
    shutil.copy2(base_nand_image, nand_img)
    shutil.copy2(base_sd_image, sd_img)

    with MT6235Machine(
        firmware_dir,
        disk_path=nand_img,
        sd_path=sd_img,
        enable_sd=True,
        enable_camera=False,
        enable_net=True,
        enable_https_proxy=True,
    ) as m:
        skipper = BootAnimSkipper(m)

        def wait_ticks(ticks: int) -> None:
            target = m.tdma_ticks + ticks
            while m.tdma_ticks < target and m.diag.fatal_error is None:
                ok, _ = m.step_slice(250_000)
                skipper.step()
                assert ok, m.diag.fatal_error

        def tap(key: str, post_ticks: int = 160) -> None:
            assert m.keypad.press(key)
            wait_ticks(25)
            assert m.keypad.release(key)
            wait_ticks(post_ticks)

        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            skipper.step()
            assert ok, m.diag.fatal_error
        assert "EntryIdleScreen" in m.milestones_hit
        assert m.virtual_sim is not None and m.network.enabled is True
        wait_ticks(200)

        # Open 互联网 menu -> launch app, verify no crash when SOC/ABM hooks active
        tap("RSK", 160)
        tap("RIGHT", 100)
        tap("OK", 250)
        assert m.diag.fatal_error is None


def test_qq2010_launch_does_not_crash_on_connect(
    tmp_path: Path, firmware_dir: Path, base_nand_image: Path, base_sd_image: Path
) -> None:
    nand_img = tmp_path / "qq2010_nand.img"
    sd_img = tmp_path / "qq2010_sd.img"
    shutil.copy2(base_nand_image, nand_img)
    shutil.copy2(base_sd_image, sd_img)

    with MT6235Machine(
        firmware_dir,
        disk_path=nand_img,
        sd_path=sd_img,
        enable_sd=True,
        enable_camera=False,
        enable_net=True,
        enable_https_proxy=True,
    ) as m:
        skipper = BootAnimSkipper(m)

        def wait_ticks(ticks: int) -> None:
            target = m.tdma_ticks + ticks
            while m.tdma_ticks < target and m.diag.fatal_error is None:
                ok, _ = m.step_slice(250_000)
                skipper.step()
                assert ok, m.diag.fatal_error

        def tap(key: str, post_ticks: int = 160) -> None:
            assert m.keypad.press(key)
            wait_ticks(25)
            assert m.keypad.release(key)
            wait_ticks(post_ticks)

        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            skipper.step()
            assert ok, m.diag.fatal_error
        wait_ticks(200)

        # 互联网菜单默认焦点为 QQ2010：等待后台 conf.3g.qq.com 轮询结束，确认无 SOC_WRITE 复位崩溃且不泄漏 QMEMMGR
        tap("RSK", 160)
        tap("OK", 250)
        for _ in range(6):
            wait_ticks(60)
            time.sleep(0.002)
        assert m.diag.fatal_error is None
        assert m.network.connect_count >= 1

        # 先验证进入 QQ（16842753.tmc）及其登录页不会因 QMEMMGR 耗尽导致 QImage_Create 返回 NULL 崩溃
        tap("OK", 450)
        assert m.diag.fatal_error is None
        tap("OK", 450)
        assert m.diag.fatal_error is None

        # 退出 QQ（返回九宫格 -> RSK 退出 -> LSK 确定）回到 QQ2010 列表，再进入 QQ浏览器 打开内置站点链接
        tap("LSK", 150)
        tap("UP", 80)
        tap("OK", 250)
        tap("RSK", 160)
        tap("LSK", 250)
        tap("DOWN", 80)
        tap("OK", 450)
        tap("DOWN", 60)
        tap("DOWN", 60)
        tap("DOWN", 60)
        tap("OK", 150)
        tap("DOWN", 60)
        prev_recv = m.network.bytes_received
        tap("OK", 600)
        deadline = time.monotonic() + 5.0
        while m.network.bytes_received == prev_recv and time.monotonic() < deadline and m.diag.fatal_error is None:
            wait_ticks(20)
            time.sleep(0.005)
        assert m.network.bytes_received > prev_recv
        # 收到 502 响应后再继续推进若干帧，确保 16908289.tmc 的错误处理分支与 vtbl[12] 桩完整执行不崩溃
        wait_ticks(400)
        assert m.diag.fatal_error is None


def test_html_xhtml_mp_and_image_transcoding() -> None:
    # 1. Complex HTML5 UTF-8 -> clean XHTML-MP (scripts/styles/svg stripped, https -> http, well-formed)
    raw_html = (
        "<!doctype html><html><head><title>测试页面</title>"
        "<script>alert(1);</script><style>body{color:red}</style></head>"
        '<body><svg><rect width="10" height="10"/></svg>'
        '<h1>欢迎</h1><p><a href="https://example.com/go">跳转</a></p>'
        '<form action="https://example.com/s"><input name="q" /><button>Go</button></form>'
        "</body></html>"
    ).encode("utf-8")
    out, out_ct = _transcode_html_if_needed(raw_html, "text/html; charset=utf-8", "http://example.com/")
    assert out_ct == "application/vnd.wap.xhtml+xml; charset=utf-8"
    assert b"application/xhtml+xml" not in out_ct.encode()
    assert b"-//WAPFORUM//DTD XHTML Mobile 1.0//EN" in out
    assert b"alert(1)" not in out and b"color:red" not in out and b"<svg" not in out
    assert b'href="http://example.com/go"' in out and b'action="http://example.com/s"' in out
    assert b'type="text"' in out
    assert "测试页面".encode("utf-8") in out and "欢迎".encode("utf-8") in out

    # 2. GB18030 meta charset decoding + >48 KiB truncation still well-formed & bounded
    gb_body = (
        "<html><head><meta charset='gb2312'><title>新浪</title></head><body>"
        + ("<p>中文新闻内容</p>" * 4000)
        + "</body></html>"
    ).encode("gb18030")
    gb_out, gb_ct = _transcode_html_if_needed(gb_body, "text/html", "http://sina.cn/")
    assert gb_ct == "application/vnd.wap.xhtml+xml; charset=utf-8"
    assert len(gb_out) <= 49_152
    assert gb_out.rstrip().endswith(b"</html>")
    assert "中文新闻内容".encode("utf-8") in gb_out

    # 3. Clean native vnd.wap.xhtml+xml is preserved (only https -> http)
    native_wap = b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><a href="https://a.test/">Go</a></body></html>'
    wap_out, wap_ct = _transcode_html_if_needed(native_wap, "application/vnd.wap.xhtml+xml")
    assert wap_ct == "application/vnd.wap.xhtml+xml"
    assert b'href="http://a.test/"' in wap_out

    # 4. Direct parser usage leaves no fallback artifacts
    tr = _FeaturePhoneHtmlTranscoder(base_url="http://site.test/a/b")
    tr.feed('<p><a href="//cdn.site.test/x">CDN</a></p>')
    tr.close()
    assert b'href="http://cdn.site.test/x"' in tr.finish()

    # 5. Image transcoding: WebP and oversized PNG -> compact baseline JPEG <= 220px
    webp_buf = io.BytesIO()
    Image.new("RGBA", (300, 150), (20, 120, 220, 200)).save(webp_buf, format="WEBP")
    jpg_bytes, jpg_ct = _transcode_image(webp_buf.getvalue(), "image/webp")
    assert jpg_ct == "image/jpeg"
    with Image.open(io.BytesIO(jpg_bytes)) as im_out:
        assert im_out.format == "JPEG"
        assert max(im_out.size) <= 220

    png_buf = io.BytesIO()
    Image.new("RGBA", (640, 480), (255, 80, 40, 255)).save(png_buf, format="PNG")
    jpg2_bytes, jpg2_ct = _transcode_image(png_buf.getvalue(), "image/png")
    assert jpg2_ct == "image/jpeg"
    with Image.open(io.BytesIO(jpg2_bytes)) as im2:
        assert max(im2.size) <= 220


def test_proxy_dead_relay_fast_fail_and_xhtml_502() -> None:
    proxy = HttpForwardingProxy(timeout=2.0)
    try:
        with socket.create_connection((proxy.host, proxy.port), timeout=3.0) as s:
            s.sendall(b"GET http://mttbro.3g.qq.com:8080/ HTTP/1.1\r\nHost: mttbro.3g.qq.com:8080\r\n\r\n")
            resp = _recv_all(s)
        head, _, body = resp.partition(b"\r\n\r\n")
        assert b"502 Bad Gateway" in head
        assert b"application/vnd.wap.xhtml+xml" in head
        assert b"Relay disabled: mttbro.3g.qq.com" in body

        with socket.create_connection((proxy.host, proxy.port), timeout=3.0) as s:
            s.sendall(b"CONNECT mttbro.3g.qq.com:8080 HTTP/1.1\r\nHost: mttbro.3g.qq.com:8080\r\n\r\n")
            resp2 = _recv_all(s)
        assert b"502 Bad Gateway" in resp2 and b"application/vnd.wap.xhtml+xml" in resp2

        # QQ2010 后台配置轮询 conf.3g.qq.com 必须快速返回 200 空响应，避免固件 COMMSOCKET 502 重试泄漏 QMEMMGR 堆
        with socket.create_connection((proxy.host, proxy.port), timeout=3.0) as s:
            s.sendall(
                b"POST /newConf/n HTTP/1.1\r\nHost: 10.0.0.172:80\r\n"
                b"X-Online-Host: conf.3g.qq.com:80\r\nContent-Length: 0\r\n\r\n"
            )
            resp3 = _recv_all(s)
        assert resp3.startswith(b"HTTP/1.1 200 OK\r\n") and b"Content-Length: 0" in resp3
    finally:
        proxy.shutdown()


def test_bridge_max_sockets_32_soc_write_and_read_renotify() -> None:
    uc = _FakeUc()
    ilm = _FakeIlmInjector()
    bridge = HostNetworkBridge(uc, ilm, enable_net=True, enable_https_proxy=False)  # type: ignore[arg-type]
    assert bridge.MAX_SOCKETS == 32

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _srv_once() -> None:
        conn, _ = srv.accept()
        with conn:
            conn.sendall(b"PENDING_BYTES")
            time.sleep(0.15)

    threading.Thread(target=_srv_once, daemon=True).start()
    sids: list[int] = []
    try:
        sid = bridge.create(0, SOC_SOCK_STREAM, 0, 120, 1)
        assert sid == 0
        sids.append(sid)
        assert bridge.setsockopt(sid, SOC_ASYNC, bytes([SOC_READ | SOC_WRITE | SOC_CONNECT | SOC_CLOSE])) == SOC_SUCCESS
        assert bridge.connect(sid, socket.inet_aton("127.0.0.1"), port) == SOC_WOULDBLOCK

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            bridge.on_frame_tick()
            events = [e[4][1] for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND]
            if SOC_CONNECT in events and SOC_READ in events:
                break
            time.sleep(0.01)

        events = [e[4][1] for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND]
        assert SOC_CONNECT in events
        # 未经历 soc_send -> SOC_WOULDBLOCK 时严禁主动派发 SOC_WRITE（避免 QQ2010 等应用空回调崩溃）
        assert SOC_WRITE not in events
        assert SOC_READ in events

        # 仅当 send() 在连接中返回 SOC_WOULDBLOCK 后，连接就绪时才应派发 SOC_WRITE
        gate = threading.Event()
        srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv2.bind(("127.0.0.1", 0))
        srv2.listen(4)
        port2 = srv2.getsockname()[1]
        try:
            sid2 = bridge.create(0, SOC_SOCK_STREAM, 0, 120, 1)
            assert sid2 >= 0
            sids.append(sid2)
            assert bridge.setsockopt(sid2, SOC_ASYNC, bytes([SOC_WRITE | SOC_CONNECT])) == SOC_SUCCESS
            vsock2 = bridge._get_sock(sid2)
            assert vsock2 is not None
            # 模拟连接尚未完成时上层调用 send() 遇到 SOC_WOULDBLOCK
            vsock2.connecting = True
            assert bridge.send(sid2, b"deferred") == SOC_WOULDBLOCK
            vsock2.connecting = False
            ilm.events.clear()
            assert bridge.connect(sid2, socket.inet_aton("127.0.0.1"), port2) == SOC_WOULDBLOCK
            conn2, _ = srv2.accept()
            conn2.close()
            deadline2 = time.monotonic() + 3.0
            while time.monotonic() < deadline2:
                bridge.on_frame_tick()
                ev2 = [e[4][1] for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][0] == sid2]
                if SOC_CONNECT in ev2 and SOC_WRITE in ev2:
                    break
                time.sleep(0.01)
            ev2 = [e[4][1] for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][0] == sid2]
            assert SOC_CONNECT in ev2
            assert SOC_WRITE in ev2
            # 再次设置 SOC_ASYNC 且未重新阻塞时不应重复触发 SOC_WRITE
            ilm.events.clear()
            assert bridge.setsockopt(sid2, SOC_ASYNC, bytes([SOC_WRITE | SOC_CONNECT])) == SOC_SUCCESS
            bridge.on_frame_tick()
            ev2_after = [e[4][1] for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][0] == sid2]
            assert SOC_WRITE not in ev2_after
        finally:
            gate.set()
            srv2.close()

        # Leave bytes unread across 30 frame ticks -> expect at least one SOC_READ re-notification
        ilm.events.clear()
        for _ in range(30):
            bridge.on_frame_tick()
        renotify = [e for e in ilm.events if e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][1] == SOC_READ]
        assert len(renotify) >= 1

        # Verify 32-socket capacity before hitting SOC_LIMIT_RESOURCE
        while len(sids) < 32:
            nsid = bridge.create(0, SOC_SOCK_SMS, 0, 79, 0)
            assert nsid >= 0
            sids.append(nsid)
        assert bridge.create(0, SOC_SOCK_SMS, 0, 79, 0) == SOC_LIMIT_RESOURCE
    finally:
        bridge.shutdown()
        srv.close()


def test_icache_invalidation_dual_alias_and_cp15_hooks() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.mem_map(0x00000000, 0x00200000)
    uc.mem_map(0xF0000000, 0x00200000)
    hooks = HookManager(uc)

    # Should cleanly handle both PA and VA LPSDRAM aliases without raising
    hooks.invalidate_cache(0x00010001, 64)
    hooks.invalidate_cache(0xF0010001, 64)
    hooks.invalidate_cache(0x01FF0000, 0x00200000)

    syms = SymbolTable(
        [
            Symbol(0x1000, "T", "cp15_invalidate_icache"),
            Symbol(0x1010, "T", "cp15_invalidate_icache_region"),
            Symbol(0x1020, "T", "cp15_invalidate_idcache_region"),
            Symbol(0x1030, "T", "cp15_invalidate_idcache_single"),
            Symbol(0x1040, "T", "cp15_drain_write_buffer"),
        ]
    )
    install_boot_mmu_hooks(hooks, syms)
    for addr in (0x1000, 0x1010, 0x1020, 0x1030):
        assert addr in hooks._hooks
    assert 0x1040 in hooks._patched


def test_proxy_request_response_decompress_and_image_size_limits() -> None:
    bomb_payload = gzip.compress(b"A" * 4096)
    huge_raw_png = io.BytesIO()
    Image.new("RGB", (600, 600), (10, 20, 30)).save(huge_raw_png, format="PNG")
    huge_png_bytes = huge_raw_png.getvalue()

    class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/big_resp":
                body = b"X" * 8192
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/bomb":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(bomb_payload)))
                self.end_headers()
                self.wfile.write(bomb_payload)
            elif self.path == "/huge_img":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(huge_png_bytes)))
                self.end_headers()
                self.wfile.write(huge_png_bytes)
            else:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        def do_POST(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _UpstreamHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    proxy = HttpForwardingProxy(
        timeout=5.0,
        max_request_body_bytes=512,
        max_response_body_bytes=4096,
        max_decompressed_bytes=1024,
        max_image_pixels=100_000,
    )
    # Note: huge_png_bytes is small in file size (<4 KiB) but 600x600 = 360,000 px > 100,000 px!
    assert len(huge_png_bytes) < 4096

    try:
        # 1. Oversized Content-Length request -> 413 Payload Too Large
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"POST http://127.0.0.1:{port}/post HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nContent-Length: 9999999\r\n\r\n".encode("ascii")
            )
            resp = _recv_all(s)
        assert b"413 Payload Too Large" in resp

        # 2. Invalid/negative Content-Length -> 400 Bad Request
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"POST http://127.0.0.1:{port}/post HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nContent-Length: -5\r\n\r\n".encode("ascii")
            )
            resp_neg = _recv_all(s)
        assert b"400 Bad Request" in resp_neg

        # 3. Oversized chunked request -> 413 Payload Too Large
        chunk_body = b"400\r\n" + (b"Z" * 0x400) + b"\r\n0\r\n\r\n"
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"POST http://127.0.0.1:{port}/post HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nTransfer-Encoding: chunked\r\n\r\n".encode("ascii")
                + chunk_body
            )
            resp_chunk = _recv_all(s)
        assert b"413 Payload Too Large" in resp_chunk

        # 4. Oversized upstream response -> 502 Bad Gateway
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(f"GET http://127.0.0.1:{port}/big_resp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii"))
            resp_big = _recv_all(s)
        assert b"502 Bad Gateway" in resp_big and b"exceeds limit" in resp_big

        # 5. Gzip bomb exceeding max_decompressed_bytes -> 502 Bad Gateway
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(f"GET http://127.0.0.1:{port}/bomb HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii"))
            resp_bomb = _recv_all(s)
        assert b"502 Bad Gateway" in resp_bomb and b"Decompressed response" in resp_bomb

        # 6. Oversized image pixels -> ImageTooLargeError / 502 Bad Gateway
        with pytest.raises(ImageTooLargeError):
            _transcode_image(huge_png_bytes, "image/png", max_pixels=100_000)
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(f"GET http://127.0.0.1:{port}/huge_img HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii"))
            resp_img = _recv_all(s)
        assert b"502 Bad Gateway" in resp_img and b"exceed limit" in resp_img

        # 7. Active proxy handler thread tracking cleans up after connections close
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with proxy._threads_lock:
                if len(proxy._active_threads) == 0:
                    break
            time.sleep(0.01)
        with proxy._threads_lock:
            assert len(proxy._active_threads) == 0
    finally:
        proxy.shutdown()
        srv.shutdown()
        srv.server_close()


def test_guest_ilm_injector_done_stops_unicorn_without_bkpt_spin() -> None:
    from unicorn import UC_PROT_ALL
    from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP
    from mtk6235.hle.ilm import _DONE_BKPT_ADDR, HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, GuestIlmInjector

    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.mem_map(0x00000000, 0x00100000, UC_PROT_ALL)
    uc.mem_map(0x50100000, 0x00010000, UC_PROT_ALL)
    uc.mem_map(HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, UC_PROT_ALL)
    hooks = HookManager(uc)

    # Minimal Thumb-1 stubs returning immediately (`bx lr` = 0x4770)
    for addr in (0x1000, 0x1010, 0x1020):
        uc.mem_write(addr, b"\x70\x47")
    syms = SymbolTable(
        [
            Symbol(0x1000, "T", "construct_int_local_para"),
            Symbol(0x1010, "T", "allocate_ilm"),
            Symbol(0x1020, "T", "msg_send_ext_queue"),
        ]
    )
    injector = GuestIlmInjector(uc, hooks, syms)
    injector.enqueue(78, 120, 90, 0x1882, b"\x01\x02\x03\x04")

    uc.reg_write(UC_ARM_REG_SP, 0x00080000)
    uc.reg_write(UC_ARM_REG_LR, 0x00002001)
    tramp_pc = injector.maybe_dispatch(uc, 0x00003000)
    assert tramp_pc == (HLE_TRAMPOLINE_BASE | 1)

    uc.emu_start(tramp_pc, 0xFFFFFFFE, count=5000)
    assert hooks.hit_counts.get("GuestIlmInjector.done") == 1
    assert injector.in_flight is False
    assert hooks.pending_resume_pc == 0x00003001
    assert (uc.reg_read(UC_ARM_REG_PC) & ~1) == _DONE_BKPT_ADDR


def test_proxy_cmwap_gateway_absolute_url_dead_ip_and_header_sanitization() -> None:
    captured_ae: list[str] = []
    gz_html = gzip.compress(b"<html><head><title>Sohu</title></head><body><p>News</p></body></html>")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured_ae.append(self.headers.get("Accept-Encoding", ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Set-Cookie", "sid=ok; Path=/")
            self.send_header("Set-Cookie", "H_WISE_SIDS=" + ("123456_" * 200) + "; Path=/")
            self.send_header("X-Trace-Dump", "Z" * 1024)
            self.send_header("Content-Length", str(len(gz_html)))
            self.end_headers()
            self.wfile.write(gz_html)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    proxy = HttpForwardingProxy(timeout=3.0)
    try:
        # 1. CMWAP absolute gateway URL (`http://10.0.0.172/...`) must honor `X-Online-Host`
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"GET http://10.0.0.172/news?id=1 HTTP/1.1\r\n"
                f"Host: 10.0.0.172\r\n"
                f"X-Online-Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n\r\n".encode("ascii")
            )
            resp = _recv_all(s)
        head, _, body = resp.partition(b"\r\n\r\n")
        assert b"200 OK" in head
        assert b"News" in body
        assert captured_ae and "gzip" in captured_ae[0].lower()
        assert b"sid=ok" in head
        assert b"H_WISE_SIDS=" not in head
        assert b"X-Trace-Dump" not in head

        # 2. Dead QQ relay IP `117.135.128.161` must fast-fail with 502 without waiting for timeout
        t0 = time.monotonic()
        with socket.create_connection((proxy.host, proxy.port), timeout=3.0) as s:
            s.sendall(b"POST http://117.135.128.161:12000/ HTTP/1.1\r\nHost: 117.135.128.161:12000\r\nContent-Length: 0\r\n\r\n")
            dead_resp = _recv_all(s)
        assert (time.monotonic() - t0) < 1.0
        assert b"502 Bad Gateway" in dead_resp and b"117.135.128.161" in dead_resp

        # 3. Literal IP URLs must not blindly upgrade http:// -> https://
        assert proxy._upgrade_http_to_https("http://93.184.216.34:8080/test") is None
        assert proxy._upgrade_http_to_https("http://m.sohu.com/news") == "https://m.sohu.com/news"
    finally:
        proxy.shutdown()
        srv.shutdown()
        srv.server_close()


def test_proxy_https_upgrade_cache_skips_repeat_http_probe(tmp_path: Path) -> None:
    key_pem = tmp_path / "key.pem"
    cert_pem = tmp_path / "cert.pem"
    _generate_self_signed_localhost_cert(key_pem, cert_pem)

    class _TlsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = f"<html><body>{self.path}</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    tls_srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _TlsHandler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    tls_srv.socket = srv_ctx.wrap_socket(tls_srv.socket, server_side=True)
    tls_port = tls_srv.server_address[1]
    threading.Thread(target=tls_srv.serve_forever, daemon=True).start()

    seen_schemes: list[str] = []
    cli_ctx = ssl.create_default_context(cafile=str(cert_pem))
    proxy = HttpForwardingProxy(timeout=3.0, ssl_context=cli_ctx)
    orig_fetch_once = proxy._fetch_once

    def _spy_fetch(method: str, url: str, headers: dict[str, str], body: bytes, *, ua_override: str | None = None):
        seen_schemes.append(url.split("://", 1)[0])
        if url.startswith("http://"):
            return 301, "Moved Permanently", [("Location", f"https://127.0.0.1:{tls_port}/p1")], b""
        return orig_fetch_once(method, url, headers, body, ua_override=ua_override)

    proxy._fetch_once = _spy_fetch  # type: ignore[method-assign]
    try:
        # First request: http -> 301 -> https, populates cache for (127.0.0.1, tls_port)
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"GET http://127.0.0.1:{tls_port}/p1 HTTP/1.1\r\nHost: 127.0.0.1:{tls_port}\r\n\r\n".encode("ascii")
            )
            r1 = _recv_all(s)
        assert b"200 OK" in r1 and b"/p1" in r1
        assert seen_schemes == ["http", "https"]

        seen_schemes.clear()
        # Second request to same host:port starts directly with https
        with socket.create_connection((proxy.host, proxy.port), timeout=5.0) as s:
            s.sendall(
                f"GET http://127.0.0.1:{tls_port}/p2 HTTP/1.1\r\nHost: 127.0.0.1:{tls_port}\r\n\r\n".encode("ascii")
            )
            r2 = _recv_all(s)
        assert b"200 OK" in r2 and b"/p2" in r2
        assert seen_schemes == ["https"]
    finally:
        proxy.shutdown()
        tls_srv.shutdown()
        tls_srv.server_close()

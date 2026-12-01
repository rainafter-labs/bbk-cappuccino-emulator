from __future__ import annotations

import gzip
import http.server
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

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
    SOC_NBIO,
    SOC_NREAD,
    SOC_READ,
    SOC_SOCK_DGRAM,
    SOC_SOCK_SMS,
    SOC_SOCK_STREAM,
    SOC_SUCCESS,
    SOC_WOULDBLOCK,
    HostNetworkBridge,
    HttpForwardingProxy,
)
from mtk6235.machine import MT6235Machine
from run import BootAnimSkipper

FW_DIR = Path(__file__).resolve().parent.parent / "firmware"
PROJECT_DIR = Path(__file__).resolve().parent.parent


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


def test_http_forwarding_proxy_http_to_https_redirect_and_connect(tmp_path: Path) -> None:
    key_pem = tmp_path / "key.pem"
    cert_pem = tmp_path / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_pem),
            "-out",
            str(cert_pem),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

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


def test_net_flag_auto_enables_virtual_sim_and_cli(tmp_path: Path, monkeypatch) -> None:
    m = MT6235Machine(FW_DIR, disk_path=tmp_path / "net_vsim.img", enable_sd=False, enable_net=True)
    try:
        assert m.network.enabled is True
        assert m.network.proxy is not None
        assert m.virtual_sim is not None  # --net auto-enables virtual SIM
    finally:
        m.network.shutdown()
        m.disk.flush()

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

        def run(self, max_steps: int = 0) -> None:
            del max_steps

        def status_summary(self) -> str:
            return "ok"

    monkeypatch.setattr(run_mod, "MT6235Machine", _FakeMachine)
    monkeypatch.setattr(sys, "argv", ["run.py", "--firmware", str(FW_DIR), "--headless", "--max-steps", "10", "--net"])
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_net"] is True
    assert captured["kwargs"]["enable_https_proxy"] is True
    assert captured["kwargs"]["enable_virtual_sim"] is True

    captured.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["run.py", "--firmware", str(FW_DIR), "--headless", "--max-steps", "10", "--net", "--no-https-proxy"],
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_net"] is True
    assert captured["kwargs"]["enable_https_proxy"] is False


def test_firmware_boot_with_network_bridge_and_live_socket_flow(tmp_path: Path) -> None:
    nand_img = tmp_path / "net_nand.img"
    sd_img = tmp_path / "net_sd.img"
    shutil.copy2(PROJECT_DIR / "nand_fat.img", nand_img)
    shutil.copy2(PROJECT_DIR / "sd_card.img", sd_img)

    m = MT6235Machine(
        FW_DIR,
        disk_path=nand_img,
        sd_path=sd_img,
        enable_sd=True,
        enable_camera=False,
        enable_net=True,
        enable_https_proxy=True,
    )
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

    try:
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
    finally:
        m.network.shutdown()
        m.audio.shutdown()
        m.disk.flush()
        if m.sd_disk is not None:
            m.sd_disk.close()

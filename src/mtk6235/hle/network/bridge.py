from __future__ import annotations

import ipaddress
import socket
import ssl
import struct
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...config.schema import NetworkConfig
from ..ilm import GuestIlmInjector
from .constants import (
    _CMWAP_GATEWAYS,
    _VIRTUAL_DNS_PRI,
    _VIRTUAL_DNS_SEC,
    _VIRTUAL_LOCAL_IP,
    ABM_L4C_SAP,
    MOD_ABM,
    MOD_L4C,
    MOD_SOC,
    MSG_ID_APP_SOC_GET_HOST_BY_NAME_IND,
    MSG_ID_APP_SOC_NOTIFY_IND,
    MSG_ID_L4C_PS_ABM_DISC_RSP,
    MSG_ID_L4C_PS_ABM_SETUP_RSP,
    SOC_ALREADY,
    SOC_APP_SAP,
    SOC_ASYNC,
    SOC_CLOSE,
    SOC_CONNECT,
    SOC_CONNRESET,
    SOC_ERROR,
    SOC_ERROR_OPT,
    SOC_INVALID_SOCKET,
    SOC_LIMIT_RESOURCE,
    SOC_NBIO,
    SOC_NODELAY,
    SOC_NOTCONN,
    SOC_NREAD,
    SOC_NREAD_ALT,
    SOC_PIPE,
    SOC_RCVBUF,
    SOC_READ,
    SOC_SENDBUF,
    SOC_SOCK_DGRAM,
    SOC_SOCK_SMS,
    SOC_SOCK_STREAM,
    SOC_SUCCESS,
    SOC_WOULDBLOCK,
    SOC_WRITE,
)
from .proxy import HttpForwardingProxy

if TYPE_CHECKING:
    from unicorn import Uc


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
    write_blocked: bool = False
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
        config: NetworkConfig | None = None,
    ) -> None:
        cfg = config or NetworkConfig()
        self.uc = uc
        self.ilm_injector = ilm_injector
        self.enabled = enable_net
        self.enable_https_proxy = enable_https_proxy
        self.max_sockets = max(1, cfg.max_sockets)
        self.virtual_local_ip = (
            ipaddress.IPv4Address(cfg.virtual_local_ip).packed
            if cfg.virtual_local_ip
            else _VIRTUAL_LOCAL_IP
        )
        self.virtual_dns_primary = (
            ipaddress.IPv4Address(cfg.virtual_dns_primary).packed
            if cfg.virtual_dns_primary
            else _VIRTUAL_DNS_PRI
        )
        self.virtual_dns_secondary = (
            ipaddress.IPv4Address(cfg.virtual_dns_secondary).packed
            if cfg.virtual_dns_secondary
            else _VIRTUAL_DNS_SEC
        )
        self.cmwap_gateways = set(cfg.cmwap_gateways) if cfg.cmwap_gateways else set(_CMWAP_GATEWAYS)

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
            HttpForwardingProxy(ssl_context=proxy_ssl_context, config=cfg)
            if (enable_net and enable_https_proxy)
            else None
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
        for sid in range(self.max_sockets):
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
            self.virtual_local_ip, self.virtual_dns_primary, self.virtual_dns_secondary, 0,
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
        if self.proxy is not None and ((dst_ip, port) in self.cmwap_gateways or port == 80):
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
                emit_write = False
                with vsock.lock:
                    if vsock.closed:
                        return
                    vsock.connected = True
                    vsock.connecting = False
                    # Why: MTK MAUI SOC 仅在先前 soc_send 返回 SOC_WOULDBLOCK 时才通知 SOC_WRITE；
                    # 无条件派发会导致 QQ2010 等未注册写回调的应用在 HandleMQQSend 跳入 0x00000000 复位崩溃。
                    if vsock.write_blocked and (vsock.async_events & SOC_WRITE):
                        vsock.write_blocked = False
                        emit_write = True
                self._notify_socket(vsock, SOC_CONNECT, result=1, error_cause=0)
                if emit_write:
                    self._notify_socket(vsock, SOC_WRITE, result=1, error_cause=0)
                self._start_tcp_reader(vsock)
            except OSError:
                with vsock.lock:
                    vsock.connecting = False
                    vsock.last_error = SOC_CONNRESET
                self._notify_socket(vsock, SOC_CONNECT, result=0, error_cause=SOC_CONNRESET)

        threading.Thread(target=_do_connect, name=f"soc-conn-{sid}", daemon=True).start()
        return SOC_WOULDBLOCK

    def _start_tcp_reader(self, vsock: _VirtualSocket) -> None:
        def _reader() -> None:
            sock = vsock.host_sock
            if sock is None:
                return
            while True:
                if vsock.closed or self._shutting_down:
                    break
                try:
                    chunk = sock.recv(16384)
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
                except ConnectionResetError:
                    # Windows raises WSAECONNRESET (10054) on UDP sockets after ICMP Port Unreachable.
                    continue
                except OSError:
                    break
                if vsock.closed or self._shutting_down or addr is None:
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
        with vsock.lock:
            if vsock.connecting:
                vsock.write_blocked = True
                return SOC_WOULDBLOCK
            if vsock.host_sock is None or not vsock.connected:
                return SOC_NOTCONN
            host_sock = vsock.host_sock
        try:
            host_sock.sendall(data)
            self.bytes_sent += len(data)
            with vsock.lock:
                vsock.write_blocked = False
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
                vsock.host_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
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
                if (val & SOC_WRITE) and vsock.connected and vsock.write_blocked:
                    vsock.write_blocked = False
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

    def flush_pending_ilms(self) -> None:
        if not self.enabled or self._shutting_down:
            return
        with self._lock:
            if not self._pending_ilms:
                return
            batch = list(self._pending_ilms)
            self._pending_ilms.clear()
        for src, dst, sap, msg_id, payload in batch:
            self.ilm_injector.enqueue(src, dst, sap, msg_id, payload)

    def on_frame_tick(self) -> None:
        if not self.enabled or self._shutting_down:
            return
        self._tick_count += 1
        if self._tick_count % 5 == 0:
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
                        and (self._tick_count - vsock.last_read_notify_tick) >= 5
                    ):
                        vsock.last_read_notify_tick = self._tick_count
                        should_renotify = True
                if should_renotify:
                    self._notify_socket(vsock, SOC_READ, result=1, error_cause=0)
        self.flush_pending_ilms()

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._lock:
            sids = list(self._sockets.keys())
            self._pending_ilms.clear()
        for sid in sids:
            self.close(sid)
        if self.proxy is not None:
            self.proxy.shutdown()

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

from unicorn import UcError
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_SP

from ...config.schema import NetworkConfig
from ...symbols import SymbolTable
from ..hooks import HookManager
from ..ilm import HLE_THUMB_NOOP_ADDR, GuestIlmInjector
from .bridge import HostNetworkBridge
from .constants import SOC_INVAL, SOC_INVALID_SOCKET, SOC_NOTCONN, SOC_SOCK_DGRAM, SOC_SUCCESS

if TYPE_CHECKING:
    from unicorn import Uc


def _install_qnetmgr_vtable_compat_guard(hooks: HookManager, syms: SymbolTable, uc: Uc) -> None:
    """扩展 QNetMgr_Create 虚表分配至 64 字节并填充槽位 12..15 为安全空返回桩。

    Why: 固件内建 `QNetMgr_Create` 仅分配 48 字节（12 槽）`IQNetMgr` 虚表，但 QQ2010
    动态加载的 QQ 浏览器插件 `16908289.tmc` 在网络出错/断开重连分支会调用 `vtbl[12]`（偏移 +48），
    在旧固件上会越界读取堆尾块尺寸 `0x00000030` 并 `blx 0x30` 触发 `UC_ERR_INSN_INVALID`。
    """
    qnet_sym = syms.get_symbol("QNetMgr_Create")
    if qnet_sym is None or qnet_sym.kind != "T":
        return
    base = qnet_sym.addr & ~1
    alloc_insn_addr = base + 0x22
    zero_insn_addr = base + 0x3E
    ret_insn_addr = base + 0x5E
    try:
        alloc_insn = bytes(uc.mem_read(alloc_insn_addr, 2))
        zero_insn = bytes(uc.mem_read(zero_insn_addr, 2))
        ret_insn = bytes(uc.mem_read(ret_insn_addr, 2))
    except UcError:
        return
    # 严格校验小端指令字节：movs r0,#48 (0x2030) / movs r1,#48 (0x2130) / pop {r4,r5,r7,pc} (0xbdb0)
    if (
        alloc_insn != struct.pack("<H", 0x2030)
        or zero_insn != struct.pack("<H", 0x2130)
        or ret_insn != struct.pack("<H", 0xBDB0)
    ):
        return
    if hooks.is_handled(ret_insn_addr):
        return

    try:
        # movs r0, #0; bx lr
        uc.mem_write(HLE_THUMB_NOOP_ADDR, struct.pack("<HH", 0x2000, 0x4770))
        hooks.invalidate_cache(HLE_THUMB_NOOP_ADDR, 4)
        uc.mem_write(alloc_insn_addr, struct.pack("<H", 0x2040))  # movs r0, #64
        uc.mem_write(zero_insn_addr, struct.pack("<H", 0x2140))  # movs r1, #64
        hooks.invalidate_cache(alloc_insn_addr, (zero_insn_addr - alloc_insn_addr) + 2)
    except UcError:
        return

    noop_thumb_ptr = struct.pack("<I", HLE_THUMB_NOOP_ADDR | 1)

    def _on_qnetmgr_create_ret(uc_inst: Uc, _a: int) -> None:
        mgr = uc_inst.reg_read(UC_ARM_REG_R0)
        if not ((0x00001000 <= mgr < 0x02000000) or (0xF0000000 <= mgr < 0xF2000000)):
            return
        vtbl = struct.unpack("<I", bytes(uc_inst.mem_read(mgr, 4)))[0]
        if not ((0x00001000 <= vtbl < 0x02000000) or (0xF0000000 <= vtbl < 0xF2000000)):
            return
        uc_inst.mem_write(vtbl + 48, noop_thumb_ptr * 4)

    hooks.register(
        "QNetMgr_Create_vtable_compat",
        ret_insn_addr,
        _on_qnetmgr_create_ret,
        passthrough=True,
        thumb=True,
    )


def install_network_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    uc: Uc,
    ilm_injector: GuestIlmInjector,
    *,
    enable_net: bool = False,
    enable_https_proxy: bool = True,
    config: NetworkConfig | None = None,
) -> HostNetworkBridge:
    """Install HLE hooks bridging MTK ABM/SOC APIs to host networking when enabled."""
    bridge = HostNetworkBridge(
        uc,
        ilm_injector,
        enable_net=enable_net,
        enable_https_proxy=enable_https_proxy,
        config=config,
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
        uc.mem_write(ip_ptr, bridge.virtual_local_ip)
        return SOC_SUCCESS

    def _on_soc_get_acct_localip(_uc: Uc, _a: int) -> int:
        sid, ip_ptr, *_ = hooks.read_args4(uc)
        if ip_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        if bridge._get_sock(_i8(sid)) is None:
            return SOC_INVALID_SOCKET & 0xFFFFFFFF
        uc.mem_write(ip_ptr, bridge.virtual_local_ip)
        return SOC_SUCCESS

    def _on_soc_getsockaddr(_uc: Uc, _a: int) -> int:
        sid, is_local, addr_ptr, *_ = hooks.read_args4(uc)
        if addr_ptr == 0:
            return SOC_INVAL & 0xFFFFFFFF
        vsock = bridge._get_sock(_i8(sid))
        if vsock is None:
            return SOC_INVALID_SOCKET & 0xFFFFFFFF
        if _u8(is_local):
            bridge._write_sockaddr(uc, addr_ptr, bridge.virtual_local_ip, 1024 + vsock.sid, vsock.sock_type)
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
    _install_qnetmgr_vtable_compat_guard(hooks, syms, uc)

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

from __future__ import annotations

import struct

from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_R0

from ..symbols import SymbolTable
from .hooks import HookManager


class CP15State:
    """Tracks virtual ARM926EJ-S CP15 registers so firmware queries stay consistent."""

    def __init__(self) -> None:
        self.cache_type = 0x0D172172  # 16KB I-Cache, 16KB D-Cache (ARM926EJ-S)
        self.tcm_status = 0x00010001  # 1 ITCM + 1 DTCM
        self.itcm_region = 0x50000019
        self.dtcm_region = 0x5010001D
        self.c1_ctrl = 0x00050078
        self.tbbr = 0x00000000
        self.dacr = 0xFFFFFFFF
        self.ifsr = 0
        self.dfsr = 0
        self.far = 0


def install_boot_mmu_hooks(hooks: HookManager, syms: SymbolTable) -> CP15State:
    state = CP15State()

    def hook_opt(name: str, cb, *, ret_lr: bool = True) -> None:
        addr = syms.get(name)
        if addr is not None:
            hooks.register(name, addr, cb, return_to_lr=ret_lr)

    # CP15 read helpers
    hook_opt("cp15_read_cache_type", lambda uc, _a: state.cache_type)
    hook_opt("cp15_read_tcm_status", lambda uc, _a: state.tcm_status)
    hook_opt("cp15_read_itcm_region", lambda uc, _a: state.itcm_region)
    hook_opt("cp15_read_dtcm_region", lambda uc, _a: state.dtcm_region)
    hook_opt("cp15_read_tbbr", lambda uc, _a: state.tbbr)
    hook_opt("cp15_read_domain_access", lambda uc, _a: state.dacr)
    hook_opt("cp15_read_ifsr", lambda uc, _a: state.ifsr)
    hook_opt("cp15_read_dfsr", lambda uc, _a: state.dfsr)
    hook_opt("cp15_read_far", lambda uc, _a: state.far)

    def _en_itcm(uc: Uc, _a: int) -> int | None:
        r0, *_ = hooks.read_args4(uc)
        state.itcm_region = (r0 & ~0x3F) | (state.itcm_region & 0x3F) | 1
        return None

    def _en_dtcm(uc: Uc, _a: int) -> int | None:
        r0, *_ = hooks.read_args4(uc)
        state.dtcm_region = (r0 & ~0x3F) | (state.dtcm_region & 0x3F) | 1
        return None

    def _write_tbbr(uc: Uc, _a: int) -> int | None:
        r0, *_ = hooks.read_args4(uc)
        state.tbbr = r0
        return None

    def _write_dacr(uc: Uc, _a: int) -> int | None:
        r0, *_ = hooks.read_args4(uc)
        r1 = hooks.read_args4(uc)[1]
        shift = (r0 & 0xF) * 2
        state.dacr = (state.dacr & ~(3 << shift)) | ((r1 & 3) << shift)
        return None

    hook_opt("cp15_enable_itcm", _en_itcm)
    hook_opt("cp15_enable_dtcm", _en_dtcm)
    hook_opt("cp15_write_tbbr", _write_tbbr)
    hook_opt("cp15_write_domain_access", _write_dacr)

    def _set_ctrl_bit(bit: int, enable: bool):
        def _cb(uc: Uc, _a: int) -> None:
            if enable:
                state.c1_ctrl |= bit
            else:
                state.c1_ctrl &= ~bit
            return None

        return _cb

    hook_opt("cp15_enable_icache", _set_ctrl_bit(1 << 12, True))
    hook_opt("cp15_disable_icache", _set_ctrl_bit(1 << 12, False))
    hook_opt("cp15_enable_dcache", _set_ctrl_bit(1 << 2, True))
    hook_opt("cp15_disable_dcache", _set_ctrl_bit(1 << 2, False))
    hook_opt("cp15_enable_mmu", _set_ctrl_bit(1 << 0, True))
    hook_opt("cp15_disable_mmu", _set_ctrl_bit(1 << 0, False))
    hook_opt("cp15_is_icache_enabled", lambda uc, _a: 1 if (state.c1_ctrl & (1 << 12)) else 0)
    hook_opt("cp15_is_dcache_enabled", lambda uc, _a: 1 if (state.c1_ctrl & (1 << 2)) else 0)

    # All remaining cp15_* maintenance / protection calls become safe no-ops
    for sym in syms.find_prefix("cp15_"):
        if (sym.addr & ~1) not in hooks._hooks:  # noqa: SLF001
            hooks.stub_return(sym.name, sym.addr, retval=None)

    # MMU / Cache high-level setup bypassed (memory is pre-mapped flat + dual-aliased),
    # while tail-calling native custom_mk_ram_info so DTCM scatter bounds (e.g.
    # dynamic cacheable region tables for kal_adm_internal_alloc_cacheable) get populated.
    mk_ram_info = syms.get("custom_mk_ram_info")

    def _mmu_init_populate_ram_info(uc: Uc, _a: int) -> None:
        if mk_ram_info is not None:
            hooks.pending_resume_pc = (mk_ram_info & ~1) | 1
            uc.emu_stop()
        else:
            uc.reg_write(UC_ARM_REG_R0, 0)
            hooks.pending_resume_pc = uc.reg_read(UC_ARM_REG_LR)
            uc.emu_stop()

    hook_opt("MMU_Init", _mmu_init_populate_ram_info, ret_lr=False)
    hook_opt("MMU_InitSecondaryMAUI", _mmu_init_populate_ram_info, ret_lr=False)
    hook_opt("dynamic_switch_mmu_permission_cb", lambda uc, _a: 0)

    def _dyn_switch_cacheable(uc: Uc, _a: int) -> int:
        ptr, _length, switch_to, _ = hooks.read_args4(uc)
        if ptr != 0:
            val = struct.unpack("<I", uc.mem_read(ptr, 4))[0]
            if (val & 0xF8000000) in (0x40000000, 0xF8000000):
                new_val = (val & 0x07FFFFFF) | (0xF8000000 if switch_to == 1 else 0x40000000)
            else:
                new_val = (val & 0x0FFFFFFF) | (0xF0000000 if switch_to == 1 else 0x00000000)
            uc.mem_write(ptr, struct.pack("<I", new_val))
        return 0

    hook_opt("dynamic_switch_cacheable_region", _dyn_switch_cacheable)

    # Secondary ROM is already pre-loaded at 0x0051bb44; skip only the NAND page reader
    # inside NFB_LoadingSecondaryMAUI (0x00105abc) so SYS_InitRegions (0x0001da80) and
    # NFB_SecondaryImageLoaded = 1 still execute natively.
    hooks.stub_return("NFB_LoadSecondaryImageFromNand", 0x00105ABC, retval=0)
    hook_opt("NFB_InitThirdROM", lambda uc, _a: 0)
    hook_opt("demp_CheckGoodBlock", lambda uc, _a: 0)

    # Skip pure CPU busy-wait delay loops so boot doesn't burn millions of instructions
    hook_opt("LCD_Delay", lambda uc, _a: None)
    hook_opt("stdDelayInMS", lambda uc, _a: None)
    hooks.stub_return("LCD_Delay_1", 0x000D83C0, retval=None)
    hooks.stub_return("LCD_Delay_2", 0x000D83D0, retval=None)

    # Simulate power key pressed at boot so PW_PowerInit does not immediately power off,
    # while also bypassing its internal 1,000,000-iteration busy-wait loop.
    hook_opt("PowerKey_Pressed", lambda uc, _a: 1)

    # Bypass external FM tuner (AR1000) I2C bit-bang probe in L1Audio_Task
    hook_opt("FMDrv_ChipInit", lambda uc, _a: None)

    return state

from __future__ import annotations

from unicorn import (
    UC_HOOK_MEM_FETCH_UNMAPPED,
    UC_HOOK_MEM_READ_UNMAPPED,
    UC_HOOK_MEM_WRITE_UNMAPPED,
    Uc,
)
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_R1,
    UC_ARM_REG_R2,
    UC_ARM_REG_R3,
    UC_ARM_REG_SP,
)

from ..firmware.symbols import SymbolTable
from ..hle.hooks import HookManager


def read_cstr(uc: Uc, addr: int, max_len: int = 256) -> str:
    if addr == 0:
        return "<NULL>"
    try:
        raw = bytes(uc.mem_read(addr, max_len))
    except Exception:
        return f"<unreadable@0x{addr:08x}>"
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace")


def format_regs(uc: Uc, syms: SymbolTable) -> str:
    pc = uc.reg_read(UC_ARM_REG_PC)
    lr = uc.reg_read(UC_ARM_REG_LR)
    sp = uc.reg_read(UC_ARM_REG_SP)
    cpsr = uc.reg_read(UC_ARM_REG_CPSR)
    r0 = uc.reg_read(UC_ARM_REG_R0)
    r1 = uc.reg_read(UC_ARM_REG_R1)
    r2 = uc.reg_read(UC_ARM_REG_R2)
    r3 = uc.reg_read(UC_ARM_REG_R3)
    return (
        f"  PC={syms.format_addr(pc)}\n"
        f"  LR={syms.format_addr(lr)} SP=0x{sp:08x} CPSR=0x{cpsr:08x} (T={1 if cpsr & 0x20 else 0}, I={1 if cpsr & 0x80 else 0}, M=0x{cpsr & 0x1f:02x})\n"
        f"  R0=0x{r0:08x} R1=0x{r1:08x} R2=0x{r2:08x} R3=0x{r3:08x}"
    )


def dump_stack(uc: Uc, syms: SymbolTable, words: int = 24) -> str:
    sp = uc.reg_read(UC_ARM_REG_SP)
    lines: list[str] = []
    try:
        data = bytes(uc.mem_read(sp, words * 4))
    except Exception:
        return f"  <unreadable stack at 0x{sp:08x}>"
    for i in range(words):
        val = int.from_bytes(data[i * 4 : (i + 1) * 4], "little")
        sym, off = syms.lookup(val & ~1)
        if sym is not None and off < 0x10000 and (val < 0x00C00000 or 0x50000000 <= val < 0x50020000 or 0xF2000000 <= val < 0xF4000000):
            lines.append(f"  [SP+0x{i*4:02x}] {syms.format_addr(val & ~1)}")
    return "\n".join(lines) if lines else "  <no code pointers on stack>"


class Diagnostics:
    """Hooks kal_assert_fail, exception vectors, and unmapped memory faults."""

    def __init__(self, uc: Uc, syms: SymbolTable, hooks: HookManager) -> None:
        self.uc = uc
        self.syms = syms
        self.hooks = hooks
        self.fatal_error: str | None = None
        self.assert_count = 0

    def install(self) -> None:
        assert_sym = self.syms.get_symbol("kal_assert_fail")
        if assert_sym is not None:
            self.hooks.register(
                "kal_assert_fail",
                assert_sym.addr,
                self._on_assert,
                return_to_lr=False,
                thumb=(assert_sym.kind == "T"),
            )

        for fname in ("kal_fatal_error_handler", "fatal_error_handler"):
            fsym = self.syms.get_symbol(fname)
            if fsym is not None:
                self.hooks.register(
                    fname,
                    fsym.addr,
                    lambda uc, addr, fn=fname: self._on_fatal(fn, addr),
                    return_to_lr=False,
                    thumb=(fsym.kind == "T"),
                )

        # Exception vector handlers in ROM (0x278 undef, 0x288 swi, 0x298 prefetch, 0x2b8 data abort)
        for vec_name, vec_addr in [
            ("EXC_Undef", 0x00000278),
            ("EXC_SWI", 0x00000288),
            ("EXC_PrefetchAbort", 0x00000298),
            ("EXC_DataAbort", 0x000002B8),
        ]:
            self.hooks.register(
                vec_name,
                vec_addr,
                lambda uc, addr, vn=vec_name: self._on_exception(vn, addr),
                return_to_lr=False,
                thumb=False,
            )

        self.uc.hook_add(
            UC_HOOK_MEM_READ_UNMAPPED | UC_HOOK_MEM_WRITE_UNMAPPED | UC_HOOK_MEM_FETCH_UNMAPPED,
            self._on_unmapped,
        )

    def _on_assert(self, uc: Uc, addr: int) -> None:
        self.assert_count += 1
        expr = read_cstr(uc, uc.reg_read(UC_ARM_REG_R0))
        filename = read_cstr(uc, uc.reg_read(UC_ARM_REG_R1))
        line = uc.reg_read(UC_ARM_REG_R2)
        msg = (
            f"[ASSERT #{self.assert_count}] {filename}:{line} expr={expr!r}\n"
            f"{format_regs(uc, self.syms)}\n"
            f"Stack backtrace:\n{dump_stack(uc, self.syms)}"
        )
        print(msg)
        self.fatal_error = msg
        uc.emu_stop()

    def _on_fatal(self, name: str, addr: int) -> None:
        r0 = self.uc.reg_read(UC_ARM_REG_R0)
        r1 = self.uc.reg_read(UC_ARM_REG_R1)
        msg = (
            f"[FATAL] {name} @ 0x{addr:08x} code=0x{r0:x} ({r0}) subcode=0x{r1:x} ({r1})\n"
            f"{format_regs(self.uc, self.syms)}\n"
            f"Stack backtrace:\n{dump_stack(self.uc, self.syms)}"
        )
        print(msg)
        self.fatal_error = msg
        self.uc.emu_stop()

    def _on_exception(self, name: str, addr: int) -> None:
        msg = (
            f"[CPU EXCEPTION] {name} @ 0x{addr:08x}\n"
            f"{format_regs(self.uc, self.syms)}\n"
            f"Stack:\n{dump_stack(self.uc, self.syms)}"
        )
        print(msg)
        self.fatal_error = msg
        self.uc.emu_stop()

    def _on_unmapped(self, uc: Uc, access: int, address: int, size: int, value: int, user_data: object) -> bool:
        msg = (
            f"[UNMAPPED MEM] access={access} addr=0x{address:08x} size={size} val=0x{value:x}\n"
            f"{format_regs(uc, self.syms)}\n"
            f"Stack:\n{dump_stack(uc, self.syms)}"
        )
        print(msg)
        self.fatal_error = msg
        uc.emu_stop()
        return False

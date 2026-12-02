from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable

from unicorn import UC_HOOK_INTR, Uc, UcError
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_R1,
    UC_ARM_REG_R2,
    UC_ARM_REG_R3,
)

ARM_BKPT = struct.pack("<I", 0xE1200070)
THUMB_BKPT = struct.pack("<H", 0xBE00)
ARM_BX_LR = struct.pack("<I", 0xE12FFF1E)
THUMB_BX_LR = struct.pack("<H", 0x4770)

HookCallback = Callable[[Uc, int], int | None]


@dataclass
class HookEntry:
    name: str
    addr: int
    callback: HookCallback
    return_to_lr: bool = True
    thumb: bool = False
    oneshot: bool = False
    passthrough: bool = False
    orig_bytes: bytes = b""


class HookManager:
    """Manages HLE BKPT traps (via a single UC_HOOK_INTR) and native ROM return patches."""

    def __init__(self, uc: Uc) -> None:
        self.uc = uc
        self._hooks: dict[int, HookEntry] = {}
        self._patched: set[int] = set()
        self.pending_resume_pc: int | None = None
        self.pending_step_over: HookEntry | None = None
        self._pending_step_over_pc: int = 0
        self.hit_counts: dict[str, int] = {}
        self.unhandled_intr: tuple[int, int] | None = None
        self._intr_handle = self.uc.hook_add(UC_HOOK_INTR, self._on_intr)

    def is_handled(self, addr: int) -> bool:
        clean = addr & ~1
        return clean in self._hooks or clean in self._patched

    def invalidate_cache(self, addr: int, size: int) -> None:
        clean = max(0, int(addr) & ~1)
        span = max(1, int(size))

        def _remove(start: int, end: int) -> None:
            if end <= start:
                return
            try:
                self.uc.ctl_remove_cache(start, end)
            except UcError:
                pass

        # Dual-alias LPSDRAM mirror shares backing bytes across PA and cached VA.
        if clean < 0x02000000:
            end = min(0x02000000, clean + span)
            _remove(clean, end)
            _remove(clean | 0xF0000000, end | 0xF0000000)
        elif 0xF0000000 <= clean < 0xF2000000:
            end = min(0xF2000000, clean + span)
            _remove(clean, end)
            _remove(clean & 0x01FFFFFF, end & 0x01FFFFFF)
        else:
            _remove(clean, min(0xFFFFFFFF, clean + span))

    def register(
        self,
        name: str,
        addr: int,
        callback: HookCallback,
        *,
        return_to_lr: bool = True,
        thumb: bool | None = None,
        oneshot: bool = False,
        passthrough: bool = False,
    ) -> None:
        if passthrough and oneshot:
            raise ValueError("passthrough and oneshot cannot both be True")
        clean_addr = addr & ~1
        if self.is_handled(clean_addr):
            raise ValueError(f"Duplicate hook at 0x{clean_addr:08x} ({name})")

        is_thumb = bool(addr & 1) if thumb is None else thumb
        bp = THUMB_BKPT if is_thumb else ARM_BKPT
        orig_bytes = bytes(self.uc.mem_read(clean_addr, len(bp)))
        self.uc.mem_write(clean_addr, bp)
        self.invalidate_cache(clean_addr, len(bp))

        self._hooks[clean_addr] = HookEntry(
            name=name,
            addr=clean_addr,
            callback=callback,
            return_to_lr=False if passthrough else return_to_lr,
            thumb=is_thumb,
            oneshot=oneshot,
            passthrough=passthrough,
            orig_bytes=orig_bytes,
        )

    def patch_return(
        self,
        name: str,
        addr: int,
        retval: int | None = None,
        *,
        thumb: bool | None = None,
    ) -> None:
        """Write native ARM/Thumb return instructions directly into guest code (zero hook overhead)."""
        clean_addr = addr & ~1
        if self.is_handled(clean_addr):
            raise ValueError(f"Duplicate patch at 0x{clean_addr:08x} ({name})")

        is_thumb = bool(addr & 1) if thumb is None else thumb
        if retval is None:
            code = THUMB_BX_LR if is_thumb else ARM_BX_LR
        elif 0 <= retval <= 0xFF:
            code = (
                struct.pack("<HH", 0x2000 | retval, 0x4770)
                if is_thumb
                else struct.pack("<II", 0xE3A00000 | retval, 0xE12FFF1E)
            )
        else:
            self.register(name, clean_addr, lambda uc, _a: retval, return_to_lr=True, thumb=is_thumb)
            return

        self.uc.mem_write(clean_addr, code)
        self.invalidate_cache(clean_addr, len(code))
        self._patched.add(clean_addr)

    def stub_return(
        self,
        name: str,
        addr: int,
        retval: int | None = 0,
        *,
        thumb: bool | None = None,
    ) -> None:
        self.register(name, addr, lambda uc, _addr: retval, return_to_lr=True, thumb=thumb)

    def _on_intr(self, uc: Uc, intno: int, _user_data: object) -> None:
        if intno != 7:  # BKPT software breakpoint
            return
        pc = uc.reg_read(UC_ARM_REG_PC) & ~1
        entry = self._hooks.get(pc)
        if entry is None and 0xF0000000 <= pc < 0xF2000000:
            entry = self._hooks.get(pc & 0x01FFFFFF)
        if entry is None:
            self.unhandled_intr = (intno, pc)
            uc.emu_stop()
            return

        self.hit_counts[entry.name] = self.hit_counts.get(entry.name, 0) + 1

        if entry.oneshot:
            del self._hooks[entry.addr]
            uc.mem_write(entry.addr, entry.orig_bytes)
            self.invalidate_cache(entry.addr, len(entry.orig_bytes))
            entry.callback(uc, pc)
            if self.pending_resume_pc is None:
                self.pending_resume_pc = pc | (1 if entry.thumb else 0)
            uc.emu_stop()
            return

        if entry.passthrough:
            entry.callback(uc, pc)
            self.pending_step_over = entry
            self._pending_step_over_pc = pc
            uc.emu_stop()
            return

        ret = entry.callback(uc, pc)
        if entry.return_to_lr:
            if ret is not None:
                uc.reg_write(UC_ARM_REG_R0, ret & 0xFFFFFFFF)
            # Restarting at raw LR (bit 0 preserved) cleanly updates CPSR.T and returns.
            self.pending_resume_pc = uc.reg_read(UC_ARM_REG_LR)
            uc.emu_stop()
        elif self.pending_resume_pc is not None:
            uc.emu_stop()

    def complete_step_over(self) -> int:
        """Restore the original instruction for one single step, then re-arm BKPT."""
        entry = self.pending_step_over
        assert entry is not None
        exec_pc = self._pending_step_over_pc or entry.addr
        self.pending_step_over = None
        self._pending_step_over_pc = 0

        self.uc.mem_write(entry.addr, entry.orig_bytes)
        self.invalidate_cache(entry.addr, len(entry.orig_bytes))
        bp = THUMB_BKPT if entry.thumb else ARM_BKPT
        try:
            self.uc.emu_start(exec_pc | (1 if entry.thumb else 0), 0xFFFFFFFE, count=1)
            raw_pc = self.uc.reg_read(UC_ARM_REG_PC) & ~1
            thumb = bool(self.uc.reg_read(UC_ARM_REG_CPSR) & 0x20)
            return raw_pc | (1 if thumb else 0)
        finally:
            self.uc.mem_write(entry.addr, bp)
            self.invalidate_cache(entry.addr, len(bp))

    @staticmethod
    def read_args4(uc: Uc) -> tuple[int, int, int, int]:
        return (
            uc.reg_read(UC_ARM_REG_R0),
            uc.reg_read(UC_ARM_REG_R1),
            uc.reg_read(UC_ARM_REG_R2),
            uc.reg_read(UC_ARM_REG_R3),
        )

    @staticmethod
    def current_pc_for_resume(uc: Uc) -> int:
        pc = uc.reg_read(UC_ARM_REG_PC) & ~1
        cpsr = uc.reg_read(UC_ARM_REG_CPSR)
        return pc | (1 if (cpsr & 0x20) else 0)

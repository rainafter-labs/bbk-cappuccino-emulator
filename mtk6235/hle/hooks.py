from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from unicorn import UC_HOOK_CODE, Uc
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_R1,
    UC_ARM_REG_R2,
    UC_ARM_REG_R3,
)


HookCallback = Callable[[Uc, int], int | None]


@dataclass
class HookEntry:
    name: str
    addr: int
    callback: HookCallback
    return_to_lr: bool = True
    handle: int | None = None


class HookManager:
    """Manages single-address Unicorn code hooks with safe ARM/Thumb LR return."""

    def __init__(self, uc: Uc) -> None:
        self.uc = uc
        self._hooks: dict[int, HookEntry] = {}
        self.pending_resume_pc: int | None = None
        self.hit_counts: dict[str, int] = {}

    def register(
        self,
        name: str,
        addr: int,
        callback: HookCallback,
        *,
        return_to_lr: bool = True,
    ) -> None:
        clean_addr = addr & ~1
        if clean_addr in self._hooks:
            raise ValueError(f"Duplicate hook at 0x{clean_addr:08x} ({name})")

        entry = HookEntry(name=name, addr=clean_addr, callback=callback, return_to_lr=return_to_lr)

        def _dispatch(uc: Uc, address: int, size: int, user_data: object) -> None:
            self.hit_counts[entry.name] = self.hit_counts.get(entry.name, 0) + 1
            ret = entry.callback(uc, address)
            if entry.return_to_lr:
                if ret is not None:
                    uc.reg_write(UC_ARM_REG_R0, ret & 0xFFFFFFFF)
                lr = uc.reg_read(UC_ARM_REG_LR)
                # Using emu_stop + restarting at raw LR (bit 0 preserved) ensures Unicorn
                # cleanly updates CPSR.T and skips executing the hooked entry instruction.
                self.pending_resume_pc = lr
                uc.emu_stop()

        entry.handle = self.uc.hook_add(UC_HOOK_CODE, _dispatch, begin=clean_addr, end=clean_addr)
        self._hooks[clean_addr] = entry

    def stub_return(self, name: str, addr: int, retval: int | None = 0) -> None:
        self.register(name, addr, lambda uc, _addr: retval, return_to_lr=True)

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

from __future__ import annotations

from typing import Protocol

from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_PC


class MmioDevice(Protocol):
    name: str

    def read(self, offset: int, size: int) -> int: ...

    def write(self, offset: int, size: int, value: int) -> None: ...


class MmioBus:
    """Dispatches 64KB-aligned MT6235B MMIO accesses with deduplicated logging."""

    def __init__(self, base: int, size: int, trace: bool = False) -> None:
        self.base = base
        self.size = size
        self.trace = trace
        self._pages: dict[int, tuple[int, MmioDevice]] = {}
        self._unknown_seen: set[tuple[str, int, int]] = set()
        self._fallback_regs: dict[int, int] = {}
        self._uc: Uc | None = None

    def register(self, dev_base: int, dev_size: int, device: MmioDevice) -> None:
        if dev_base < self.base or dev_base + dev_size > self.base + self.size:
            raise ValueError(f"{device.name} @ 0x{dev_base:08x} outside bus range")
        start_page = dev_base >> 16
        end_page = (dev_base + dev_size - 1) >> 16
        for page in range(start_page, end_page + 1):
            if page in self._pages:
                raise ValueError(f"MMIO page overlap at 0x{page << 16:08x}")
            self._pages[page] = (dev_base, device)

    def attach(self, uc: Uc) -> None:
        self._uc = uc
        uc.mmio_map(self.base, self.size, self._on_read, None, self._on_write, None)

    def _pc(self) -> int:
        if self._uc is None:
            return 0
        return self._uc.reg_read(UC_ARM_REG_PC)

    def _on_read(self, uc: Uc, offset: int, size: int, _ud: object) -> int:
        addr = self.base + offset
        entry = self._pages.get(addr >> 16)
        if entry is not None:
            dev_base, dev = entry
            val = dev.read(addr - dev_base, size)
            if self.trace:
                print(f"[MMIO R] {dev.name}+0x{addr - dev_base:04x} (0x{addr:08x}) sz={size} -> 0x{val:x} @ PC=0x{self._pc():08x}")
            return val

        val = self._fallback_regs.get(addr & ~3, 0)
        key = ("R", addr, size)
        if self.trace or key not in self._unknown_seen:
            self._unknown_seen.add(key)
            print(f"[MMIO ?R] 0x{addr:08x} sz={size} -> 0x{val:x} @ PC=0x{self._pc():08x}")
        return val

    def _on_write(self, uc: Uc, offset: int, size: int, value: int, _ud: object) -> None:
        addr = self.base + offset
        entry = self._pages.get(addr >> 16)
        if entry is not None:
            dev_base, dev = entry
            if self.trace:
                print(f"[MMIO W] {dev.name}+0x{addr - dev_base:04x} (0x{addr:08x}) sz={size} <- 0x{value:x} @ PC=0x{self._pc():08x}")
            dev.write(addr - dev_base, size, value)
            return

        # Store default 32-bit fallback for unimplemented read-back config registers
        aligned = addr & ~3
        shift = (addr & 3) * 8
        mask = ((1 << (size * 8)) - 1) << shift
        cur = self._fallback_regs.get(aligned, 0)
        self._fallback_regs[aligned] = (cur & ~mask) | ((value << shift) & mask)

        key = ("W", addr, size)
        if self.trace or key not in self._unknown_seen:
            self._unknown_seen.add(key)
            print(f"[MMIO ?W] 0x{addr:08x} sz={size} <- 0x{value:x} @ PC=0x{self._pc():08x}")

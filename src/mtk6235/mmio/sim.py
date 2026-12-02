from __future__ import annotations

from typing import TYPE_CHECKING

from .system import RegBankDevice

if TYPE_CHECKING:
    from .cirq import CirqDevice


class SimDevice(RegBankDevice):
    """MT6235B SIM controller at 0x810A0000 (CIRQ IRQ 4), reporting no SIM card via NATR."""

    SIM_CTRL = 0x0000
    SIM_IRQEN = 0x0010
    SIM_STS = 0x0014
    SIM_STS_NATR = 0x0020
    SIM_STS_SIMOFF = 0x0040

    def __init__(self, cirq: CirqDevice | None = None) -> None:
        super().__init__("SIM")
        self._cirq = cirq
        self._sts = 0
        self._pending_sts = 0
        self._delay_ticks = 0
        self.irq_count = 0

    def read(self, offset: int, size: int) -> int:
        if (offset & ~3) == self.SIM_STS:
            val = self._sts
            self._sts = 0
            shift = (offset & 3) * 8
            mask = (1 << (size * 8)) - 1
            return (val >> shift) & mask
        return super().read(offset, size)

    def write(self, offset: int, size: int, value: int) -> None:
        reg = offset & ~3
        old_ctrl = self._regs.get(self.SIM_CTRL, 0)
        super().write(offset, size, value)
        if reg == self.SIM_CTRL:
            new_ctrl = self._regs.get(self.SIM_CTRL, 0)
            if not (old_ctrl & 1) and (new_ctrl & 1):
                self._pending_sts = self.SIM_STS_NATR
                self._delay_ticks = 2
            elif (old_ctrl & 1) and not (new_ctrl & 1):
                self._pending_sts = self.SIM_STS_SIMOFF
                self._delay_ticks = 1

    def on_frame_tick(self) -> None:
        """Advance pending SIM reset/poweroff status and raise CIRQ IRQ 4 when unmasked."""
        if self._pending_sts:
            if self._delay_ticks > 0:
                self._delay_ticks -= 1
            if self._delay_ticks == 0:
                self._sts |= self._pending_sts
                self._pending_sts = 0
                if (self._sts & self._regs.get(self.SIM_IRQEN, 0)) != 0 and self._cirq is not None:
                    self._cirq.raise_code(4)
                    self.irq_count += 1

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from .system import RegBankDevice

if TYPE_CHECKING:
    from .cirq import CirqDevice


class TdmaBaseDevice(RegBankDevice):
    """MT6235B TDMA / 32k slow-clock control at 0x82000000."""

    def __init__(self) -> None:
        super().__init__(
            "TDMA",
            defaults={
                0x000C: 0x00001387,  # TDMA_TQWRAP (4999)
                0x021C: 0x00000002,  # 32k slow clock ready bit (bit 1)
                0x0224: 0x00000000,  # Upper 10 bits of 32kHz calibration counter
                0x0228: 0x00000319,  # ~793 ticks (651 <= 793 < 950 passes wait_32k_start)
            },
        )
        self._tqcnt = 0
        self._f32k_cnt = 0
        self._f32k_poll_div = 0

    def tick_32k(self, ticks: int = 150) -> None:
        self._f32k_cnt = (self._f32k_cnt + ticks) & 0xFFFFFFFF

    def read(self, offset: int, size: int) -> int:
        reg = offset & ~3
        if reg == 0x0000:  # TDMA_TQCNT: advance dynamically when polled
            wrap = max(8192, (self._regs.get(0x000C, 0x1387) & 0xFFFF) + 16)
            self._tqcnt = (self._tqcnt + 1) % wrap
            val = self._tqcnt
        elif reg == 0x0230:  # TDMA 32kHz free-running counter: advance every 4 reads so
            # Slow_Clk_32bits_Register_Read (back-to-back equality check) succeeds in <=2 tries
            # while EINT_RestoreMaskAll (delta >= 2 wait) finishes within <=8 polls.
            self._f32k_poll_div += 1
            if self._f32k_poll_div >= 4:
                self._f32k_poll_div = 0
                self._f32k_cnt = (self._f32k_cnt + 1) & 0xFFFFFFFF
            val = self._f32k_cnt
        else:
            return super().read(offset, size)
        shift = (offset & 3) * 8
        mask = (1 << (size * 8)) - 1
        return (val >> shift) & mask


class RtcDevice(RegBankDevice):
    """MT6235B RTC at 0x810c0000."""

    def __init__(self, initial_time: datetime | None = None) -> None:
        dt = initial_time or datetime.now()
        yea = max(0, min(30, dt.year - 2000))
        dow = ((dt.weekday() + 1) % 7) + 1
        super().__init__(
            "RTC",
            defaults={
                0x0000: 0x0000,  # RTC_BBPU
                0x0004: 0x0000,  # RTC_IRQ_STA
                0x0014: dt.second,  # RTC_TC_SEC
                0x0018: dt.minute,  # RTC_TC_MIN
                0x001C: dt.hour,  # RTC_TC_HOU
                0x0020: dt.day,  # RTC_TC_DOM
                0x0024: dow,  # RTC_TC_DOW (1..7)
                0x0028: dt.month,  # RTC_TC_MTH
                0x002C: yea,  # RTC_TC_YEA (2000..2030)
                0x0030: 0,  # RTC_AL_SEC
                0x0034: 0,  # RTC_AL_MIN
                0x0038: 0,  # RTC_AL_HOU
                0x003C: 1,  # RTC_AL_DOM
                0x0040: 1,  # RTC_AL_DOW
                0x0044: 1,  # RTC_AL_MTH
                0x0048: yea,  # RTC_AL_YEA
                0x0050: 0xA357,  # RTC_POWERKEY1
                0x0054: 0x67D2,  # RTC_POWERKEY2
                0x006C: 0x0000,
            },
        )

    def read(self, offset: int, size: int) -> int:
        # RTC_BBPU bit 6 is CBUSY; always return 0 (not busy) so RTC_WriteIfReady never spins
        if (offset & ~3) == 0x0000:
            val = super().read(offset, size)
            return val & ~(1 << 6) if (offset == 0) else val
        return super().read(offset, size)


class GptDevice(RegBankDevice):
    """MT6235B General Purpose Timer (GPT1/GPT2/GPT3) at 0x81060000 (IRQ 10)."""

    def __init__(self, cirq: CirqDevice | None = None) -> None:
        super().__init__("GPT")
        self._cirq = cirq
        self._sta = 0
        self._gpt1_counter = 0
        self._gpt2_counter = 0
        self._gpt3_counter = 0

    def tick(self, ticks: int = 1) -> bool:
        """Advance GPT timers and raise IRQ 10 if GPT1/GPT2 expired."""
        raised = False
        if self._regs.get(0x0024, 0) & 1:  # GPT3 enable
            self._gpt3_counter = (self._gpt3_counter + ticks) & 0xFFFF
            self._regs[0x0028] = self._gpt3_counter

        con1 = self._regs.get(0x0000, 0)
        if con1 & 0x8000:
            self._gpt1_counter += ticks
            dat1 = max(1, self._regs.get(0x0004, 10) & 0xFFFF)
            if self._gpt1_counter >= dat1:
                self._gpt1_counter = 0
                self._sta |= 0x0001
                raised = True
                if not (con1 & 0x4000):  # one-shot
                    self._regs[0x0000] = con1 & ~0x8000

        con2 = self._regs.get(0x0008, 0)
        if con2 & 0x8000:
            self._gpt2_counter += ticks
            dat2 = max(1, self._regs.get(0x000C, 1) & 0xFFFF)
            if self._gpt2_counter >= dat2:
                self._gpt2_counter = 0
                self._sta |= 0x0002
                raised = True
                if not (con2 & 0x4000):
                    self._regs[0x0008] = con2 & ~0x8000

        if raised and self._cirq is not None:
            self._cirq.raise_code(10)
        return raised

    def read(self, offset: int, size: int) -> int:
        reg = offset & ~3
        if reg == 0x0010:  # GPT_STA (read-clear; auto-complete GPT2 busy-wait)
            if (self._regs.get(0x0008, 0) & 0x8000) != 0:
                self._sta |= 0x0002
                if not (self._regs.get(0x0008, 0) & 0x4000):
                    self._regs[0x0008] &= ~0x8000
            val = self._sta
            self._sta = 0
            return val
        if reg == 0x0028:
            self._gpt3_counter = (self._gpt3_counter + 1) & 0xFFFF
            return self._gpt3_counter
        return super().read(offset, size)

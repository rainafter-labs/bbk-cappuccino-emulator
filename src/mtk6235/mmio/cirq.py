from __future__ import annotations


_DEFAULT_IRQ_SEL = [
    0x04A03081,  # lines 0..4:   codes [1, 2, 3, 40, 4]
    0x09207185,  # lines 5..9:   codes [5, 6, 7, 8, 9]
    0x0E34C2CA,  # lines 10..14: codes [10, 11, 12, 13, 14]
    0x1201140F,  # lines 15..19: codes [15, 16, 17, 0, 18]
    0x17595513,  # lines 20..24: codes [19, 20, 21, 22, 23]
    0x1C6DA658,  # lines 25..29: codes [24, 25, 26, 27, 28]
    0x2181F79D,  # lines 30..34: codes [29, 30, 31, 32, 33]
    0x269648E2,  # lines 35..39: codes [34, 35, 36, 37, 38]
    0x2CAEAA67,  # lines 40..44: codes [39, 41, 42, 43, 44]
    0x31C2FBAD,  # lines 45..49: codes [45, 46, 47, 48, 49]
]

NUM_IRQ_LINES = 50
ALL_LINES_MASK = (1 << NUM_IRQ_LINES) - 1


class CirqDevice:
    """MT6235B Central Interrupt Controller (CIRQ) at 0x81010000."""

    def __init__(self) -> None:
        self.name = "CIRQ"
        self._sel = list(_DEFAULT_IRQ_SEL)
        self._code_to_line: dict[int, int] = {}
        self._rebuild_mapping()
        self.mask = ALL_LINES_MASK
        self.pending = 0
        self.sens = 0
        self._in_service: list[int] = []
        self._eint_mask: int = 0xFFFFFFFF
        self._extra: dict[int, int] = {}
        self.raised_counts: dict[int, int] = {}

    def _rebuild_mapping(self) -> None:
        mapping: dict[int, int] = {}
        for word_idx, word in enumerate(self._sel):
            for k in range(5):
                line = word_idx * 5 + k
                code = (word >> (6 * k)) & 0x3F
                mapping[code] = line
        self._code_to_line = mapping

    def line_for_code(self, code: int) -> int | None:
        return self._code_to_line.get(code)

    def raise_code(self, code: int) -> None:
        line = self._code_to_line.get(code)
        if line is None:
            return
        self.pending |= 1 << line
        self.raised_counts[code] = self.raised_counts.get(code, 0) + 1

    def clear_code(self, code: int) -> None:
        line = self._code_to_line.get(code)
        if line is not None:
            self.pending &= ~(1 << line)

    def is_code_unmasked(self, code: int) -> bool:
        line = self._code_to_line.get(code)
        if line is None:
            return False
        return ((self.mask >> line) & 1) == 0

    def _highest_unblocked_line(self) -> int:
        active = self.pending & ~self.mask & ALL_LINES_MASK
        if self._in_service:
            # Hardware CIRQ masks equal/lower-priority lines (>= min in-service) until EOI
            active &= (1 << min(self._in_service)) - 1
        if active == 0:
            return 0x100  # Bit 8 = NO_IRQ
        # Lowest set bit = highest-priority active line
        return (active & -active).bit_length() - 1

    def has_pending_irq(self) -> bool:
        return self._highest_unblocked_line() < NUM_IRQ_LINES

    def active_line(self) -> int:
        return self._highest_unblocked_line()

    def _read32(self, reg: int) -> int:
        if 0x0000 <= reg <= 0x0024:
            return self._sel[reg >> 2]
        if reg in (0x0030, 0x0034):  # IRQ_STA0/1 (active status or pending)
            active = self.pending & ALL_LINES_MASK
            return active & 0xFFFFFFFF if reg == 0x0030 else (active >> 32)
        if reg == 0x0038:
            return self.mask & 0xFFFFFFFF
        if reg == 0x003C:
            return (self.mask >> 32) & 0x3FFFF
        if reg == 0x0060:
            return self.sens & 0xFFFFFFFF
        if reg == 0x0064:
            return (self.sens >> 32) & 0x3FFFF
        if reg == 0x0078:  # IRQ_STA2: ack read latches line as in-service until EOI
            line = self._highest_unblocked_line()
            if line < NUM_IRQ_LINES and line not in self._in_service:
                self._in_service.append(line)
            return line
        if reg == 0x0104:  # EINT_MASK
            return self._eint_mask
        return self._extra.get(reg, 0)

    def _write32(self, reg: int, value: int) -> None:
        value &= 0xFFFFFFFF
        if 0x0000 <= reg <= 0x0024:
            self._sel[reg >> 2] = value
            self._rebuild_mapping()
            return
        if reg == 0x0038:
            self.mask = (self.mask & ~0xFFFFFFFF) | value
            return
        if reg == 0x003C:
            self.mask = (self.mask & 0xFFFFFFFF) | ((value & 0x3FFFF) << 32)
            return
        if reg == 0x0040:  # IRQ_MASK_CLR0
            self.mask &= ~value
            return
        if reg == 0x0044:  # IRQ_MASK_CLR1
            self.mask &= ~(value << 32)
            return
        if reg == 0x0048:  # IRQ_MASK_SET0
            self.mask |= value
            return
        if reg == 0x004C:  # IRQ_MASK_SET1
            self.mask |= (value & 0x3FFFF) << 32
            return
        if reg == 0x0058:  # IRQ_EOI0
            self.pending &= ~value
            self._in_service = [l for l in self._in_service if l >= 32 or not ((value >> l) & 1)]
            return
        if reg == 0x005C:  # IRQ_EOI1
            self.pending &= ~(value << 32)
            self._in_service = [l for l in self._in_service if l < 32 or not ((value >> (l - 32)) & 1)]
            return
        if reg == 0x0060:
            self.sens = (self.sens & ~0xFFFFFFFF) | value
            return
        if reg == 0x0064:
            self.sens = (self.sens & 0xFFFFFFFF) | ((value & 0x3FFFF) << 32)
            return
        if reg == 0x007C:  # IRQ_EOI2 (acknowledge by line index)
            line = value & 0x3F
            if line < NUM_IRQ_LINES:
                self.pending &= ~(1 << line)
                if line in self._in_service:
                    self._in_service.remove(line)
            return
        if reg == 0x0104:  # EINT_MASK
            self._eint_mask = value
            return
        if reg == 0x0108:  # EINT_MASK_CLR
            self._eint_mask &= ~value
            return
        if reg == 0x010C:  # EINT_MASK_SET
            self._eint_mask |= value
            return
        self._extra[reg] = value

    def read(self, offset: int, size: int) -> int:
        reg = offset & ~3
        val = self._read32(reg)
        shift = (offset & 3) * 8
        mask = (1 << (size * 8)) - 1
        return (val >> shift) & mask

    def write(self, offset: int, size: int, value: int) -> None:
        reg = offset & ~3
        if size == 4 and (offset & 3) == 0:
            self._write32(reg, value)
            return
        shift = (offset & 3) * 8
        mask = ((1 << (size * 8)) - 1) << shift
        # Avoid reading IRQ_STA2 semantics on write; mutate raw word for read-modify-write regs
        cur = (
            0
            if reg in (0x0040, 0x0044, 0x0048, 0x004C, 0x0058, 0x005C, 0x007C, 0x0108, 0x010C)
            else self._read32(reg)
        )
        new_val = (cur & ~mask) | ((value << shift) & mask)
        self._write32(reg, new_val)

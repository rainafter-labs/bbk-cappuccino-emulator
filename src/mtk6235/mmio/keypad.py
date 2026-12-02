from __future__ import annotations

from typing import TYPE_CHECKING

from .system import RegBankDevice

if TYPE_CHECKING:
    from .cirq import CirqDevice

# Verified from keypad_custom_def @ 0x00343874 (active-low bitmap across KP_MEM1..5)
KEY_INDEX: dict[str, int] = {
    "LSK": 0,
    "LEFT": 1,
    "HASH": 2,
    "#": 2,
    "RIGHT": 3,
    "POWER": 8,
    "END": 8,
    "SEND": 9,
    "CALL": 9,
    "0": 10,
    "OK": 11,
    "ENTER": 11,
    "UP": 12,
    "1": 18,
    "2": 19,
    "3": 20,
    "STAR": 21,
    "*": 21,
    "4": 27,
    "5": 28,
    "6": 29,
    "RSK": 30,
    "BACK": 30,
    "7": 36,
    "8": 37,
    "9": 38,
    "DOWN": 39,
}


class KeypadDevice(RegBankDevice):
    """MT6235B Keypad controller at 0x81080000 (IRQ 8, active-low bitmap in KP_MEM1..5)."""

    def __init__(self, cirq: CirqDevice | None = None) -> None:
        super().__init__(
            "KP",
            defaults={
                0x0000: 0x0000,  # KP_STA (bit 0 = key scan status / active)
                0x0004: 0xFFFF,  # KP_MEM1
                0x0008: 0xFFFF,  # KP_MEM2
                0x000C: 0xFFFF,  # KP_MEM3
                0x0010: 0xFFFF,  # KP_MEM4
                0x0014: 0xFFFF,  # KP_MEM5
                0x0018: 0x0400,  # KP_DEBOUNCE
            },
        )
        self._cirq = cirq
        # Active-low 80-bit bitmap (5 x 16-bit)
        self._mem = [0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF]
        self.key_events = 0

    def set_key_bit(self, bit_index: int, pressed: bool) -> None:
        word = bit_index >> 4
        bit = bit_index & 0xF
        if not (0 <= word < 5):
            return
        old_val = self._mem[word]
        if pressed:
            self._mem[word] &= ~(1 << bit)
        else:
            self._mem[word] |= 1 << bit
        self._regs[0x0004 + word * 4] = self._mem[word]
        any_pressed = any(w != 0xFFFF for w in self._mem)
        self._regs[0x0000] = 0x0001 if any_pressed else 0x0000
        if self._mem[word] != old_val:
            self.key_events += 1
            if self._cirq is not None:
                self._cirq.raise_code(8)

    def press(self, key_name: str) -> bool:
        idx = KEY_INDEX.get(key_name.upper())
        if idx is None:
            return False
        self.set_key_bit(idx, True)
        return True

    def release(self, key_name: str) -> bool:
        idx = KEY_INDEX.get(key_name.upper())
        if idx is None:
            return False
        self.set_key_bit(idx, False)
        return True

    def release_all(self) -> None:
        changed = any(w != 0xFFFF for w in self._mem)
        for w in range(5):
            self._mem[w] = 0xFFFF
            self._regs[0x0004 + w * 4] = 0xFFFF
        self._regs[0x0000] = 0x0000
        if changed and self._cirq is not None:
            self.key_events += 1
            self._cirq.raise_code(8)

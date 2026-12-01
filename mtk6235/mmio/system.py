from __future__ import annotations


class RegBankDevice:
    """Generic 32-bit-backed MMIO register bank with fixed read-only/default overrides."""

    def __init__(self, name: str, defaults: dict[int, int] | None = None) -> None:
        self.name = name
        self._regs: dict[int, int] = dict(defaults or {})

    def read(self, offset: int, size: int) -> int:
        aligned = offset & ~3
        val = self._regs.get(aligned, 0)
        shift = (offset & 3) * 8
        mask = (1 << (size * 8)) - 1
        return (val >> shift) & mask

    def write(self, offset: int, size: int, value: int) -> None:
        aligned = offset & ~3
        shift = (offset & 3) * 8
        mask = ((1 << (size * 8)) - 1) << shift
        cur = self._regs.get(aligned, 0)
        self._regs[aligned] = (cur & ~mask) | ((value << shift) & mask)


class SejDevice(RegBankDevice):
    """MT6235B SEJ / Hardware Cipher Engine (0x810d0000) in non-secure passthrough mode."""

    def __init__(self) -> None:
        super().__init__("SEJ")

    def write(self, offset: int, size: int, value: int) -> None:
        super().write(offset, size, value)
        # In non-secure/bypass mode, words written to DATA_IN (+0xc4) appear at both
        # ENCRYPT_OUT (+0xcc) and DECRYPT_OUT (+0xd0).
        if (offset & ~3) == 0x00C4:
            val = self._regs[0x00C4]
            self._regs[0x00CC] = val
            self._regs[0x00D0] = val


class NfiDevice(RegBankDevice):
    """Minimal MT6235B NFI (0x81120000) answering NAND Read ID (0x90) for Samsung K9F1G08."""

    def __init__(self) -> None:
        super().__init__("NFI")
        self._id_words = [0x1580F1EC, 0x00000040]
        self._id_idx = 0

    def read(self, offset: int, size: int) -> int:
        reg = offset & ~3
        if reg == 0x0040:  # NFI_STA: ready (0)
            return 0
        if reg == 0x0044:  # NFI_FIFOSTA: 8 bytes available
            return 8
        if reg == 0x0038:  # NFI_DATAR
            val = self._id_words[self._id_idx % 2]
            self._id_idx += 1
            return val
        return super().read(offset, size)

    def write(self, offset: int, size: int, value: int) -> None:
        super().write(offset, size, value)
        reg = offset & ~3
        if reg == 0x0010 and (value & 0xFF) == 0x90:  # NFI_CMD = READ_ID
            self._id_idx = 0


class AuxAdcDevice(RegBankDevice):
    """MT6235B AUXADC (0x82050000): reports healthy ~4.0V VBAT and room temp so BMT boots normally."""

    def __init__(self) -> None:
        super().__init__(
            "AUXADC",
            defaults={
                0x000C: 0x0000,  # AUXADC_CON3: not busy (bit 0 = 0)
                0x0010: 0x0200,  # ch 0
                0x0014: 0x0200,  # ch 1
                0x0018: 0x0200,  # ch 2 (VBATTMP)
                0x001C: 0x0200,  # ch 3 (ACCID)
                0x0020: 0x02DA,  # ch 4 (VISENSE)
                0x0024: 0x02DA,  # ch 5 (VBAT ~4.0V)
                0x0028: 0x0000,  # ch 6 (VCHARGER unplugged)
            },
        )

    def read(self, offset: int, size: int) -> int:
        if (offset & ~3) in (0x0000, 0x000C):  # AUXADC_CON0 / AUXADC_CON3: conversion done
            return 0
        return super().read(offset, size)


def create_system_devices() -> list[tuple[int, int, RegBankDevice]]:
    # 0x80000000: EFUSE / Chip misc
    efuse = RegBankDevice("EFUSE", defaults={0xF018: 0})
    # 0x80010000: CONFG (HW_VER=0x8a01, SW_VER=0x0001, HW_CODE=0x6235)
    confg = RegBankDevice(
        "CONFG",
        defaults={
            0x0000: 0x00018A01,  # +0x00 HW_VER (16b) | +0x02 ?
            0x0004: 0x00000001,  # +0x04 SW_VER
            0x0008: 0x00006235,  # +0x08 HW_CODE = MT6235
        },
    )
    # 0x80030000: RGU / WDT (WDT_STA=0)
    wdt = RegBankDevice("WDT", defaults={0x000C: 0})
    sej = SejDevice()
    nfi = NfiDevice()
    auxadc = AuxAdcDevice()
    return [
        (0x80000000, 0x10000, efuse),
        (0x80010000, 0x10000, confg),
        (0x80030000, 0x10000, wdt),
        (0x810D0000, 0x10000, sej),
        (0x81120000, 0x10000, nfi),
        (0x82050000, 0x10000, auxadc),
    ]

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PIL import Image

if TYPE_CHECKING:
    from .cirq import CirqDevice

LCD_WIDTH = 240
LCD_HEIGHT = 320
LCD_ORIGIN = 512


def _build_rgb565_lut() -> list[tuple[int, int, int]]:
    lut: list[tuple[int, int, int]] = []
    for c in range(65536):
        r5 = (c >> 11) & 0x1F
        g6 = (c >> 5) & 0x3F
        b5 = c & 0x1F
        r = (r5 << 3) | (r5 >> 2)
        g = (g6 << 2) | (g6 >> 4)
        b = (b5 << 3) | (b5 >> 2)
        lut.append((r, g, b))
    return lut


_RGB565_LUT = _build_rgb565_lut()


class LcdDevice:
    """MT6235B LCD Controller at 0x90000000 (240x320 layered compositor + IRQ 16)."""

    def __init__(
        self,
        ram_buf: ctypes.Array[ctypes.c_char],
        sysram_buf: ctypes.Array[ctypes.c_char] | None = None,
        cirq: CirqDevice | None = None,
        dump_dir: str | Path | None = None,
        on_frame: Callable[[bytes], None] | None = None,
    ) -> None:
        self.name = "LCD"
        self._ram_buf = ram_buf
        self._sysram_buf = sysram_buf
        self._cirq = cirq
        self._dump_dir = Path(dump_dir) if dump_dir is not None else None
        if self._dump_dir is not None:
            self._dump_dir.mkdir(parents=True, exist_ok=True)
        self._on_frame = on_frame

        self._regs: dict[int, int] = {0x006C: 0x000000}
        self._intsta = 0
        self.framebuffer = bytearray(LCD_WIDTH * LCD_HEIGHT * 3)
        self.frame_count = 0
        self.saved_count = 0
        self._last_saved_hash: int | None = None

    def _read_guest_bytes(self, addr: int, length: int) -> bytes:
        top = addr & 0xF8000000
        if top in (0x40000000, 0xF8000000) and self._sysram_buf is not None:
            off = addr & 0xFFFF
            end = min(len(self._sysram_buf), off + length)
            return bytes(self._sysram_buf[off:end])
        off = addr & 0x01FFFFFF
        end = min(len(self._ram_buf), off + length)
        if off >= len(self._ram_buf):
            return b""
        return bytes(self._ram_buf[off:end])

    def _composite_frame(self) -> None:
        def _signed16(v: int) -> int:
            return v - 0x10000 if v > 0x7FFF else v

        # Clear only the active ROI window to LCD_WROI_BG (+0x6c, 0xRRGGBB),
        # preserving outer pixels from previous frames on partial updates.
        bg = self._regs.get(0x006C, 0x000000)
        bg_px = bytes(((bg >> 16) & 0xFF, (bg >> 8) & 0xFF, bg & 0xFF))

        wroicon = self._regs.get(0x0050, 0)
        wroiofs = self._regs.get(0x0054, 0x02000200)
        wroisize = self._regs.get(0x0060, 0)
        roi_x = _signed16(wroiofs & 0xFFFF) - LCD_ORIGIN
        roi_y = _signed16((wroiofs >> 16) & 0xFFFF) - LCD_ORIGIN
        roi_w = (wroisize & 0xFFFF) or LCD_WIDTH
        roi_h = ((wroisize >> 16) & 0xFFFF) or LCD_HEIGHT

        rx0, ry0 = max(0, roi_x), max(0, roi_y)
        rx1, ry1 = min(LCD_WIDTH, roi_x + roi_w), min(LCD_HEIGHT, roi_y + roi_h)
        if rx0 >= rx1 or ry0 >= ry1:
            rx0, ry0, rx1, ry1 = 0, 0, LCD_WIDTH, LCD_HEIGHT

        if rx0 == 0 and ry0 == 0 and rx1 == LCD_WIDTH and ry1 == LCD_HEIGHT:
            canvas = bytearray(bg_px * (LCD_WIDTH * LCD_HEIGHT))
        else:
            canvas = bytearray(self.framebuffer)
            row_fill = bg_px * (rx1 - rx0)
            for dy in range(ry0, ry1):
                start = (dy * LCD_WIDTH + rx0) * 3
                canvas[start : start + len(row_fill)] = row_fill

        enabled = [i for i in range(6) if (wroicon & (1 << (31 - i))) != 0]
        if not enabled:
            # Early boot writes can leave LCD_WROICON layer bits 0 while configuring Layer 0
            if self._regs.get(0x007C, 0) != 0 and self._regs.get(0x0080, 0) != 0:
                enabled = [0]

        for layer in enabled:
            base = 0x0070 + layer * 0x20
            lcon = self._regs.get(base + 0x00, 0)
            lkey = self._regs.get(base + 0x04, 0)
            loffs = self._regs.get(base + 0x08, 0x02000200)
            laddr = self._regs.get(base + 0x0C, 0)
            lsize = self._regs.get(base + 0x10, 0)

            lw = lsize & 0xFFFF
            lh = (lsize >> 16) & 0xFFFF
            if lw == 0 or lh == 0 or laddr == 0:
                continue

            lx = _signed16(loffs & 0xFFFF)
            ly = _signed16((loffs >> 16) & 0xFFFF)
            dst_x0 = lx - LCD_ORIGIN
            dst_y0 = ly - LCD_ORIGIN

            fmt = (lcon >> 9) & 0x3
            opacity_en = bool((lcon >> 8) & 1)
            opacity = lcon & 0xFF
            src_key_en = bool((lcon >> 14) & 1)

            bpp = 3 if fmt == 3 else (4 if fmt == 0 and (lcon & 0x80000) else 2)
            raw = self._read_guest_bytes(laddr, lw * lh * bpp)
            if len(raw) < lw * lh * bpp:
                continue

            lut = _RGB565_LUT
            key16 = lkey & 0xFFFF

            x_start = max(0, rx0 - dst_x0)
            x_end = min(lw, rx1 - dst_x0)
            y_start = max(0, ry0 - dst_y0)
            y_end = min(lh, ry1 - dst_y0)
            if x_start >= x_end or y_start >= y_end:
                continue

            if (
                fmt == 1
                and not opacity_en
                and not src_key_en
                and rx0 == 0
                and rx1 == LCD_WIDTH
                and x_start == 0
                and x_end == lw
                and dst_x0 == 0
                and lw == LCD_WIDTH
            ):
                # Fast full-width RGB565 copy
                out_pos = y_start * LCD_WIDTH * 3
                for py in range(y_start, y_end):
                    row_off = py * lw * 2
                    for px in range(lw):
                        c = raw[row_off + px * 2] | (raw[row_off + px * 2 + 1] << 8)
                        r, g, b = lut[c]
                        canvas[out_pos] = r
                        canvas[out_pos + 1] = g
                        canvas[out_pos + 2] = b
                        out_pos += 3
            else:
                alpha = opacity if opacity_en else 255
                inv_alpha = 255 - alpha
                for py in range(y_start, y_end):
                    dy = dst_y0 + py
                    row_base = py * lw * bpp
                    for px in range(x_start, x_end):
                        dx = dst_x0 + px
                        off = row_base + px * bpp
                        if bpp == 2:
                            c = raw[off] | (raw[off + 1] << 8)
                            if src_key_en and c == key16:
                                continue
                            r, g, b = lut[c]
                        elif bpp == 3:
                            b, g, r = raw[off], raw[off + 1], raw[off + 2]
                            if src_key_en and ((r << 16) | (g << 8) | b) == (lkey & 0xFFFFFF):
                                continue
                        else:
                            b, g, r, a = raw[off], raw[off + 1], raw[off + 2], raw[off + 3]
                            if a == 0:
                                continue

                        c_off = (dy * LCD_WIDTH + dx) * 3
                        if alpha == 255:
                            canvas[c_off] = r
                            canvas[c_off + 1] = g
                            canvas[c_off + 2] = b
                        else:
                            canvas[c_off] = (r * alpha + canvas[c_off] * inv_alpha) // 255
                            canvas[c_off + 1] = (g * alpha + canvas[c_off + 1] * inv_alpha) // 255
                            canvas[c_off + 2] = (b * alpha + canvas[c_off + 2] * inv_alpha) // 255

        self.framebuffer = canvas
        self.frame_count += 1
        frame_bytes = bytes(canvas)

        if self._dump_dir is not None:
            h = hash(frame_bytes)
            if h != self._last_saved_hash:
                self._last_saved_hash = h
                self.saved_count += 1
                img = Image.frombytes("RGB", (LCD_WIDTH, LCD_HEIGHT), frame_bytes)
                img.save(self._dump_dir / f"frame_{self.saved_count:04d}.png")

        if self._on_frame is not None:
            self._on_frame(frame_bytes)

    def read(self, offset: int, size: int) -> int:
        reg = offset & ~3
        if reg == 0x0000:  # LCD_STA: always idle
            return 0
        if reg == 0x0008:  # LCD_INTSTA (read-clear)
            val = self._intsta
            self._intsta = 0
            shift = (offset & 3) * 8
            mask = (1 << (size * 8)) - 1
            return (val >> shift) & mask
        val = self._regs.get(reg, 0)
        shift = (offset & 3) * 8
        mask = (1 << (size * 8)) - 1
        return (val >> shift) & mask

    def write(self, offset: int, size: int, value: int) -> None:
        reg = offset & ~3
        shift = (offset & 3) * 8
        mask = ((1 << (size * 8)) - 1) << shift
        cur = self._regs.get(reg, 0)
        new_val = (cur & ~mask) | ((value << shift) & mask)
        self._regs[reg] = new_val

        if reg == 0x000C and (new_val & 0x8000):  # LCD_START trigger
            wroicon = self._regs.get(0x0050, 0)
            has_layer = (wroicon & 0xFC000000) != 0 or (
                self._regs.get(0x007C, 0) != 0 and self._regs.get(0x0080, 0) != 0
            )
            if has_layer:
                self._composite_frame()
            self._regs[0x000C] = new_val & ~0x8000
            if self._regs.get(0x0004, 0) & 1:
                self._intsta |= 1
                if self._cirq is not None:
                    self._cirq.raise_code(16)

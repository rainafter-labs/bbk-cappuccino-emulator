from __future__ import annotations

import ctypes
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import pygame
from PIL import Image

if TYPE_CHECKING:
    from .cirq import CirqDevice

LCD_WIDTH = 240
LCD_HEIGHT = 320
LCD_ORIGIN = 512

_RGB565_MASKS = (0xF800, 0x07E0, 0x001F, 0)
_RGB24_MASKS = (0x0000FF, 0x00FF00, 0xFF0000, 0)
_BGR24_MASKS = (0xFF0000, 0x00FF00, 0x0000FF, 0)
_BGRA32_MASKS = (0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)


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


def _write_surface_pixels(
    surf: pygame.Surface,
    data: memoryview | bytes | bytearray,
    w: int,
    h: int,
    bpp: int,
) -> None:
    pitch = surf.get_pitch()
    row_bytes = w * bpp
    with memoryview(surf.get_buffer()) as mv:
        if pitch == row_bytes:
            mv[: row_bytes * h] = data[: row_bytes * h]
        else:
            for y in range(h):
                src_off = y * row_bytes
                dst_off = y * pitch
                mv[dst_off : dst_off + row_bytes] = data[src_off : src_off + row_bytes]


def _read_surface_pixels(surf: pygame.Surface, w: int, h: int, bpp: int) -> bytes:
    pitch = surf.get_pitch()
    row_bytes = w * bpp
    with memoryview(surf.get_buffer()) as mv:
        if pitch == row_bytes:
            return bytes(mv[: row_bytes * h])
        out = bytearray(row_bytes * h)
        for y in range(h):
            src_off = y * pitch
            dst_off = y * row_bytes
            out[dst_off : dst_off + row_bytes] = mv[src_off : src_off + row_bytes]
        return bytes(out)


def _copy_surface_into(surf: pygame.Surface, dst: bytearray, w: int, h: int, bpp: int) -> None:
    pitch = surf.get_pitch()
    row_bytes = w * bpp
    with memoryview(surf.get_buffer()) as mv:
        if pitch == row_bytes:
            dst[:] = mv[: row_bytes * h]
        else:
            for y in range(h):
                src_off = y * pitch
                dst_off = y * row_bytes
                dst[dst_off : dst_off + row_bytes] = mv[src_off : src_off + row_bytes]


def _apply_layer_rotate(surf: pygame.Surface, rot: int) -> pygame.Surface:
    """Apply MT6235 LCD_LCON bits 13..11 layer mirror/rotation transform."""
    if rot == 0:
        return surf
    if rot >= 4:
        surf = pygame.transform.flip(surf, True, False)
        rot &= 3
    if rot == 1:
        return pygame.transform.rotate(surf, -90)
    if rot == 2:
        return pygame.transform.rotate(surf, 180)
    if rot == 3:
        return pygame.transform.rotate(surf, 90)
    return surf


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
        # Cast to unsigned-byte memoryviews so SDL Surface buffer copies match element format 'B'.
        self._ram_view = memoryview(ram_buf).cast("B")
        self._sysram_view = memoryview(sysram_buf).cast("B") if sysram_buf is not None else None
        self._cirq = cirq
        self._dump_dir = Path(dump_dir) if dump_dir is not None else None
        if self._dump_dir is not None:
            self._dump_dir.mkdir(parents=True, exist_ok=True)
        self._on_frame = on_frame

        self._regs: dict[int, int] = {0x006C: 0x000000}
        self._intsta = 0
        self.framebuffer = bytearray(LCD_WIDTH * LCD_HEIGHT * 3)
        self._fb_surf = pygame.Surface((LCD_WIDTH, LCD_HEIGHT), 0, 24, _RGB24_MASKS)
        self._surface_cache: dict[tuple[str, int, int], pygame.Surface] = {}
        self.frame_count = 0
        self.w2m_count = 0
        self.saved_count = 0
        self._last_saved_hash: int | None = None

    @property
    def fb_surface(self) -> pygame.Surface:
        return self._fb_surf

    def _get_surface(self, kind: str, w: int, h: int) -> pygame.Surface:
        key = (kind, w, h)
        surf = self._surface_cache.get(key)
        if surf is None:
            if len(self._surface_cache) >= 64:
                self._surface_cache.clear()
            if kind == "rgb565":
                surf = pygame.Surface((w, h), 0, 16, _RGB565_MASKS)
            elif kind == "rgb24":
                surf = pygame.Surface((w, h), 0, 24, _RGB24_MASKS)
            elif kind == "bgr24":
                surf = pygame.Surface((w, h), 0, 24, _BGR24_MASKS)
            elif kind == "bgra32":
                surf = pygame.Surface((w, h), pygame.SRCALPHA, 32, _BGRA32_MASKS)
            else:
                raise ValueError(f"Unknown surface kind: {kind}")
            self._surface_cache[key] = surf
        return surf

    def _read_guest_view(self, addr: int, length: int) -> memoryview:
        top = addr & 0xF8000000
        if top in (0x40000000, 0xF8000000) and self._sysram_view is not None:
            off = addr & 0xFFFF
            if off >= len(self._sysram_view):
                return memoryview(b"")
            end = min(len(self._sysram_view), off + length)
            return self._sysram_view[off:end]
        off = addr & 0x01FFFFFF
        if off >= len(self._ram_view):
            return memoryview(b"")
        end = min(len(self._ram_view), off + length)
        return self._ram_view[off:end]

    def _write_guest_bytes(self, addr: int, data: bytes) -> None:
        top = addr & 0xF8000000
        if top in (0x40000000, 0xF8000000) and self._sysram_view is not None:
            off = addr & 0xFFFF
            n = min(len(data), max(0, len(self._sysram_view) - off))
            if n > 0:
                self._sysram_view[off : off + n] = data[:n]
            return
        off = addr & 0x01FFFFFF
        n = min(len(data), max(0, len(self._ram_view) - off))
        if n > 0:
            self._ram_view[off : off + n] = data[:n]

    def _write_w2m(self, roi_surf: pygame.Surface, rw: int, rh: int) -> None:
        w2m_addr = self._regs.get(0x004C, 0)
        if w2m_addr == 0:
            return
        w2m_con = self._regs.get(0x0048, 0)
        block_mode = bool(w2m_con & 0x0008)
        pitch_px = (self._regs.get(0x0040, 0) & 0xFFFF) if block_mode else rw
        if pitch_px == 0:
            pitch_px = rw
        fmt_bits = w2m_con & 0x0006

        if fmt_bits == 0x0000:  # RGB565 (2 bpp)
            dst = self._get_surface("rgb565", rw, rh)
            dst.set_colorkey(None)
            dst.set_alpha(None)
            dst.blit(roi_surf, (0, 0))
            bpp_out = 2
        elif fmt_bits == 0x0002:  # ARGB8888 (4 bpp)
            dst = self._get_surface("bgra32", rw, rh)
            dst.fill((0, 0, 0, 255))
            dst.set_alpha(None)
            dst.blit(roi_surf, (0, 0))
            bpp_out = 4
        elif fmt_bits == 0x0004:  # RGB888 / BGR24 little-endian (3 bpp)
            dst = self._get_surface("bgr24", rw, rh)
            dst.set_colorkey(None)
            dst.set_alpha(None)
            dst.blit(roi_surf, (0, 0))
            bpp_out = 3
        else:
            return

        out = _read_surface_pixels(dst, rw, rh, bpp_out)
        if pitch_px == rw:
            self._write_guest_bytes(w2m_addr, out)
        else:
            row_bytes = rw * bpp_out
            stride_bytes = pitch_px * bpp_out
            for ry in range(rh):
                src_off = ry * row_bytes
                self._write_guest_bytes(w2m_addr + ry * stride_bytes, out[src_off : src_off + row_bytes])

    def refresh_display(self) -> None:
        """Re-composite the active display layers without triggering W2M or LCD IRQ 16."""
        if self.frame_count == 0:
            return
        wroicon = self._regs.get(0x0050, 0)
        w2m_en = bool(wroicon & 0x4000)
        lcm_en = bool(wroicon & 0x8000) or not w2m_en
        if not lcm_en:
            return
        self._composite_frame(allow_w2m=False)

    def _composite_frame(self, *, allow_w2m: bool = True) -> None:
        def _signed16(v: int) -> int:
            return v - 0x10000 if v > 0x7FFF else v

        bg = self._regs.get(0x006C, 0x000000)
        bg_rgb = ((bg >> 16) & 0xFF, (bg >> 8) & 0xFF, bg & 0xFF)

        wroicon = self._regs.get(0x0050, 0)
        w2m_en = allow_w2m and bool(wroicon & 0x4000)
        lcm_en = bool(wroicon & 0x8000) or not bool(wroicon & 0x4000)

        wroiofs = self._regs.get(0x0054, 0x02000200)
        wroisize = self._regs.get(0x0060, 0)
        roi_x = _signed16(wroiofs & 0xFFFF) - LCD_ORIGIN
        roi_y = _signed16((wroiofs >> 16) & 0xFFFF) - LCD_ORIGIN
        roi_w = (wroisize & 0xFFFF) or LCD_WIDTH
        roi_h = ((wroisize >> 16) & 0xFFFF) or LCD_HEIGHT

        if lcm_en:
            rx0, ry0 = max(0, roi_x), max(0, roi_y)
            rx1, ry1 = min(LCD_WIDTH, roi_x + roi_w), min(LCD_HEIGHT, roi_y + roi_h)
            if rx0 >= rx1 or ry0 >= ry1:
                rx0, ry0, rx1, ry1 = 0, 0, LCD_WIDTH, LCD_HEIGHT
        else:
            if roi_w <= 0 or roi_h <= 0:
                return
            rx0, ry0, rx1, ry1 = roi_x, roi_y, roi_x + roi_w, roi_y + roi_h

        rw, rh = rx1 - rx0, ry1 - ry0
        roi_surf = self._get_surface("rgb24", rw, rh)
        roi_surf.fill(bg_rgb)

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

            rot = (lcon >> 11) & 0x7
            dst_w, dst_h = (lh, lw) if (rot & 1) else (lw, lh)
            dst_x0 = _signed16(loffs & 0xFFFF) - LCD_ORIGIN
            dst_y0 = _signed16((loffs >> 16) & 0xFFFF) - LCD_ORIGIN
            if dst_x0 >= rx1 or dst_x0 + dst_w <= rx0 or dst_y0 >= ry1 or dst_y0 + dst_h <= ry0:
                continue

            fmt = (lcon >> 9) & 0x3
            opacity_en = bool((lcon >> 8) & 1)
            opacity = lcon & 0xFF
            src_key_en = bool((lcon >> 14) & 1)

            bpp = 3 if fmt == 3 else (4 if fmt == 0 and (lcon & 0x80000) else 2)
            raw = self._read_guest_view(laddr, lw * lh * bpp)
            if len(raw) < lw * lh * bpp:
                continue

            if bpp == 2:
                ls = self._get_surface("rgb565", lw, lh)
                _write_surface_pixels(ls, raw, lw, lh, 2)
                ckey = _RGB565_LUT[lkey & 0xFFFF] if src_key_en else None
            elif bpp == 3:
                ls = self._get_surface("bgr24", lw, lh)
                _write_surface_pixels(ls, raw, lw, lh, 3)
                ckey = ((lkey >> 16) & 0xFF, (lkey >> 8) & 0xFF, lkey & 0xFF) if src_key_en else None
            else:
                ls = self._get_surface("bgra32", lw, lh)
                _write_surface_pixels(ls, raw, lw, lh, 4)
                ckey = None

            if rot != 0:
                ls = _apply_layer_rotate(ls, rot)

            if bpp == 4:
                ls.set_alpha(opacity if opacity_en else 255)
            else:
                ls.set_colorkey(ckey)
                ls.set_alpha(opacity if opacity_en else None)

            roi_surf.blit(ls, (dst_x0 - rx0, dst_y0 - ry0))

        if w2m_en:
            self.w2m_count += 1
            self._write_w2m(roi_surf, rw, rh)

        if lcm_en:
            self._fb_surf.blit(roi_surf, (rx0, ry0))
            _copy_surface_into(self._fb_surf, self.framebuffer, LCD_WIDTH, LCD_HEIGHT, 3)
            self.frame_count += 1

            if self._dump_dir is not None or self._on_frame is not None:
                frame_bytes = bytes(self.framebuffer)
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

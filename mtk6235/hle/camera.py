from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pygame
from PIL import Image, ImageDraw

from ..symbols import SymbolTable
from .hooks import HookManager

if TYPE_CHECKING:
    from unicorn import Uc

    from ..mmio.lcd import LcdDevice

# Firmware ISP/JPEG global addresses verified from i518B_C_4.08.sym + runtime probes
_ISP_IDLE_DONE_FLAG_ADDR = 0xF17910AA
_CAMERA_PROCESS_STAGE_ADDR = 0xF17910BC
_ISP_PREVIEW_CONFIG_DATA_ADDR = 0xF17910C8
_ISP_CAPTURE_JPEG_DATA_ADDR = 0xF1791154
_ISP_CAPTURE_MEM_DATA_ADDR = 0xF17911AC
_ISP_DIGITAL_ZOOM_FACTOR_ADDR = 0xF050A891
_JPG_ENCODE_ADDR = 0xF151F934

_SRC_WIDTH = 640
_SRC_HEIGHT = 480
_SRC_FRAME_BYTES = _SRC_WIDTH * _SRC_HEIGHT * 3
_PREVIEW_TICK_INTERVAL = 10  # ~46ms (~21 FPS)

_RGB565_MASKS = (0xF800, 0x07E0, 0x001F, 0)
_QUALITY_MAP = {0: 65, 1: 78, 2: 88, 3: 94}

# SMPTE-style color bars for animated synthetic test pattern fallback
_COLOR_BARS = (
    (220, 220, 220),
    (220, 220, 32),
    (32, 220, 220),
    (32, 200, 32),
    (220, 32, 220),
    (220, 32, 32),
    (32, 64, 220),
    (24, 24, 24),
)


def _crop_and_resize(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    target_w = max(16, int(target_w))
    target_h = max(16, int(target_h))
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h
    if src_ratio > target_ratio * 1.01:
        new_w = max(1, int(round(src_h * target_ratio)))
        left = (src_w - new_w) // 2
        img = img.crop((left, 0, left + new_w, src_h))
    elif src_ratio < target_ratio * 0.99:
        new_h = max(1, int(round(src_w / target_ratio)))
        top = (src_h - new_h) // 2
        img = img.crop((0, top, src_w, top + new_h))
    if img.size != (target_w, target_h):
        img = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return img


def image_to_rgb565(img: Image.Image) -> bytes:
    """Convert an RGB PIL Image into tightly packed little-endian RGB565 bytes."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    src = pygame.image.frombuffer(rgb.tobytes(), (w, h), "RGB")
    dst = pygame.Surface((w, h), 0, 16, _RGB565_MASKS)
    dst.blit(src, (0, 0))
    pitch = dst.get_pitch()
    row_bytes = w * 2
    with memoryview(dst.get_buffer()) as mv:
        if pitch == row_bytes:
            return bytes(mv[: row_bytes * h])
        out = bytearray(row_bytes * h)
        for y in range(h):
            src_off = y * pitch
            dst_off = y * row_bytes
            out[dst_off : dst_off + row_bytes] = mv[src_off : src_off + row_bytes]
        return bytes(out)


def rgb565_to_image(raw: bytes, width: int, height: int) -> Image.Image:
    """Decode little-endian RGB565 guest bytes into a PIL RGB Image."""
    w, h = max(1, width), max(1, height)
    expected = w * h * 2
    buf = raw[:expected].ljust(expected, b"\x00")
    surf16 = pygame.Surface((w, h), 0, 16, _RGB565_MASKS)
    pitch = surf16.get_pitch()
    row_bytes = w * 2
    with memoryview(surf16.get_buffer()) as mv:
        if pitch == row_bytes:
            mv[:expected] = buf
        else:
            for y in range(h):
                mv[y * pitch : y * pitch + row_bytes] = buf[y * row_bytes : (y + 1) * row_bytes]
    rgb_surf = pygame.Surface((w, h), 0, 24, (0x0000FF, 0x00FF00, 0xFF0000, 0))
    rgb_surf.blit(surf16, (0, 0))
    rpitch = rgb_surf.get_pitch()
    rrow = w * 3
    with memoryview(rgb_surf.get_buffer()) as mv:
        if rpitch == rrow:
            rgb_bytes = bytes(mv[: rrow * h])
        else:
            out = bytearray(rrow * h)
            for y in range(h):
                out[y * rrow : (y + 1) * rrow] = mv[y * rpitch : y * rpitch + rrow]
            rgb_bytes = bytes(out)
    return Image.frombytes("RGB", (w, h), rgb_bytes)


def encode_jpeg(img: Image.Image, quality: int = 85, max_size: int = 0x177000) -> bytes:
    """Encode baseline non-progressive 4:2:0 JPEG compatible with MAUI decoders."""
    rgb = img.convert("RGB")
    q = max(35, min(95, int(quality)))
    while True:
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=q, subsampling="4:2:0", progressive=False, optimize=False)
        data = buf.getvalue()
        if max_size <= 0 or len(data) <= max_size or q <= 35:
            return data[:max_size] if max_size > 0 and len(data) > max_size else data
        q = max(35, q - 12)


class HostCameraSource:
    """Captures RGB24 frames from a V4L2 webcam via ffmpeg, with animated synthetic fallback."""

    def __init__(self, device: str | None = None) -> None:
        self.device = device
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._latest_rgb: bytes | None = None
        self._running = False
        self._using_v4l2 = False
        self._synth_seq = 0
        self.frames_captured = 0

    @property
    def is_live_v4l2(self) -> bool:
        return self._using_v4l2 and self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._running = True
            self._using_v4l2 = False

        dev = self.device
        use_v4l2 = (
            dev is not None
            and dev not in ("", "synthetic", "none")
            and os.path.exists(dev)
            and shutil.which("ffmpeg") is not None
        )
        if use_v4l2 and dev is not None:
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "v4l2",
                "-video_size",
                f"{_SRC_WIDTH}x{_SRC_HEIGHT}",
                "-framerate",
                "20",
                "-i",
                dev,
                "-vf",
                f"scale={_SRC_WIDTH}:{_SRC_HEIGHT}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self._proc = proc
                self._using_v4l2 = True
                self._thread = threading.Thread(
                    target=self._v4l2_reader_loop,
                    args=(proc,),
                    name="host-v4l2-camera",
                    daemon=True,
                )
                self._thread.start()
                # Wait briefly so the first real webcam frame is ready if device opens fast.
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and not self._stop_event.is_set():
                    with self._lock:
                        if self._latest_rgb is not None:
                            return
                    if proc.poll() is not None:
                        break
                    time.sleep(0.03)
            except OSError:
                self._stop_proc()
                self._using_v4l2 = False

    def _v4l2_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        while not self._stop_event.is_set():
            buf = bytearray()
            while len(buf) < _SRC_FRAME_BYTES and not self._stop_event.is_set():
                chunk = stdout.read(_SRC_FRAME_BYTES - len(buf))
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) != _SRC_FRAME_BYTES:
                break
            frame_bytes = bytes(buf)
            with self._lock:
                self._latest_rgb = frame_bytes
                self.frames_captured += 1

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass
        self._using_v4l2 = False

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        self._stop_proc()
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=1.0)
        with self._lock:
            self._latest_rgb = None

    def _generate_synthetic_image(self) -> Image.Image:
        self._synth_seq += 1
        seq = self._synth_seq
        img = Image.new("RGB", (_SRC_WIDTH, _SRC_HEIGHT), (16, 20, 28))
        draw = ImageDraw.Draw(img)
        bar_w = _SRC_WIDTH // len(_COLOR_BARS)
        for idx, color in enumerate(_COLOR_BARS):
            x0 = idx * bar_w
            x1 = _SRC_WIDTH if idx == len(_COLOR_BARS) - 1 else (idx + 1) * bar_w
            draw.rectangle([x0, 0, x1, int(_SRC_HEIGHT * 0.68)], fill=color)
        # Bottom gradient strip
        draw.rectangle([0, int(_SRC_HEIGHT * 0.68), _SRC_WIDTH, _SRC_HEIGHT], fill=(28, 36, 48))
        # Animated moving marker + focus reticle so consecutive preview frames differ clearly
        cx = 80 + ((seq * 29) % (_SRC_WIDTH - 160))
        cy = 120 + ((seq * 17) % (_SRC_HEIGHT - 240))
        draw.ellipse([cx - 38, cy - 38, cx + 38, cy + 38], outline=(255, 255, 255), fill=(40, 140, 255), width=4)
        draw.rectangle([24, 24, _SRC_WIDTH - 24, _SRC_HEIGHT - 24], outline=(255, 220, 60), width=3)
        draw.line([(cx - 50, cy), (cx + 50, cy)], fill=(255, 255, 255), width=2)
        draw.line([(cx, cy - 50), (cx, cy + 50)], fill=(255, 255, 255), width=2)
        return img

    def capture_image(self, width: int, height: int) -> Image.Image:
        raw: bytes | None = None
        with self._lock:
            if self._using_v4l2 and self._latest_rgb is not None:
                raw = self._latest_rgb
        if raw is not None:
            img = Image.frombytes("RGB", (_SRC_WIDTH, _SRC_HEIGHT), raw)
        else:
            img = self._generate_synthetic_image()
        return _crop_and_resize(img, width, height)


class CameraController:
    """High-level emulation of the MT6235 ISP/sensor preview and JPEG capture pipeline."""

    def __init__(
        self,
        uc: Uc,
        lcd: LcdDevice,
        *,
        camera_device: str | None = None,
        enable_camera: bool = True,
    ) -> None:
        self.uc = uc
        self.lcd = lcd
        self.enabled = enable_camera
        self.source = HostCameraSource(camera_device)
        self.powered = False
        self.preview_active = False
        self.fb_addr = 0
        self.fb_size = 0
        self.target_w = 320
        self.target_h = 240
        self.lcd_update = True
        self.digital_zoom_factor = 10
        self.preview_frame_count = 0
        self.capture_count = 0
        self.jpeg_encode_count = 0
        self._last_tick = 0
        self._captured_img: Image.Image | None = None

    def _layer_rotation_for_fb(self) -> int:
        """Return LCD layer rot bits (13..11) for the layer pointing to fb_addr."""
        for layer in range(6):
            base = 0x0070 + layer * 0x20
            if self.lcd._regs.get(base + 0x0C, 0) == self.fb_addr:
                return (self.lcd._regs.get(base, 0) >> 11) & 0x7
        return 0

    def _write_preview_frame(self, *, refresh_lcd: bool) -> bool:
        if not self.preview_active or self.fb_addr == 0:
            return False
        w = self.target_w if self.target_w > 0 else 320
        h = self.target_h if self.target_h > 0 else 240
        expected = w * h * 2
        if self.fb_size > 0 and expected > self.fb_size:
            return False
        rot = self._layer_rotation_for_fb()
        r = rot & 3
        # Capture upright in displayed orientation, then pre-invert LCD hardware transform.
        src_w, src_h = (h, w) if (r & 1) else (w, h)
        img = self.source.capture_image(src_w, src_h)
        if r == 1:
            img = img.transpose(Image.Transpose.ROTATE_90)
        elif r == 2:
            img = img.transpose(Image.Transpose.ROTATE_180)
        elif r == 3:
            img = img.transpose(Image.Transpose.ROTATE_270)
        if rot >= 4:
            img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        rgb565 = image_to_rgb565(img)
        self.uc.mem_write(self.fb_addr, rgb565[:expected])
        self.preview_frame_count += 1
        if refresh_lcd and self.lcd_update:
            self.lcd.refresh_display()
        return True

    def on_frame_tick(self, tdma_ticks: int) -> None:
        if not self.enabled or not self.preview_active or self.fb_addr == 0:
            return
        if tdma_ticks - self._last_tick < _PREVIEW_TICK_INTERVAL:
            return
        self._last_tick = tdma_ticks
        self._write_preview_frame(refresh_lcd=True)

    def shutdown(self) -> None:
        self.preview_active = False
        self.powered = False
        self.source.stop()


def install_camera_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    lcd: LcdDevice,
    uc: Uc,
    *,
    camera_device: str | None = None,
    enable_camera: bool = True,
) -> CameraController:
    """Install HLE hooks at MT6235 ISP/JPEG driver boundary when camera is enabled."""
    ctrl = CameraController(uc, lcd, camera_device=camera_device, enable_camera=enable_camera)
    if not enable_camera:
        return ctrl

    def _read_u32(addr: int) -> int:
        return struct.unpack("<I", bytes(uc.mem_read(addr, 4)))[0]

    def _read_u16(addr: int) -> int:
        return struct.unpack("<H", bytes(uc.mem_read(addr, 2)))[0]

    def _on_init_isp_if(_uc: Uc, _a: int) -> None:
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
        stage = _read_u32(_CAMERA_PROCESS_STAGE_ADDR)
        uc.mem_write(_CAMERA_PROCESS_STAGE_ADDR, struct.pack("<I", stage | 1))
        uc.mem_write(_ISP_DIGITAL_ZOOM_FACTOR_ADDR, b"\x0a")
        ctrl.powered = True
        ctrl.preview_active = False
        ctrl.digital_zoom_factor = 10
        ctrl.source.start()
        return None

    def _on_power_off_isp(_uc: Uc, _a: int) -> None:
        ctrl.preview_active = False
        ctrl.powered = False
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x00")
        stage = _read_u32(_CAMERA_PROCESS_STAGE_ADDR)
        uc.mem_write(_CAMERA_PROCESS_STAGE_ADDR, struct.pack("<I", stage | 2))
        ctrl.source.stop()
        return None

    def _on_yuv_preview(_uc: Uc, _a: int) -> int:
        cfg = bytes(uc.mem_read(_ISP_PREVIEW_CONFIG_DATA_ADDR, 96))
        target_w, target_h = struct.unpack("<HH", cfg[62:66])
        fb_addr, fb_size = struct.unpack("<II", cfg[72:80])
        lcd_update = bool(cfg[92])
        ctrl.target_w = target_w or 320
        ctrl.target_h = target_h or 240
        ctrl.fb_addr = fb_addr
        ctrl.fb_size = fb_size
        ctrl.lcd_update = lcd_update
        ctrl.preview_active = True
        ctrl._last_tick = 0
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x02")
        ctrl._write_preview_frame(refresh_lcd=lcd_update)
        return 1

    def _on_exit_preview(_uc: Uc, _a: int) -> int:
        ctrl.preview_active = False
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
        stage = _read_u32(_CAMERA_PROCESS_STAGE_ADDR)
        uc.mem_write(_CAMERA_PROCESS_STAGE_ADDR, struct.pack("<I", stage | 0x20))
        return 1

    def _on_yuv_capture_jpeg(_uc: Uc, _a: int) -> int:
        ctrl.preview_active = False
        cfg = bytes(uc.mem_read(_ISP_CAPTURE_JPEG_DATA_ADDR, 80))
        target_w, target_h = struct.unpack("<HH", cfg[24:28])
        q_enum = cfg[28]
        jpeg_addr, jpeg_max_size = struct.unpack("<II", cfg[56:64])
        w = target_w or 640
        h = target_h or 480
        img = ctrl.source.capture_image(w, h)
        ctrl._captured_img = img
        jpeg_bytes = encode_jpeg(img, quality=_QUALITY_MAP.get(q_enum, 85), max_size=jpeg_max_size)
        if jpeg_addr != 0 and jpeg_max_size >= len(jpeg_bytes):
            uc.mem_write(jpeg_addr, jpeg_bytes)
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
        ctrl.capture_count += 1
        return len(jpeg_bytes)

    def _on_yuv_capture_mem(_uc: Uc, _a: int) -> int:
        ctrl.preview_active = False
        cfg = bytes(uc.mem_read(_ISP_CAPTURE_MEM_DATA_ADDR, 64))
        img_buf_addr, img_buf_size = struct.unpack("<II", cfg[40:48])
        img_w, img_h = struct.unpack("<HH", cfg[52:56])
        w = img_w or 240
        h = img_h or 320
        img = ctrl.source.capture_image(w, h)
        ctrl._captured_img = img
        rgb565 = image_to_rgb565(img)
        if img_buf_addr != 0 and (img_buf_size == 0 or img_buf_size >= len(rgb565)):
            uc.mem_write(img_buf_addr, rgb565)
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
        ctrl.capture_count += 1
        return 1

    def _on_jpeg_encode(_uc: Uc, _a: int) -> int:
        r0, *_ = hooks.read_args4(uc)
        struct_addr = r0 if r0 != 0 else _JPG_ENCODE_ADDR
        src_type = uc.mem_read(struct_addr, 1)[0]
        rgb_addr = _read_u32(struct_addr + 4)
        w = _read_u16(struct_addr + 40) or 640
        h = _read_u16(struct_addr + 42) or 480
        q_enum = uc.mem_read(struct_addr + 44, 1)[0]
        dst_addr = _read_u32(struct_addr + 48)
        dst_max = _read_u32(struct_addr + 52)

        if ctrl._captured_img is not None:
            img = _crop_and_resize(ctrl._captured_img, w, h)
            ctrl._captured_img = None
        elif src_type == 2 and rgb_addr != 0:
            raw = bytes(uc.mem_read(rgb_addr, w * h * 2))
            img = rgb565_to_image(raw, w, h)
        else:
            img = ctrl.source.capture_image(w, h)

        jpeg_bytes = encode_jpeg(img, quality=_QUALITY_MAP.get(q_enum, 85), max_size=dst_max)
        if dst_addr != 0 and (dst_max == 0 or dst_max >= len(jpeg_bytes)):
            uc.mem_write(dst_addr, jpeg_bytes)
        ctrl.jpeg_encode_count += 1
        return len(jpeg_bytes)

    def _on_isp_digital_zoom(_uc: Uc, _a: int) -> int:
        factor, *_ = hooks.read_args4(uc)
        zf = max(10, factor & 0xFF)
        ctrl.digital_zoom_factor = zf
        uc.mem_write(_ISP_DIGITAL_ZOOM_FACTOR_ADDR, struct.pack("<B", zf))
        return 1

    def _reg(name: str, cb, *, ret_lr: bool = True) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.register(name, sym.addr, cb, return_to_lr=ret_lr, thumb=(sym.kind == "T"))

    def _stub(name: str, val: int | None) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.patch_return(name, sym.addr, retval=val, thumb=(sym.kind == "T"))

    _reg("init_isp_if", _on_init_isp_if)
    _reg("power_off_isp", _on_power_off_isp)
    _reg("camera_yuv_preview_process", _on_yuv_preview)
    _reg("exit_camera_preview_process", _on_exit_preview)
    _reg("camera_yuv_capture_jpeg_process", _on_yuv_capture_jpeg)
    _reg("camera_yuv_capture_mem_process", _on_yuv_capture_mem)
    _reg("jpeg_encode_process", _on_jpeg_encode)  # ARM function; thumb=False from sym.kind
    _reg("isp_digital_zoom", _on_isp_digital_zoom)

    _stub("camera_image_setting", None)
    _stub("camera_yuv_operation_setting", None)
    _stub("camera_operation_setting", None)
    _stub("isp_fast_zoom_setting", None)
    _stub("exit_jpeg_encode_process", 1)

    return ctrl

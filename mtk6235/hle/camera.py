from __future__ import annotations

import fcntl
import glob
import io
import os
import shutil
import struct
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import pygame
from PIL import Image, ImageDraw

from ..symbols import SymbolTable
from .hooks import HookManager

if TYPE_CHECKING:
    from unicorn import Uc

    from ..mmio.lcd import LcdDevice
    from .ilm import GuestIlmInjector

# Firmware ISP/JPEG/MJPEG global addresses verified from i518B_C_4.08.sym + disassembly
_ISP_IDLE_DONE_FLAG_ADDR = 0xF17910AA
_CAMERA_PROCESS_STAGE_ADDR = 0xF17910BC
_ISP_PREVIEW_CONFIG_DATA_ADDR = 0xF17910C8
_ISP_CAPTURE_JPEG_DATA_ADDR = 0xF1791154
_ISP_CAPTURE_MEM_DATA_ADDR = 0xF17911AC
_ISP_DIGITAL_ZOOM_FACTOR_ADDR = 0xF050A891
_JPG_ENCODE_ADDR = 0xF151F934

_MJPEG_ENCODE_ENABLE_ADDR = 0xF17910A8
_MJPEG_ENCODE_FPS_ADDR = 0xF17910AE
_MJPEG_ENCODE_DATA_ADDR = 0xF1791288
_VID_CONTEXT_P_ADDR = 0xF05084CC

_MOD_MED = 0x24
_MOD_VISUAL_HISR = 0x41
_SAP_VISUAL_MED = 0x41
_MSG_ID_MEDIA_VID_MJPEG_ENCODE_IND = 0x1625

_VIDIOC_QUERYCAP = 0x80685600
_V4L2_CAP_VIDEO_CAPTURE = 0x00000001
_V4L2_CAP_DEVICE_CAPS = 0x80000000

_SRC_WIDTH = 640
_SRC_HEIGHT = 480
_SRC_FRAME_BYTES = _SRC_WIDTH * _SRC_HEIGHT * 3
_PREVIEW_TICK_INTERVAL = 10  # ~46ms (~21 FPS)
_VIDEO_ENCODE_TICK_INTERVAL = 18  # ~83ms (~12 FPS)
_DEFAULT_VIDEO_FPS = 15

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


def _is_guest_ram(addr: int, length: int) -> bool:
    """Return True if [addr, addr + length) lies cleanly within MT6235 guest RAM."""
    if addr <= 0 or length <= 0:
        return False
    end = addr + length
    return (0 < addr and end <= 0x02000000) or (0xF0000000 <= addr and end <= 0xF2000000)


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


def discover_v4l2_device() -> str | None:
    """Return the best V4L2 video capture device path (preferring physical cameras over loopback)."""
    if shutil.which("ffmpeg") is None:
        return None
    candidates: list[tuple[int, int, str]] = []
    for path in glob.glob("/dev/video*"):
        suffix = path.removeprefix("/dev/video")
        idx = int(suffix) if suffix.isdigit() else 999
        fd: int | None = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            buf = bytearray(104)
            fcntl.ioctl(fd, _VIDIOC_QUERYCAP, buf)
            driver = bytes(buf[0:16]).split(b"\x00", 1)[0].decode("ascii", "ignore").lower()
            card = bytes(buf[16:48]).split(b"\x00", 1)[0].decode("ascii", "ignore").lower()
            caps, dev_caps = struct.unpack_from("<II", buf, 84)
            eff_caps = dev_caps if (caps & _V4L2_CAP_DEVICE_CAPS) else caps
            if not (eff_caps & _V4L2_CAP_VIDEO_CAPTURE):
                continue
            is_loopback = 1 if ("loopback" in driver or "loopback" in card) else 0
            candidates.append((is_loopback, idx, path))
        except OSError:
            continue
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]


class HostCameraSource:
    """Captures RGB24 frames from a V4L2 webcam via ffmpeg, with animated synthetic fallback."""

    def __init__(self, device: str | None = None) -> None:
        self.device = device
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None
        self._latest_rgb: bytes | None = None
        self._running = False
        self._using_v4l2 = False
        self._synth_seq = 0
        self._last_attempt_ts = 0.0
        self.frames_captured = 0
        self.last_v4l2_error: str | None = None

    @property
    def is_live_v4l2(self) -> bool:
        return self._using_v4l2 and self._proc is not None and self._proc.poll() is None

    def _resolve_v4l2_device(self) -> str | None:
        dev = self.device
        if dev == "auto":
            dev = discover_v4l2_device()
        if (
            dev is not None
            and dev not in ("", "synthetic", "none")
            and os.path.exists(dev)
            and shutil.which("ffmpeg") is not None
        ):
            return dev
        return None

    @staticmethod
    def _build_v4l2_cmds(dev: str) -> list[list[str]]:
        tail = [
            "-vf",
            f"scale={_SRC_WIDTH}:{_SRC_HEIGHT}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        base = ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "v4l2"]
        return [
            base + ["-video_size", f"{_SRC_WIDTH}x{_SRC_HEIGHT}", "-i", dev] + tail,
            base + ["-i", dev] + tail,
        ]

    def ensure_started(self) -> None:
        """Start capture if stopped or retry V4L2 if the capture subprocess exited."""
        with self._lock:
            running = self._running
            last_try = self._last_attempt_ts
        if not running:
            self.start()
            return
        if self._resolve_v4l2_device() is not None and not self.is_live_v4l2:
            if time.monotonic() - last_try >= 5.0:
                self.stop()
                self.start()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._running = True
            self._using_v4l2 = False
            self._last_attempt_ts = time.monotonic()

        dev = self._resolve_v4l2_device()
        if dev is None:
            return

        err_msgs: list[str] = []
        for cmd in self._build_v4l2_cmds(dev):
            if self._stop_event.is_set():
                return
            stderr_lines: deque[str] = deque(maxlen=8)
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as exc:
                err_msgs.append(str(exc))
                continue

            with self._lock:
                self._latest_rgb = None
                self._proc = proc
                self._using_v4l2 = True
            self._err_thread = threading.Thread(
                target=self._v4l2_stderr_loop,
                args=(proc, stderr_lines),
                name="host-v4l2-err",
                daemon=True,
            )
            self._err_thread.start()
            self._thread = threading.Thread(
                target=self._v4l2_reader_loop,
                args=(proc,),
                name="host-v4l2-camera",
                daemon=True,
            )
            self._thread.start()

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not self._stop_event.is_set():
                with self._lock:
                    if self._latest_rgb is not None:
                        print(f"[CAMERA] V4L2 live: {dev} ({_SRC_WIDTH}x{_SRC_HEIGHT})")
                        self.last_v4l2_error = None
                        return
                if proc.poll() is not None:
                    break
                time.sleep(0.03)

            self._stop_proc()
            reason = " | ".join(stderr_lines).strip() or "no video frames within 3.0s"
            err_msgs.append(reason)

        self.last_v4l2_error = "; ".join(err_msgs)
        print(f"[CAMERA] V4L2 failed ({dev}): {self.last_v4l2_error}; falling back to synthetic")

    @staticmethod
    def _v4l2_stderr_loop(proc: subprocess.Popen[bytes], lines: deque[str]) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for raw in stderr:
                txt = raw.decode("utf-8", errors="replace").strip()
                if txt:
                    lines.append(txt)
        except (OSError, ValueError):
            pass

    def _v4l2_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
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
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                if self._proc is proc:
                    self._using_v4l2 = False
                    if not self._stop_event.is_set():
                        self._running = False

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            # Terminate the child process first so pipe readers observe clean EOF
            # instead of racing against stream.close() on Python 3.13 buffered readers.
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
            cur = threading.current_thread()
            for attr in ("_thread", "_err_thread"):
                th = getattr(self, attr)
                setattr(self, attr, None)
                if th is not None and th is not cur and th.is_alive():
                    th.join(timeout=1.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        self._using_v4l2 = False

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        self._last_attempt_ts = 0.0
        self._stop_proc()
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
    """High-level emulation of the MT6235 ISP/sensor preview, JPEG, and MJPEG video pipeline."""

    def __init__(
        self,
        uc: Uc,
        lcd: LcdDevice,
        *,
        ilm_injector: GuestIlmInjector | None = None,
        camera_device: str | None = None,
        enable_camera: bool = True,
    ) -> None:
        self.uc = uc
        self.lcd = lcd
        self.ilm_injector = ilm_injector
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

        # MJPEG video recorder state
        self.video_preview_active = False
        self.video_recording = False
        self.video_paused = False
        self.video_encode_w = 176
        self.video_encode_h = 144
        self.video_enc_buf1 = 0
        self.video_enc_buf2 = 0
        self.video_enc_buf_size = 0
        self.video_frame_count = 0
        self._video_pingpong = 0
        self._video_ready_buf = 0
        self._video_last_encode_tick = 0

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
        if not _is_guest_ram(self.fb_addr, expected):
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

    def _maybe_emit_video_frame(self, tdma_ticks: int) -> None:
        if (
            not self.video_recording
            or self.video_paused
            or self.ilm_injector is None
            or tdma_ticks - self._video_last_encode_tick < _VIDEO_ENCODE_TICK_INTERVAL
        ):
            return
        if self.ilm_injector.pending_count() >= 2:
            return
        vid_ctx = struct.unpack("<I", bytes(self.uc.mem_read(_VID_CONTEXT_P_ADDR, 4)))[0]
        if vid_ctx == 0:
            return
        state = self.uc.mem_read(vid_ctx, 1)[0]
        processing = self.uc.mem_read(vid_ctx + 0x560, 1)[0]
        if state != 2 or processing != 0:
            return

        # Prefer enc_buf2 (ping-pong secondary buffer) so video encoding never overwrites
        # the LCD-rotated preview buffer fb_addr1 while preview is active.
        buf_addr = self.video_enc_buf2 or self.video_enc_buf1
        if buf_addr == 0:
            return

        w = self.target_w or self.video_encode_w or 176
        h = self.target_h or self.video_encode_h or 144
        expected = w * h * 2
        if self.video_enc_buf_size > 0 and expected > self.video_enc_buf_size:
            return
        if not _is_guest_ram(buf_addr, expected):
            return

        img = self.source.capture_image(w, h)
        rgb565 = image_to_rgb565(img)
        self.uc.mem_write(buf_addr, rgb565[:expected])
        self._video_ready_buf = buf_addr
        self._video_pingpong ^= 1
        self._video_last_encode_tick = tdma_ticks
        self.video_frame_count += 1
        self.ilm_injector.enqueue(
            _MOD_VISUAL_HISR,
            _MOD_MED,
            _SAP_VISUAL_MED,
            _MSG_ID_MEDIA_VID_MJPEG_ENCODE_IND,
            b"\x00\x00",
        )

    def on_frame_tick(self, tdma_ticks: int) -> None:
        if not self.enabled:
            return
        if self.preview_active and self.fb_addr != 0 and tdma_ticks - self._last_tick >= _PREVIEW_TICK_INTERVAL:
            self._last_tick = tdma_ticks
            self._write_preview_frame(refresh_lcd=True)
        self._maybe_emit_video_frame(tdma_ticks)

    def shutdown(self) -> None:
        self.preview_active = False
        self.video_preview_active = False
        self.video_recording = False
        self.video_paused = False
        self.powered = False
        self.source.stop()


def install_camera_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    lcd: LcdDevice,
    uc: Uc,
    *,
    ilm_injector: GuestIlmInjector | None = None,
    camera_device: str | None = None,
    enable_camera: bool = True,
) -> CameraController:
    """Install HLE hooks at MT6235 ISP/JPEG/MJPEG driver boundaries when camera is enabled."""
    ctrl = CameraController(
        uc,
        lcd,
        ilm_injector=ilm_injector,
        camera_device=camera_device,
        enable_camera=enable_camera,
    )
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
        ctrl.video_preview_active = False
        ctrl.video_recording = False
        ctrl.video_paused = False
        ctrl.digital_zoom_factor = 10
        ctrl.source.ensure_started()
        return None

    def _on_power_off_isp(_uc: Uc, _a: int) -> None:
        ctrl.preview_active = False
        ctrl.video_preview_active = False
        ctrl.video_recording = False
        ctrl.video_paused = False
        ctrl.powered = False
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x00")
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x00")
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
        ctrl.video_preview_active = False
        ctrl.video_recording = False
        ctrl.video_paused = False
        ctrl.preview_active = True
        ctrl._last_tick = 0
        ctrl.source.ensure_started()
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

    def _on_mjpeg_encode_process(_uc: Uc, _a: int) -> int:
        r0, *_ = hooks.read_args4(uc)
        struct_addr = r0 if r0 != 0 else _MJPEG_ENCODE_DATA_ADDR
        cfg = bytes(uc.mem_read(struct_addr, 0x5C))
        if struct_addr != _MJPEG_ENCODE_DATA_ADDR:
            uc.mem_write(_MJPEG_ENCODE_DATA_ADDR, cfg)

        # Verified mjpeg_encode_process_struct layout from vid_preview_req_hdlr @ 0x0031d5aa:
        # +0x10/+0x12 preview (image_width, image_height), +0x14/+0x16 target_width/height,
        # +0x18 lcd_update, +0x28/+0x2C LCD update layer masks (not pointers!),
        # +0x34/+0x38 fb_addr1/fb_size1 (preview + buf1), +0x3C/+0x40 fb_addr2/fb_size2 (buf2).
        preview_w, preview_h = struct.unpack("<HH", cfg[0x10:0x14])
        target_w, target_h = struct.unpack("<HH", cfg[0x14:0x18])
        lcd_update = bool(cfg[0x18])
        fb_addr1, fb_size1, fb_addr2, fb_size2 = struct.unpack("<IIII", cfg[0x34:0x44])

        encode_w, encode_h = target_w, target_h
        vid_ctx = _read_u32(_VID_CONTEXT_P_ADDR)
        if vid_ctx != 0:
            ctx_img_w, ctx_img_h, ctx_enc_w, ctx_enc_h = struct.unpack(
                "<HHHH", bytes(uc.mem_read(vid_ctx + 0xCC, 8))
            )
            if preview_w == 0 or preview_h == 0:
                preview_w = ctx_img_w or 320
                preview_h = ctx_img_h or 240
            if ctx_enc_w and ctx_enc_h:
                encode_w, encode_h = ctx_enc_w, ctx_enc_h

        ctrl._captured_img = None
        ctrl.target_w = preview_w or 320
        ctrl.target_h = preview_h or 240
        ctrl.fb_addr = fb_addr1
        ctrl.fb_size = fb_size1
        ctrl.lcd_update = lcd_update
        ctrl.preview_active = True
        ctrl.video_preview_active = True
        ctrl.video_recording = False
        ctrl.video_paused = False
        ctrl.video_encode_w = encode_w or 176
        ctrl.video_encode_h = encode_h or 144
        ctrl.video_enc_buf1 = fb_addr1
        ctrl.video_enc_buf2 = fb_addr2
        ctrl.video_enc_buf_size = fb_size2 or fb_size1
        ctrl._video_pingpong = 0
        ctrl._video_ready_buf = 0
        ctrl._last_tick = 0

        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x07")
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x00")
        ctrl.source.ensure_started()
        ctrl._write_preview_frame(refresh_lcd=lcd_update)
        return 1

    def _on_mjpeg_encode_start(_uc: Uc, _a: int) -> int:
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x01")
        uc.mem_write(_MJPEG_ENCODE_FPS_ADDR, struct.pack("<H", _DEFAULT_VIDEO_FPS))
        ctrl._captured_img = None
        ctrl.video_recording = True
        ctrl.video_paused = False
        ctrl._video_pingpong = 0
        ctrl._video_ready_buf = 0
        ctrl._video_last_encode_tick = 0
        return 1

    def _on_mjpeg_encode_pause(_uc: Uc, _a: int) -> int:
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x00")
        ctrl.video_paused = True
        return 1

    def _on_mjpeg_encode_resume(_uc: Uc, _a: int) -> int:
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x01")
        ctrl.video_paused = False
        ctrl._video_last_encode_tick = 0
        return 1

    def _on_exit_mjpeg_encode(_uc: Uc, _a: int) -> int:
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x00")
        uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
        ctrl.video_recording = False
        ctrl.video_paused = False
        ctrl.video_preview_active = False
        ctrl.preview_active = False
        ctrl._video_ready_buf = 0
        return 1

    def _on_mjpeg_get_encode_buffer(_uc: Uc, _a: int) -> int:
        out_ptr, *_ = hooks.read_args4(uc)
        if ctrl._video_ready_buf == 0 or out_ptr == 0:
            return 0
        uc.mem_write(out_ptr, struct.pack("<I", ctrl._video_ready_buf))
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

    _reg("mjpeg_encode_process", _on_mjpeg_encode_process)
    _reg("mjpeg_encode_start", _on_mjpeg_encode_start)
    _reg("mjpeg_encode_pause", _on_mjpeg_encode_pause)
    _reg("mjpeg_encode_resume", _on_mjpeg_encode_resume)
    _reg("exit_mjpeg_encode_process", _on_exit_mjpeg_encode)
    _reg("mjpeg_get_encode_buffer", _on_mjpeg_get_encode_buffer)
    _stub("get_mjpeg_frame_rate", _DEFAULT_VIDEO_FPS)

    _stub("camera_image_setting", None)
    _stub("camera_yuv_operation_setting", None)
    _stub("camera_operation_setting", None)
    _stub("isp_fast_zoom_setting", None)
    _stub("exit_jpeg_encode_process", 1)

    return ctrl

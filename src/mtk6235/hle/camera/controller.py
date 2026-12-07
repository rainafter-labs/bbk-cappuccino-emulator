from __future__ import annotations

import struct
from typing import TYPE_CHECKING, Any, Callable

from PIL import Image

from ...config.schema import CameraConfig
from ...symbols import SymbolTable
from ..hooks import HookManager
from .capture import HostCameraSource
from .imaging import _crop_and_resize, encode_jpeg, image_to_rgb565, rgb565_to_image

if TYPE_CHECKING:
    from unicorn import Uc

    from ...mmio.lcd import LcdDevice
    from ..ilm import GuestIlmInjector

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

_PREVIEW_TICK_INTERVAL = 10  # ~46ms (~21 FPS)
_VIDEO_ENCODE_TICK_INTERVAL = 18  # ~83ms (~12 FPS)
_DEFAULT_VIDEO_FPS = 15

_QUALITY_MAP = {0: 65, 1: 78, 2: 88, 3: 94}


def _is_guest_ram(addr: int, length: int) -> bool:
    """Return True if [addr, addr + length) lies cleanly within MT6235 guest RAM."""
    if addr <= 0 or length <= 0:
        return False
    end = addr + length
    return (0 < addr and end <= 0x02000000) or (0xF0000000 <= addr and end <= 0xF2000000)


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
        config: CameraConfig | None = None,
        source: Any | None = None,
        on_camera_request: Callable[[bool, int, int], None] | None = None,
    ) -> None:
        cfg = config or CameraConfig()
        self.uc = uc
        self.lcd = lcd
        self.ilm_injector = ilm_injector
        self.enabled = enable_camera
        self.jpeg_min_quality = cfg.jpeg_min_quality
        self.default_video_fps = cfg.default_video_fps
        self._on_camera_request = on_camera_request
        self._last_camera_request: tuple[bool, int, int] | None = None
        self.source: Any = (
            source
            if source is not None
            else HostCameraSource(
                camera_device,
                width=cfg.source_width,
                height=cfg.source_height,
                ffmpeg_bin=cfg.ffmpeg_bin,
            )
        )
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

    def _notify_camera_request(self, active: bool, width: int = 0, height: int = 0) -> None:
        state = (bool(active), max(0, int(width)) if active else 0, max(0, int(height)) if active else 0)
        if hasattr(self.source, "notify_request"):
            self.source.notify_request(state[0], state[1], state[2])
            return
        if state == self._last_camera_request:
            return
        self._last_camera_request = state
        if self._on_camera_request is not None:
            self._on_camera_request(state[0], state[1], state[2])

    def shutdown(self) -> None:
        self.preview_active = False
        self.video_preview_active = False
        self.video_recording = False
        self.video_paused = False
        self.powered = False
        self._notify_camera_request(False, 0, 0)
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
    config: CameraConfig | None = None,
    source: Any | None = None,
    on_camera_request: Callable[[bool, int, int], None] | None = None,
) -> CameraController:
    """Install HLE hooks at MT6235 ISP/JPEG/MJPEG driver boundaries when camera is enabled."""
    ctrl = CameraController(
        uc,
        lcd,
        ilm_injector=ilm_injector,
        camera_device=camera_device,
        enable_camera=enable_camera,
        config=config,
        source=source,
        on_camera_request=on_camera_request,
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
        ctrl._notify_camera_request(True, ctrl.target_w, ctrl.target_h)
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
        ctrl._notify_camera_request(False, 0, 0)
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
        ctrl._notify_camera_request(True, ctrl.target_w, ctrl.target_h)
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
        try:
            jpeg_bytes = encode_jpeg(
                img,
                quality=_QUALITY_MAP.get(q_enum, 85),
                max_size=jpeg_max_size,
                min_quality=ctrl.jpeg_min_quality,
            )
        except ValueError:
            uc.mem_write(_ISP_IDLE_DONE_FLAG_ADDR, b"\x01")
            return 0
        if (
            jpeg_addr != 0
            and (jpeg_max_size == 0 or jpeg_max_size >= len(jpeg_bytes))
            and _is_guest_ram(jpeg_addr, len(jpeg_bytes))
        ):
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
        if (
            img_buf_addr != 0
            and (img_buf_size == 0 or img_buf_size >= len(rgb565))
            and _is_guest_ram(img_buf_addr, len(rgb565))
        ):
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
        ctrl._notify_camera_request(True, ctrl.target_w, ctrl.target_h)
        ctrl.source.ensure_started()
        ctrl._write_preview_frame(refresh_lcd=lcd_update)
        return 1

    def _on_mjpeg_encode_start(_uc: Uc, _a: int) -> int:
        uc.mem_write(_MJPEG_ENCODE_ENABLE_ADDR, b"\x01")
        uc.mem_write(_MJPEG_ENCODE_FPS_ADDR, struct.pack("<H", ctrl.default_video_fps))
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
        elif src_type == 2 and rgb_addr != 0 and _is_guest_ram(rgb_addr, w * h * 2):
            raw = bytes(uc.mem_read(rgb_addr, w * h * 2))
            img = rgb565_to_image(raw, w, h)
        else:
            img = ctrl.source.capture_image(w, h)

        try:
            jpeg_bytes = encode_jpeg(
                img,
                quality=_QUALITY_MAP.get(q_enum, 85),
                max_size=dst_max,
                min_quality=ctrl.jpeg_min_quality,
            )
        except ValueError:
            return 0
        if (
            dst_addr != 0
            and (dst_max == 0 or dst_max >= len(jpeg_bytes))
            and _is_guest_ram(dst_addr, len(jpeg_bytes))
        ):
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
    _stub("get_mjpeg_frame_rate", ctrl.default_video_fps)

    _stub("camera_image_setting", None)
    _stub("camera_yuv_operation_setting", None)
    _stub("camera_operation_setting", None)
    _stub("isp_fast_zoom_setting", None)
    _stub("exit_jpeg_encode_process", 1)

    return ctrl

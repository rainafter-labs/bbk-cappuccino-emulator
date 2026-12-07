from __future__ import annotations

import os
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from unicorn import UC_ARCH_ARM, UC_MODE_ARM, UC_PROT_ALL, Uc

from mtk6235.firmware.symbols import Symbol, SymbolTable
from mtk6235.hle.camera import ExternalFrameSource, install_camera_hooks
from mtk6235.hle.hooks import HookManager
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from mtk6235.server.bridges import SidecarSession
from mtk6235.server.protocol import (
    MsgKind,
    decode_control,
    encode_camera_frame,
    encode_control,
    read_frame,
)
from mtk6235.server.transport import StdioTransport


def test_external_frame_source_push_fallback_validation_and_requests() -> None:
    reqs: list[tuple[bool, int, int]] = []
    src = ExternalFrameSource(width=320, height=240, on_camera_request=lambda a, w, h: reqs.append((a, w, h)))

    # Fallback synthetic image works before any frame is pushed
    fallback = src.capture_image(160, 120)
    assert fallback.size == (160, 120)
    assert src.is_live is False

    # Start & deduplication
    src.ensure_started()
    src.ensure_started()
    src.notify_request(True, 240, 320)
    src.notify_request(True, 240, 320)
    assert reqs == [(True, 320, 240), (True, 240, 320)]

    # Reject wrong byte count or invalid dimensions
    with pytest.raises(ValueError):
        src.push_frame(16, 16, b"\x00" * 10)
    with pytest.raises(ValueError):
        src.push_frame(0, 16, b"")

    # Push solid blue frame -> capture returns blue
    blue = bytes([0, 0, 255]) * (64 * 48)
    src.push_frame(64, 48, blue)
    assert src.is_live is True
    assert src.frames_captured == 1
    img = src.capture_image(32, 24)
    assert img.size == (32, 24)
    assert img.getpixel((16, 12)) == (0, 0, 255)

    # Stop emits inactive request and clears live frame
    src.stop()
    src.stop()
    assert reqs == [(True, 320, 240), (True, 240, 320), (False, 0, 0)]
    assert src.is_live is False


def test_camera_controller_emits_camera_request_and_writes_external_rgb565() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.mem_map(0x00000000, 0x200000, UC_PROT_ALL)
    uc.mem_map(0xF0000000, 0x02000000, UC_PROT_ALL)
    hooks = HookManager(uc)

    syms = SymbolTable(
        [
            Symbol(0x00010000, "T", "init_isp_if"),
            Symbol(0x00010100, "T", "power_off_isp"),
            Symbol(0x00010200, "T", "camera_yuv_preview_process"),
        ]
    )
    refreshes = [0]
    lcd = SimpleNamespace(_regs={}, refresh_display=lambda: refreshes.__setitem__(0, refreshes[0] + 1))

    reqs: list[tuple[bool, int, int]] = []
    ext = ExternalFrameSource(on_camera_request=lambda a, w, h: reqs.append((a, w, h)))
    ctrl = install_camera_hooks(hooks, syms, lcd, uc, enable_camera=True, source=ext)  # type: ignore[arg-type]

    # Power on ISP via hook callback directly
    hooks._hooks[0x00010000].callback(uc, 0x00010000)
    assert ctrl.powered is True
    assert reqs == [(True, 320, 240)]

    # Push bright red RGB24 frame and configure preview at 64x48
    red_rgb = bytes([248, 0, 0]) * (64 * 48)
    ext.push_frame(64, 48, red_rgb)
    fb_addr = 0x00100000
    cfg = bytearray(96)
    struct.pack_into("<HH", cfg, 62, 64, 48)
    struct.pack_into("<II", cfg, 72, fb_addr, 64 * 48 * 2)
    cfg[92] = 1
    uc.mem_write(0xF17910C8, bytes(cfg))

    hooks._hooks[0x00010200].callback(uc, 0x00010200)
    assert reqs == [(True, 320, 240), (True, 64, 48)]
    assert refreshes[0] == 1
    first_px = struct.unpack("<H", bytes(uc.mem_read(fb_addr, 2)))[0]
    assert first_px == 0xF800  # pure RGB565 red

    # Power off ISP emits inactive request
    hooks._hooks[0x00010100].callback(uc, 0x00010100)
    assert reqs == [(True, 320, 240), (True, 64, 48), (False, 0, 0)]


def test_sidecar_session_bridges_camera_request_and_camera_frame(tmp_path: Path) -> None:
    fw_dir = tmp_path / "fw"
    fw_dir.mkdir()
    h2s_r, h2s_w = os.pipe()
    s2h_r, s2h_w = os.pipe()
    transport = StdioTransport(os.fdopen(h2s_r, "rb", buffering=0), os.fdopen(s2h_w, "wb", buffering=0))
    host_out = os.fdopen(h2s_w, "wb", buffering=0)
    host_in = os.fdopen(s2h_r, "rb", buffering=0)

    captured_colors: list[tuple[int, int, int]] = []

    class FakeCamMachine:
        def __init__(self, *, camera_source=None, on_camera_request=None, **_kwargs) -> None:
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self.device_state = {"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = False
            self.lcd = SimpleNamespace(frame_count=0, framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3))
            self.keypad = SimpleNamespace(press=lambda _c: True, release=lambda _c: True, release_all=lambda: None)
            self.audio = SimpleNamespace(backend=None)
            self.diag = SimpleNamespace(fatal_error=None)
            self.camera_source = camera_source
            self._step_num = 0

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def step_slice(self, count: int) -> tuple[bool, int]:
            self.total_steps += count
            self._step_num += 1
            if self._step_num == 1 and self.camera_source is not None:
                self.camera_source.notify_request(True, 160, 120)
            if self.camera_source is not None and self.camera_source.frames_captured > 0:
                img = self.camera_source.capture_image(32, 24)
                captured_colors.append(img.getpixel((16, 12)))
                if len(captured_colors) == 1:
                    self.camera_source.stop()
            time.sleep(0.002)
            return True, count

        def close(self) -> None:
            if self.camera_source is not None:
                self.camera_source.stop()

    session = SidecarSession(transport, machine_cls=FakeCamMachine)  # type: ignore[arg-type]
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "camera_mode": "external"},
            )
        )
        host_out.flush()

        saw_req_on = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.CAMERA_REQUEST:
                body = decode_control(fr)
                if body == {"active": True, "w": 160, "h": 120}:
                    saw_req_on = True
                    break
        assert saw_req_on

        # Push green RGB24 frame back to sidecar
        green = bytes([0, 255, 0]) * (160 * 120)
        host_out.write(encode_camera_frame(3, 160, 120, green))
        host_out.flush()

        saw_req_off = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.CAMERA_REQUEST:
                body = decode_control(fr)
                if body == {"active": False, "w": 0, "h": 0}:
                    saw_req_off = True
                    break
        assert saw_req_off
        assert (0, 255, 0) in captured_colors

        host_out.write(encode_control(MsgKind.SHUTDOWN, 4, {}))
        host_out.flush()
        th.join(timeout=5.0)
        assert rc_box == [0]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass

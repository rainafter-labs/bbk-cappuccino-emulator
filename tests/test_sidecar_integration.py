from __future__ import annotations

import io
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image

from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from mtk6235.server.protocol import (
    PIXEL_FMT_RGB24,
    SCREENSHOT_FMT_PNG,
    Frame,
    MsgKind,
    decode_control,
    decode_lcd_frame,
    decode_screenshot_data,
    encode_control,
    read_frame,
)


def _read_until(stdout, predicate, *, timeout_s: float = 45.0) -> tuple[Frame, list[Frame]]:
    seen: list[Frame] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        frame = read_frame(stdout)
        if frame is None:
            raise AssertionError(f"Sidecar stdout reached unexpected EOF; seen={[f.kind.name for f in seen]}")
        seen.append(frame)
        if frame.kind == MsgKind.FATAL:
            raise AssertionError(f"Sidecar emitted FATAL: {decode_control(frame)}")
        if predicate(frame):
            return frame, seen
    raise AssertionError(f"Timed out after {timeout_s}s waiting for frame; seen={[f.kind.name for f in seen]}")


def test_sidecar_subprocess_stdio_boot_frame_key_screenshot_shutdown(
    tmp_path: Path,
    firmware_dir: Path,
    base_nand_image: Path,
) -> None:
    nand_img = tmp_path / "sidecar_nand.img"
    shutil.copy2(base_nand_image, nand_img)

    proc = subprocess.Popen(
        [sys.executable, "-m", "mtk6235.server", "--protocol", "stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    try:
        # 1. Negotiate hello; verify first bytes on stdout are clean binary HELLO_ACK
        proc.stdin.write(
            encode_control(
                MsgKind.HELLO,
                1,
                {"min_version": "1.0", "max_version": "1.999", "client": "pytest-sidecar"},
            )
        )
        proc.stdin.flush()

        hello_ack_frame = read_frame(proc.stdout)
        assert hello_ack_frame is not None
        assert hello_ack_frame.kind == MsgKind.HELLO_ACK
        hello_ack = decode_control(hello_ack_frame)
        assert hello_ack["protocol_version"] == "1.0"

        # 2. Boot machine with isolated NAND image and boot animation skip
        proc.stdin.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {
                    "firmware_dir": str(firmware_dir),
                    "nand_img": str(nand_img),
                    "no_config": True,
                    "no_sd": True,
                    "skip_boot_anim": True,
                    "audio_sink": "protocol",
                    "camera_mode": "external",
                },
            )
        )
        proc.stdin.flush()

        ready_frame, _ = _read_until(proc.stdout, lambda f: f.kind == MsgKind.READY, timeout_s=30.0)
        ready = decode_control(ready_frame)
        assert ready["width"] == LCD_WIDTH
        assert ready["height"] == LCD_HEIGHT
        assert ready["symbols_count"] > 0

        # 3. Wait for a full 240x320 RGB24 non-uniform LCD frame
        def _is_nonempty_frame(f: Frame) -> bool:
            if f.kind != MsgKind.FRAME:
                return False
            lcd = decode_lcd_frame(f)
            if lcd.width != LCD_WIDTH or lcd.height != LCD_HEIGHT or lcd.fmt != PIXEL_FMT_RGB24:
                return False
            samples = {lcd.pixels[i : i + 3] for i in range(0, len(lcd.pixels), 300)}
            return len(samples) > 3

        lcd_frame, pre_frames = _read_until(proc.stdout, _is_nonempty_frame, timeout_s=45.0)
        assert any(f.kind == MsgKind.MILESTONE for f in pre_frames)
        lcd_payload = decode_lcd_frame(lcd_frame)
        assert len(lcd_payload.pixels) == LCD_WIDTH * LCD_HEIGHT * 3

        # 4. Exercise key press/release, release_all, speed, pause/resume, and screenshot
        proc.stdin.write(encode_control(MsgKind.KEY, 3, {"code": "OK", "down": True}))
        proc.stdin.write(encode_control(MsgKind.KEY, 4, {"code": "OK", "down": False}))
        proc.stdin.write(encode_control(MsgKind.KEY_RELEASE_ALL, 5, {}))
        proc.stdin.write(encode_control(MsgKind.RUN_CONTROL, 6, {"op": "speed", "speed": 2.0}))
        proc.stdin.write(encode_control(MsgKind.RUN_CONTROL, 7, {"op": "pause"}))
        proc.stdin.write(encode_control(MsgKind.SCREENSHOT, 8, {"format": "png"}))
        proc.stdin.write(encode_control(MsgKind.RUN_CONTROL, 9, {"op": "resume"}))
        proc.stdin.flush()

        shot_frame, post_frames = _read_until(proc.stdout, lambda f: f.kind == MsgKind.SCREENSHOT_DATA, timeout_s=20.0)
        shot = decode_screenshot_data(shot_frame)
        assert shot.fmt == SCREENSHOT_FMT_PNG
        assert shot.width == LCD_WIDTH
        assert shot.height == LCD_HEIGHT
        img = Image.open(io.BytesIO(shot.data))
        assert img.size == (LCD_WIDTH, LCD_HEIGHT)

        # Verify E9: device_state events emitted over stdio with positive backlight
        device_states = [
            decode_control(f)
            for f in (*pre_frames, *post_frames)
            if f.kind == MsgKind.DEVICE_STATE
        ]
        assert device_states, "Expected at least one DEVICE_STATE event during boot"
        assert any(float(s["backlight"]) > 0.0 for s in device_states), (
            f"Expected positive backlight DEVICE_STATE event, got {device_states}"
        )

        # 5. Graceful shutdown + disk flush confirmation
        proc.stdin.write(encode_control(MsgKind.SHUTDOWN, 10, {}))
        proc.stdin.flush()
        proc.stdin.close()

        ack_frame, _ = _read_until(proc.stdout, lambda f: f.kind == MsgKind.SHUTDOWN_ACK, timeout_s=20.0)
        assert decode_control(ack_frame)["flushed"] is True
        rc = proc.wait(timeout=10)
        assert rc == 0, proc.stderr.read().decode("utf-8", "replace")
        assert nand_img.is_file() and nand_img.stat().st_size > 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from mtk6235.server._msgpack import MsgPackError, dumps, loads
from mtk6235.server.bridges import SidecarSession
from mtk6235.server.protocol import (
    AUDIO_FMT_WAV,
    MAX_AUDIO_PAYLOAD_BYTES,
    MAX_CONTROL_PAYLOAD_BYTES,
    MAX_WIRE_LEN,
    MIN_FRAME_LEN,
    PIXEL_FMT_RGB24,
    PROTOCOL_VERSION,
    SCREENSHOT_FMT_PNG,
    MsgKind,
    ProtocolError,
    decode_audio_load,
    decode_camera_frame,
    decode_control,
    decode_frame,
    decode_lcd_frame,
    decode_screenshot_data,
    encode_audio_load,
    encode_camera_frame,
    encode_control,
    encode_frame,
    encode_lcd_frame,
    encode_screenshot_data,
    negotiate_version,
    read_frame,
)
from mtk6235.server.transport import StdioTransport

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "protocol" / "v1"


def test_msgpack_roundtrip_and_strict_validation() -> None:
    sample = {
        "nil": None,
        "b_true": True,
        "b_false": False,
        "i_zero": 0,
        "i_pos_fix": 127,
        "i_neg_fix": -32,
        "i_u16": 65535,
        "i_u32": 0xDEADBEEF,
        "i_u64": (1 << 63) + 7,
        "i_neg64": -(1 << 62),
        "flt": 1.25,
        "txt": "中文字符与ASCII_123",
        "bin": b"\x00\x01\xfe\xff",
        "arr": [1, "two", {"nested": [True, False, 1]}],
    }
    raw = dumps(sample)
    decoded = loads(raw)
    assert decoded == sample
    assert type(decoded["b_true"]) is bool
    assert type(decoded["i_pos_fix"]) is int
    assert type(decoded["arr"][2]["nested"][2]) is int

    # Trailing bytes rejected
    with pytest.raises(MsgPackError):
        loads(raw + b"\x00")

    # Truncated buffer rejected
    with pytest.raises(MsgPackError):
        loads(raw[:-1])

    # Invalid UTF-8 rejected
    bad_utf8 = bytes([0xA2, 0xFF, 0xFE])
    with pytest.raises(MsgPackError):
        loads(bad_utf8)

    # Excess nesting depth rejected
    deep: Any = 1
    for _ in range(40):
        deep = [deep]
    with pytest.raises(MsgPackError):
        dumps(deep, max_depth=32)


def test_golden_protocol_fixtures_byte_for_byte_roundtrip() -> None:
    manifest = json.loads((FIXTURES_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["protocol_version"] == PROTOCOL_VERSION
    assert len(manifest["fixtures"]) >= 18

    for entry in manifest["fixtures"]:
        raw = (FIXTURES_DIR / entry["filename"]).read_bytes()
        assert len(raw) == entry["size"]
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]

        frame = decode_frame(raw)
        assert int(frame.kind) == entry["kind"]
        assert frame.seq == entry["seq"]

        if frame.kind == MsgKind.FRAME:
            lcd = decode_lcd_frame(frame)
            re_encoded = encode_lcd_frame(
                frame.seq,
                lcd.pixels,
                width=lcd.width,
                height=lcd.height,
                roi_x=lcd.roi_x,
                roi_y=lcd.roi_y,
                fmt=lcd.fmt,
            )
        elif frame.kind == MsgKind.CAMERA_FRAME:
            cam = decode_camera_frame(frame)
            re_encoded = encode_camera_frame(frame.seq, cam.width, cam.height, cam.rgb24, fmt=cam.fmt)
        elif frame.kind == MsgKind.AUDIO_LOAD:
            aud = decode_audio_load(frame)
            re_encoded = encode_audio_load(frame.seq, aud.audio_id, aud.audio_bytes, fmt=aud.fmt)
        elif frame.kind == MsgKind.SCREENSHOT_DATA:
            shot = decode_screenshot_data(frame)
            re_encoded = encode_screenshot_data(frame.seq, shot.width, shot.height, shot.data, fmt=shot.fmt)
        else:
            ctrl = decode_control(frame)
            re_encoded = encode_control(frame.kind, frame.seq, ctrl)

        assert re_encoded == raw, f"Roundtrip mismatch for {entry['filename']}"


def test_protocol_max_boundaries_and_explicit_rejection() -> None:
    # 1. Full 240x320 RGB24 LCD frame (230,400 bytes pixels)
    full_pixels = bytes((i % 251 for i in range(LCD_WIDTH * LCD_HEIGHT * 3)))
    lcd_wire = encode_lcd_frame(42, full_pixels, width=LCD_WIDTH, height=LCD_HEIGHT, fmt=PIXEL_FMT_RGB24)
    lcd_frame = decode_frame(lcd_wire)
    decoded_lcd = decode_lcd_frame(lcd_frame)
    assert decoded_lcd.width == LCD_WIDTH
    assert decoded_lcd.height == LCD_HEIGHT
    assert len(decoded_lcd.pixels) == 230_400
    assert decoded_lcd.pixels == full_pixels

    # 2. Max audio block at exact MAX_AUDIO_PAYLOAD_BYTES ceiling
    max_audio_bytes = b"\x55" * (MAX_AUDIO_PAYLOAD_BYTES - 33)
    aud_id = hashlib.sha256(b"max-audio").hexdigest()
    aud_wire = encode_audio_load(7, aud_id, max_audio_bytes, fmt=AUDIO_FMT_WAV)
    aud_frame = decode_frame(aud_wire)
    decoded_aud = decode_audio_load(aud_frame)
    assert decoded_aud.audio_id == aud_id
    assert len(decoded_aud.audio_bytes) == len(max_audio_bytes)
    assert decoded_aud.audio_bytes == max_audio_bytes

    # Over MAX_AUDIO_PAYLOAD_BYTES by 1 byte -> explicit rejection on encode & decode
    with pytest.raises(ProtocolError):
        encode_audio_load(8, aud_id, max_audio_bytes + b"\x00", fmt=AUDIO_FMT_WAV)
    oversized_aud_wire = struct.pack(">IBI", 5 + MAX_AUDIO_PAYLOAD_BYTES + 1, int(MsgKind.AUDIO_LOAD), 8) + (
        b"\x00" * (MAX_AUDIO_PAYLOAD_BYTES + 1)
    )
    with pytest.raises(ProtocolError):
        decode_frame(oversized_aud_wire)
    with pytest.raises(ProtocolError):
        read_frame(io.BytesIO(oversized_aud_wire))

    # 3. Control message over MAX_CONTROL_PAYLOAD_BYTES rejected on both encode & decode
    big_text = "a" * MAX_CONTROL_PAYLOAD_BYTES
    with pytest.raises(ProtocolError):
        encode_control(MsgKind.LOG, 9, {"level": "info", "message": big_text})
    oversized_ctrl_wire = struct.pack(">IBI", 5 + MAX_CONTROL_PAYLOAD_BYTES + 1, int(MsgKind.LOG), 9) + (
        b"\x00" * (MAX_CONTROL_PAYLOAD_BYTES + 1)
    )
    with pytest.raises(ProtocolError):
        decode_frame(oversized_ctrl_wire)
    with pytest.raises(ProtocolError):
        read_frame(io.BytesIO(oversized_ctrl_wire))

    # 4. Wire frame length < MIN_FRAME_LEN or > MAX_WIRE_LEN rejected
    too_short_wire = struct.pack(">IBI", MIN_FRAME_LEN - 1, int(MsgKind.PING), 1)
    with pytest.raises(ProtocolError):
        decode_frame(too_short_wire)
    with pytest.raises(ProtocolError):
        read_frame(io.BytesIO(too_short_wire))

    too_long_header = struct.pack(">I", MAX_WIRE_LEN + 1) + b"\x00" * 8
    with pytest.raises(ProtocolError):
        read_frame(io.BytesIO(too_long_header))

    # 5. Unknown kind and invalid screenshot/camera sizes rejected
    unknown_kind_wire = struct.pack(">IBI", 5, 0x7E, 1)
    with pytest.raises(ProtocolError):
        decode_frame(unknown_kind_wire)
    with pytest.raises(ProtocolError):
        encode_screenshot_data(1, 240, 320, b"x", fmt=SCREENSHOT_FMT_PNG + 10)


def test_hello_version_negotiation_and_rejection() -> None:
    assert negotiate_version("1.0", "1.0") == "1.0"
    assert negotiate_version("1.0", "1.5") == "1.0"
    assert negotiate_version("1.0", "1.0", server_major=1, server_minor=2) == "1.0"
    assert negotiate_version("1.1", "1.9", server_major=1, server_minor=2) == "1.2"

    with pytest.raises(ProtocolError):
        negotiate_version("1.2", "1.5", server_major=1, server_minor=0)
    with pytest.raises(ProtocolError):
        negotiate_version("2.0", "2.9", server_major=1, server_minor=0)
    with pytest.raises(ProtocolError):
        negotiate_version("0.1", "0.9", server_major=1, server_minor=0)
    with pytest.raises(ProtocolError):
        negotiate_version("1.5", "1.0")


def _make_pipe_pair() -> tuple[Any, Any, StdioTransport]:
    h2s_r, h2s_w = os.pipe()
    s2h_r, s2h_w = os.pipe()
    transport = StdioTransport(os.fdopen(h2s_r, "rb", buffering=0), os.fdopen(s2h_w, "wb", buffering=0))
    host_out = os.fdopen(h2s_w, "wb", buffering=0)
    host_in = os.fdopen(s2h_r, "rb", buffering=0)
    return host_out, host_in, transport


def test_session_incompatible_hello_and_cold_start_not_booted() -> None:
    # 1. Incompatible MAJOR version in hello returns error and exit code 2
    host_out, host_in, transport = _make_pipe_pair()
    session = SidecarSession(transport)
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "2.0", "max_version": "2.9"}))
        host_out.flush()
        err_frame = read_frame(host_in)
        assert err_frame is not None and err_frame.kind == MsgKind.ERROR
        body = decode_control(err_frame)
        assert body["code"] == "incompatible_protocol"
        assert body["ref_seq"] == 1
        th.join(timeout=3.0)
        assert not th.is_alive()
        assert rc_box == [2]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass

    # 2. Cold-start transient: commands before hello -> not_negotiated; before boot -> not_booted
    host_out, host_in, transport = _make_pipe_pair()
    session = SidecarSession(transport)
    rc_box2: list[int] = []
    th2 = threading.Thread(target=lambda: rc_box2.append(session.run()), daemon=True)
    th2.start()
    try:
        host_out.write(encode_control(MsgKind.BOOT, 1, {}))
        host_out.flush()
        f1 = read_frame(host_in)
        assert f1 is not None and f1.kind == MsgKind.ERROR
        assert decode_control(f1)["code"] == "not_negotiated"

        host_out.write(encode_control(MsgKind.HELLO, 2, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.flush()
        f2 = read_frame(host_in)
        assert f2 is not None and f2.kind == MsgKind.HELLO_ACK

        pre_boot_msgs = [
            encode_control(MsgKind.KEY, 10, {"code": "OK", "down": True}),
            encode_control(MsgKind.KEY_RELEASE_ALL, 11, {}),
            encode_control(MsgKind.RUN_CONTROL, 12, {"op": "pause"}),
            encode_control(MsgKind.SD, 13, {"op": "eject"}),
            encode_camera_frame(14, 16, 16, b"\x00" * (16 * 16 * 3)),
            encode_control(MsgKind.POWER_ENV, 15, {"battery_pct": 50}),
            encode_control(MsgKind.SCREENSHOT, 16, {"format": "png"}),
        ]
        for idx, raw in enumerate(pre_boot_msgs, start=10):
            host_out.write(raw)
            host_out.flush()
            resp = read_frame(host_in)
            assert resp is not None and resp.kind == MsgKind.ERROR
            err = decode_control(resp)
            assert err["code"] == "not_booted"
            assert err["ref_seq"] == idx

        host_out.write(encode_control(MsgKind.SHUTDOWN, 99, {}))
        host_out.flush()
        ack = read_frame(host_in)
        assert ack is not None and ack.kind == MsgKind.SHUTDOWN_ACK
        th2.join(timeout=3.0)
        assert rc_box2 == [0]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass


def test_cancellation_safety_during_active_io_shutdown_and_eof(tmp_path: Path) -> None:
    fw_dir = tmp_path / "fw"
    fw_dir.mkdir()
    closed_records: list[dict[str, bool]] = []

    class FakeBootableMachine:
        def __init__(
            self,
            *,
            on_frame=None,
            on_milestone=None,
            on_device_state=None,
            audio_sink=None,
            camera_source=None,
            on_camera_request=None,
        ) -> None:
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self.device_state = {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = False
            self._closed = False
            self.disk_flushed = False
            self.lcd = SimpleNamespace(
                frame_count=0,
                framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3),
            )
            self.keypad = SimpleNamespace(
                press=lambda _c: True,
                release=lambda _c: True,
                release_all=lambda: None,
            )
            self.audio = SimpleNamespace(backend=audio_sink)
            self.diag = SimpleNamespace(fatal_error=None)
            self._on_frame = on_frame
            self._audio_id = hashlib.sha256(b"synth-wav").hexdigest()
            self._wav_chunk = b"RIFF" + b"\x00" * 4096

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def step_slice(self, count: int) -> tuple[bool, int]:
            self.total_steps += count
            self.tdma_ticks += 1
            self.lcd.frame_count += 1
            if self._on_frame is not None:
                self._on_frame(bytes(self.lcd.framebuffer))
            # Emit audio_load traffic during active stepping
            if hasattr(self, "_transport_ref") and self._transport_ref is not None and self.lcd.frame_count <= 20:
                self._transport_ref.send_audio_load(self._audio_id, self._wav_chunk)
            time.sleep(0.001)
            return True, count

        def close(self) -> None:
            if not self._closed:
                self._closed = True
                self.disk_flushed = True
                closed_records.append({"closed": True, "flushed": self.disk_flushed})

    def _run_case(use_shutdown: bool) -> None:
        closed_records.clear()
        host_out, host_in, transport = _make_pipe_pair()

        class WiredMachine(FakeBootableMachine):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self._transport_ref = transport

        session = SidecarSession(transport, machine_cls=WiredMachine)  # type: ignore[arg-type]
        rc_box: list[int] = []
        th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
        th.start()
        try:
            host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
            host_out.write(
                encode_control(
                    MsgKind.BOOT,
                    2,
                    {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "audio_sink": "none"},
                )
            )
            host_out.flush()

            saw_frame = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                fr = read_frame(host_in)
                assert fr is not None
                if fr.kind == MsgKind.FRAME:
                    saw_frame = True
                    break
            assert saw_frame

            if use_shutdown:
                host_out.write(encode_control(MsgKind.SHUTDOWN, 3, {}))
                host_out.flush()
                saw_ack = False
                end = time.monotonic() + 5.0
                while time.monotonic() < end:
                    fr = read_frame(host_in)
                    if fr is None:
                        break
                    if fr.kind == MsgKind.SHUTDOWN_ACK:
                        assert decode_control(fr)["flushed"] is True
                        saw_ack = True
                        break
                assert saw_ack
            else:
                # Drain concurrently in background while closing stdin to simulate parent crash EOF
                def _drain() -> None:
                    while True:
                        try:
                            if read_frame(host_in) is None:
                                break
                        except Exception:
                            break

                drain_th = threading.Thread(target=_drain, daemon=True)
                drain_th.start()
                host_out.close()

            th.join(timeout=5.0)
            assert not th.is_alive()
            assert rc_box == [0]
            assert closed_records == [{"closed": True, "flushed": True}]
        finally:
            for s in (host_out, host_in):
                try:
                    s.close()
                except OSError:
                    pass

    _run_case(use_shutdown=True)
    _run_case(use_shutdown=False)


def test_protocol_u16_dimension_bounds_raise_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        encode_lcd_frame(1, b"\x00" * 3, width=70000, height=1)
    with pytest.raises(ProtocolError):
        encode_lcd_frame(1, b"\x00" * 3, width=1, height=70000)
    with pytest.raises(ProtocolError):
        encode_lcd_frame(1, b"\x00" * 3, width=1, height=1, roi_x=70000, roi_y=0)
    with pytest.raises(ProtocolError):
        encode_lcd_frame(1, b"\x00" * 3, width=1, height=1, roi_x=0, roi_y=70000)
    with pytest.raises(ProtocolError):
        encode_camera_frame(1, 70000, 1, b"\x00" * (70000 * 3))
    with pytest.raises(ProtocolError):
        encode_screenshot_data(1, 70000, 1, b"\x01", fmt=SCREENSHOT_FMT_PNG)


def test_session_invalid_hello_with_none_or_non_string_versions() -> None:
    for payload in (
        {"min_version": None, "max_version": "1.0"},
        {"min_version": "1.0", "max_version": None},
        {"min_version": 1, "max_version": "1.0"},
        {"min_version": "   ", "max_version": "1.0"},
    ):
        host_out, host_in, transport = _make_pipe_pair()
        session = SidecarSession(transport)
        rc_box: list[int] = []
        th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
        th.start()
        try:
            host_out.write(encode_control(MsgKind.HELLO, 7, payload))
            host_out.flush()
            err_frame = read_frame(host_in)
            assert err_frame is not None and err_frame.kind == MsgKind.ERROR
            body = decode_control(err_frame)
            assert body["code"] == "invalid_hello"
            assert body["fatal"] is True
            assert body["ref_seq"] == 7
            th.join(timeout=3.0)
            assert not th.is_alive()
            assert rc_box == [2]
        finally:
            for s in (host_out, host_in):
                try:
                    s.close()
                except OSError:
                    pass


def test_session_malformed_wire_frame_emits_protocol_error_and_nonzero_exit(tmp_path: Path) -> None:
    # 1. Malformed wire frame before hello (oversized length header)
    host_out, host_in, transport = _make_pipe_pair()
    session = SidecarSession(transport)
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(struct.pack(">I", MAX_WIRE_LEN + 1) + b"\x00" * 8)
        host_out.flush()
        err_frame = read_frame(host_in)
        assert err_frame is not None and err_frame.kind == MsgKind.ERROR
        body = decode_control(err_frame)
        assert body["code"] == "protocol_error"
        assert body["fatal"] is True
        th.join(timeout=3.0)
        assert not th.is_alive()
        assert rc_box == [2]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass

    # 2. Malformed wire frame while booted/running (unknown MsgKind) closes machine & exits non-zero
    fw_dir = tmp_path / "fw_malformed"
    fw_dir.mkdir()
    closed_events: list[bool] = []

    class ClosingMachine:
        def __init__(self, **_kwargs) -> None:
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self.device_state = {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = False
            self.lcd = SimpleNamespace(frame_count=0, framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3))
            self.keypad = SimpleNamespace(
                press=lambda _c: True,
                release=lambda _c: True,
                release_all=lambda: None,
            )
            self.audio = SimpleNamespace(backend=None)
            self.diag = SimpleNamespace(fatal_error=None)

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def step_slice(self, count: int) -> tuple[bool, int]:
            self.total_steps += count
            time.sleep(0.001)
            return True, count

        def close(self) -> None:
            closed_events.append(True)

    host_out, host_in, transport = _make_pipe_pair()
    session2 = SidecarSession(transport, machine_cls=ClosingMachine)  # type: ignore[arg-type]
    rc_box2: list[int] = []
    th2 = threading.Thread(target=lambda: rc_box2.append(session2.run()), daemon=True)
    th2.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "audio_sink": "none"},
            )
        )
        host_out.flush()

        deadline = time.monotonic() + 5.0
        saw_ready = False
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.READY:
                saw_ready = True
                break
        assert saw_ready

        # Send unknown wire frame kind 0x7E
        host_out.write(struct.pack(">IBI", 5, 0x7E, 99))
        host_out.flush()

        saw_proto_err = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            if fr is None:
                break
            if fr.kind == MsgKind.ERROR:
                err_body = decode_control(fr)
                if err_body.get("code") == "protocol_error":
                    assert err_body["fatal"] is True
                    saw_proto_err = True
                    break
        assert saw_proto_err
        th2.join(timeout=5.0)
        assert not th2.is_alive()
        assert rc_box2 == [2]
        assert closed_events == [True]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass


def test_session_run_control_reset_stops_old_machine_and_routes_following_commands(tmp_path: Path) -> None:
    fw_dir = tmp_path / "fw_reset"
    fw_dir.mkdir()
    counter = [0]
    closed_ids: list[int] = []
    key_calls: list[tuple[int, str, bool]] = []
    use_after_close: list[str] = []

    class ResettableMachine:
        def __init__(self, *, on_frame=None, **_kwargs) -> None:
            counter[0] += 1
            self.instance_id = counter[0]
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self.device_state = {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = False
            self._closed = False
            self._on_frame = on_frame
            self.lcd = SimpleNamespace(frame_count=0, framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3))
            self.keypad = SimpleNamespace(
                press=self._press,
                release=self._release,
                release_all=self._release_all,
            )
            self.audio = SimpleNamespace(backend=None)
            self.diag = SimpleNamespace(fatal_error=None)

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def _press(self, code: str) -> bool:
            if self._closed:
                use_after_close.append(f"press({self.instance_id},{code})")
            key_calls.append((self.instance_id, code, True))
            return True

        def _release(self, code: str) -> bool:
            if self._closed:
                use_after_close.append(f"release({self.instance_id},{code})")
            key_calls.append((self.instance_id, code, False))
            return True

        def _release_all(self) -> None:
            if self._closed:
                use_after_close.append(f"release_all({self.instance_id})")

        def step_slice(self, count: int) -> tuple[bool, int]:
            if self._closed:
                use_after_close.append(f"step_slice({self.instance_id})")
                return False, 0
            self.total_steps += count
            self.tdma_ticks += 1
            self.lcd.frame_count += 1
            if self._on_frame is not None:
                self._on_frame(bytes(self.lcd.framebuffer))
            time.sleep(0.001)
            return True, count

        def close(self) -> None:
            if not self._closed:
                self._closed = True
                closed_ids.append(self.instance_id)

    host_out, host_in, transport = _make_pipe_pair()
    session = SidecarSession(transport, machine_cls=ResettableMachine)  # type: ignore[arg-type]
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "audio_sink": "none"},
            )
        )
        host_out.flush()

        # Wait until first machine is actively stepping and emitting frames
        saw_first_frame = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.FRAME:
                saw_first_frame = True
                break
        assert saw_first_frame

        # Send reset immediately followed by key in the same batch; key must route to instance 2.
        host_out.write(
            encode_control(MsgKind.RUN_CONTROL, 3, {"op": "reset"})
            + encode_control(MsgKind.KEY, 4, {"code": "OK", "down": True})
        )
        host_out.flush()

        # Wait for second READY and second machine FRAME
        ready_count = 0
        saw_second_frame = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            assert fr.kind != MsgKind.FATAL
            if fr.kind == MsgKind.READY:
                ready_count += 1
            elif fr.kind == MsgKind.FRAME and ready_count >= 1:
                saw_second_frame = True
                break
        assert ready_count == 1
        assert saw_second_frame

        host_out.write(encode_control(MsgKind.SHUTDOWN, 5, {}))
        host_out.flush()
        host_out.close()

        tail_kinds: list[MsgKind] = []
        saw_ack = False
        while True:
            fr = read_frame(host_in)
            if fr is None:
                break
            if saw_ack:
                tail_kinds.append(fr.kind)
            if fr.kind == MsgKind.SHUTDOWN_ACK:
                saw_ack = True

        assert saw_ack
        assert tail_kinds == [], f"Unexpected trailing frames after SHUTDOWN_ACK: {tail_kinds}"

        th.join(timeout=5.0)
        assert not th.is_alive()
        assert rc_box == [0]
        assert use_after_close == []
        assert closed_ids == [1, 2]
        assert (2, "OK", True) in key_calls
        assert not any(inst == 1 for inst, _, _ in key_calls)
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass


def test_transport_concurrent_seq_monotonic_and_close_drops_pending_frame(monkeypatch) -> None:
    # 1. Multi-threaded sends produce strictly monotonic seq numbers on the wire
    _host_out, host_in, transport = _make_pipe_pair()
    seqs: list[int] = []
    reader_err: list[BaseException] = []

    def _reader() -> None:
        try:
            while True:
                fr = read_frame(host_in)
                if fr is None:
                    break
                seqs.append(fr.seq)
        except BaseException as exc:  # pragma: no cover - diagnostic capture
            reader_err.append(exc)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    transport.start()
    try:
        _host_out.close()
        pixels = b"\x11" * (LCD_WIDTH * LCD_HEIGHT * 3)
        audio_id = hashlib.sha256(b"seq-test").hexdigest()

        def _worker(worker_id: int) -> None:
            for idx in range(25):
                transport.send_control(MsgKind.PONG, {"w": worker_id, "i": idx})
                if idx % 3 == 0:
                    transport.send_latest_frame(pixels)
                if idx % 5 == 0:
                    transport.send_audio_load(audio_id, b"RIFF" + b"\x00" * 64)

        threads = [threading.Thread(target=_worker, args=(w,)) for w in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        transport.close(drain=True)
        reader.join(timeout=5.0)

        assert not reader_err
        assert not reader.is_alive()
        assert len(seqs) >= 100
        assert all(seqs[i] < seqs[i + 1] for i in range(len(seqs) - 1))
    finally:
        try:
            host_in.close()
        except OSError:
            pass

    # 2. Pending LCD frame is discarded deterministically on close(drain=True) after SHUTDOWN_ACK
    import mtk6235.server.transport as transport_mod

    orig_write_frame = transport_mod.write_frame
    writing_first = threading.Event()
    allow_finish = threading.Event()
    write_count = [0]

    def _gated_write_frame(stream, wire_bytes) -> None:
        write_count[0] += 1
        if write_count[0] == 1:
            writing_first.set()
            assert allow_finish.wait(timeout=3.0)
        orig_write_frame(stream, wire_bytes)

    _host_out2, host_in2, transport2 = _make_pipe_pair()
    with monkeypatch.context() as mp:
        mp.setattr(transport_mod, "write_frame", _gated_write_frame)
        transport2.start()
        try:
            _host_out2.close()
            transport2.send_control(MsgKind.PONG, {"n": 1})
            assert writing_first.wait(timeout=2.0)

            pixels = b"\x22" * (LCD_WIDTH * LCD_HEIGHT * 3)
            transport2.send_latest_frame(pixels)
            transport2.send_control(MsgKind.SHUTDOWN_ACK, {"flushed": True})

            close_th = threading.Thread(target=lambda: transport2.close(drain=True), daemon=True)
            close_th.start()
            deadline = time.monotonic() + 2.0
            while not transport2._writer_stop and time.monotonic() < deadline:
                time.sleep(0.002)
            assert transport2._writer_stop
            allow_finish.set()
            close_th.join(timeout=3.0)
            assert not close_th.is_alive()

            emitted: list[MsgKind] = []
            while True:
                fr = read_frame(host_in2)
                if fr is None:
                    break
                emitted.append(fr.kind)

            assert emitted == [MsgKind.PONG, MsgKind.SHUTDOWN_ACK]
        finally:
            allow_finish.set()
            try:
                host_in2.close()
            except OSError:
                pass

    # 3. clear_pending_frame() drops queued frame before SHUTDOWN_ACK even while running
    _host_out3, host_in3, transport3 = _make_pipe_pair()
    try:
        _host_out3.close()
        pixels = b"\x33" * (LCD_WIDTH * LCD_HEIGHT * 3)
        with transport3._out_cond:
            transport3.start()
            transport3.send_latest_frame(pixels)
            transport3.clear_pending_frame()
            transport3.send_control(MsgKind.SHUTDOWN_ACK, {"flushed": True})
        transport3.close(drain=True)

        emitted3: list[MsgKind] = []
        while True:
            fr = read_frame(host_in3)
            if fr is None:
                break
            emitted3.append(fr.kind)

        assert emitted3 == [MsgKind.SHUTDOWN_ACK]
    finally:
        try:
            host_in3.close()
        except OSError:
            pass

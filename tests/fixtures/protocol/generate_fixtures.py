"""Generate deterministic v1 protocol golden fixtures (synthetic media only, no firmware)."""

from __future__ import annotations

import hashlib
import io
import json
import wave
from pathlib import Path

from mtk6235.hle.audio.synth import _pcm_to_wav, synthesize_dual_tone
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from mtk6235.server.protocol import (
    AUDIO_FMT_WAV,
    PIXEL_FMT_RGB24,
    PROTOCOL_VERSION,
    MsgKind,
    decode_frame,
    encode_audio_load,
    encode_camera_frame,
    encode_control,
    encode_lcd_frame,
)

OUT_DIR = Path(__file__).resolve().parent / "v1"


def _synthetic_lcd_rgb24(w: int = LCD_WIDTH, h: int = LCD_HEIGHT) -> bytes:
    bars = [
        (255, 255, 255),
        (255, 220, 40),
        (40, 220, 220),
        (40, 200, 60),
        (220, 40, 220),
        (220, 40, 40),
        (40, 80, 220),
        (24, 24, 24),
    ]
    buf = bytearray(w * h * 3)
    bar_w = max(1, w // len(bars))
    for y in range(h):
        for x in range(w):
            idx = min(len(bars) - 1, x // bar_w)
            r, g, b = bars[idx]
            off = (y * w + x) * 3
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b
    return bytes(buf)


def _synthetic_wav() -> bytes:
    pcm = synthesize_dual_tone(440, 880, 60, gain=0.4, sample_rate=44100)
    wav = _pcm_to_wav(pcm, sample_rate=44100)
    # Sanity check valid WAV
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getframerate() == 44100
    return wav


def generate_all(out_dir: Path = OUT_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    lcd_rgb24 = _synthetic_lcd_rgb24()
    cam_rgb24 = _synthetic_lcd_rgb24(160, 120)
    wav_bytes = _synthetic_wav()
    wav_id = hashlib.sha256(wav_bytes).hexdigest()

    fixtures: list[tuple[str, bytes]] = [
        (
            "hello.bin",
            encode_control(
                MsgKind.HELLO,
                1,
                {
                    "min_version": "1.0",
                    "max_version": "1.999",
                    "client": "bbk-cappuccino-desktop",
                    "capabilities": ["audio_protocol", "camera_external"],
                },
            ),
        ),
        (
            "hello_ack.bin",
            encode_control(
                MsgKind.HELLO_ACK,
                1,
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "package_version": "0.2.0",
                    "capabilities": [
                        "audio_protocol",
                        "camera_external",
                        "power_env",
                        "device_state",
                        "screenshot",
                        "sd_cold_switch",
                    ],
                },
            ),
        ),
        (
            "boot.bin",
            encode_control(
                MsgKind.BOOT,
                2,
                {
                    "firmware_dir": "synthetic/firmware",
                    "no_config": True,
                    "no_sd": True,
                    "skip_boot_anim": True,
                    "audio_sink": "protocol",
                    "camera_mode": "external",
                },
            ),
        ),
        (
            "ready.bin",
            encode_control(
                MsgKind.READY,
                2,
                {
                    "firmware_dir": "synthetic/firmware",
                    "symbols_count": 1234,
                    "width": LCD_WIDTH,
                    "height": LCD_HEIGHT,
                    "sd_mounted": False,
                    "audio_sink": "protocol",
                    "camera_mode": "external",
                },
            ),
        ),
        ("key_down.bin", encode_control(MsgKind.KEY, 3, {"code": "OK", "down": True})),
        ("key_release_all.bin", encode_control(MsgKind.KEY_RELEASE_ALL, 4, {})),
        ("run_control_speed.bin", encode_control(MsgKind.RUN_CONTROL, 5, {"op": "speed", "speed": 1.5})),
        (
            "power_env.bin",
            encode_control(MsgKind.POWER_ENV, 6, {"battery_pct": 75, "charger": True, "headset": False}),
        ),
        (
            "device_state.bin",
            encode_control(
                MsgKind.DEVICE_STATE,
                7,
                {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.6, "vibrator": False},
            ),
        ),
        (
            "camera_request.bin",
            encode_control(MsgKind.CAMERA_REQUEST, 8, {"active": True, "w": 320, "h": 240}),
        ),
        (
            "camera_frame_rgb24.bin",
            encode_camera_frame(9, 160, 120, cam_rgb24, fmt=PIXEL_FMT_RGB24),
        ),
        (
            "frame_full_240x320_rgb24.bin",
            encode_lcd_frame(10, lcd_rgb24, width=LCD_WIDTH, height=LCD_HEIGHT, fmt=PIXEL_FMT_RGB24),
        ),
        ("audio_has.bin", encode_control(MsgKind.AUDIO_HAS, 11, {"id": wav_id})),
        ("audio_load_wav.bin", encode_audio_load(12, wav_id, wav_bytes, fmt=AUDIO_FMT_WAV)),
        (
            "audio_play.bin",
            encode_control(
                MsgKind.AUDIO_PLAY,
                13,
                {"ch": 0, "id": wav_id, "volume": 0.45, "loops": 0, "offset_ms": 0},
            ),
        ),
        ("audio_volume.bin", encode_control(MsgKind.AUDIO_VOLUME, 14, {"ch": 0, "volume": 0.8})),
        ("audio_route.bin", encode_control(MsgKind.AUDIO_ROUTE, 15, {"route": "headset"})),
        (
            "error_not_booted.bin",
            encode_control(
                MsgKind.ERROR,
                16,
                {"code": "not_booted", "message": "KEY rejected before boot completed", "ref_seq": 3, "fatal": False},
            ),
        ),
        ("shutdown.bin", encode_control(MsgKind.SHUTDOWN, 17, {})),
        ("shutdown_ack.bin", encode_control(MsgKind.SHUTDOWN_ACK, 18, {"flushed": True})),
    ]

    entries: list[dict[str, object]] = []
    for filename, raw in fixtures:
        path = out_dir / filename
        path.write_bytes(raw)
        frame = decode_frame(raw)
        entries.append(
            {
                "filename": filename,
                "kind": int(frame.kind),
                "kind_name": frame.kind.name,
                "seq": frame.seq,
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps({"protocol_version": PROTOCOL_VERSION, "fixtures": entries}, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest_path


if __name__ == "__main__":
    manifest = generate_all()
    print(f"Generated protocol fixtures at {manifest}")

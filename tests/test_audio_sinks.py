from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import pytest

from mtk6235.hle.audio.controller import AudioController
from mtk6235.hle.audio.sinks import AudioSink, NullAudioSink, ProtocolSink, PygameSink
from mtk6235.hle.audio.synth import SAMPLE_RATE, _pcm_to_wav, synthesize_dual_tone
from mtk6235.server.protocol import MsgKind


def _make_wav(freq1: int = 440, freq2: int = 880, dur_ms: int = 50) -> bytes:
    pcm = synthesize_dual_tone(freq1, freq2, dur_ms, gain=0.4, sample_rate=SAMPLE_RATE)
    return _pcm_to_wav(pcm, sample_rate=SAMPLE_RATE)


def test_protocol_sink_and_audio_module_do_not_import_pygame() -> None:
    code = (
        "import sys; "
        "from mtk6235.hle.audio.sinks import ProtocolSink, PygameSink, NullAudioSink; "
        "events = []; "
        "s = ProtocolSink(emit_control=lambda k, b: events.append((k.name, b)) or 1, "
        "emit_audio_load=lambda i, w: events.append(('AUDIO_LOAD', i, len(w))) or 2, query_has=False); "
        "s.play_pcm(0, b'\\x01\\x02\\x03\\x04', volume=0.5, loops=0); "
        "s.set_channel_volume(0, 0.7); "
        "s.set_route('headset'); "
        "s.shutdown(); "
        "assert 'pygame' not in sys.modules, f'Unexpected pygame import: {list(sys.modules)}'; "
        "assert [e[0] for e in events] == ['AUDIO_LOAD', 'AUDIO_PLAY', 'AUDIO_VOLUME', 'AUDIO_ROUTE']"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_protocol_sink_eight_channels_dedup_volume_and_route() -> None:
    events: list[tuple[str, Any]] = []
    seq = [0]

    def _emit_ctrl(kind: MsgKind, body: dict[str, Any]) -> int:
        seq[0] += 1
        events.append((kind.name, dict(body)))
        return seq[0]

    def _emit_load(aid: str, wav: bytes) -> int:
        seq[0] += 1
        events.append(("AUDIO_LOAD", {"id": aid, "size": len(wav)}))
        return seq[0]

    sink = ProtocolSink(
        emit_control=_emit_ctrl,
        emit_audio_load=_emit_load,
        query_has=False,
        async_decode=False,
    )
    assert isinstance(sink, AudioSink)

    wav1 = _make_wav(440, 880, 40)
    pcm1 = synthesize_dual_tone(440, 880, 40, gain=0.4, sample_rate=SAMPLE_RATE)
    expected_id1 = hashlib.sha256(_pcm_to_wav(pcm1, sample_rate=SAMPLE_RATE)).hexdigest()

    # Map guest files for video, media, snd
    files = {
        r"E:\video.wav": wav1,
        r"E:\song.wav": _make_wav(523, 659, 40),
        r"E:\sfx.wav": _make_wav(330, 660, 40),
    }
    ticks = [0]
    ctrl = AudioController(
        read_guest_file=files.get,
        enable_audio=True,
        get_ticks=lambda: ticks[0],
        sink=sink,
    )

    # Channel 0: keytone (first play loads + plays; second play deduplicates!)
    ctrl.play_keytone(440, 880, 40)
    ctrl.play_keytone(440, 880, 40)
    load_events = [e for e in events if e[0] == "AUDIO_LOAD"]
    play_events = [e for e in events if e[0] == "AUDIO_PLAY"]
    assert len(load_events) == 1
    assert load_events[0][1]["id"] == expected_id1
    assert len(play_events) == 2
    assert play_events[0][1]["ch"] == 0
    assert play_events[1][1]["ch"] == 0

    # Channel 1: tone sequence
    ctrl.play_tone_sequence([(600, 0, 40, 0)])
    assert any(k == "AUDIO_PLAY" and b["ch"] == 1 for k, b in events)

    # Channel 2: video audio
    ctrl.play_video_audio(r"E:\video.wav")
    ctrl.stop_video_audio()
    assert any(k == "AUDIO_PLAY" and b["ch"] == 2 for k, b in events)
    assert ("AUDIO_STOP", {"ch": 2}) in events

    # Channel 3: media file + pause/resume + TDMA progress intact
    ctrl.play_media_file(r"E:\song.wav", start_offset=10)
    ticks[0] += 100
    assert ctrl.get_media_progress_ms() > 10
    ctrl.pause_media()
    ctrl.resume_media()
    ctrl.stop_media()
    assert ("AUDIO_PAUSE", {"ch": 3}) in events
    assert ("AUDIO_RESUME", {"ch": 3}) in events
    assert ("AUDIO_STOP", {"ch": 3}) in events

    # Channels 4, 5, 6: MMA BGM + SFX0 + SFX1
    bgm_wav = _make_wav(220, 440, 40)
    sfx_wav = _make_wav(880, 990, 40)
    ctrl.prepare_mma_open(bgm_wav, 0)
    ctrl.finish_mma_open(0x101)
    ctrl.play_mma(0x101)  # ch 4 (_CH_BGM)
    ctrl.prepare_mma_open(sfx_wav, 1)
    ctrl.finish_mma_open(0x102)
    ctrl.play_mma(0x102)  # ch 5 (_CH_SFX0)
    ctrl.prepare_mma_open(sfx_wav, 1)
    ctrl.finish_mma_open(0x103)
    ctrl.play_mma(0x103)  # ch 6 (_CH_SFX1)
    assert any(k == "AUDIO_PLAY" and b["ch"] == 4 and b["loops"] == -1 for k, b in events)
    assert any(k == "AUDIO_PLAY" and b["ch"] == 5 and b["loops"] == 0 for k, b in events)
    assert any(k == "AUDIO_PLAY" and b["ch"] == 6 and b["loops"] == 0 for k, b in events)

    # Channel 7: SND
    ctrl.play_snd_file(r"E:\sfx.wav", 2)
    ctrl.stop_snd()
    assert any(k == "AUDIO_PLAY" and b["ch"] == 7 and b["loops"] == 1 for k, b in events)
    assert ("AUDIO_STOP", {"ch": 7}) in events

    # Volume clamp & route transitions
    ctrl.set_channel_volume(3, 1.5)
    ctrl.set_channel_volume(3, -0.2)
    assert ("AUDIO_VOLUME", {"ch": 3, "volume": 1.0}) in events
    assert ("AUDIO_VOLUME", {"ch": 3, "volume": 0.0}) in events

    ctrl.set_route("headset")
    ctrl.set_route("headset")  # deduplicated when unchanged
    ctrl.set_route("earpiece")
    route_events = [b["route"] for k, b in events if k == "AUDIO_ROUTE"]
    assert route_events == ["headset", "earpiece"]
    with pytest.raises(ValueError):
        ctrl.set_route("bluetooth_unknown")

    ctrl.shutdown()


def test_protocol_sink_audio_has_query_hit_and_miss() -> None:
    events: list[tuple[str, Any]] = []
    sink_box: list[ProtocolSink] = []

    def _emit_ctrl(kind: MsgKind, body: dict[str, Any]) -> int:
        events.append((kind.name, dict(body)))
        if kind == MsgKind.AUDIO_HAS:
            aid = body["id"]
            has_val = aid == cached_id
            threading.Thread(target=lambda: sink_box[0].resolve_has_reply(aid, has_val), daemon=True).start()
        return len(events)

    sink = ProtocolSink(
        emit_control=_emit_ctrl,
        emit_audio_load=lambda aid, wav: events.append(("AUDIO_LOAD", {"id": aid, "size": len(wav)})) or len(events),
        query_has=True,
        has_timeout_s=1.0,
        async_decode=False,
    )
    sink_box.append(sink)

    cached_wav = _make_wav(440, 550, 30)
    cached_id = hashlib.sha256(cached_wav).hexdigest()
    uncached_wav = _make_wav(660, 770, 30)
    uncached_id = hashlib.sha256(uncached_wav).hexdigest()

    # Hit: AUDIO_HAS -> reply True -> AUDIO_PLAY only (no AUDIO_LOAD)
    sink.play_wav(0, cached_wav, volume=0.6, loops=0)
    assert [e[0] for e in events] == ["AUDIO_HAS", "AUDIO_PLAY"]

    # Miss: AUDIO_HAS -> reply False -> AUDIO_LOAD -> AUDIO_PLAY
    events.clear()
    sink.play_wav(1, uncached_wav, volume=0.7, loops=2, offset_ms=150)
    assert [e[0] for e in events] == ["AUDIO_HAS", "AUDIO_LOAD", "AUDIO_PLAY"]
    assert events[1][1]["id"] == uncached_id
    assert events[2][1]["offset_ms"] == 150
    assert events[2][1]["loops"] == 2
    sink.shutdown()


def test_protocol_sink_async_decode_race_cancelled_on_stop(monkeypatch) -> None:
    events: list[tuple[str, Any]] = []
    decode_started = threading.Event()
    allow_decode_finish = threading.Event()

    def _slow_decode(*_args, **_kwargs) -> bytes:
        decode_started.set()
        allow_decode_finish.wait(timeout=2.0)
        return _make_wav(440, 440, 30)

    import mtk6235.hle.audio.sinks as sinks_mod

    monkeypatch.setattr(sinks_mod, "decode_media_to_wav", _slow_decode)

    sink = ProtocolSink(
        emit_control=lambda k, b: events.append((k.name, dict(b))) or len(events),
        emit_audio_load=lambda aid, wav: events.append(("AUDIO_LOAD", aid)) or len(events),
        query_has=False,
        async_decode=True,
    )

    sink.play_media_bytes_async(3, b"fake-mp3", volume=0.9)
    assert decode_started.wait(timeout=2.0)
    sink.stop_channel(3)
    allow_decode_finish.set()
    time.sleep(0.05)

    assert [e[0] for e in events] == ["AUDIO_STOP"]
    sink.shutdown()


def test_null_and_pygame_sink_interface_contracts() -> None:
    null_sink = NullAudioSink()
    assert isinstance(null_sink, AudioSink)
    assert null_sink.enabled is False
    null_sink.play_pcm(0, b"\x00\x01")
    null_sink.pause_channel(0)
    null_sink.unpause_channel(0)
    null_sink.stop_channel(0)
    null_sink.set_channel_volume(0, 0.5)
    null_sink.set_route("earpiece")
    null_sink.shutdown()

    pg_sink = PygameSink(enabled=False)
    assert isinstance(pg_sink, AudioSink)
    pg_sink.set_channel_volume(0, 0.5)
    pg_sink.set_route("headset")
    pg_sink.shutdown()

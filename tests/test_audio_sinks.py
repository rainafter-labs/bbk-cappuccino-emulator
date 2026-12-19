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
from unicorn import UC_ARCH_ARM, UC_MODE_ARM, Uc
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3

from mtk6235.firmware.symbols import Symbol, SymbolTable
from mtk6235.hle.audio.controller import AudioController, install_audio_hooks
from mtk6235.hle.hooks import HookManager
from mtk6235.hle.audio.sinks import AudioSink, NullAudioSink, ProtocolSink, PygameSink
from mtk6235.hle.audio.synth import SAMPLE_RATE, _pcm_to_wav, synthesize_dual_tone
from mtk6235.server.protocol import MsgKind


def _make_wav(freq1: int = 440, freq2: int = 880, dur_ms: int = 50) -> bytes:
    pcm = synthesize_dual_tone(freq1, freq2, dur_ms, gain=0.4, sample_rate=SAMPLE_RATE)
    return _pcm_to_wav(pcm, sample_rate=SAMPLE_RATE)


@pytest.fixture
def media_hooks():
    # 通过实际注册的固件回调验证通道与进度，避免仅测试控制器而漏掉错误的钩子映射。
    names = [
        "mdi_audio_play_file_portion_with_vol_path", "mdi_audio_stop_file", "mdi_audio_stop_id",
        "mdi_audio_stop_string", "mdi_audio_stop_all", "mdi_audio_pause", "mdi_audio_resume",
        "mdi_audio_restore_file_with_vol_path", "media_aud_store", "media_aud_restore",
        "aud_melody_play_by_id", "aud_melody_play_by_string", "aud_media_play_byte_stream",
        "mdi_audio_snd_stop", "KT_Play", "KT_Stop", "media_aud_get_progress_time",
    ]
    syms = SymbolTable([Symbol(0x1000 + 4 * i, "T", name) for i, name in enumerate(names)])
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.mem_map(0x1000, 0x10000)
    hooks = HookManager(uc)
    events = []
    ticks = [0]
    sink = ProtocolSink(
        emit_control=lambda kind, body: events.append((kind, body)) or len(events),
        emit_audio_load=lambda *_: 1, query_has=False, async_decode=False,
    )
    # Why: 覆盖恢复测试中 6000ms / 12000ms 偏移切片，确保无 ffmpeg/pyav 的纯单测环境也可通过 _slice_pcm_wav。
    song_buf = io.BytesIO()
    with wave.open(song_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00\x00" * (SAMPLE_RATE * 15))
    song = song_buf.getvalue()
    ring = _make_wav(660, 990, 100)
    files = {"E:/song.wav": song, "E:/ring.wav": ring}
    ctrl = install_audio_hooks(hooks, syms, files.get, sink=sink, get_ticks=lambda: ticks[0])
    uc.mem_write(0x2000, "E:/song.wav\0".encode("utf-16le"))
    uc.mem_write(0x2200, "E:/ring.wav\0".encode("utf-16le"))
    uc.mem_write(0x2400, (0).to_bytes(4, "little") + (0x2000).to_bytes(4, "little") + bytes([4, 6, 0, 0]))
    uc.mem_write(0x3000, ring)

    def call(name, *args):
        for reg, arg in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
            uc.reg_write(reg, arg)
        entry = hooks._hooks[syms.require(name)]
        entry.callback(uc, entry.addr)

    def progress():
        call("media_aud_get_progress_time", 0, 0x2800)
        return int.from_bytes(uc.mem_read(0x2800, 4), "little")

    call("mdi_audio_play_file_portion_with_vol_path", 0x2000, 0, 0, 2)
    assert events.pop()[1]["ch"] == 3
    ticks[0] += 1300
    assert progress() == 6000
    yield ctrl, call, progress, ticks, events, len(ring)
    ctrl.shutdown()


def test_unlock_and_sound_settings_do_not_stop_background_song(media_hooks):
    _, call, progress, ticks, events, _ = media_hooks
    for sound_id in (0x0A, 0x0C):
        for _ in range(10):
            call("KT_Play", 1200, 0, 100)
            call("KT_Stop")
        call("mdi_audio_stop_id", sound_id)
        call("mdi_audio_stop_string")
        ticks[0] += 1300
    assert progress() == 18000
    assert all(body["ch"] == 0 for _, body in events)
    call("mdi_audio_pause")
    call("mdi_audio_stop_id", 0x0A)
    ticks[0] += 1300
    assert progress() == 18000
    call("mdi_audio_resume")
    ticks[0] += 1300
    assert progress() == 24000
    call("mdi_audio_stop_file")
    assert progress() == 0
    assert events[-1] == (MsgKind.AUDIO_STOP, {"ch": 3})


def test_preview_and_snd_ownership_is_independent_of_song(media_hooks):
    ctrl, call, progress, ticks, events, size = media_hooks
    for sound_id in (0x97, 0x98):
        call("aud_melody_play_by_id", sound_id)
        call("aud_media_play_byte_stream", 0x3000, size, 1)
        kind, body = events.pop()
        assert kind == MsgKind.AUDIO_PLAY and body["ch"] == 7 and body["loops"] == -1
        call("mdi_audio_stop_id", 0x0C)
        call("mdi_audio_stop_string")
        call("mdi_audio_snd_stop")
        assert not events
        call("mdi_audio_stop_id", sound_id)
        call("mdi_audio_stop_id", sound_id)
        assert events == [(MsgKind.AUDIO_STOP, {"ch": 7})]
        events.clear()
    call("aud_melody_play_by_string")
    call("aud_media_play_byte_stream", 0x3000, size, 2)
    call("mdi_audio_stop_string")
    assert events[-1] == (MsgKind.AUDIO_STOP, {"ch": 7})
    ctrl.play_snd_buffer(_make_wav(), 1)
    events.clear()
    call("mdi_audio_stop_id", 0x98)
    call("mdi_audio_stop_string")
    assert not events
    call("mdi_audio_snd_stop")
    assert events == [(MsgKind.AUDIO_STOP, {"ch": 7})]
    ticks[0] += 1300
    assert progress() == 12000
    call("mdi_audio_stop_all")
    assert progress() == 0
    assert (MsgKind.AUDIO_STOP, {"ch": 3}) in events


def test_standalone_preview_can_pause_and_stop_after_music(media_hooks):
    _, call, progress, _, events, size = media_hooks
    call("mdi_audio_stop_file")
    call("aud_melody_play_by_id", 0x97)
    call("aud_media_play_byte_stream", 0x3000, size, 1)
    events.clear()
    call("mdi_audio_pause")
    call("mdi_audio_resume")
    call("mdi_audio_stop_id", 0x97)
    assert events == [(kind, {"ch": 7}) for kind in (
        MsgKind.AUDIO_PAUSE, MsgKind.AUDIO_RESUME, MsgKind.AUDIO_STOP
    )]
    assert progress() == 0


def test_ringtone_preview_stores_pauses_and_restores_background_music(media_hooks):
    _, call, progress, ticks, events, size = media_hooks
    # 预览第一首铃声：固件先调用 media_aud_store 挂起后台音乐，再在通道 7 播铃声
    call("media_aud_store", 0x27)
    call("aud_melody_play_by_id", 0x97)
    call("aud_media_play_byte_stream", 0x3000, size, 1)
    assert events[0] == (MsgKind.AUDIO_PAUSE, {"ch": 3})
    assert events[1][0] == MsgKind.AUDIO_PLAY and events[1][1]["ch"] == 7
    ticks[0] += 1300
    assert progress() == 6000

    # 切换第二首铃声：仅停止旧铃声并播新铃声，后台音乐保持暂停、不短暂响起
    events.clear()
    call("mdi_audio_stop_id", 0x97)
    ticks[0] += 300
    call("aud_melody_play_by_id", 0x98)
    call("aud_media_play_byte_stream", 0x3000, size, 1)
    assert [kind for kind, _ in events] == [MsgKind.AUDIO_STOP, MsgKind.AUDIO_PLAY]
    assert all(body["ch"] == 7 for _, body in events)
    assert progress() == 6000

    # 退出铃声预览：停止铃声，期间若 restore 校验失败未进入 media_aud_restore 则不恢复
    events.clear()
    call("mdi_audio_stop_id", 0x98)
    assert events == [(MsgKind.AUDIO_STOP, {"ch": 7})]
    events.clear()
    call("mdi_audio_restore_file_with_vol_path", 0x2000, 4)
    assert not events
    ticks[0] += 650
    assert progress() == 6000

    # 后台恢复定时器触发后经 media_aud_restore 续播，进度从 6000ms 继续推进
    call("mdi_audio_restore_file_with_vol_path", 0x2000, 4)
    call("media_aud_restore", 0x27, 0x2400)
    assert events == [(MsgKind.AUDIO_RESUME, {"ch": 3})]
    ticks[0] += 1300
    assert progress() == 12000


def test_restore_after_custom_file_preview_or_stop_all_resumes_stored_offset(media_hooks):
    _, call, progress, ticks, events, _ = media_hooks
    # 场景 1：自定义文件铃声覆盖通道 3 并停止后，后台音乐按挂起时的进度重播恢复
    call("media_aud_store", 0x27)
    events.clear()
    call("mdi_audio_play_file_portion_with_vol_path", 0x2200, 0, 0, 1)
    assert events[-1][0] == MsgKind.AUDIO_PLAY and events[-1][1]["ch"] == 3
    ticks[0] += 650
    call("mdi_audio_stop_file")
    assert events[-1] == (MsgKind.AUDIO_STOP, {"ch": 3})
    events.clear()
    call("mdi_audio_restore_file_with_vol_path", 0x2000, 4)
    call("media_aud_restore", 0x27, 0x2400)
    assert events[-1][0] == MsgKind.AUDIO_PLAY and events[-1][1]["ch"] == 3
    assert progress() == 6000
    ticks[0] += 1300
    assert progress() == 12000

    # 场景 2：mdi_audio_suspend_background_play -> mdi_audio_stop_all -> media_aud_store -> media_aud_restore
    events.clear()
    call("mdi_audio_stop_all")
    call("media_aud_store", 0x27)
    assert (MsgKind.AUDIO_STOP, {"ch": 3}) in events
    events.clear()
    call("media_aud_restore", 0x27, 0x2400)
    assert events[-1][0] == MsgKind.AUDIO_PLAY and events[-1][1]["ch"] == 3
    assert progress() == 12000
    ticks[0] += 1300
    assert progress() == 18000

    # 场景 3：处于挂起态时用户显式停止曲目，应清除已保存进度
    call("media_aud_store", 0x27)
    call("mdi_audio_stop_file")
    assert progress() == 0
    call("media_aud_restore", 0x27, 0x2400)
    assert progress() == 0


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


def test_pygame_sink_volume_transitions_and_zero_recovery(monkeypatch) -> None:
    class _FakeSound:
        def __init__(self, file=None) -> None:
            self.file = file
            self.volume = 1.0

        def set_volume(self, vol: float) -> None:
            self.volume = float(vol)

    class _FakeChannel:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.volume = 1.0
            self.sound: _FakeSound | None = None
            self.loops = 0

        def set_volume(self, vol: float) -> None:
            self.volume = float(vol)

        def play(self, snd: _FakeSound, loops: int = 0) -> None:
            self.sound = snd
            self.loops = loops

        def pause(self) -> None:
            pass

        def unpause(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class _FakeMixer:
        def __init__(self) -> None:
            self.channels = [_FakeChannel(i) for i in range(8)]
            self.initialized = False

        def get_init(self):
            return (self.initialized and (SAMPLE_RATE, -16, 2)) or None

        def init(self, **_kwargs) -> None:
            self.initialized = True

        def set_num_channels(self, _n: int) -> None:
            pass

        def Channel(self, idx: int) -> _FakeChannel:
            return self.channels[idx]

        def Sound(self, file=None) -> _FakeSound:
            return _FakeSound(file=file)

        def stop(self) -> None:
            pass

    class _FakePygame:
        def __init__(self) -> None:
            self.mixer = _FakeMixer()

    fake_pygame = _FakePygame()
    monkeypatch.setitem(sys.modules, "pygame", fake_pygame)

    import mtk6235.hle.audio.sinks as sinks_mod

    wav = _make_wav(440, 880, 30)
    monkeypatch.setattr(sinks_mod, "decode_media_to_wav", lambda *_a, **_kw: wav)

    sink = PygameSink(enabled=True, sample_rate=SAMPLE_RATE)

    # 1. play_pcm + repeated volume steps + zero-to-nonzero recovery
    sink.play_pcm(0, b"\x01\x02\x03\x04", volume=0.8)
    ch0 = fake_pygame.mixer.channels[0]
    assert ch0.sound is not None
    assert ch0.sound.volume == pytest.approx(1.0)
    assert ch0.volume == pytest.approx(0.8)

    for target in (0.4, 0.2, 1.0, 0.0, 0.8):
        sink.set_channel_volume(0, target)
        assert ch0.sound.volume == pytest.approx(1.0)
        assert ch0.sound.volume * ch0.volume == pytest.approx(target)

    # 2. play_media_bytes_async preserves snd=1.0 and ch=target across updates
    sink.play_media_bytes_async(1, b"fake-media", volume=0.6)
    ch1 = fake_pygame.mixer.channels[1]
    deadline = time.monotonic() + 2.0
    while ch1.sound is None and time.monotonic() < deadline:
        time.sleep(0.005)
    assert ch1.sound is not None
    assert ch1.sound.volume == pytest.approx(1.0)
    assert ch1.volume == pytest.approx(0.6)

    for target in (0.3, 0.0, 0.75):
        sink.set_channel_volume(1, target)
        assert ch1.sound.volume == pytest.approx(1.0)
        assert ch1.sound.volume * ch1.volume == pytest.approx(target)

    sink.shutdown()

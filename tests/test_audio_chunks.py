import hashlib
import struct
import threading

import pytest

from mtk6235.config.schema import EmulatorConfig
from mtk6235.hle.audio.controller import AudioController
from mtk6235.server import protocol as wire
from mtk6235.server.bridges import SidecarSession


class AudioPeer:
    def __init__(self):
        self.events = []
        self.sink = None
        self.decoded = set()
        self.accept_encoded = True

    def send_control(self, kind, body):
        self.events.append((kind, body))
        if kind == wire.MsgKind.AUDIO_HAS:
            self.sink.resolve_has_reply(body["id"], body["id"] in self.decoded)
        return len(self.events)

    def send_audio_load(self, audio_id, data, *, fmt):
        packet = wire.encode_audio_load(len(self.events), audio_id, data, fmt=fmt)
        frame = wire.decode_frame(packet)
        assert len(frame.payload) <= wire.MAX_AUDIO_PAYLOAD_BYTES
        self.events.append((frame.kind, wire.decode_audio_load(frame)))
        if fmt in (2, 3) and self.accept_encoded:
            self.decoded.add(audio_id)
        return len(self.events)


def connect(capabilities):
    peer = AudioPeer()
    session = SidecarSession(peer)
    hello = {"min_version": "1.0", "max_version": "1.0", "capabilities": capabilities}
    assert session._handle_hello(wire.decode_frame(wire.encode_control(wire.MsgKind.HELLO, 1, hello)))
    peer.sink = session._create_audio_sink(EmulatorConfig())
    return peer


def test_long_track_roundtrip_and_replay_after_eviction():
    peer = connect(["audio_wav_chunks"])
    wav = bytes(range(256)) * (128 * 1024 * 1024 // 256)
    audio_id = hashlib.sha256(wav).hexdigest()
    for _ in range(2):
        peer.events.clear()
        peer.sink.play_wav(3, wav, loops=2, offset_ms=150)
        assert peer.events[0][0] == wire.MsgKind.AUDIO_HAS
        offset = 0
        for kind, part in peer.events[1:-1]:
            assert kind == wire.MsgKind.AUDIO_LOAD and part.fmt == 1 and part.audio_id == audio_id
            assert struct.unpack_from(">II", part.audio_bytes) == (len(wav), offset)
            data = memoryview(part.audio_bytes)[8:]
            assert data == memoryview(wav)[offset:offset + len(data)]
            offset += len(data)
        assert offset == len(wav)
        assert peer.events[-1] == (wire.MsgKind.AUDIO_PLAY, {
            "ch": 3, "id": audio_id, "volume": 0.8, "loops": 2, "offset_ms": 150,
        })


def test_legacy_peer_keeps_short_wav_and_reports_oversize():
    peer = connect([])
    peer.sink.play_wav(3, bytes(wire.MAX_AUDIO_PAYLOAD_BYTES - 33))
    assert peer.events[-2][1].fmt == 0
    peer.sink.play_wav(3, bytes(wire.MAX_AUDIO_PAYLOAD_BYTES - 32))
    assert peer.events[-1][0] == wire.MsgKind.ERROR
    assert not peer.events[-1][1]["fatal"]


def test_encoded_single_frame_limit():
    data = bytes(wire.MAX_AUDIO_PAYLOAD_BYTES - 33)
    packet = wire.encode_audio_load(1, "00" * 32, data, fmt=2)
    assert wire.decode_audio_load(wire.decode_frame(packet)).audio_bytes == data
    for bad in (b"", data + b"x"):
        with pytest.raises(wire.ProtocolError):
            wire.encode_audio_load(1, "00" * 32, bad, fmt=2)


@pytest.mark.parametrize("bad", [
    b"",
    bytes(8),
    struct.pack(">II", 134217729, 0) + b"x",
    struct.pack(">II", 20000000, 20000000) + b"x",
    struct.pack(">II", 20000000, 0) + b"x",
])
@pytest.mark.parametrize("fmt", [1, 3])
def test_invalid_chunks_rejected_on_both_paths(bad, fmt):
    with pytest.raises(wire.ProtocolError):
        wire.encode_audio_load(1, "00" * 32, bad, fmt=fmt)
    frame = wire.decode_frame(wire.encode_frame(wire.MsgKind.AUDIO_LOAD, 1, bytes(32) + bytes([fmt]) + bad))
    with pytest.raises(wire.ProtocolError):
        wire.decode_audio_load(frame)


def music_player(peer, data):
    peer.sink.async_decode = False
    return AudioController(lambda _: data, enable_audio=True, sink=peer.sink)


@pytest.mark.parametrize("ext", ["MP3", "mp2", "aac", "m4a", "wma", "amr", "awb"])
def test_encoded_music_is_played_only_after_decode_and_reused(monkeypatch, ext):
    peer = connect(["audio_wav_chunks", "audio_encoded"])
    assert "audio_encoded" in peer.events[0][1]["capabilities"]
    data = b"compressed data"
    player = music_player(peer, data)
    monkeypatch.setattr("mtk6235.hle.audio.sinks.decode_media_to_wav", lambda *_a, **_kw: pytest.fail("不应转码"))
    for _ in range(2):
        player.play_media_file("E:/song." + ext, loops=2)
        assert peer.events[-2][0] == wire.MsgKind.AUDIO_HAS
        assert peer.events[-1][0] == wire.MsgKind.AUDIO_PLAY
        assert peer.events[-1][1]["loops"] == 2
        player.stop_media()
    loads = [payload for kind, payload in peer.events if kind == wire.MsgKind.AUDIO_LOAD]
    assert len(loads) == 1 and loads[0].fmt == 2 and loads[0].audio_bytes == data
    assert loads[0].audio_id == hashlib.sha256(data).hexdigest()


def test_encoded_max_roundtrip():
    peer = connect(["audio_wav_chunks", "audio_encoded"])
    data = bytes(range(256)) * (128 * 1024 * 1024 // 256)
    music_player(peer, data).play_media_file("E:/song.mp3")
    offset = 0
    for kind, part in peer.events:
        if kind != wire.MsgKind.AUDIO_LOAD:
            continue
        assert part.fmt == 3
        assert struct.unpack_from(">II", part.audio_bytes) == (len(data), offset)
        piece = memoryview(part.audio_bytes)[8:]
        assert piece == memoryview(data)[offset:offset + len(piece)]
        offset += len(piece)
    assert offset == len(data)
    assert peer.events[-1][0] == wire.MsgKind.AUDIO_PLAY


@pytest.mark.parametrize("caps,ext,end,formats", [
    ([], "mp3", 0, [0]),
    (["audio_encoded"], "mid", 0, [0]),
    (["audio_encoded"], "imy", 0, [0]),
    (["audio_encoded"], "mp3", 500, [0]),
    (["audio_encoded"], "mp3", 0, [2, 0]),
])
def test_decode_fallback(monkeypatch, caps, ext, end, formats):
    peer = connect(caps)
    peer.accept_encoded = False
    calls = []
    def decode(data, **kwargs):
        calls.append((data, kwargs["end_ms"]))
        return b"RIFF decoded"
    monkeypatch.setattr("mtk6235.hle.audio.sinks.decode_media_to_wav", decode)
    music_player(peer, b"original").play_media_file("E:/song." + ext, end_offset=end)
    assert calls == [(b"original", end)]
    assert [p.fmt for k, p in peer.events if k == wire.MsgKind.AUDIO_LOAD] == formats
    assert [p["id"] for k, p in peer.events if k == wire.MsgKind.AUDIO_PLAY] == [hashlib.sha256(b"RIFF decoded").hexdigest()]


def test_timeout_falls_back_once_and_discards_late_reply(monkeypatch):
    peer = connect(["audio_encoded"])
    peer.sink._decode_timeout_s = 0.01
    data = b"encoded"
    digest = hashlib.sha256(data).hexdigest()
    send = peer.send_control

    def drop_reply(kind, body):
        if kind == wire.MsgKind.AUDIO_HAS and body["id"] == digest:
            return 0
        return send(kind, body)

    peer.sink._emit_control = drop_reply
    monkeypatch.setattr("mtk6235.hle.audio.sinks.decode_media_to_wav", lambda *_a, **_kw: b"RIFF fallback")
    music_player(peer, data).play_media_file("E:/song.mp3")
    peer.sink.resolve_has_reply(digest, True)
    assert [p.fmt for k, p in peer.events if k == wire.MsgKind.AUDIO_LOAD] == [2, 0]
    plays = [p for k, p in peer.events if k == wire.MsgKind.AUDIO_PLAY]
    assert len(plays) == 1 and plays[0]["id"] == hashlib.sha256(b"RIFF fallback").hexdigest()


def test_both_decoders_failed(monkeypatch):
    peer = connect(["audio_encoded"])
    peer.accept_encoded = False
    monkeypatch.setattr("mtk6235.hle.audio.sinks.decode_media_to_wav", lambda *_a, **_kw: None)
    music_player(peer, b"invalid").play_media_file("E:/song.mp3")
    assert peer.events[-1][0] == wire.MsgKind.ERROR
    assert peer.events[-1][1]["code"] == "audio_decode_failed"
    assert not any(k == wire.MsgKind.AUDIO_PLAY for k, _ in peer.events)


@pytest.mark.parametrize("action", ["pause", "stop", "shutdown", "replace"])
def test_late_decode_cannot_restart_channel(action):
    peer = connect(["audio_encoded"])
    player = music_player(peer, b"compressed")
    started, proceed = threading.Event(), threading.Event()
    send = peer.send_control
    def gated(kind, body):
        if kind == wire.MsgKind.AUDIO_HAS and peer.decoded and not started.is_set():
            started.set()
            proceed.wait(3)
        return send(kind, body)
    peer.sink._emit_control = gated
    worker = threading.Thread(target=player.play_media_file, args=("E:/song.mp3",))
    worker.start()
    try:
        assert started.wait(2)
        if action == "replace":
            music_player(peer, b"next").play_media_file("E:/next.mp3")
        else:
            {"pause": player.pause_media, "stop": player.stop_media, "shutdown": peer.sink.shutdown}[action]()
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    plays = [p["id"] for k, p in peer.events if k == wire.MsgKind.AUDIO_PLAY]
    assert plays == ([hashlib.sha256(b"next").hexdigest()] if action == "replace" else [])
    if action == "pause":
        player.resume_media()
        assert peer.events[-1][0] == wire.MsgKind.AUDIO_PLAY

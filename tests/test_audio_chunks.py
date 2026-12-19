import hashlib
import struct

import pytest

from mtk6235.config.schema import EmulatorConfig
from mtk6235.server import protocol as wire
from mtk6235.server.bridges import SidecarSession


class AudioPeer:
    def __init__(self):
        self.events = []
        self.sink = None

    def send_control(self, kind, body):
        self.events.append((kind, body))
        if kind == wire.MsgKind.AUDIO_HAS:
            self.sink.resolve_has_reply(body["id"], False)
        return len(self.events)

    def send_audio_load(self, audio_id, data, *, fmt):
        packet = wire.encode_audio_load(len(self.events), audio_id, data, fmt=fmt)
        frame = wire.decode_frame(packet)
        assert len(frame.payload) <= wire.MAX_AUDIO_PAYLOAD_BYTES
        self.events.append((frame.kind, wire.decode_audio_load(frame)))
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


@pytest.mark.parametrize("bad", [
    b"",
    bytes(8),
    struct.pack(">II", 134217729, 0) + b"x",
    struct.pack(">II", 20000000, 20000000) + b"x",
    struct.pack(">II", 20000000, 0) + b"x",
])
def test_invalid_chunks_rejected_on_both_paths(bad):
    with pytest.raises(wire.ProtocolError):
        wire.encode_audio_load(1, "00" * 32, bad, fmt=1)
    frame = wire.decode_frame(wire.encode_frame(wire.MsgKind.AUDIO_LOAD, 1, bytes(32) + b"\x01" + bad))
    with pytest.raises(wire.ProtocolError):
        wire.decode_audio_load(frame)

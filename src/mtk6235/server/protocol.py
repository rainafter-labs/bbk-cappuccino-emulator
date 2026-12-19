"""Binary protocol v1 definitions, codecs, version negotiation, and bounds enforcement."""

from __future__ import annotations

import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, BinaryIO

from ._msgpack import DEFAULT_MAX_DEPTH, MsgPackError, dumps, loads

PROTOCOL_VERSION = "1.0"
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0

MIN_FRAME_LEN = 5  # u8 kind + u32 seq
MAX_CONTROL_PAYLOAD_BYTES = 1_048_576  # 1 MiB
MAX_AUDIO_PAYLOAD_BYTES = 16_777_216  # 16 MiB (includes 33-byte header)
MAX_FRAME_PIXELS_BYTES = 240 * 320 * 4  # 307,200 B
MAX_CAMERA_PAYLOAD_BYTES = 1920 * 1080 * 3 + 5  # 6,220,805 B
MAX_SCREENSHOT_PAYLOAD_BYTES = 4_194_304  # 4 MiB
MAX_WIRE_LEN = 5 + MAX_AUDIO_PAYLOAD_BYTES + 1024  # 16,778,245 B

PIXEL_FMT_RGB24 = 0
PIXEL_FMT_RGB565 = 1
SCREENSHOT_FMT_RGB24 = 0
SCREENSHOT_FMT_PNG = 1
AUDIO_FMT_WAV = 0
AUDIO_FMT_WAV_CHUNK = 1
AUDIO_FMT_ENCODED = 2
AUDIO_FMT_ENCODED_CHUNK = 3
MAX_WAV_BYTES = 128 * 1024 * 1024

_VERSION_RE = re.compile(r"^([0-9]+)\.([0-9]+)$")
_FRAME_WIRE_HDR = struct.Struct(">IBI")  # len, kind, seq
_FRAME_BODY_HDR = struct.Struct(">BI")  # kind, seq
_LCD_HDR = struct.Struct(">HHHHB")  # w, h, roi_x, roi_y, fmt
_CAM_HDR = struct.Struct(">HHB")  # w, h, fmt
_SCREENSHOT_HDR = struct.Struct(">HHB")  # w, h, fmt
_AUDIO_LOAD_HDR = struct.Struct(">32sB")  # digest32, fmt
_WAV_CHUNK_HDR = struct.Struct(">II")  # 完整长度、字节偏移
MAX_INLINE_WAV_BYTES = MAX_AUDIO_PAYLOAD_BYTES - _AUDIO_LOAD_HDR.size
WAV_CHUNK_SIZE = MAX_INLINE_WAV_BYTES - _WAV_CHUNK_HDR.size


class ProtocolError(ValueError):
    """Raised when a protocol frame violates format, version, or size bounds."""


class MsgKind(IntEnum):
    # Host -> Sidecar (0x01 - 0x0C)
    HELLO = 0x01
    BOOT = 0x02
    KEY = 0x03
    KEY_RELEASE_ALL = 0x04
    RUN_CONTROL = 0x05
    SD = 0x06
    CAMERA_FRAME = 0x07
    POWER_ENV = 0x08
    SCREENSHOT = 0x09
    SHUTDOWN = 0x0A
    AUDIO_HAS_REPLY = 0x0B
    PING = 0x0C

    # Sidecar -> Host (0x81 - 0x97)
    HELLO_ACK = 0x81
    READY = 0x82
    STATS = 0x83
    LOG = 0x84
    ERROR = 0x85
    FATAL = 0x86
    MILESTONE = 0x87
    FRAME = 0x88
    CAMERA_REQUEST = 0x89
    STORAGE = 0x8A
    DEVICE_STATE = 0x8B
    SCREENSHOT_DATA = 0x8C
    PONG = 0x8D
    SHUTDOWN_ACK = 0x8E
    AUDIO_HAS = 0x90
    AUDIO_LOAD = 0x91
    AUDIO_PLAY = 0x92
    AUDIO_PAUSE = 0x93
    AUDIO_RESUME = 0x94
    AUDIO_STOP = 0x95
    AUDIO_VOLUME = 0x96
    AUDIO_ROUTE = 0x97


BINARY_KINDS: frozenset[MsgKind] = frozenset(
    {
        MsgKind.CAMERA_FRAME,
        MsgKind.FRAME,
        MsgKind.SCREENSHOT_DATA,
        MsgKind.AUDIO_LOAD,
    }
)

_MAX_PAYLOAD_BY_KIND: dict[MsgKind, int] = {
    MsgKind.FRAME: _LCD_HDR.size + MAX_FRAME_PIXELS_BYTES,
    MsgKind.CAMERA_FRAME: MAX_CAMERA_PAYLOAD_BYTES,
    MsgKind.SCREENSHOT_DATA: MAX_SCREENSHOT_PAYLOAD_BYTES,
    MsgKind.AUDIO_LOAD: MAX_AUDIO_PAYLOAD_BYTES,
}


@dataclass(frozen=True)
class Frame:
    """Decoded wire frame holding kind, sequence id, and raw payload bytes."""

    kind: MsgKind
    seq: int
    payload: bytes


@dataclass(frozen=True)
class FramePayload:
    """Decoded LCD frame payload."""

    width: int
    height: int
    roi_x: int
    roi_y: int
    fmt: int
    pixels: bytes


@dataclass(frozen=True)
class CameraFramePayload:
    """Decoded host camera RGB24 frame payload."""

    width: int
    height: int
    fmt: int
    rgb24: bytes


@dataclass(frozen=True)
class AudioLoadPayload:
    """Decoded audio asset upload payload."""

    audio_id: str
    fmt: int
    audio_bytes: bytes


@dataclass(frozen=True)
class ScreenshotPayload:
    """Decoded screenshot response payload."""

    width: int
    height: int
    fmt: int
    data: bytes


def parse_version(ver: str) -> tuple[int, int]:
    """Parse strict `MAJOR.MINOR` version string."""
    if not isinstance(ver, str):
        raise ProtocolError(f"Protocol version must be a string, got {type(ver).__name__}")
    match = _VERSION_RE.match(ver.strip())
    if match is None:
        raise ProtocolError(f"Invalid protocol version string: {ver!r}")
    return int(match.group(1)), int(match.group(2))


def negotiate_version(
    client_min: str,
    client_max: str,
    *,
    server_major: int = PROTOCOL_MAJOR,
    server_minor: int = PROTOCOL_MINOR,
) -> str:
    """Negotiate protocol version against client [min_version, max_version] range."""
    c_min = parse_version(client_min)
    c_max = parse_version(client_max)
    if c_min > c_max:
        raise ProtocolError(f"Invalid client version range: {client_min!r} > {client_max!r}")
    min_maj, min_min = c_min
    max_maj, max_min = c_max
    if not (min_maj <= server_major <= max_maj):
        raise ProtocolError(
            f"Incompatible protocol MAJOR version: client=[{client_min}, {client_max}], "
            f"server={server_major}.{server_minor}"
        )
    if min_maj == server_major and min_min > server_minor:
        raise ProtocolError(
            f"Client requires newer protocol MINOR version {client_min} than server {server_major}.{server_minor}"
        )
    neg_minor = server_minor if max_maj > server_major else min(server_minor, max_min)
    return f"{server_major}.{neg_minor}"


def max_payload_for_kind(kind: MsgKind) -> int:
    """Return strict maximum payload size in bytes for a given message kind."""
    return _MAX_PAYLOAD_BY_KIND.get(kind, MAX_CONTROL_PAYLOAD_BYTES)


def _validate_kind(kind: int) -> MsgKind:
    try:
        return MsgKind(kind)
    except ValueError as exc:
        raise ProtocolError(f"Unknown protocol message kind: 0x{kind:02x}") from exc


def encode_frame(kind: MsgKind | int, seq: int, payload: bytes | bytearray | memoryview) -> bytes:
    """Encode a complete length-prefixed wire frame with strict limit validation."""
    msg_kind = _validate_kind(int(kind))
    if not (0 <= seq <= 0xFFFFFFFF):
        raise ProtocolError(f"Sequence number out of u32 bounds: {seq}")
    payload_bytes = bytes(payload)
    limit = max_payload_for_kind(msg_kind)
    if len(payload_bytes) > limit:
        raise ProtocolError(
            f"Payload for {msg_kind.name} exceeds limit ({len(payload_bytes)} > {limit} bytes)"
        )
    wire_len = MIN_FRAME_LEN + len(payload_bytes)
    if wire_len < MIN_FRAME_LEN or wire_len > MAX_WIRE_LEN:
        raise ProtocolError(f"Wire frame length {wire_len} out of bounds [{MIN_FRAME_LEN}, {MAX_WIRE_LEN}]")
    return _FRAME_WIRE_HDR.pack(wire_len, int(msg_kind), seq) + payload_bytes


def decode_frame(raw_wire: bytes | bytearray | memoryview) -> Frame:
    """Decode one complete wire frame, rejecting truncation, trailing bytes, or oversized lengths."""
    mv = memoryview(raw_wire)
    if len(mv) < 4 + MIN_FRAME_LEN:
        raise ProtocolError(f"Wire buffer too short ({len(mv)} < {4 + MIN_FRAME_LEN} bytes)")
    wire_len, kind_raw, seq = _FRAME_WIRE_HDR.unpack_from(mv, 0)
    if wire_len < MIN_FRAME_LEN or wire_len > MAX_WIRE_LEN:
        raise ProtocolError(f"Frame length {wire_len} out of bounds [{MIN_FRAME_LEN}, {MAX_WIRE_LEN}]")
    expected_total = 4 + wire_len
    if len(mv) != expected_total:
        raise ProtocolError(f"Wire buffer length mismatch (got {len(mv)}, expected {expected_total})")
    msg_kind = _validate_kind(kind_raw)
    payload_bytes = bytes(mv[_FRAME_WIRE_HDR.size :])
    limit = max_payload_for_kind(msg_kind)
    if len(payload_bytes) > limit:
        raise ProtocolError(
            f"Payload for {msg_kind.name} exceeds limit ({len(payload_bytes)} > {limit} bytes)"
        )
    return Frame(kind=msg_kind, seq=seq, payload=payload_bytes)


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def read_frame(stream: BinaryIO) -> Frame | None:
    """Read one wire frame from a binary stream; return None on clean EOF."""
    hdr = _read_exact(stream, 4)
    if len(hdr) == 0:
        return None
    if len(hdr) < 4:
        raise ProtocolError(f"Truncated 4-byte frame length header ({len(hdr)} bytes)")
    (wire_len,) = struct.unpack(">I", hdr)
    if wire_len < MIN_FRAME_LEN or wire_len > MAX_WIRE_LEN:
        raise ProtocolError(f"Incoming frame length {wire_len} out of bounds [{MIN_FRAME_LEN}, {MAX_WIRE_LEN}]")
    body = _read_exact(stream, wire_len)
    if len(body) != wire_len:
        raise ProtocolError(f"Truncated frame body (got {len(body)}, expected {wire_len})")
    kind_raw, seq = _FRAME_BODY_HDR.unpack_from(body, 0)
    msg_kind = _validate_kind(kind_raw)
    payload_bytes = body[_FRAME_BODY_HDR.size :]
    limit = max_payload_for_kind(msg_kind)
    if len(payload_bytes) > limit:
        raise ProtocolError(
            f"Incoming payload for {msg_kind.name} exceeds limit ({len(payload_bytes)} > {limit} bytes)"
        )
    return Frame(kind=msg_kind, seq=seq, payload=payload_bytes)


def write_frame(stream: BinaryIO, wire_bytes: bytes | bytearray | memoryview) -> None:
    """Write encoded frame bytes to stream and flush."""
    stream.write(wire_bytes)
    stream.flush()


def encode_control(kind: MsgKind, seq: int, body: dict[str, Any]) -> bytes:
    """Encode a MessagePack dictionary control message into a wire frame."""
    if kind in BINARY_KINDS:
        raise ProtocolError(f"{kind.name} is a binary payload message, not a control message")
    if not isinstance(body, dict):
        raise ProtocolError(f"Control message body must be dict, got {type(body).__name__}")
    for key in body:
        if not isinstance(key, str):
            raise ProtocolError(f"Control message keys must be str, got {type(key).__name__}")
    try:
        packed = dumps(body, max_depth=DEFAULT_MAX_DEPTH, max_len=MAX_CONTROL_PAYLOAD_BYTES)
    except MsgPackError as exc:
        raise ProtocolError(str(exc)) from exc
    return encode_frame(kind, seq, packed)


def decode_control(frame: Frame) -> dict[str, Any]:
    """Decode a control frame payload into a dictionary."""
    if frame.kind in BINARY_KINDS:
        raise ProtocolError(f"{frame.kind.name} is a binary payload message, not a control message")
    try:
        obj = loads(frame.payload, max_depth=DEFAULT_MAX_DEPTH, max_len=MAX_CONTROL_PAYLOAD_BYTES)
    except MsgPackError as exc:
        raise ProtocolError(str(exc)) from exc
    if not isinstance(obj, dict):
        raise ProtocolError(f"Control message payload must decode to dict, got {type(obj).__name__}")
    for key in obj:
        if not isinstance(key, str):
            raise ProtocolError(f"Control message keys must be str, got {type(key).__name__}")
    return obj


def encode_lcd_frame(
    seq: int,
    pixels: bytes | bytearray | memoryview,
    *,
    width: int = 240,
    height: int = 320,
    roi_x: int = 0,
    roi_y: int = 0,
    fmt: int = PIXEL_FMT_RGB24,
) -> bytes:
    """Encode an LCD `frame` binary message."""
    if not (0 < width <= 0xFFFF and 0 < height <= 0xFFFF and 0 <= roi_x <= 0xFFFF and 0 <= roi_y <= 0xFFFF):
        raise ProtocolError(f"Invalid LCD frame geometry: {width}x{height} @ ({roi_x}, {roi_y})")
    if fmt == PIXEL_FMT_RGB24:
        bpp = 3
    elif fmt == PIXEL_FMT_RGB565:
        bpp = 2
    else:
        raise ProtocolError(f"Unsupported LCD pixel format: {fmt}")
    pix = bytes(pixels)
    expected = width * height * bpp
    if len(pix) != expected or expected > MAX_FRAME_PIXELS_BYTES:
        raise ProtocolError(f"LCD pixel buffer length {len(pix)} != expected {expected} (limit {MAX_FRAME_PIXELS_BYTES})")
    return encode_frame(MsgKind.FRAME, seq, _LCD_HDR.pack(width, height, roi_x, roi_y, fmt) + pix)


def decode_lcd_frame(frame: Frame) -> FramePayload:
    """Decode and validate an LCD `frame` message."""
    if frame.kind != MsgKind.FRAME:
        raise ProtocolError(f"Expected FRAME kind, got {frame.kind.name}")
    if len(frame.payload) < _LCD_HDR.size:
        raise ProtocolError("Truncated LCD frame header")
    width, height, roi_x, roi_y, fmt = _LCD_HDR.unpack_from(frame.payload, 0)
    if width <= 0 or height <= 0:
        raise ProtocolError(f"Invalid LCD dimensions: {width}x{height}")
    if fmt == PIXEL_FMT_RGB24:
        bpp = 3
    elif fmt == PIXEL_FMT_RGB565:
        bpp = 2
    else:
        raise ProtocolError(f"Unsupported LCD pixel format: {fmt}")
    pixels = frame.payload[_LCD_HDR.size :]
    expected = width * height * bpp
    if len(pixels) != expected or expected > MAX_FRAME_PIXELS_BYTES:
        raise ProtocolError(f"LCD pixel payload size {len(pixels)} != expected {expected}")
    return FramePayload(width=width, height=height, roi_x=roi_x, roi_y=roi_y, fmt=fmt, pixels=pixels)


def encode_camera_frame(
    seq: int,
    width: int,
    height: int,
    rgb24: bytes | bytearray | memoryview,
    *,
    fmt: int = PIXEL_FMT_RGB24,
) -> bytes:
    """Encode a host-to-sidecar `camera_frame` binary message."""
    if fmt != PIXEL_FMT_RGB24:
        raise ProtocolError(f"Unsupported camera pixel format: {fmt}")
    if not (0 < width <= 0xFFFF and 0 < height <= 0xFFFF):
        raise ProtocolError(f"Invalid camera dimensions: {width}x{height}")
    raw = bytes(rgb24)
    expected = width * height * 3
    if len(raw) != expected:
        raise ProtocolError(f"Camera RGB24 payload length {len(raw)} != expected {expected}")
    payload = _CAM_HDR.pack(width, height, fmt) + raw
    if len(payload) > MAX_CAMERA_PAYLOAD_BYTES:
        raise ProtocolError(f"Camera frame exceeds limit ({len(payload)} > {MAX_CAMERA_PAYLOAD_BYTES})")
    return encode_frame(MsgKind.CAMERA_FRAME, seq, payload)


def decode_camera_frame(frame: Frame) -> CameraFramePayload:
    """Decode and validate a `camera_frame` message."""
    if frame.kind != MsgKind.CAMERA_FRAME:
        raise ProtocolError(f"Expected CAMERA_FRAME kind, got {frame.kind.name}")
    if len(frame.payload) < _CAM_HDR.size:
        raise ProtocolError("Truncated camera_frame header")
    width, height, fmt = _CAM_HDR.unpack_from(frame.payload, 0)
    if fmt != PIXEL_FMT_RGB24 or width <= 0 or height <= 0:
        raise ProtocolError(f"Invalid camera_frame header: {width}x{height} fmt={fmt}")
    rgb24 = frame.payload[_CAM_HDR.size :]
    expected = width * height * 3
    if len(rgb24) != expected:
        raise ProtocolError(f"Camera RGB24 payload size {len(rgb24)} != expected {expected}")
    return CameraFramePayload(width=width, height=height, fmt=fmt, rgb24=rgb24)


def iter_audio_chunks(data: bytes) -> Iterator[bytes]:
    if not MAX_INLINE_WAV_BYTES < len(data) <= MAX_WAV_BYTES:
        raise ProtocolError(f"Invalid chunked audio length: {len(data)}")
    for offset in range(0, len(data), WAV_CHUNK_SIZE):
        yield _WAV_CHUNK_HDR.pack(len(data), offset) + data[offset:offset + WAV_CHUNK_SIZE]


def _validate_audio_bytes(fmt: int, data: bytes | bytearray | memoryview) -> None:
    if fmt in (AUDIO_FMT_WAV, AUDIO_FMT_ENCODED):
        return
    if fmt not in (AUDIO_FMT_WAV_CHUNK, AUDIO_FMT_ENCODED_CHUNK):
        raise ProtocolError(f"Unsupported audio_load format: {fmt}")
    if len(data) <= _WAV_CHUNK_HDR.size:
        raise ProtocolError("Truncated audio chunk")
    total, offset = _WAV_CHUNK_HDR.unpack_from(data)
    if (
        not MAX_INLINE_WAV_BYTES < total <= MAX_WAV_BYTES
        or offset >= total
        or offset % WAV_CHUNK_SIZE
        or len(data) - _WAV_CHUNK_HDR.size != min(WAV_CHUNK_SIZE, total - offset)
    ):
        raise ProtocolError("Invalid audio chunk bounds")


def encode_audio_load(
    seq: int,
    audio_id: str,
    audio_bytes: bytes | bytearray | memoryview,
    *,
    fmt: int = AUDIO_FMT_WAV,
) -> bytes:
    """Encode an `audio_load` binary message with 32-byte SHA-256 id header."""
    _validate_audio_bytes(fmt, audio_bytes)
    try:
        digest = bytes.fromhex(audio_id)
    except ValueError as exc:
        raise ProtocolError(f"audio_id must be 64-char hex SHA-256: {audio_id!r}") from exc
    if len(digest) != 32:
        raise ProtocolError(f"audio_id digest must be 32 bytes, got {len(digest)}")
    raw = bytes(audio_bytes)
    if not raw:
        raise ProtocolError("audio_load payload cannot be empty")
    payload = _AUDIO_LOAD_HDR.pack(digest, fmt) + raw
    if len(payload) > MAX_AUDIO_PAYLOAD_BYTES:
        raise ProtocolError(f"audio_load exceeds limit ({len(payload)} > {MAX_AUDIO_PAYLOAD_BYTES})")
    return encode_frame(MsgKind.AUDIO_LOAD, seq, payload)


def decode_audio_load(frame: Frame) -> AudioLoadPayload:
    """Decode and validate an `audio_load` binary frame."""
    if frame.kind != MsgKind.AUDIO_LOAD:
        raise ProtocolError(f"Expected AUDIO_LOAD kind, got {frame.kind.name}")
    if len(frame.payload) <= _AUDIO_LOAD_HDR.size:
        raise ProtocolError("Truncated or empty audio_load payload")
    digest, fmt = _AUDIO_LOAD_HDR.unpack_from(frame.payload, 0)
    data = frame.payload[_AUDIO_LOAD_HDR.size :]
    _validate_audio_bytes(fmt, data)
    return AudioLoadPayload(
        audio_id=digest.hex(),
        fmt=fmt,
        audio_bytes=data,
    )


def encode_screenshot_data(
    seq: int,
    width: int,
    height: int,
    image_bytes: bytes | bytearray | memoryview,
    *,
    fmt: int = SCREENSHOT_FMT_PNG,
) -> bytes:
    """Encode a `screenshot_data` binary message."""
    if fmt not in (SCREENSHOT_FMT_RGB24, SCREENSHOT_FMT_PNG):
        raise ProtocolError(f"Unsupported screenshot format: {fmt}")
    if not (0 < width <= 0xFFFF and 0 < height <= 0xFFFF):
        raise ProtocolError(f"Invalid screenshot dimensions: {width}x{height}")
    raw = bytes(image_bytes)
    if not raw:
        raise ProtocolError("Screenshot payload cannot be empty")
    if fmt == SCREENSHOT_FMT_RGB24 and len(raw) != width * height * 3:
        raise ProtocolError(f"RGB24 screenshot length {len(raw)} != {width * height * 3}")
    payload = _SCREENSHOT_HDR.pack(width, height, fmt) + raw
    if len(payload) > MAX_SCREENSHOT_PAYLOAD_BYTES:
        raise ProtocolError(f"Screenshot exceeds limit ({len(payload)} > {MAX_SCREENSHOT_PAYLOAD_BYTES})")
    return encode_frame(MsgKind.SCREENSHOT_DATA, seq, payload)


def decode_screenshot_data(frame: Frame) -> ScreenshotPayload:
    """Decode and validate a `screenshot_data` frame."""
    if frame.kind != MsgKind.SCREENSHOT_DATA:
        raise ProtocolError(f"Expected SCREENSHOT_DATA kind, got {frame.kind.name}")
    if len(frame.payload) <= _SCREENSHOT_HDR.size:
        raise ProtocolError("Truncated or empty screenshot_data payload")
    width, height, fmt = _SCREENSHOT_HDR.unpack_from(frame.payload, 0)
    if fmt not in (SCREENSHOT_FMT_RGB24, SCREENSHOT_FMT_PNG) or width <= 0 or height <= 0:
        raise ProtocolError(f"Invalid screenshot header: {width}x{height} fmt={fmt}")
    data = frame.payload[_SCREENSHOT_HDR.size :]
    if fmt == SCREENSHOT_FMT_RGB24 and len(data) != width * height * 3:
        raise ProtocolError(f"RGB24 screenshot size {len(data)} != {width * height * 3}")
    return ScreenshotPayload(width=width, height=height, fmt=fmt, data=data)

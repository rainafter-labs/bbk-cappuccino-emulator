"""Built-in strict MessagePack encoder/decoder (GPL-2.0-only compatible, zero external deps).

PyPI's ``msgpack`` package is licensed under Apache-2.0 only, which is incompatible with
this repository's ``GPL-2.0-only`` license. This self-contained codec produces standard
MessagePack wire bytes compatible with Rust ``rmp-serde`` and TypeScript ``@msgpack/msgpack``.
"""

from __future__ import annotations

import struct
from typing import Any

DEFAULT_MAX_DEPTH = 32
DEFAULT_MAX_LEN = 1_048_576


class MsgPackError(ValueError):
    """Raised when encoding or decoding invalid or oversized MessagePack data."""


def _encode_value(val: Any, out: bytearray, depth: int, max_depth: int, max_len: int) -> None:
    if depth > max_depth:
        raise MsgPackError(f"MessagePack nesting depth exceeds {max_depth}")

    if val is None:
        out.append(0xC0)
    elif isinstance(val, bool):
        out.append(0xC3 if val else 0xC2)
    elif isinstance(val, int):
        if 0 <= val <= 0x7F:
            out.append(val)
        elif -32 <= val < 0:
            out.append(val & 0xFF)
        elif 0 <= val <= 0xFF:
            out.extend((0xCC, val))
        elif 0 <= val <= 0xFFFF:
            out.append(0xCD)
            out.extend(struct.pack(">H", val))
        elif 0 <= val <= 0xFFFFFFFF:
            out.append(0xCE)
            out.extend(struct.pack(">I", val))
        elif 0 <= val <= 0xFFFFFFFFFFFFFFFF:
            out.append(0xCF)
            out.extend(struct.pack(">Q", val))
        elif -128 <= val < -32:
            out.extend((0xD0, val & 0xFF))
        elif -32768 <= val < -128:
            out.append(0xD1)
            out.extend(struct.pack(">h", val))
        elif -2147483648 <= val < -32768:
            out.append(0xD2)
            out.extend(struct.pack(">i", val))
        elif -9223372036854775808 <= val < -2147483648:
            out.append(0xD3)
            out.extend(struct.pack(">q", val))
        else:
            raise MsgPackError(f"Integer out of 64-bit MessagePack range: {val}")
    elif isinstance(val, float):
        out.append(0xCB)
        out.extend(struct.pack(">d", val))
    elif isinstance(val, str):
        raw = val.encode("utf-8")
        n = len(raw)
        if n <= 31:
            out.append(0xA0 | n)
        elif n <= 0xFF:
            out.extend((0xD9, n))
        elif n <= 0xFFFF:
            out.append(0xDA)
            out.extend(struct.pack(">H", n))
        elif n <= 0xFFFFFFFF:
            out.append(0xDB)
            out.extend(struct.pack(">I", n))
        else:
            raise MsgPackError(f"String too large for MessagePack: {n} bytes")
        out.extend(raw)
    elif isinstance(val, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(val) if not isinstance(val, (bytes, bytearray)) else val
        n = len(raw_bytes)
        if n <= 0xFF:
            out.extend((0xC4, n))
        elif n <= 0xFFFF:
            out.append(0xC5)
            out.extend(struct.pack(">H", n))
        elif n <= 0xFFFFFFFF:
            out.append(0xC6)
            out.extend(struct.pack(">I", n))
        else:
            raise MsgPackError(f"Binary blob too large for MessagePack: {n} bytes")
        out.extend(raw_bytes)
    elif isinstance(val, (list, tuple)):
        n = len(val)
        if n <= 15:
            out.append(0x90 | n)
        elif n <= 0xFFFF:
            out.append(0xDC)
            out.extend(struct.pack(">H", n))
        elif n <= 0xFFFFFFFF:
            out.append(0xDD)
            out.extend(struct.pack(">I", n))
        else:
            raise MsgPackError(f"Array too large for MessagePack: {n} items")
        next_depth = depth + 1
        for item in val:
            _encode_value(item, out, next_depth, max_depth, max_len)
    elif isinstance(val, dict):
        n = len(val)
        if n <= 15:
            out.append(0x80 | n)
        elif n <= 0xFFFF:
            out.append(0xDE)
            out.extend(struct.pack(">H", n))
        elif n <= 0xFFFFFFFF:
            out.append(0xDF)
            out.extend(struct.pack(">I", n))
        else:
            raise MsgPackError(f"Map too large for MessagePack: {n} entries")
        next_depth = depth + 1
        for k, v in val.items():
            _encode_value(k, out, next_depth, max_depth, max_len)
            _encode_value(v, out, next_depth, max_depth, max_len)
    else:
        raise MsgPackError(f"Unsupported type for MessagePack encoding: {type(val).__name__}")

    if len(out) > max_len:
        raise MsgPackError(f"Encoded MessagePack exceeds limit ({len(out)} > {max_len} bytes)")


def dumps(
    obj: Any,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_len: int = DEFAULT_MAX_LEN,
) -> bytes:
    """Serialize a Python object into strict standard MessagePack bytes."""
    out = bytearray()
    _encode_value(obj, out, 0, max_depth, max_len)
    return bytes(out)


class _Decoder:
    def __init__(self, data: memoryview, *, max_depth: int) -> None:
        self.mv = data
        self.pos = 0
        self.end = len(data)
        self.max_depth = max_depth

    def _take(self, n: int) -> memoryview:
        if self.pos + n > self.end:
            raise MsgPackError(f"Unexpected EOF in MessagePack stream at offset {self.pos} (need {n} bytes)")
        chunk = self.mv[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def _take_u8(self) -> int:
        return self._take(1)[0]

    def _take_fmt(self, fmt: str) -> Any:
        sz = struct.calcsize(fmt)
        return struct.unpack(fmt, self._take(sz))[0]

    def _decode_str(self, length: int) -> str:
        raw = bytes(self._take(length))
        try:
            return raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise MsgPackError(f"Invalid UTF-8 string in MessagePack: {exc}") from exc

    def _decode_array(self, count: int, depth: int) -> list[Any]:
        if count > self.end - self.pos:
            raise MsgPackError(f"MessagePack array count {count} exceeds remaining bytes {self.end - self.pos}")
        next_depth = depth + 1
        return [self.decode_value(next_depth) for _ in range(count)]

    def _decode_map(self, count: int, depth: int) -> dict[Any, Any]:
        if count * 2 > self.end - self.pos:
            raise MsgPackError(f"MessagePack map count {count} exceeds remaining bytes {self.end - self.pos}")
        next_depth = depth + 1
        result: dict[Any, Any] = {}
        for _ in range(count):
            k = self.decode_value(next_depth)
            v = self.decode_value(next_depth)
            try:
                result[k] = v
            except TypeError as exc:
                raise MsgPackError(f"Unhashable MessagePack map key: {type(k).__name__}") from exc
        return result

    def decode_value(self, depth: int) -> Any:
        if depth > self.max_depth:
            raise MsgPackError(f"MessagePack nesting depth exceeds {self.max_depth}")

        tag = self._take_u8()
        if tag <= 0x7F:
            return tag
        if tag >= 0xE0:
            return tag - 256
        if 0x80 <= tag <= 0x8F:
            return self._decode_map(tag & 0x0F, depth)
        if 0x90 <= tag <= 0x9F:
            return self._decode_array(tag & 0x0F, depth)
        if 0xA0 <= tag <= 0xBF:
            return self._decode_str(tag & 0x1F)

        if tag == 0xC0:
            return None
        if tag == 0xC2:
            return False
        if tag == 0xC3:
            return True
        if tag == 0xC4:
            return bytes(self._take(self._take_u8()))
        if tag == 0xC5:
            return bytes(self._take(self._take_fmt(">H")))
        if tag == 0xC6:
            return bytes(self._take(self._take_fmt(">I")))
        if tag == 0xCA:
            return float(self._take_fmt(">f"))
        if tag == 0xCB:
            return float(self._take_fmt(">d"))
        if tag == 0xCC:
            return self._take_u8()
        if tag == 0xCD:
            return int(self._take_fmt(">H"))
        if tag == 0xCE:
            return int(self._take_fmt(">I"))
        if tag == 0xCF:
            return int(self._take_fmt(">Q"))
        if tag == 0xD0:
            return int(self._take_fmt(">b"))
        if tag == 0xD1:
            return int(self._take_fmt(">h"))
        if tag == 0xD2:
            return int(self._take_fmt(">i"))
        if tag == 0xD3:
            return int(self._take_fmt(">q"))
        if tag == 0xD9:
            return self._decode_str(self._take_u8())
        if tag == 0xDA:
            return self._decode_str(int(self._take_fmt(">H")))
        if tag == 0xDB:
            return self._decode_str(int(self._take_fmt(">I")))
        if tag == 0xDC:
            return self._decode_array(int(self._take_fmt(">H")), depth)
        if tag == 0xDD:
            return self._decode_array(int(self._take_fmt(">I")), depth)
        if tag == 0xDE:
            return self._decode_map(int(self._take_fmt(">H")), depth)
        if tag == 0xDF:
            return self._decode_map(int(self._take_fmt(">I")), depth)

        raise MsgPackError(f"Unsupported or reserved MessagePack tag: 0x{tag:02x}")


def loads(
    data: bytes | bytearray | memoryview,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_len: int = DEFAULT_MAX_LEN,
) -> Any:
    """Deserialize strict MessagePack bytes, rejecting truncation, trailing bytes, and over-nesting."""
    mv = memoryview(data)
    if len(mv) == 0:
        raise MsgPackError("Empty MessagePack buffer")
    if len(mv) > max_len:
        raise MsgPackError(f"MessagePack payload exceeds limit ({len(mv)} > {max_len} bytes)")
    dec = _Decoder(mv, max_depth=max_depth)
    val = dec.decode_value(0)
    if dec.pos != dec.end:
        raise MsgPackError(f"Trailing bytes after MessagePack object ({dec.end - dec.pos} bytes)")
    return val

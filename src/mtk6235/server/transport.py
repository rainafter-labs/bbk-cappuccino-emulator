"""Full-duplex stdio binary transport with fd isolation and latest-frame backpressure."""

from __future__ import annotations

from collections import deque
import os
import queue
import struct
import sys
import threading
from typing import Any, BinaryIO, Callable

from .protocol import (
    PIXEL_FMT_RGB24,
    Frame,
    MsgKind,
    ProtocolError,
    encode_audio_load,
    encode_control,
    encode_lcd_frame,
    encode_screenshot_data,
    read_frame,
    write_frame,
)


def _set_binary_mode(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(fd, os.O_BINARY)


class StdioTransport:
    """Threaded binary frame transport over dedicated stdin/stdout file descriptors."""

    def __init__(self, in_stream: BinaryIO, out_stream: BinaryIO) -> None:
        self._in_stream = in_stream
        self._out_stream = out_stream
        self._seq = 0
        self._seq_lock = threading.Lock()

        self._in_queue: queue.Queue[Frame | None] = queue.Queue()
        self._fast_handlers: dict[MsgKind, Any] = {}
        self._eof_event = threading.Event()
        self._closed = False
        self._close_lock = threading.Lock()
        self._read_error: BaseException | None = None

        # Outbound queues: reliable ordered events + conflated latest LCD frame slot.
        self._out_cond = threading.Condition()
        self._reliable_out: deque[tuple[int, bytes]] = deque()
        self._pending_frame: tuple[int, bytearray] | None = None
        self._emit_order = 0
        self._last_popped_order = 0
        self._writer_stop = False
        self._writer_drain = True

        self._reader_thread = threading.Thread(target=self._reader_loop, name="sidecar-stdin-reader", daemon=True)
        self._writer_thread = threading.Thread(target=self._writer_loop, name="sidecar-stdout-writer", daemon=True)
        self._started = False

    @classmethod
    def claim_stdio(cls) -> StdioTransport:
        """Duplicate fd 0/1 for binary protocol I/O and redirect stdout (fd 1) to stderr (fd 2)."""
        in_fd = os.dup(0)
        out_fd = os.dup(1)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        _set_binary_mode(in_fd)
        _set_binary_mode(out_fd)
        in_stream = os.fdopen(in_fd, "rb", buffering=0)
        out_stream = os.fdopen(out_fd, "wb", buffering=0)
        return cls(in_stream, out_stream)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._reader_thread.start()
        self._writer_thread.start()

    @property
    def eof(self) -> bool:
        return self._eof_event.is_set()

    @property
    def read_error(self) -> BaseException | None:
        return self._read_error

    def next_seq(self) -> int:
        with self._seq_lock:
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            if self._seq == 0:
                self._seq = 1
            return self._seq

    def set_fast_handler(self, kind: MsgKind, cb: Any | None) -> None:
        """Register or clear a reader-thread fast handler for a message kind."""
        if cb is None:
            self._fast_handlers.pop(kind, None)
        else:
            self._fast_handlers[kind] = cb

    def _reader_loop(self) -> None:
        try:
            while not self._closed:
                frame = read_frame(self._in_stream)
                if frame is None:
                    break
                handler = self._fast_handlers.get(frame.kind)
                if handler is not None:
                    try:
                        handler(frame)
                    except Exception:
                        pass
                    continue
                self._in_queue.put(frame)
        except (OSError, ValueError, ProtocolError) as exc:
            self._read_error = exc
        finally:
            self._eof_event.set()
            self._in_queue.put(None)

    def _writer_loop(self) -> None:
        while True:
            wire_bytes: bytes | bytearray | None = None
            with self._out_cond:
                while (
                    not self._reliable_out
                    and self._pending_frame is None
                    and not self._writer_stop
                ):
                    self._out_cond.wait(timeout=0.1)

                if self._writer_stop and not self._writer_drain:
                    break
                if self._reliable_out:
                    order, wire_bytes = self._reliable_out.popleft()
                    if order > self._last_popped_order:
                        self._last_popped_order = order
                elif self._pending_frame is not None:
                    order, frame_buf = self._pending_frame
                    self._pending_frame = None
                    if order < self._last_popped_order:
                        # Reassign seq if a higher-priority reliable message overtook this LCD frame.
                        new_seq = self.next_seq()
                        struct.pack_into(">I", frame_buf, 5, new_seq)
                        self._emit_order += 1
                        self._last_popped_order = self._emit_order
                    elif order > self._last_popped_order:
                        self._last_popped_order = order
                    wire_bytes = frame_buf
                elif self._writer_stop:
                    break

            if wire_bytes is not None:
                try:
                    write_frame(self._out_stream, wire_bytes)
                except (OSError, ValueError):
                    with self._out_cond:
                        self._pending_frame = None
                        self._writer_stop = True
                    break

            with self._out_cond:
                if (
                    self._writer_stop
                    and (not self._writer_drain or (not self._reliable_out and self._pending_frame is None))
                ):
                    break

    def recv(self, timeout: float | None = None) -> Frame | None:
        """Pop the next inbound frame from the reader queue, or None on EOF/timeout."""
        try:
            item = self._in_queue.get(timeout=timeout)
        except queue.Empty:
            return None
        return item

    def try_recv_all(self) -> list[Frame | None]:
        """Non-blocking drain of all currently queued inbound frames (and optional None EOF marker)."""
        items: list[Frame | None] = []
        while True:
            try:
                items.append(self._in_queue.get_nowait())
            except queue.Empty:
                break
        return items

    def clear_pending_frame(self) -> None:
        """Discard any unsent conflated LCD frame."""
        with self._out_cond:
            self._pending_frame = None

    def _send_reliable(self, encoder: Callable[[int], bytes], *, seq: int | None = None) -> int:
        with self._out_cond:
            used_seq = self.next_seq() if seq is None else seq
            wire = encoder(used_seq)
            if not self._writer_stop:
                self._emit_order += 1
                self._reliable_out.append((self._emit_order, wire))
                self._out_cond.notify()
            return used_seq

    def send_control(self, kind: MsgKind, body: dict[str, Any], *, seq: int | None = None) -> int:
        return self._send_reliable(lambda s: encode_control(kind, s, body), seq=seq)

    def send_latest_frame(
        self,
        pixels: bytes,
        *,
        width: int = 240,
        height: int = 320,
        roi_x: int = 0,
        roi_y: int = 0,
        fmt: int = PIXEL_FMT_RGB24,
    ) -> int:
        """Queue an LCD frame, replacing any unsent older frame for backpressure."""
        with self._out_cond:
            used_seq = self.next_seq()
            wire = encode_lcd_frame(used_seq, pixels, width=width, height=height, roi_x=roi_x, roi_y=roi_y, fmt=fmt)
            if not self._writer_stop:
                self._emit_order += 1
                self._pending_frame = (self._emit_order, bytearray(wire))
                self._out_cond.notify()
            return used_seq

    def send_audio_load(self, audio_id: str, audio_bytes: bytes, *, fmt: int = 0) -> int:
        return self._send_reliable(lambda s: encode_audio_load(s, audio_id, audio_bytes, fmt=fmt))

    def send_screenshot_data(self, width: int, height: int, image_bytes: bytes, *, fmt: int) -> int:
        return self._send_reliable(lambda s: encode_screenshot_data(s, width, height, image_bytes, fmt=fmt))

    def close(self, *, drain: bool = True, timeout: float = 2.0) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True

        with self._out_cond:
            self._writer_drain = drain
            self._pending_frame = None
            self._writer_stop = True
            self._out_cond.notify_all()

        if self._started and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=timeout)

        for stream in (self._in_stream, self._out_stream):
            try:
                stream.close()
            except OSError:
                pass

        if self._started and self._reader_thread.is_alive() and threading.current_thread() is not self._reader_thread:
            self._reader_thread.join(timeout=0.5)

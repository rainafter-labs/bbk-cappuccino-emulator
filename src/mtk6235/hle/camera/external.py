"""External RGB24 camera frame source fed by host/sidecar `camera_frame` messages."""

from __future__ import annotations

import threading
from typing import Callable

from PIL import Image

from .imaging import _crop_and_resize, generate_synthetic_image


class ExternalFrameSource:
    """Thread-safe camera frame source backed by external RGB24 pushes with synthetic fallback."""

    def __init__(
        self,
        *,
        width: int = 640,
        height: int = 480,
        on_camera_request: Callable[[bool, int, int], None] | None = None,
    ) -> None:
        self.src_width = max(16, int(width))
        self.src_height = max(16, int(height))
        self._on_camera_request = on_camera_request
        self._lock = threading.Lock()
        self._latest_frame: tuple[int, int, bytes] | None = None
        self._active = False
        self._requested_w = 0
        self._requested_h = 0
        self._synth_seq = 0
        self.frames_captured = 0

    @property
    def is_live(self) -> bool:
        with self._lock:
            return self._active and self._latest_frame is not None

    def push_frame(self, width: int, height: int, rgb24: bytes | bytearray | memoryview) -> None:
        """Accept one RGB24 frame from the host and validate its exact byte size."""
        w = int(width)
        h = int(height)
        if w <= 0 or h <= 0:
            raise ValueError(f"Invalid external camera frame dimensions: {w}x{h}")
        raw = bytes(rgb24)
        expected = w * h * 3
        if len(raw) != expected:
            raise ValueError(f"External camera RGB24 frame size {len(raw)} != expected {expected}")
        with self._lock:
            self._latest_frame = (w, h, raw)
            self.frames_captured += 1

    def notify_request(self, active: bool, width: int = 0, height: int = 0) -> None:
        """Notify host when camera capture starts, changes resolution, or stops."""
        act = bool(active)
        req_w = max(0, int(width)) if act else 0
        req_h = max(0, int(height)) if act else 0
        emit = False
        with self._lock:
            if (act, req_w, req_h) != (self._active, self._requested_w, self._requested_h):
                self._active = act
                self._requested_w = req_w
                self._requested_h = req_h
                emit = True
            if not act:
                self._latest_frame = None
        if emit and self._on_camera_request is not None:
            self._on_camera_request(act, req_w, req_h)

    def ensure_started(self) -> None:
        with self._lock:
            already_active = self._active
        if not already_active:
            self.notify_request(True, self.src_width, self.src_height)

    def start(self) -> None:
        self.ensure_started()

    def stop(self) -> None:
        self.notify_request(False, 0, 0)

    def capture_image(self, width: int, height: int) -> Image.Image:
        """Return latest pushed RGB24 frame cropped/resized to target dimensions, or synthetic pattern."""
        frame: tuple[int, int, bytes] | None
        with self._lock:
            frame = self._latest_frame
            if frame is None:
                self._synth_seq += 1
                seq = self._synth_seq
            else:
                seq = 0
        if frame is None:
            return generate_synthetic_image(width, height, seq)
        fw, fh, raw = frame
        img = Image.frombytes("RGB", (fw, fh), raw)
        return _crop_and_resize(img, width, height)

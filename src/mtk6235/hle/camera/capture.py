from __future__ import annotations

import fcntl
import glob
import os
import shutil
import struct
import subprocess
import threading
import time
from collections import deque

from PIL import Image, ImageDraw

from .imaging import _crop_and_resize

_VIDIOC_QUERYCAP = 0x80685600
_V4L2_CAP_VIDEO_CAPTURE = 0x00000001
_V4L2_CAP_DEVICE_CAPS = 0x80000000

_DEFAULT_SRC_WIDTH = 640
_DEFAULT_SRC_HEIGHT = 480

# SMPTE-style color bars for animated synthetic test pattern fallback
_COLOR_BARS = (
    (220, 220, 220),
    (220, 220, 32),
    (32, 220, 220),
    (32, 200, 32),
    (220, 32, 220),
    (220, 32, 32),
    (32, 64, 220),
    (24, 24, 24),
)


def discover_v4l2_device(ffmpeg_bin: str = "ffmpeg") -> str | None:
    """Return the best V4L2 video capture device path (preferring physical cameras over loopback)."""
    if shutil.which(ffmpeg_bin) is None:
        return None
    candidates: list[tuple[int, int, str]] = []
    for path in glob.glob("/dev/video*"):
        suffix = path.removeprefix("/dev/video")
        idx = int(suffix) if suffix.isdigit() else 999
        fd: int | None = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            buf = bytearray(104)
            fcntl.ioctl(fd, _VIDIOC_QUERYCAP, buf)
            driver = bytes(buf[0:16]).split(b"\x00", 1)[0].decode("ascii", "ignore").lower()
            card = bytes(buf[16:48]).split(b"\x00", 1)[0].decode("ascii", "ignore").lower()
            caps, dev_caps = struct.unpack_from("<II", buf, 84)
            eff_caps = dev_caps if (caps & _V4L2_CAP_DEVICE_CAPS) else caps
            if not (eff_caps & _V4L2_CAP_VIDEO_CAPTURE):
                continue
            is_loopback = 1 if ("loopback" in driver or "loopback" in card) else 0
            candidates.append((is_loopback, idx, path))
        except OSError:
            continue
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]


class HostCameraSource:
    """Captures RGB24 frames from a V4L2 webcam via ffmpeg, with animated synthetic fallback."""

    def __init__(
        self,
        device: str | None = None,
        *,
        width: int = _DEFAULT_SRC_WIDTH,
        height: int = _DEFAULT_SRC_HEIGHT,
        ffmpeg_bin: str = "ffmpeg",
    ) -> None:
        self.device = device
        self.src_width = max(16, int(width))
        self.src_height = max(16, int(height))
        self.src_frame_bytes = self.src_width * self.src_height * 3
        self.ffmpeg_bin = ffmpeg_bin
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None
        self._latest_rgb: bytes | None = None
        self._running = False
        self._using_v4l2 = False
        self._synth_seq = 0
        self._last_attempt_ts = 0.0
        self.frames_captured = 0
        self.last_v4l2_error: str | None = None

    @property
    def is_live_v4l2(self) -> bool:
        return self._using_v4l2 and self._proc is not None and self._proc.poll() is None

    def _resolve_v4l2_device(self) -> str | None:
        dev = self.device
        if dev == "auto":
            dev = discover_v4l2_device(self.ffmpeg_bin)
        if (
            dev is not None
            and dev not in ("", "synthetic", "none")
            and os.path.exists(dev)
            and shutil.which(self.ffmpeg_bin) is not None
        ):
            return dev
        return None

    def _build_v4l2_cmds(self, dev: str) -> list[list[str]]:
        tail = [
            "-vf",
            f"scale={self.src_width}:{self.src_height}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        base = [self.ffmpeg_bin, "-nostdin", "-loglevel", "error", "-f", "v4l2"]
        return [
            base + ["-video_size", f"{self.src_width}x{self.src_height}", "-i", dev] + tail,
            base + ["-i", dev] + tail,
        ]

    def ensure_started(self) -> None:
        """Start capture if stopped or retry V4L2 if the capture subprocess exited."""
        with self._lock:
            running = self._running
            last_try = self._last_attempt_ts
        if not running:
            self.start()
            return
        if self._resolve_v4l2_device() is not None and not self.is_live_v4l2:
            if time.monotonic() - last_try >= 5.0:
                self.stop()
                self.start()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._running = True
            self._using_v4l2 = False
            self._last_attempt_ts = time.monotonic()

        dev = self._resolve_v4l2_device()
        if dev is None:
            return

        err_msgs: list[str] = []
        for cmd in self._build_v4l2_cmds(dev):
            if self._stop_event.is_set():
                return
            stderr_lines: deque[str] = deque(maxlen=8)
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as exc:
                err_msgs.append(str(exc))
                continue

            with self._lock:
                self._latest_rgb = None
                self._proc = proc
                self._using_v4l2 = True
            self._err_thread = threading.Thread(
                target=self._v4l2_stderr_loop,
                args=(proc, stderr_lines),
                name="host-v4l2-err",
                daemon=True,
            )
            self._err_thread.start()
            self._thread = threading.Thread(
                target=self._v4l2_reader_loop,
                args=(proc,),
                name="host-v4l2-camera",
                daemon=True,
            )
            self._thread.start()

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not self._stop_event.is_set():
                with self._lock:
                    if self._latest_rgb is not None:
                        print(f"[CAMERA] V4L2 live: {dev} ({self.src_width}x{self.src_height})")
                        self.last_v4l2_error = None
                        return
                if proc.poll() is not None:
                    break
                time.sleep(0.03)

            self._stop_proc()
            reason = " | ".join(stderr_lines).strip() or "no video frames within 3.0s"
            err_msgs.append(reason)

        self.last_v4l2_error = "; ".join(err_msgs)
        print(f"[CAMERA] V4L2 failed ({dev}): {self.last_v4l2_error}; falling back to synthetic")

    @staticmethod
    def _v4l2_stderr_loop(proc: subprocess.Popen[bytes], lines: deque[str]) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for raw in stderr:
                txt = raw.decode("utf-8", errors="replace").strip()
                if txt:
                    lines.append(txt)
        except (OSError, ValueError):
            pass

    def _v4l2_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while not self._stop_event.is_set():
                buf = bytearray()
                while len(buf) < self.src_frame_bytes and not self._stop_event.is_set():
                    chunk = stdout.read(self.src_frame_bytes - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                if len(buf) != self.src_frame_bytes:
                    break
                frame_bytes = bytes(buf)
                with self._lock:
                    self._latest_rgb = frame_bytes
                    self.frames_captured += 1
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                if self._proc is proc:
                    self._using_v4l2 = False
                    if not self._stop_event.is_set():
                        self._running = False

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            # Terminate the child process first so pipe readers observe clean EOF
            # instead of racing against stream.close() on Python 3.13 buffered readers.
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass
            cur = threading.current_thread()
            for attr in ("_thread", "_err_thread"):
                th = getattr(self, attr)
                setattr(self, attr, None)
                if th is not None and th is not cur and th.is_alive():
                    th.join(timeout=1.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        self._using_v4l2 = False

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        self._last_attempt_ts = 0.0
        self._stop_proc()
        with self._lock:
            self._latest_rgb = None

    def _generate_synthetic_image(self) -> Image.Image:
        self._synth_seq += 1
        seq = self._synth_seq
        w, h = self.src_width, self.src_height
        img = Image.new("RGB", (w, h), (16, 20, 28))
        draw = ImageDraw.Draw(img)
        bar_w = w // len(_COLOR_BARS)
        for idx, color in enumerate(_COLOR_BARS):
            x0 = idx * bar_w
            x1 = w if idx == len(_COLOR_BARS) - 1 else (idx + 1) * bar_w
            draw.rectangle([x0, 0, x1, int(h * 0.68)], fill=color)
        draw.rectangle([0, int(h * 0.68), w, h], fill=(28, 36, 48))
        cx = 80 + ((seq * 29) % max(1, w - 160))
        cy = 120 + ((seq * 17) % max(1, h - 240))
        draw.ellipse([cx - 38, cy - 38, cx + 38, cy + 38], outline=(255, 255, 255), fill=(40, 140, 255), width=4)
        draw.rectangle([24, 24, w - 24, h - 24], outline=(255, 220, 60), width=3)
        draw.line([(cx - 50, cy), (cx + 50, cy)], fill=(255, 255, 255), width=2)
        draw.line([(cx, cy - 50), (cx, cy + 50)], fill=(255, 255, 255), width=2)
        return img

    def capture_image(self, width: int, height: int) -> Image.Image:
        raw: bytes | None = None
        with self._lock:
            if self._using_v4l2 and self._latest_rgb is not None:
                raw = self._latest_rgb
        if raw is not None:
            img = Image.frombytes("RGB", (self.src_width, self.src_height), raw)
        else:
            img = self._generate_synthetic_image()
        return _crop_and_resize(img, width, height)

from __future__ import annotations

import array
from collections import OrderedDict
from functools import lru_cache
import hashlib
import io
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from typing import Callable

import pygame
from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_R0

from ..symbols import SymbolTable
from .hooks import HookManager

SAMPLE_RATE = 44_100
_CH_KEYTONE = 0
_CH_TONE = 1
_CH_VIDEO = 2
_CH_MEDIA = 3
_CH_BGM = 4
_CH_SFX0 = 5
_CH_SFX1 = 6
_CH_SND = 7
_NUM_CHANNELS = 8

_WAV_CACHE_MAX = 32
_wav_cache: OrderedDict[tuple[bytes, int, int], bytes] = OrderedDict()
_wav_cache_lock = threading.Lock()

# L1SP_Tones entry size in ARM C (uint16 freq1, freq2, on_ms, off_ms; int8 next_tone; pad)
_TONE_ENTRY_FMT = "<HHHHbB"
_TONE_ENTRY_SIZE = 10

_SOUNDFONT_CANDIDATES = (
    "/usr/share/soundfonts/FluidR3_GM.sf2",
    "/usr/share/soundfonts/FluidR3_GS.sf2",
    "/usr/share/sounds/sf2/FluidR3_GM.sf2",
    "/usr/share/sounds/sf2/default-GM.sf2",
    "/usr/share/soundfonts/default.sf2",
)

_NOTE_SEMITONES = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_IMY_REPEAT_RE = re.compile(r"\(([^()]*)\)@(\d+)")


def _append_dual_tone_samples(
    buf: array.array,
    freq1: int,
    freq2: int,
    duration_ms: int,
    gain: float,
    *,
    silence: bool = False,
) -> None:
    n_samples = max(1, int(SAMPLE_RATE * duration_ms / 1000))
    if silence or (freq1 <= 0 and freq2 <= 0) or gain <= 0.0:
        buf.extend([0] * (n_samples * 2))
        return

    freqs = [f for f in (freq1, freq2) if 20 <= f <= 20_000]
    if not freqs:
        buf.extend([0] * (n_samples * 2))
        return

    amp = min(1.0, max(0.0, gain)) * 32767.0 / len(freqs)
    ramp = min(n_samples // 4, int(SAMPLE_RATE * 0.003))
    w1 = 2.0 * math.pi * freqs[0] / SAMPLE_RATE
    w2 = (2.0 * math.pi * freqs[1] / SAMPLE_RATE) if len(freqs) > 1 else 0.0

    for i in range(n_samples):
        env = 1.0
        if ramp > 0:
            if i < ramp:
                env = 0.5 * (1.0 - math.cos(math.pi * i / ramp))
            elif i >= n_samples - ramp:
                env = 0.5 * (1.0 - math.cos(math.pi * (n_samples - 1 - i) / ramp))
        v = math.sin(w1 * i)
        if w2:
            v += math.sin(w2 * i)
        sample = max(-32767, min(32767, int(v * amp * env)))
        buf.append(sample)
        buf.append(sample)


@lru_cache(maxsize=128)
def synthesize_dual_tone(freq1: int, freq2: int, duration_ms: int, gain: float = 0.35) -> bytes:
    """Synthesize 44.1 kHz stereo 16-bit signed PCM for a single dual-frequency tone."""
    clamped_ms = min(max(duration_ms if duration_ms > 0 else 180, 10), 5000)
    buf = array.array("h")
    _append_dual_tone_samples(buf, freq1, freq2, clamped_ms, gain)
    return buf.tobytes()


def synthesize_tone_sequence(entries: list[tuple[int, int, int, int]], gain: float = 0.35) -> bytes:
    """Synthesize 44.1 kHz stereo 16-bit signed PCM from [(freq1, freq2, on_ms, off_ms), ...]."""
    buf = array.array("h")
    total_ms = 0
    for freq1, freq2, on_ms, off_ms in entries[:16]:
        if total_ms >= 2500:
            break
        if on_ms > 0:
            dur = min(on_ms, 2500 - total_ms)
            _append_dual_tone_samples(buf, freq1, freq2, dur, gain)
            total_ms += dur
        if off_ms > 0 and total_ms < 2500:
            gap = min(off_ms, 2500 - total_ms)
            _append_dual_tone_samples(buf, 0, 0, gap, gain, silence=True)
            total_ms += gap
    return buf.tobytes()


def _pcm_to_wav(pcm_bytes: bytes) -> bytes:
    """Wrap raw 44.1 kHz stereo 16-bit PCM into a RIFF/WAVE header."""
    data_size = len(pcm_bytes)
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        2,  # stereo
        SAMPLE_RATE,
        SAMPLE_RATE * 4,
        4,
        16,
        b"data",
        data_size,
    )
    return hdr + pcm_bytes


def _find_soundfont() -> str | None:
    for candidate in _SOUNDFONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _decode_midi_to_wav(raw_bytes: bytes) -> bytes | None:
    """Render SMF MIDI (`MThd`) bytes to 44.1 kHz stereo WAV using FluidSynth."""
    fluidsynth = shutil.which("fluidsynth")
    soundfont = _find_soundfont()
    if fluidsynth is None or soundfont is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            in_mid = Path(tmpdir) / "in.mid"
            out_wav = Path(tmpdir) / "out.wav"
            in_mid.write_bytes(raw_bytes)
            res = subprocess.run(
                [fluidsynth, "-ni", "-q", "-F", str(out_wav), "-r", str(SAMPLE_RATE), soundfont, str(in_mid)],
                capture_output=True,
                check=False,
                timeout=15,
            )
            if res.returncode != 0 or not out_wav.is_file():
                return None
            wav = out_wav.read_bytes()
    except Exception:
        return None
    if len(wav) <= 44 or wav[:4] != b"RIFF":
        return None
    return wav


def _unfold_imelody_headers(text: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    last_key: str | None = None
    for line in text.splitlines():
        if line.startswith((" ", "\t")) and last_key is not None:
            headers[last_key] += line.strip()
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        last_key = key.strip().upper()
        headers[last_key] = val.strip()
    return headers


def _expand_imelody_repeats(melody: str) -> str:
    expanded = melody
    for _ in range(4):
        new_str = _IMY_REPEAT_RE.sub(
            lambda m: m.group(1) * (2 if int(m.group(2)) == 0 else min(int(m.group(2)), 4)),
            expanded,
        )
        if new_str == expanded:
            break
        expanded = new_str
    return expanded


def synthesize_imelody_to_wav(raw_bytes: bytes, gain: float = 0.45) -> bytes | None:
    """Parse iMelody (`BEGIN:IMELODY`) text and synthesize 44.1 kHz stereo WAV."""
    try:
        text = raw_bytes.decode("ascii", errors="ignore")
    except Exception:
        return None
    headers = _unfold_imelody_headers(text)
    melody = headers.get("MELODY", "")
    if not melody:
        return None
    try:
        beat = int(headers.get("BEAT", "120"))
    except ValueError:
        beat = 120
    beat = min(max(beat, 25), 900)
    quarter_ms = 60_000.0 / beat

    melody = _expand_imelody_repeats(melody)
    buf = array.array("h")
    total_ms = 0
    note_count = 0
    i = 0
    n = len(melody)

    while i < n and total_ms < 10_000:
        ch = melody[i]
        if ch.isspace() or ch in "()@":
            i += 1
            continue

        low = melody[i:].lower()
        hw_match = False
        for token in ("ledon", "ledoff", "vibeon", "vibeoff", "backon", "backoff"):
            if low.startswith(token):
                i += len(token)
                hw_match = True
                break
        if hw_match:
            continue

        if ch in ("V", "v"):
            i += 1
            if i < n and melody[i] in "+-":
                i += 1
            else:
                while i < n and melody[i].isdigit():
                    i += 1
            continue

        octave = 4
        if ch == "*" and i + 1 < n and melody[i + 1].isdigit():
            octave = int(melody[i + 1])
            i += 2
            if i >= n:
                break
            ch = melody[i]

        accidental = 0
        if ch == "#":
            accidental = 1
            i += 1
        elif ch == "&":
            accidental = -1
            i += 1
        if i >= n:
            break

        note_ch = melody[i].lower()
        if note_ch not in _NOTE_SEMITONES and note_ch != "r":
            i += 1
            continue
        i += 1

        dur_digit = 2
        if i < n and "0" <= melody[i] <= "5":
            dur_digit = int(melody[i])
            i += 1

        dur_ms = quarter_ms * (2.0 ** (2 - dur_digit))
        if i < n and melody[i] in ".:;":
            mod = melody[i]
            i += 1
            if mod == ".":
                dur_ms *= 1.5
            elif mod == ":":
                dur_ms *= 1.75
            elif mod == ";":
                dur_ms *= 2.0 / 3.0

        step_ms = min(max(int(round(dur_ms)), 10), 10_000 - total_ms)
        if note_ch == "r":
            _append_dual_tone_samples(buf, 0, 0, step_ms, gain, silence=True)
        else:
            midi_note = 12 * (octave + 1) + _NOTE_SEMITONES[note_ch] + accidental
            freq = int(round(440.0 * (2.0 ** ((midi_note - 69) / 12.0))))
            _append_dual_tone_samples(buf, freq, 0, step_ms, gain)
            note_count += 1
        total_ms += step_ms

    if note_count == 0 or not buf:
        return None
    return _pcm_to_wav(buf.tobytes())


def _decode_ffmpeg_to_wav(raw_bytes: bytes, *, start_ms: int = 0, end_ms: int = 0) -> bytes | None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    # Seekable temp file ensures MP4/M4A/3GP containers with trailing moov atoms decode cleanly.
    try:
        with tempfile.NamedTemporaryFile(suffix=".media") as tmp:
            tmp.write(raw_bytes)
            tmp.flush()
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", tmp.name]
            if start_ms > 0:
                cmd.extend(["-ss", f"{start_ms / 1000.0:.3f}"])
            if end_ms > start_ms:
                cmd.extend(["-t", f"{(end_ms - start_ms) / 1000.0:.3f}"])
            cmd.extend(["-vn", "-f", "wav", "-ar", str(SAMPLE_RATE), "-ac", "2", "pipe:1"])
            res = subprocess.run(cmd, capture_output=True, check=False, timeout=15)
    except Exception:
        return None
    if res.returncode != 0 or len(res.stdout) <= 44 or res.stdout.endswith(b"data\x00\x00\x00\x00"):
        return None
    return res.stdout


def decode_media_to_wav(
    raw_bytes: bytes,
    *,
    start_ms: int = 0,
    end_ms: int = 0,
) -> bytes | None:
    """Decode audio bytes (WAV, SMF MIDI, iMelody, MP3, M4A, MP4, AMR, AAC) to 44.1 kHz WAV."""
    if not raw_bytes:
        return None

    key = (hashlib.sha256(raw_bytes).digest(), start_ms, end_ms)
    with _wav_cache_lock:
        cached = _wav_cache.get(key)
        if cached is not None:
            _wav_cache.move_to_end(key)
            return cached

    wav: bytes | None
    if start_ms == 0 and end_ms == 0 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        wav = raw_bytes
    elif raw_bytes[:4] == b"MThd":
        wav = _decode_midi_to_wav(raw_bytes)
    elif b"BEGIN:IMELODY" in raw_bytes[:64].upper():
        wav = synthesize_imelody_to_wav(raw_bytes)
    else:
        wav = _decode_ffmpeg_to_wav(raw_bytes, start_ms=start_ms, end_ms=end_ms)

    if wav is not None:
        with _wav_cache_lock:
            _wav_cache[key] = wav
            _wav_cache.move_to_end(key)
            while len(_wav_cache) > _WAV_CACHE_MAX:
                _wav_cache.popitem(last=False)
    return wav


def _play_style_loops(play_style: int) -> int:
    """Convert MTK DEVICE_AUDIO_PLAY_STYLE to pygame loops (-1 = infinite, 0 = once)."""
    # Disassembly of aud_melody_play_style_convert (0x1aac3c): 0=CRESCENDO, 1=INFINITE repeat; 2=ONCE.
    return -1 if play_style in (0, 1) else 0


def _repeats_to_loops(repeats: int) -> int:
    """Convert MMA/SND repeat count (0 = infinite, 1 = once, N > 1 = N times) to pygame loops."""
    if repeats <= 0:
        return -1
    if repeats == 1:
        return 0
    return repeats - 1


class HostAudioBackend:
    """Thread-safe lazy Pygame mixer backend with dedicated tone/video/media/game channels."""

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = enabled
        self._lock = threading.Lock()
        self._mixer_ready = False
        self._mixer_failed = False
        self._channels: dict[int, pygame.mixer.Channel] = {}
        self._channel_gen: dict[int, int] = {idx: 0 for idx in range(_NUM_CHANNELS)}

    def _ensure_mixer(self) -> bool:
        if not self.enabled or self._mixer_failed:
            return False
        if self._mixer_ready:
            return True
        try:
            if pygame.mixer.get_init() is None:
                pygame.mixer.init(frequency=SAMPLE_RATE, size=-16, channels=2, buffer=512)
            pygame.mixer.set_num_channels(_NUM_CHANNELS)
            for idx in range(_NUM_CHANNELS):
                self._channels[idx] = pygame.mixer.Channel(idx)
            self._mixer_ready = True
            return True
        except Exception:
            self._mixer_failed = True
            return False

    def play_pcm(self, channel_idx: int, pcm_bytes: bytes, *, volume: float = 0.5, loops: int = 0) -> None:
        if not pcm_bytes:
            return
        wav = _pcm_to_wav(pcm_bytes)
        with self._lock:
            if not self._ensure_mixer():
                return
            self._channel_gen[channel_idx] = self._channel_gen.get(channel_idx, 0) + 1
            ch = self._channels[channel_idx]
            snd = pygame.mixer.Sound(file=io.BytesIO(wav))
            snd.set_volume(max(0.0, min(1.0, volume)))
            ch.play(snd, loops=loops)

    def play_media_bytes_async(
        self,
        channel_idx: int,
        raw_bytes: bytes,
        *,
        volume: float = 0.8,
        start_ms: int = 0,
        end_ms: int = 0,
        loops: int = 0,
        loop: bool | None = None,
    ) -> None:
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        with self._lock:
            if not self._ensure_mixer():
                return
            gen = self._channel_gen.get(channel_idx, 0) + 1
            self._channel_gen[channel_idx] = gen

        def _worker() -> None:
            wav = decode_media_to_wav(raw_bytes, start_ms=start_ms, end_ms=end_ms)
            if wav is None:
                return
            with self._lock:
                if not self._mixer_ready or self._channel_gen.get(channel_idx) != gen:
                    return
                ch = self._channels.get(channel_idx)
                if ch is None:
                    return
                snd = pygame.mixer.Sound(file=io.BytesIO(wav))
                snd.set_volume(max(0.0, min(1.0, volume)))
                ch.play(snd, loops=effective_loops)

        threading.Thread(target=_worker, daemon=True).start()

    def pause_channel(self, channel_idx: int) -> None:
        with self._lock:
            ch = self._channels.get(channel_idx)
            if ch is not None and self._mixer_ready:
                try:
                    ch.pause()
                except Exception:
                    pass

    def unpause_channel(self, channel_idx: int) -> None:
        with self._lock:
            ch = self._channels.get(channel_idx)
            if ch is not None and self._mixer_ready:
                try:
                    ch.unpause()
                except Exception:
                    pass

    def stop_channel(self, channel_idx: int) -> None:
        with self._lock:
            self._channel_gen[channel_idx] = self._channel_gen.get(channel_idx, 0) + 1
            ch = self._channels.get(channel_idx)
            if ch is not None and self._mixer_ready:
                try:
                    ch.stop()
                except Exception:
                    pass

    def shutdown(self) -> None:
        with self._lock:
            for idx in list(self._channel_gen):
                self._channel_gen[idx] += 1
            if self._mixer_ready:
                try:
                    pygame.mixer.stop()
                except Exception:
                    pass
                self._channels.clear()
                self._mixer_ready = False


class AudioController:
    """Coordinates MTK L1Audio tone synthesis and MAUI MDI/MED media, MMA, and video audio."""

    def __init__(
        self,
        read_guest_file: Callable[[str], bytes | None] | None,
        *,
        enable_audio: bool = False,
    ) -> None:
        self._read_guest_file = read_guest_file
        self.backend = HostAudioBackend(enabled=enable_audio)
        self.keytone_volume = 0.45
        self.tone_volume = 0.55
        self.media_volume = 0.85
        self.pending_video_path: str | None = None
        self.events: list[str] = []
        self._last_media_sig: tuple[bytes, int, int] | None = None
        self._last_media_ts: float = 0.0
        self._pending_mma_open: list[tuple[bytes, int]] = []
        self._mma_handles: dict[int, tuple[bytes, int]] = {}
        self._mma_channels: dict[int, int] = {}
        self._sfx_toggle: int = 0

    def _play_dedup_media(self, raw: bytes, *, start_ms: int = 0, end_ms: int = 0, loops: int = 0) -> None:
        if not self.backend.enabled or not raw:
            return
        sig = (hashlib.sha256(raw).digest(), start_ms, end_ms)
        now = time.monotonic()
        if sig == self._last_media_sig and (now - self._last_media_ts) < 0.5:
            return
        self._last_media_sig = sig
        self._last_media_ts = now
        self.backend.play_media_bytes_async(
            _CH_MEDIA,
            raw,
            volume=self.media_volume,
            start_ms=start_ms,
            end_ms=end_ms,
            loops=loops,
        )

    def play_keytone(self, freq1: int, freq2: int, duration_ms: int) -> None:
        self.events.append(f"KT_Play({freq1},{freq2},{duration_ms})")
        if self.backend.enabled:
            pcm = synthesize_dual_tone(freq1, freq2, duration_ms or 120, gain=0.4)
            self.backend.play_pcm(_CH_KEYTONE, pcm, volume=self.keytone_volume)

    def stop_keytone(self) -> None:
        self.events.append("KT_Stop")
        self.backend.stop_channel(_CH_KEYTONE)

    def play_tone_sequence(self, entries: list[tuple[int, int, int, int]]) -> None:
        self.events.append(f"TONE_Play({len(entries)})")
        if self.backend.enabled and entries:
            pcm = synthesize_tone_sequence(entries, gain=0.45)
            self.backend.play_pcm(_CH_TONE, pcm, volume=self.tone_volume)

    def stop_tone(self) -> None:
        self.events.append("TONE_Stop")
        self.backend.stop_channel(_CH_TONE)

    def play_video_audio(self, guest_path: str | None) -> None:
        path = guest_path or self.pending_video_path
        if not path:
            return
        self.events.append(f"VIDEO_Play({path})")
        if not self.backend.enabled or self._read_guest_file is None:
            return
        raw = self._read_guest_file(path)
        if raw:
            self.backend.play_media_bytes_async(_CH_VIDEO, raw, volume=self.media_volume)

    def stop_video_audio(self) -> None:
        self.events.append("VIDEO_Stop")
        self.backend.stop_channel(_CH_VIDEO)

    def play_media_file(
        self,
        guest_path: str,
        *,
        start_offset: int = 0,
        end_offset: int = 0,
        loops: int = 0,
        loop: bool | None = None,
    ) -> None:
        self.events.append(f"MEDIA_PlayFile({guest_path},{start_offset},{end_offset})")
        if not self.backend.enabled or self._read_guest_file is None:
            return
        raw = self._read_guest_file(guest_path)
        if not raw:
            return
        start_ms = max(0, int(start_offset))
        end_ms = max(0, int(end_offset))
        if end_ms > 0 and end_ms <= start_ms:
            end_ms = 0
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        self._play_dedup_media(raw, start_ms=start_ms, end_ms=end_ms, loops=effective_loops)

    def play_media_buffer(self, data: bytes, *, loops: int = 0, loop: bool | None = None) -> None:
        self.events.append(f"MEDIA_PlayBuffer({len(data)})")
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        self._play_dedup_media(data, loops=effective_loops)

    def pause_media(self) -> None:
        self.events.append("MEDIA_Pause")
        self.backend.pause_channel(_CH_MEDIA)

    def resume_media(self) -> None:
        self.events.append("MEDIA_Resume")
        self.backend.unpause_channel(_CH_MEDIA)

    def stop_media(self, *, stop_all: bool = False) -> None:
        self.events.append("MEDIA_StopAll" if stop_all else "MEDIA_Stop")
        self._last_media_sig = None
        self.backend.stop_channel(_CH_MEDIA)
        if stop_all:
            self.backend.stop_channel(_CH_KEYTONE)
            self.backend.stop_channel(_CH_TONE)
            self.backend.stop_channel(_CH_BGM)
            self.backend.stop_channel(_CH_SFX0)
            self.backend.stop_channel(_CH_SFX1)
            self.backend.stop_channel(_CH_SND)
            self._mma_channels.clear()

    def prepare_mma_open(self, data: bytes, repeats: int) -> None:
        self._pending_mma_open.append((data, repeats))

    def finish_mma_open(self, handle: int) -> None:
        if not self._pending_mma_open:
            return
        data, repeats = self._pending_mma_open.pop()
        if handle != 0:
            self._mma_handles[handle] = (data, repeats)
            self.events.append(f"MMA_Open(0x{handle:x},{len(data)},rep={repeats})")

    def play_mma(self, handle: int) -> None:
        entry = self._mma_handles.get(handle)
        if entry is None:
            return
        data, repeats = entry
        self.events.append(f"MMA_Play(0x{handle:x},{len(data)},rep={repeats})")
        if repeats <= 0:
            ch = _CH_BGM
        else:
            ch = _CH_SFX0 if (self._sfx_toggle & 1) == 0 else _CH_SFX1
            self._sfx_toggle += 1
        self._mma_channels[handle] = ch
        if self.backend.enabled and data:
            self.backend.play_media_bytes_async(
                ch,
                data,
                volume=self.media_volume,
                loops=_repeats_to_loops(repeats),
            )

    def stop_mma(self, handle: int) -> None:
        self.events.append(f"MMA_Stop(0x{handle:x})")
        ch = self._mma_channels.pop(handle, None)
        if ch is not None:
            self.backend.stop_channel(ch)

    def close_mma(self, handle: int) -> None:
        ch = self._mma_channels.pop(handle, None)
        if ch is not None:
            self.backend.stop_channel(ch)
        self._mma_handles.pop(handle, None)
        self.events.append(f"MMA_Close(0x{handle:x})")

    def close_all_mma(self) -> None:
        self.backend.stop_channel(_CH_BGM)
        self.backend.stop_channel(_CH_SFX0)
        self.backend.stop_channel(_CH_SFX1)
        self._mma_channels.clear()
        self._mma_handles.clear()
        self.events.append("MMA_CloseAll")

    def play_snd_buffer(self, data: bytes, repeats: int) -> None:
        self.events.append(f"SND_PlayBuffer({len(data)},rep={repeats})")
        if self.backend.enabled and data:
            self.backend.play_media_bytes_async(
                _CH_SND,
                data,
                volume=self.media_volume,
                loops=_repeats_to_loops(repeats),
            )

    def play_snd_file(self, guest_path: str, repeats: int) -> None:
        self.events.append(f"SND_PlayFile({guest_path},rep={repeats})")
        if not self.backend.enabled or self._read_guest_file is None:
            return
        raw = self._read_guest_file(guest_path)
        if raw:
            self.backend.play_media_bytes_async(
                _CH_SND,
                raw,
                volume=self.media_volume,
                loops=_repeats_to_loops(repeats),
            )

    def stop_snd(self) -> None:
        self.events.append("SND_Stop")
        self.backend.stop_channel(_CH_SND)

    def shutdown(self) -> None:
        self.backend.shutdown()


def _read_guest_wstr(uc: Uc, ptr: int, max_chars: int = 260) -> str:
    if ptr == 0:
        return ""
    try:
        raw = bytes(uc.mem_read(ptr, max_chars * 2))
    except Exception:
        return ""
    # Ensure NUL sits on an even 2-byte UTF-16 boundary
    pos = 0
    while pos + 1 < len(raw):
        if raw[pos] == 0 and raw[pos + 1] == 0:
            raw = raw[:pos]
            break
        pos += 2
    return raw.decode("utf-16le", errors="ignore")


def _read_guest_buf(uc: Uc, ptr: int, length: int) -> bytes | None:
    if ptr == 0 or not (0 < length <= 16 * 1024 * 1024):
        return None
    try:
        return bytes(uc.mem_read(ptr, length))
    except Exception:
        return None


def _signed_i16(val: int) -> int:
    val &= 0xFFFF
    return val - 0x10000 if val >= 0x8000 else val


def _read_tone_entries(uc: Uc, ptr: int) -> list[tuple[int, int, int, int]]:
    if ptr == 0:
        return []
    entries: list[tuple[int, int, int, int]] = []
    seen_idx: set[int] = set()
    idx = 0
    while len(entries) < 16 and idx not in seen_idx:
        seen_idx.add(idx)
        try:
            raw = bytes(uc.mem_read(ptr + idx * _TONE_ENTRY_SIZE, _TONE_ENTRY_SIZE))
        except Exception:
            break
        f1, f2, on_ms, off_ms, next_idx, _pad = struct.unpack(_TONE_ENTRY_FMT, raw)
        entries.append((f1, f2, on_ms, off_ms))
        if next_idx <= 0 or next_idx == idx:
            break
        idx = next_idx
    return entries


def install_audio_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    read_guest_file: Callable[[str], bytes | None] | None,
    *,
    enable_audio: bool = False,
) -> AudioController:
    """Install HLE KeyTone/Tone traps and passthrough media/MMA/video audio observers."""
    ctrl = AudioController(read_guest_file, enable_audio=enable_audio)

    def _reg_hle(name: str, cb) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.register(name, sym.addr, cb, thumb=(sym.kind == "T"))

    def _patch(name: str, retval: int | None) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.patch_return(name, sym.addr, retval=retval, thumb=(sym.kind == "T"))

    def _reg_pass(name: str, cb) -> None:
        sym = syms.get_symbol(name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.register(name, sym.addr, cb, thumb=(sym.kind == "T"), passthrough=True)

    # Replace KT_*/TONE_* DSP spin-waits so KT_StopAndWait/TONE_StopAndWait never assert.
    _reg_hle("KT_Play", lambda uc, _a: ctrl.play_keytone(*hooks.read_args4(uc)[:3]))
    _reg_hle("KT_Stop", lambda _uc, _a: ctrl.stop_keytone())
    _reg_hle("KT_StopAndWait", lambda _uc, _a: ctrl.stop_keytone())
    _patch("KT_IsPlayable", 1)

    def _kt_set_vol(uc: Uc, _a: int) -> None:
        vol, *_ = hooks.read_args4(uc)
        ctrl.keytone_volume = min(1.0, max(0.05, ((vol >> 4) & 0xF) / 15.0 or 0.45))

    def _kt_set_amp(uc: Uc, _a: int) -> None:
        amp, *_ = hooks.read_args4(uc)
        if amp > 0:
            ctrl.keytone_volume = min(1.0, max(0.05, (amp & 0xFFFF) / 32768.0))

    _reg_hle("KT_SetOutputVolume", _kt_set_vol)
    _reg_hle("KT_SetAmplitude", _kt_set_amp)

    _reg_hle("TONE_Play", lambda uc, _a: ctrl.play_tone_sequence(_read_tone_entries(uc, hooks.read_args4(uc)[0])))
    _reg_hle("TONE_Stop", lambda _uc, _a: ctrl.stop_tone())
    _reg_hle("TONE_StopAndWait", lambda _uc, _a: ctrl.stop_tone())

    def _tone_set_vol(uc: Uc, _a: int) -> None:
        vol, *_ = hooks.read_args4(uc)
        ctrl.tone_volume = min(1.0, max(0.05, ((vol >> 4) & 0xF) / 15.0 or 0.55))

    _reg_hle("TONE_SetOutputVolume", _tone_set_vol)

    # Passthrough BKPT observers for video audio
    def _on_video_open(uc: Uc, _a: int) -> None:
        ptr, *_ = hooks.read_args4(uc)
        path = _read_guest_wstr(uc, ptr)
        if path:
            ctrl.pending_video_path = path

    _reg_pass("mdi_video_ply_open_clip_file", _on_video_open)
    _reg_pass("mdi_video_ply_open_file", _on_video_open)
    _reg_pass("mdi_video_ply_play", lambda _uc, _a: ctrl.play_video_audio(None))
    _reg_pass("mdi_video_ply_stop", lambda _uc, _a: ctrl.stop_video_audio())
    _reg_pass("mdi_video_ply_close_file", lambda _uc, _a: ctrl.stop_video_audio())
    _reg_pass("mdi_video_ply_close_clip_file", lambda _uc, _a: ctrl.stop_video_audio())

    # Single-funnel file playback (covers play_file, play_file_with_vol_path, alarm, select_file_ring)
    def _on_audio_play_portion(uc: Uc, _a: int) -> None:
        ptr, start_off, end_off, play_style = hooks.read_args4(uc)
        path = _read_guest_wstr(uc, ptr)
        if path:
            ctrl.play_media_file(
                path,
                start_offset=start_off,
                end_offset=end_off,
                loops=_play_style_loops(play_style),
            )

    _reg_pass("mdi_audio_play_file_portion_with_vol_path", _on_audio_play_portion)

    # MED-level stream/ID/ringtone/melody dispatchers (covers mdi_audio_play_id* and play_string*)
    def _on_med_play_stream(uc: Uc, _a: int) -> None:
        ptr, length, play_style, _ = hooks.read_args4(uc)
        data = _read_guest_buf(uc, ptr, length)
        if data is not None:
            ctrl.play_media_buffer(data, loops=_play_style_loops(play_style))

    _reg_pass("aud_media_play_byte_stream", _on_med_play_stream)
    _reg_pass("aud_melody_play_smf", _on_med_play_stream)
    _reg_pass("aud_melody_play_imy", _on_med_play_stream)

    _reg_pass("mdi_audio_stop_file", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("mdi_audio_stop_string", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("mdi_audio_stop_id", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("aud_media_stop_req_hdlr", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("mdi_audio_stop_all", lambda _uc, _a: ctrl.stop_media(stop_all=True))
    _reg_pass("mdi_audio_pause", lambda _uc, _a: ctrl.pause_media())
    _reg_pass("mdi_audio_resume", lambda _uc, _a: ctrl.resume_media())

    # MMA multi-channel game/Java audio
    def _on_mma_open_string(uc: Uc, _a: int) -> None:
        ptr, length, _mdi_type, repeats = hooks.read_args4(uc)
        data = _read_guest_buf(uc, ptr, length)
        if data is not None:
            ctrl.prepare_mma_open(data, repeats & 0xFFFF)

    _reg_pass("mdi_audio_mma_open_string", _on_mma_open_string)
    mma_open_sym = syms.get_symbol("mdi_audio_mma_open_string")
    if mma_open_sym is not None:
        exit_addr = (mma_open_sym.addr & ~1) + 0x58
        if (
            not hooks.is_handled(exit_addr)
            and struct.unpack("<H", bytes(hooks.uc.mem_read(exit_addr, 2)))[0] == 0xB00F
        ):
            hooks.register(
                "mdi_audio_mma_open_string.exit",
                exit_addr,
                lambda uc, _a: ctrl.finish_mma_open(uc.reg_read(UC_ARM_REG_R0)),
                thumb=True,
                passthrough=True,
            )

    _reg_pass("mdi_audio_mma_play", lambda uc, _a: ctrl.play_mma(hooks.read_args4(uc)[0]))
    _reg_pass("mdi_audio_mma_stop", lambda uc, _a: ctrl.stop_mma(hooks.read_args4(uc)[0]))
    _reg_pass("mdi_audio_mma_close", lambda uc, _a: ctrl.close_mma(hooks.read_args4(uc)[0]))
    _reg_pass("mdi_audio_mma_close_all", lambda _uc, _a: ctrl.close_all_mma())

    # Background SND audio
    def _on_snd_play_string(uc: Uc, _a: int) -> None:
        ptr, length, repeats, _ = hooks.read_args4(uc)
        data = _read_guest_buf(uc, ptr, length)
        if data is not None:
            ctrl.play_snd_buffer(data, _signed_i16(repeats))

    def _on_snd_play_file(uc: Uc, _a: int) -> None:
        ptr, repeats, *_ = hooks.read_args4(uc)
        path = _read_guest_wstr(uc, ptr)
        if path:
            ctrl.play_snd_file(path, _signed_i16(repeats))

    _reg_pass("mdi_audio_snd_play_string_with_vol_path", _on_snd_play_string)
    _reg_pass("mdi_audio_snd_play_file_with_vol_path", _on_snd_play_file)
    _reg_pass("mdi_audio_snd_stop", lambda _uc, _a: ctrl.stop_snd())

    return ctrl

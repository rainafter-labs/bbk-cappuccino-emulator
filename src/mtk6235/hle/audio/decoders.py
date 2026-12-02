from __future__ import annotations

import hashlib
import io
import subprocess
import tempfile
import threading
import wave
from collections import OrderedDict
from pathlib import Path

from ...platform import (
    WINDOWS_FFMPEG_DIRS,
    WINDOWS_FLUIDSYNTH_DIRS,
    expand_env_and_user,
    resolve_binary,
    soundfont_search_paths,
    subprocess_kwargs,
)
from .synth import SAMPLE_RATE, synthesize_imelody_to_wav

_WAV_CACHE_MAX = 32
_wav_cache: OrderedDict[tuple[bytes, int, int, int, str], bytes] = OrderedDict()
_wav_cache_lock = threading.Lock()


def _find_soundfont(
    soundfont_path: str | Path | None = None,
    *,
    fluidsynth_exe: str | Path | None = None,
) -> str | None:
    if soundfont_path is not None:
        p = Path(expand_env_and_user(soundfont_path))
        if p.is_file():
            return str(p)
        return None
    for candidate in soundfont_search_paths(fluidsynth_exe=fluidsynth_exe):
        if candidate.is_file():
            return str(candidate)
    return None


def _decode_midi_to_wav(
    raw_bytes: bytes,
    *,
    sample_rate: int = SAMPLE_RATE,
    soundfont_path: str | Path | None = None,
    fluidsynth_bin: str = "fluidsynth",
) -> bytes | None:
    """Render SMF MIDI (`MThd`) bytes to stereo WAV using FluidSynth."""
    fluidsynth = resolve_binary(fluidsynth_bin, platform_paths=WINDOWS_FLUIDSYNTH_DIRS)
    soundfont = _find_soundfont(soundfont_path, fluidsynth_exe=fluidsynth)
    if fluidsynth is None or soundfont is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            in_mid = Path(tmpdir) / "in.mid"
            out_wav = Path(tmpdir) / "out.wav"
            in_mid.write_bytes(raw_bytes)
            res = subprocess.run(
                [fluidsynth, "-ni", "-q", "-F", str(out_wav), "-r", str(sample_rate), soundfont, str(in_mid)],
                capture_output=True,
                check=False,
                timeout=15,
                **subprocess_kwargs(),
            )
            if res.returncode != 0 or not out_wav.is_file():
                return None
            wav = out_wav.read_bytes()
    except Exception:
        return None
    if len(wav) <= 44 or wav[:4] != b"RIFF":
        return None
    return wav


def _slice_pcm_wav(
    raw_bytes: bytes,
    *,
    start_ms: int = 0,
    end_ms: int = 0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes | None:
    """Slice an uncompressed PCM WAV at the target sample rate without external tools."""
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            if wf.getcomptype() != "NONE" or wf.getframerate() != sample_rate:
                return None
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            if nchannels <= 0 or sampwidth <= 0:
                return None
            n_frames = wf.getnframes()
            start_frame = min(n_frames, max(0, int(round(start_ms * sample_rate / 1000.0))))
            if end_ms > start_ms:
                end_frame = min(n_frames, max(start_frame, int(round(end_ms * sample_rate / 1000.0))))
            else:
                end_frame = n_frames
            wf.setpos(start_frame)
            pcm = wf.readframes(end_frame - start_frame)
            if not pcm:
                return None
            out_buf = io.BytesIO()
            with wave.open(out_buf, "wb") as out_wf:
                out_wf.setnchannels(nchannels)
                out_wf.setsampwidth(sampwidth)
                out_wf.setframerate(sample_rate)
                out_wf.writeframes(pcm)
            return out_buf.getvalue()
    except (wave.Error, EOFError, ValueError):
        return None


def _decode_ffmpeg_to_wav(
    raw_bytes: bytes,
    *,
    start_ms: int = 0,
    end_ms: int = 0,
    sample_rate: int = SAMPLE_RATE,
    ffmpeg_bin: str = "ffmpeg",
) -> bytes | None:
    ffmpeg = resolve_binary(ffmpeg_bin, platform_paths=WINDOWS_FFMPEG_DIRS)
    if ffmpeg is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            in_media = Path(tmpdir) / "in.media"
            in_media.write_bytes(raw_bytes)
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(in_media)]
            if start_ms > 0:
                cmd.extend(["-ss", f"{start_ms / 1000.0:.3f}"])
            if end_ms > start_ms:
                cmd.extend(["-t", f"{(end_ms - start_ms) / 1000.0:.3f}"])
            cmd.extend(["-vn", "-f", "wav", "-ar", str(sample_rate), "-ac", "2", "pipe:1"])
            res = subprocess.run(
                cmd,
                capture_output=True,
                check=False,
                timeout=15,
                **subprocess_kwargs(),
            )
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
    sample_rate: int = SAMPLE_RATE,
    soundfont_path: str | Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
    fluidsynth_bin: str = "fluidsynth",
) -> bytes | None:
    """Decode audio bytes (WAV, SMF MIDI, iMelody, MP3, M4A, MP4, AMR, AAC) to WAV."""
    if not raw_bytes:
        return None

    sf_key = str(soundfont_path or "")
    key = (hashlib.sha256(raw_bytes).digest(), start_ms, end_ms, sample_rate, sf_key)
    with _wav_cache_lock:
        cached = _wav_cache.get(key)
        if cached is not None:
            _wav_cache.move_to_end(key)
            return cached

    wav: bytes | None
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        if start_ms == 0 and end_ms == 0:
            wav = raw_bytes
        else:
            wav = _slice_pcm_wav(
                raw_bytes,
                start_ms=start_ms,
                end_ms=end_ms,
                sample_rate=sample_rate,
            )
            if wav is None:
                wav = _decode_ffmpeg_to_wav(
                    raw_bytes,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    sample_rate=sample_rate,
                    ffmpeg_bin=ffmpeg_bin,
                )
    elif raw_bytes[:4] == b"MThd":
        wav = _decode_midi_to_wav(
            raw_bytes,
            sample_rate=sample_rate,
            soundfont_path=soundfont_path,
            fluidsynth_bin=fluidsynth_bin,
        )
    elif b"BEGIN:IMELODY" in raw_bytes[:64].upper():
        wav = synthesize_imelody_to_wav(raw_bytes, sample_rate=sample_rate)
    else:
        wav = _decode_ffmpeg_to_wav(
            raw_bytes,
            start_ms=start_ms,
            end_ms=end_ms,
            sample_rate=sample_rate,
            ffmpeg_bin=ffmpeg_bin,
        )

    if wav is not None:
        with _wav_cache_lock:
            _wav_cache[key] = wav
            _wav_cache.move_to_end(key)
            while len(_wav_cache) > _WAV_CACHE_MAX:
                _wav_cache.popitem(last=False)
    return wav

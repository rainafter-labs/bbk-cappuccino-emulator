from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path

from .synth import SAMPLE_RATE, synthesize_imelody_to_wav

_WAV_CACHE_MAX = 32
_wav_cache: OrderedDict[tuple[bytes, int, int, int, str], bytes] = OrderedDict()
_wav_cache_lock = threading.Lock()

_SOUNDFONT_CANDIDATES = (
    "/usr/share/soundfonts/FluidR3_GM.sf2",
    "/usr/share/soundfonts/FluidR3_GS.sf2",
    "/usr/share/sounds/sf2/FluidR3_GM.sf2",
    "/usr/share/sounds/sf2/default-GM.sf2",
    "/usr/share/soundfonts/default.sf2",
)


def _find_soundfont(soundfont_path: str | Path | None = None) -> str | None:
    if soundfont_path is not None:
        p = Path(soundfont_path)
        if p.is_file():
            return str(p)
        return None
    for candidate in _SOUNDFONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _decode_midi_to_wav(
    raw_bytes: bytes,
    *,
    sample_rate: int = SAMPLE_RATE,
    soundfont_path: str | Path | None = None,
    fluidsynth_bin: str = "fluidsynth",
) -> bytes | None:
    """Render SMF MIDI (`MThd`) bytes to stereo WAV using FluidSynth."""
    fluidsynth = shutil.which(fluidsynth_bin)
    soundfont = _find_soundfont(soundfont_path)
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
            )
            if res.returncode != 0 or not out_wav.is_file():
                return None
            wav = out_wav.read_bytes()
    except Exception:
        return None
    if len(wav) <= 44 or wav[:4] != b"RIFF":
        return None
    return wav


def _decode_ffmpeg_to_wav(
    raw_bytes: bytes,
    *,
    start_ms: int = 0,
    end_ms: int = 0,
    sample_rate: int = SAMPLE_RATE,
    ffmpeg_bin: str = "ffmpeg",
) -> bytes | None:
    ffmpeg = shutil.which(ffmpeg_bin)
    if ffmpeg is None:
        return None
    try:
        with tempfile.NamedTemporaryFile(suffix=".media") as tmp:
            tmp.write(raw_bytes)
            tmp.flush()
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", tmp.name]
            if start_ms > 0:
                cmd.extend(["-ss", f"{start_ms / 1000.0:.3f}"])
            if end_ms > start_ms:
                cmd.extend(["-t", f"{(end_ms - start_ms) / 1000.0:.3f}"])
            cmd.extend(["-vn", "-f", "wav", "-ar", str(sample_rate), "-ac", "2", "pipe:1"])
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
    if start_ms == 0 and end_ms == 0 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        wav = raw_bytes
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

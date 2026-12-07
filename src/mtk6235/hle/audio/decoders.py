from __future__ import annotations

import hashlib
import io
import subprocess
import tempfile
import threading
import wave
from collections import OrderedDict
from pathlib import Path
from typing import Any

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


_INCOMPATIBLE_LICENSE_MARKERS = (
    "gplv3",
    "lgplv3",
    "version 3",
    "--enable-version3",
    "nonfree",
    "--enable-nonfree",
)


def probe_pyav_license() -> dict[str, Any]:
    """Inspect installed PyAV/FFmpeg build licenses for GPL-2.0-only compatibility."""
    try:
        import av  # type: ignore[import-not-found]
    except ImportError:
        return {
            "installed": False,
            "gpl2_only_compatible": True,
            "av_version": None,
            "libraries": {},
            "incompatible_libraries": [],
            "reason": "PyAV not installed",
        }

    licenses: dict[str, str] = {}
    configs: dict[str, str] = {}

    raw_meta = getattr(getattr(av, "_core", None), "library_meta", None)
    if raw_meta is None:
        raw_meta = getattr(av, "library_meta", None)

    if isinstance(raw_meta, dict):
        for lib_name, meta_entry in raw_meta.items():
            if isinstance(meta_entry, dict):
                lic = meta_entry.get("license")
                cfg = meta_entry.get("configuration")
                if lic is not None:
                    licenses[str(lib_name)] = str(lic)
                if cfg is not None:
                    configs[str(lib_name)] = str(cfg)

    if not licenses and not configs:
        licenses = {str(k): str(v) for k, v in (getattr(av, "library_licenses", None) or {}).items()}
        configs = {str(k): str(v) for k, v in (getattr(av, "library_configurations", None) or {}).items()}

    if not licenses and not configs:
        return {
            "installed": True,
            "gpl2_only_compatible": False,
            "av_version": getattr(av, "__version__", None),
            "libraries": {},
            "incompatible_libraries": ["unknown"],
            "reason": (
                "Unable to inspect PyAV FFmpeg build licenses/configuration; "
                "refusing default bundling (fail-closed for GPL-2.0-only)"
            ),
        }

    incompatible: list[str] = []
    for lib_name in sorted(set(licenses.keys()) | set(configs.keys())):
        combined = f"{licenses.get(lib_name, '')} {configs.get(lib_name, '')}".lower()
        if any(marker in combined for marker in _INCOMPATIBLE_LICENSE_MARKERS):
            incompatible.append(lib_name)

    compatible = len(incompatible) == 0
    return {
        "installed": True,
        "gpl2_only_compatible": compatible,
        "av_version": getattr(av, "__version__", None),
        "libraries": licenses,
        "incompatible_libraries": incompatible,
        "reason": (
            "Compatible with GPL-2.0-only"
            if compatible
            else "PyAV FFmpeg build contains GPLv3/LGPLv3/nonfree terms incompatible with GPL-2.0-only; keep excluded from default sidecar artifacts"
        ),
    }


def _decode_pyav_to_wav(
    raw_bytes: bytes,
    *,
    start_ms: int = 0,
    end_ms: int = 0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes | None:
    """Decode compressed audio bytes via optional PyAV into stereo 16-bit PCM WAV."""
    try:
        import av  # type: ignore[import-not-found]
    except ImportError:
        return None

    pcm_chunks: list[bytes] = []
    try:
        with av.open(io.BytesIO(raw_bytes)) as container:
            audio_streams = getattr(container.streams, "audio", None)
            if not audio_streams:
                return None
            stream = audio_streams[0]
            resampler = av.AudioResampler(format="s16", layout="stereo", rate=sample_rate)

            def _collect(resampled: Any) -> None:
                if resampled is None:
                    return
                frames = resampled if isinstance(resampled, (list, tuple)) else [resampled]
                for rf in frames:
                    samples = int(getattr(rf, "samples", 0))
                    if samples <= 0:
                        continue
                    need = samples * 4
                    plane_bytes = bytes(rf.planes[0])
                    pcm_chunks.append(plane_bytes[:need])

            for frame in container.decode(stream):
                _collect(resampler.resample(frame))
            _collect(resampler.resample(None))
    except Exception:
        return None

    pcm = b"".join(pcm_chunks)
    total_frames = len(pcm) // 4
    if total_frames <= 0:
        return None

    start_frame = min(total_frames, max(0, int(round(start_ms * sample_rate / 1000.0))))
    if end_ms > start_ms:
        end_frame = min(total_frames, max(start_frame, int(round(end_ms * sample_rate / 1000.0))))
    else:
        end_frame = total_frames

    sliced = pcm[start_frame * 4 : end_frame * 4]
    if not sliced:
        return None

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as out_wf:
        out_wf.setnchannels(2)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sample_rate)
        out_wf.writeframes(sliced)
    return out_buf.getvalue()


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
                wav = _decode_pyav_to_wav(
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
        wav = _decode_pyav_to_wav(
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

    if wav is not None:
        with _wav_cache_lock:
            _wav_cache[key] = wav
            _wav_cache.move_to_end(key)
            while len(_wav_cache) > _WAV_CACHE_MAX:
                _wav_cache.popitem(last=False)
    return wav

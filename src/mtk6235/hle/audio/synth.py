from __future__ import annotations

import array
import math
import re
import struct
import sys
from functools import lru_cache

SAMPLE_RATE = 44_100


def _array_i16_le_bytes(buf: array.array) -> bytes:
    if sys.byteorder == "big":
        swapped = array.array("h", buf)
        swapped.byteswap()
        return swapped.tobytes()
    return buf.tobytes()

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
    sample_rate: int = SAMPLE_RATE,
) -> None:
    n_samples = max(1, int(sample_rate * duration_ms / 1000))
    if silence or (freq1 <= 0 and freq2 <= 0) or gain <= 0.0:
        buf.extend([0] * (n_samples * 2))
        return

    freqs = [f for f in (freq1, freq2) if 20 <= f <= 20_000]
    if not freqs:
        buf.extend([0] * (n_samples * 2))
        return

    amp = min(1.0, max(0.0, gain)) * 32767.0 / len(freqs)
    ramp = min(n_samples // 4, int(sample_rate * 0.003))
    w1 = 2.0 * math.pi * freqs[0] / sample_rate
    w2 = (2.0 * math.pi * freqs[1] / sample_rate) if len(freqs) > 1 else 0.0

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
def synthesize_dual_tone(
    freq1: int,
    freq2: int,
    duration_ms: int,
    gain: float = 0.35,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize stereo 16-bit signed PCM for a single dual-frequency tone."""
    clamped_ms = min(max(duration_ms if duration_ms > 0 else 180, 10), 5000)
    buf = array.array("h")
    _append_dual_tone_samples(buf, freq1, freq2, clamped_ms, gain, sample_rate=sample_rate)
    return _array_i16_le_bytes(buf)


def synthesize_tone_sequence(
    entries: list[tuple[int, int, int, int]],
    gain: float = 0.35,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize stereo 16-bit signed PCM from [(freq1, freq2, on_ms, off_ms), ...]."""
    buf = array.array("h")
    total_ms = 0
    for freq1, freq2, on_ms, off_ms in entries[:16]:
        if total_ms >= 2500:
            break
        if on_ms > 0:
            dur = min(on_ms, 2500 - total_ms)
            _append_dual_tone_samples(buf, freq1, freq2, dur, gain, sample_rate=sample_rate)
            total_ms += dur
        if off_ms > 0 and total_ms < 2500:
            gap = min(off_ms, 2500 - total_ms)
            _append_dual_tone_samples(buf, 0, 0, gap, gain, silence=True, sample_rate=sample_rate)
            total_ms += gap
    return _array_i16_le_bytes(buf)


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw stereo 16-bit PCM into a RIFF/WAVE header."""
    data_size = len(pcm_bytes)
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        2,
        sample_rate,
        sample_rate * 4,
        4,
        16,
        b"data",
        data_size,
    )
    return hdr + pcm_bytes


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


def synthesize_imelody_to_wav(
    raw_bytes: bytes,
    gain: float = 0.45,
    sample_rate: int = SAMPLE_RATE,
) -> bytes | None:
    """Parse iMelody (`BEGIN:IMELODY`) text and synthesize stereo WAV."""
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
            _append_dual_tone_samples(buf, 0, 0, step_ms, gain, silence=True, sample_rate=sample_rate)
        else:
            midi_note = 12 * (octave + 1) + _NOTE_SEMITONES[note_ch] + accidental
            freq = int(round(440.0 * (2.0 ** ((midi_note - 69) / 12.0))))
            _append_dual_tone_samples(buf, freq, 0, step_ms, gain, sample_rate=sample_rate)
            note_count += 1
        total_ms += step_ms

    if note_count == 0 or not buf:
        return None
    return _pcm_to_wav(_array_i16_le_bytes(buf), sample_rate=sample_rate)

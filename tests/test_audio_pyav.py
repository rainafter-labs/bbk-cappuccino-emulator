from __future__ import annotations

import builtins
import io
import sys
import types
import wave

import pytest

from mtk6235.hle.audio import decoders


def _make_fake_av(
    *,
    pcm_samples: int = 4410,
    stride_pad: int = 16,
    licenses: dict[str, str] | None = None,
    configs: dict[str, str] | None = None,
    decode_raises: bool = False,
) -> types.SimpleNamespace:
    # Build deterministic 16-bit stereo samples (L=1000, R=-1000) with alignment padding at plane end
    frame_payload = b"\xe8\x03\x18\xfc" * pcm_samples + (b"\xaa" * stride_pad)

    class _Plane:
        def __bytes__(self) -> bytes:
            return frame_payload

    class _Frame:
        def __init__(self, samples: int) -> None:
            self.samples = samples
            self.planes = [_Plane()]

    class _AudioResampler:
        def __init__(self, *, format: str, layout: str, rate: int) -> None:
            assert format == "s16"
            assert layout == "stereo"
            self.rate = rate
            self._flushed = False

        def resample(self, frame: object) -> list[_Frame]:
            if frame is None:
                if self._flushed:
                    return []
                self._flushed = True
                return [_Frame(pcm_samples)]
            return [_Frame(pcm_samples)]

    class _Container:
        def __init__(self, _bio: object) -> None:
            self.streams = types.SimpleNamespace(audio=[object()])

        def __enter__(self) -> _Container:
            return self

        def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
            return None

        def decode(self, _stream: object):
            if decode_raises:
                raise RuntimeError("corrupt compressed stream")
            yield object()

    return types.SimpleNamespace(
        __version__="14.0.0-fake",
        library_licenses=licenses if licenses is not None else {"libavcodec": "LGPL version 2.1 or later"},
        library_configurations=configs if configs is not None else {"libavcodec": "--enable-lgpl"},
        AudioResampler=_AudioResampler,
        open=lambda bio: _Container(bio),
    )


def test_decode_pyav_to_wav_and_time_slicing(monkeypatch: pytest.MonkeyPatch) -> None:
    decoders._wav_cache.clear()
    # Two chunks of 4410 frames each (flushed + decoded = 8820 frames = 200 ms @ 44.1 kHz)
    fake_av = _make_fake_av(pcm_samples=4410, stride_pad=32)
    monkeypatch.setitem(sys.modules, "av", fake_av)

    wav_full = decoders.decode_media_to_wav(b"FAKE_MP3_STREAM", sample_rate=44_100)
    assert wav_full is not None
    with wave.open(io.BytesIO(wav_full), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 44_100
        assert wf.getnframes() == 8820
        assert wf.readframes(1) == b"\xe8\x03\x18\xfc"

    # Slice 50 ms .. 150 ms -> 100 ms = 4410 frames
    wav_sliced = decoders.decode_media_to_wav(
        b"FAKE_MP3_STREAM",
        start_ms=50,
        end_ms=150,
        sample_rate=44_100,
    )
    assert wav_sliced is not None
    with wave.open(io.BytesIO(wav_sliced), "rb") as wf:
        assert wf.getnframes() == 4410


def test_decode_falls_back_to_ffmpeg_when_pyav_missing_or_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    decoders._wav_cache.clear()
    called: list[tuple[bytes, int, int]] = []

    def _fake_ffmpeg(raw_bytes: bytes, *, start_ms: int = 0, end_ms: int = 0, **_kwargs) -> bytes:
        called.append((raw_bytes, start_ms, end_ms))
        return b"RIFF_FALLBACK_WAV"

    monkeypatch.setattr(decoders, "_decode_ffmpeg_to_wav", _fake_ffmpeg)

    # 1. Force ImportError for 'av'
    real_import = builtins.__import__

    def _block_av(name: str, *args, **kwargs):
        if name == "av":
            raise ImportError("No module named 'av'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "av", raising=False)
    monkeypatch.setattr(builtins, "__import__", _block_av)
    assert decoders.decode_media_to_wav(b"MP3_A", start_ms=10, end_ms=20) == b"RIFF_FALLBACK_WAV"

    # 2. Simulate installed 'av' failing during decode -> also falls back to ffmpeg
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setitem(sys.modules, "av", _make_fake_av(decode_raises=True))
    assert decoders.decode_media_to_wav(b"MP3_B", start_ms=0, end_ms=0) == b"RIFF_FALLBACK_WAV"

    assert called == [(b"MP3_A", 10, 20), (b"MP3_B", 0, 0)]


def test_probe_pyav_license_compatibility_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    # Case 1: av not installed -> safe/compatible
    real_import = builtins.__import__

    def _block_av(name: str, *args, **kwargs):
        if name == "av":
            raise ImportError("No module named 'av'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "av", raising=False)
    monkeypatch.setattr(builtins, "__import__", _block_av)
    res_missing = decoders.probe_pyav_license()
    assert res_missing["installed"] is False
    assert res_missing["gpl2_only_compatible"] is True

    # Case 2: av._core.library_meta LGPLv2.1 build -> compatible with GPL-2.0-only
    monkeypatch.setattr(builtins, "__import__", real_import)
    av_lgpl2_meta = _make_fake_av(licenses={}, configs={})
    av_lgpl2_meta._core = types.SimpleNamespace(
        library_meta={
            "libavcodec": {"version": (61, 0, 0), "license": "LGPL version 2.1 or later", "configuration": "--enable-lgpl"},
            "libavutil": {"version": (59, 0, 0), "license": "LGPLv2.1", "configuration": "--enable-lgpl"},
        }
    )
    monkeypatch.setitem(sys.modules, "av", av_lgpl2_meta)
    res_lgpl2 = decoders.probe_pyav_license()
    assert res_lgpl2["installed"] is True
    assert res_lgpl2["gpl2_only_compatible"] is True
    assert res_lgpl2["incompatible_libraries"] == []

    # Case 3: av._core.library_meta matching real PyPI av==19.0.2 (LGPL version 3 or later + --enable-version3)
    av_v3_meta = _make_fake_av(licenses={}, configs={})
    av_v3_meta._core = types.SimpleNamespace(
        library_meta={
            "libavcodec": {
                "version": (63, 1, 102),
                "license": "LGPL version 3 or later",
                "configuration": "--enable-shared --enable-version3",
            },
            "libswresample": {
                "version": (7, 1, 102),
                "license": "LGPL version 3 or later",
                "configuration": "--enable-shared --enable-version3",
            },
        }
    )
    monkeypatch.setitem(sys.modules, "av", av_v3_meta)
    res_v3_meta = decoders.probe_pyav_license()
    assert res_v3_meta["installed"] is True
    assert res_v3_meta["gpl2_only_compatible"] is False
    assert set(res_v3_meta["incompatible_libraries"]) == {"libavcodec", "libswresample"}

    # Case 4: legacy av.library_licenses / av.library_configurations fallback (GPLv3 / --enable-nonfree)
    monkeypatch.setitem(
        sys.modules,
        "av",
        _make_fake_av(
            licenses={"libavcodec": "GPL version 3 or later", "libavformat": "LGPLv3"},
            configs={"libavcodec": "--enable-gpl --enable-version3", "libavformat": "--enable-nonfree"},
        ),
    )
    res_gpl3 = decoders.probe_pyav_license()
    assert res_gpl3["installed"] is True
    assert res_gpl3["gpl2_only_compatible"] is False
    assert set(res_gpl3["incompatible_libraries"]) == {"libavcodec", "libavformat"}

    # Case 5: fail-closed if av is installed but exposes no license/configuration metadata
    monkeypatch.setitem(sys.modules, "av", _make_fake_av(licenses={}, configs={}))
    res_unknown = decoders.probe_pyav_license()
    assert res_unknown["installed"] is True
    assert res_unknown["gpl2_only_compatible"] is False
    assert res_unknown["incompatible_libraries"] == ["unknown"]

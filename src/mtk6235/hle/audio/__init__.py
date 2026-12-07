from __future__ import annotations

from .backend import HostAudioBackend
from .controller import AudioController, _play_style_loops, _repeats_to_loops, install_audio_hooks
from .decoders import _decode_pyav_to_wav, _find_soundfont, decode_media_to_wav, probe_pyav_license
from .sinks import AudioSink, NullAudioSink, ProtocolSink, PygameSink
from .synth import (
    SAMPLE_RATE,
    _pcm_to_wav,
    synthesize_dual_tone,
    synthesize_imelody_to_wav,
    synthesize_tone_sequence,
)

__all__ = [
    "AudioController",
    "AudioSink",
    "HostAudioBackend",
    "NullAudioSink",
    "ProtocolSink",
    "PygameSink",
    "SAMPLE_RATE",
    "_find_soundfont",
    "_pcm_to_wav",
    "_play_style_loops",
    "_repeats_to_loops",
    "decode_media_to_wav",
    "install_audio_hooks",
    "probe_pyav_license",
    "synthesize_dual_tone",
    "synthesize_imelody_to_wav",
    "synthesize_tone_sequence",
]

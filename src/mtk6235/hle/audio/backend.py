from __future__ import annotations

from .sinks import NUM_AUDIO_CHANNELS as _NUM_CHANNELS
from .sinks import PygameSink

__all__ = ["HostAudioBackend", "_NUM_CHANNELS"]


class HostAudioBackend(PygameSink):
    """Thread-safe lazy Pygame mixer backend with dedicated tone/video/media/game channels."""

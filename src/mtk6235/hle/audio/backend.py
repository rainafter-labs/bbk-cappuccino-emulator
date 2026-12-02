from __future__ import annotations

import io
import threading
from pathlib import Path

import pygame

from .decoders import decode_media_to_wav
from .synth import SAMPLE_RATE, _pcm_to_wav

_NUM_CHANNELS = 8


class HostAudioBackend:
    """Thread-safe lazy Pygame mixer backend with dedicated tone/video/media/game channels."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        sample_rate: int = SAMPLE_RATE,
        soundfont_path: str | Path | None = None,
        ffmpeg_bin: str = "ffmpeg",
        fluidsynth_bin: str = "fluidsynth",
    ) -> None:
        self.enabled = enabled
        self.sample_rate = sample_rate
        self.soundfont_path = soundfont_path
        self.ffmpeg_bin = ffmpeg_bin
        self.fluidsynth_bin = fluidsynth_bin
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
                pygame.mixer.init(frequency=self.sample_rate, size=-16, channels=2, buffer=1024)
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
        wav = _pcm_to_wav(pcm_bytes, sample_rate=self.sample_rate)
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
            wav = decode_media_to_wav(
                raw_bytes,
                start_ms=start_ms,
                end_ms=end_ms,
                sample_rate=self.sample_rate,
                soundfont_path=self.soundfont_path,
                ffmpeg_bin=self.ffmpeg_bin,
                fluidsynth_bin=self.fluidsynth_bin,
            )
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

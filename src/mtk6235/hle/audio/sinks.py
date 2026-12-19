"""AudioSink abstraction with lazy PygameSink, ProtocolSink (no mixer), and NullAudioSink."""

from __future__ import annotations

import hashlib
import io
import threading
from collections import OrderedDict
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from .decoders import decode_media_to_wav
from .synth import SAMPLE_RATE, _pcm_to_wav

NUM_AUDIO_CHANNELS = 8
VALID_AUDIO_ROUTES = frozenset({"speaker", "earpiece", "headset"})


@runtime_checkable
class AudioSink(Protocol):
    """Abstract 8-channel audio output sink consumed by AudioController."""

    enabled: bool
    sample_rate: int

    def play_pcm(self, channel_idx: int, pcm_bytes: bytes, *, volume: float = 0.5, loops: int = 0) -> None: ...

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
        encoded: bool = False,
    ) -> None: ...

    def pause_channel(self, channel_idx: int) -> None: ...

    def unpause_channel(self, channel_idx: int) -> None: ...

    def stop_channel(self, channel_idx: int) -> None: ...

    def set_channel_volume(self, channel_idx: int, volume: float) -> None: ...

    def set_route(self, route: str) -> None: ...

    def shutdown(self) -> None: ...


class PygameSink:
    """Thread-safe lazy Pygame mixer sink with 8 dedicated channels (no module-level pygame import)."""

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
        self.route = "speaker"
        self._lock = threading.Lock()
        self._mixer_ready = False
        self._mixer_failed = False
        self._channels: dict[int, Any] = {}
        self._channel_volumes: dict[int, float] = {}
        self._channel_gen: dict[int, int] = {idx: 0 for idx in range(NUM_AUDIO_CHANNELS)}

    def _ensure_mixer(self) -> bool:
        if not self.enabled or self._mixer_failed:
            return False
        if self._mixer_ready:
            return True
        try:
            import pygame

            if pygame.mixer.get_init() is None:
                pygame.mixer.init(frequency=self.sample_rate, size=-16, channels=2, buffer=1024)
            pygame.mixer.set_num_channels(NUM_AUDIO_CHANNELS)
            for idx in range(NUM_AUDIO_CHANNELS):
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
            import pygame

            self._channel_gen[channel_idx] = self._channel_gen.get(channel_idx, 0) + 1
            ch = self._channels[channel_idx]
            snd = pygame.mixer.Sound(file=io.BytesIO(wav))
            vol = max(0.0, min(1.0, float(volume)))
            self._channel_volumes[channel_idx] = vol
            snd.set_volume(1.0)
            ch.set_volume(vol)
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
        encoded: bool = False,
    ) -> None:
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        vol = max(0.0, min(1.0, float(volume)))
        with self._lock:
            if not self._ensure_mixer():
                return
            gen = self._channel_gen.get(channel_idx, 0) + 1
            self._channel_gen[channel_idx] = gen
            self._channel_volumes[channel_idx] = vol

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
                import pygame

                snd = pygame.mixer.Sound(file=io.BytesIO(wav))
                effective_vol = self._channel_volumes.get(channel_idx, vol)
                snd.set_volume(1.0)
                ch.set_volume(effective_vol)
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

    def set_channel_volume(self, channel_idx: int, volume: float) -> None:
        vol = max(0.0, min(1.0, float(volume)))
        with self._lock:
            self._channel_volumes[channel_idx] = vol
            ch = self._channels.get(channel_idx)
            if ch is not None and self._mixer_ready:
                try:
                    ch.set_volume(vol)
                except Exception:
                    pass

    def set_route(self, route: str) -> None:
        if route not in VALID_AUDIO_ROUTES:
            raise ValueError(f"Unsupported audio route: {route!r}")
        self.route = route

    def shutdown(self) -> None:
        with self._lock:
            for idx in list(self._channel_gen):
                self._channel_gen[idx] += 1
            if self._mixer_ready:
                try:
                    import pygame

                    pygame.mixer.stop()
                except Exception:
                    pass
                self._channels.clear()
                self._mixer_ready = False


class NullAudioSink:
    """Silent no-op AudioSink for headless or audio-disabled sidecar sessions."""

    def __init__(self, *, sample_rate: int = SAMPLE_RATE) -> None:
        self.enabled = False
        self.sample_rate = sample_rate
        self.route = "speaker"

    def play_pcm(self, channel_idx: int, pcm_bytes: bytes, *, volume: float = 0.5, loops: int = 0) -> None:
        del channel_idx, pcm_bytes, volume, loops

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
        encoded: bool = False,
    ) -> None:
        del channel_idx, raw_bytes, volume, start_ms, end_ms, loops, loop, encoded

    def pause_channel(self, channel_idx: int) -> None:
        del channel_idx

    def unpause_channel(self, channel_idx: int) -> None:
        del channel_idx

    def stop_channel(self, channel_idx: int) -> None:
        del channel_idx

    def set_channel_volume(self, channel_idx: int, volume: float) -> None:
        del channel_idx, volume

    def set_route(self, route: str) -> None:
        if route not in VALID_AUDIO_ROUTES:
            raise ValueError(f"Unsupported audio route: {route!r}")
        self.route = route

    def shutdown(self) -> None:
        pass


class ProtocolSink:
    """Protocol-backed AudioSink emitting sidecar audio_* commands without touching pygame.mixer."""

    def __init__(
        self,
        *,
        transport: Any | None = None,
        emit_control: Callable[[Any, dict[str, Any]], int] | None = None,
        emit_audio_load: Callable[[str, bytes], int] | None = None,
        wav_chunks: bool = False,
        encoded_audio: bool = False,
        decode_timeout_s: float = 5.0,
        enabled: bool = True,
        sample_rate: int = SAMPLE_RATE,
        soundfont_path: str | Path | None = None,
        ffmpeg_bin: str = "ffmpeg",
        fluidsynth_bin: str = "fluidsynth",
        query_has: bool = True,
        has_timeout_s: float = 0.1,
        max_cached_ids: int = 128,
        async_decode: bool = True,
    ) -> None:
        from ...server.protocol import (
            AUDIO_FMT_ENCODED,
            AUDIO_FMT_ENCODED_CHUNK,
            AUDIO_FMT_WAV,
            AUDIO_FMT_WAV_CHUNK,
            MAX_INLINE_WAV_BYTES,
            MAX_WAV_BYTES,
            MsgKind,
            iter_audio_chunks,
        )

        self._MsgKind = MsgKind
        self._max_wav_bytes = MAX_WAV_BYTES if wav_chunks else MAX_INLINE_WAV_BYTES
        self._inline_limit = MAX_INLINE_WAV_BYTES
        self._encoded_audio = encoded_audio and transport is not None and query_has
        self._decode_timeout_s = decode_timeout_s

        def send_audio(aid: str, data: bytes, *, encoded: bool = False) -> int:
            if len(data) <= MAX_INLINE_WAV_BYTES:
                fmt = AUDIO_FMT_ENCODED if encoded else AUDIO_FMT_WAV
                return transport.send_audio_load(aid, data, fmt=fmt)
            fmt = AUDIO_FMT_ENCODED_CHUNK if encoded else AUDIO_FMT_WAV_CHUNK
            for chunk in iter_audio_chunks(data):
                seq = transport.send_audio_load(aid, chunk, fmt=fmt)
            return seq

        self._send_audio = send_audio
        if emit_control is None:
            if transport is None:
                raise ValueError("ProtocolSink requires either transport or emit_control")
            emit_control = transport.send_control
        if emit_audio_load is None:
            if transport is None:
                raise ValueError("ProtocolSink requires either transport or emit_audio_load")

            emit_audio_load = send_audio

        self._emit_control = emit_control
        self._emit_audio_load = emit_audio_load
        self.enabled = bool(enabled)
        self.sample_rate = int(sample_rate)
        self.soundfont_path = soundfont_path
        self.ffmpeg_bin = ffmpeg_bin
        self.fluidsynth_bin = fluidsynth_bin
        self.query_has = bool(query_has)
        self.has_timeout_s = max(0.0, float(has_timeout_s))
        self.max_cached_ids = max(1, int(max_cached_ids))
        self.async_decode = bool(async_decode)

        self.route = "speaker"
        self._lock = threading.Lock()
        self._closed = False
        self._channel_gen: dict[int, int] = {idx: 0 for idx in range(NUM_AUDIO_CHANNELS)}
        self._known_ids: OrderedDict[str, None] = OrderedDict()

        self._has_lock = threading.Lock()
        self._pending_has: dict[str, list[Future[bool]]] = {}
        self._paused: set[int] = set()
        self._deferred: dict[int, dict[str, Any]] = {}

    def _remember_id(self, audio_id: str) -> None:
        self._known_ids[audio_id] = None
        self._known_ids.move_to_end(audio_id)
        while len(self._known_ids) > self.max_cached_ids:
            self._known_ids.popitem(last=False)

    def resolve_has_reply(self, audio_id: str, has_val: bool) -> None:
        """Resolve an outstanding `audio_has` query from incoming `audio_has_reply`."""
        with self._has_lock:
            waiters = self._pending_has.get(audio_id)
            if waiters:
                waiters.pop(0).set_result(has_val)
                if not waiters:
                    del self._pending_has[audio_id]

    def _query_audio(self, audio_id: str, timeout: float) -> bool:
        reply: Future[bool] = Future()
        with self._has_lock:
            if self._closed:
                return False
            self._pending_has.setdefault(audio_id, []).append(reply)
        try:
            self._emit_control(self._MsgKind.AUDIO_HAS, {"id": audio_id})
            return reply.result(timeout=timeout)
        except TimeoutError:
            return False
        finally:
            with self._has_lock:
                waiters = self._pending_has.get(audio_id)
                if waiters and reply in waiters:
                    waiters.remove(reply)
                    if not waiters:
                        del self._pending_has[audio_id]

    def _remote_has_audio(self, audio_id: str) -> bool:
        with self._lock:
            if audio_id in self._known_ids:
                self._known_ids.move_to_end(audio_id)
                return True

        if not self.query_has or self.has_timeout_s <= 0.0:
            return False

        has_val = self._query_audio(audio_id, self.has_timeout_s)

        if has_val:
            with self._lock:
                self._remember_id(audio_id)
        return has_val

    def play_wav(
        self,
        channel_idx: int,
        wav_bytes: bytes,
        *,
        volume: float = 0.8,
        loops: int = 0,
        offset_ms: int = 0,
        expected_gen: int | None = None,
    ) -> None:
        if not self.enabled or not wav_bytes or self._closed:
            return
        if len(wav_bytes) > self._max_wav_bytes:
            self._emit_control(self._MsgKind.ERROR, {
                "code": "audio_too_large",
                "message": f"WAV exceeds negotiated limit ({len(wav_bytes)} > {self._max_wav_bytes})",
                "fatal": False,
            })
            return
        audio_id = hashlib.sha256(wav_bytes).hexdigest()
        # 桌面按解码后字节数淘汰缓存，长曲目重播前必须重新询问。
        refresh_cache = self.query_has and len(wav_bytes) > self._inline_limit
        if refresh_cache:
            with self._lock:
                self._known_ids.pop(audio_id, None)
        if not self._remote_has_audio(audio_id):
            with self._lock:
                if self._closed:
                    return
                if expected_gen is not None and self._channel_gen.get(channel_idx) != expected_gen:
                    return
                if audio_id not in self._known_ids:
                    self._emit_audio_load(audio_id, wav_bytes)
                    if refresh_cache:
                        self._known_ids.clear()
                    self._remember_id(audio_id)

        self._play_loaded(channel_idx, audio_id, volume, loops, offset_ms, expected_gen)

    def _play_loaded(
        self, channel_idx: int, audio_id: str, volume: float, loops: int, offset_ms: int, expected_gen: int | None
    ) -> None:
        with self._lock:
            if self._closed:
                return
            if expected_gen is not None and self._channel_gen.get(channel_idx) != expected_gen:
                return
            body = {
                "ch": int(channel_idx),
                "id": audio_id,
                "volume": max(0.0, min(1.0, float(volume))),
                "loops": int(loops),
                "offset_ms": max(0, int(offset_ms)),
            }
            if channel_idx in self._paused:
                self._deferred[channel_idx] = body
            else:
                self._emit_control(self._MsgKind.AUDIO_PLAY, body)

    def _load_encoded(self, channel: int, gen: int, raw: bytes) -> str | None:
        audio_id = hashlib.sha256(raw).hexdigest()
        with self._lock:
            known = audio_id in self._known_ids
        if known and self._query_audio(audio_id, self.has_timeout_s):
            return audio_id
        with self._lock:
            if self._closed or self._channel_gen[channel] != gen:
                return None
            self._send_audio(audio_id, raw, encoded=True)
            # 解码后的曲目可能挤出整个桌面缓存。
            self._known_ids.clear()
        # 桌面在解码结束后才回复，等待期间不占用通道锁。
        if not self._query_audio(audio_id, self._decode_timeout_s):
            return None
        with self._lock:
            self._remember_id(audio_id)
        return audio_id

    def play_pcm(self, channel_idx: int, pcm_bytes: bytes, *, volume: float = 0.5, loops: int = 0) -> None:
        if not self.enabled or not pcm_bytes or self._closed:
            return
        wav = _pcm_to_wav(pcm_bytes, sample_rate=self.sample_rate)
        with self._lock:
            gen = self._channel_gen.get(channel_idx, 0) + 1
            self._channel_gen[channel_idx] = gen
        self.play_wav(channel_idx, wav, volume=volume, loops=loops, offset_ms=0, expected_gen=gen)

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
        encoded: bool = False,
    ) -> None:
        if not self.enabled or not raw_bytes or self._closed:
            return
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        with self._lock:
            gen = self._channel_gen.get(channel_idx, 0) + 1
            self._channel_gen[channel_idx] = gen
            self._paused.discard(channel_idx)
            self._deferred.pop(channel_idx, None)

        def _worker() -> None:
            direct = self._encoded_audio and encoded and not start_ms and not end_ms
            if direct and len(raw_bytes) <= self._max_wav_bytes:
                audio_id = self._load_encoded(channel_idx, gen, raw_bytes)
                if audio_id is not None:
                    self._play_loaded(channel_idx, audio_id, volume, effective_loops, 0, gen)
                    return
                with self._lock:
                    if self._closed or self._channel_gen[channel_idx] != gen:
                        return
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
                if direct:
                    with self._lock:
                        if not self._closed and self._channel_gen[channel_idx] == gen:
                            self._emit_control(self._MsgKind.ERROR, {
                                "code": "audio_decode_failed",
                                "message": "无法解码音频文件",
                                "fatal": False,
                            })
                return
            self.play_wav(
                channel_idx,
                wav,
                volume=volume,
                loops=effective_loops,
                offset_ms=0,
                expected_gen=gen,
            )

        if self.async_decode:
            threading.Thread(target=_worker, name=f"protocol-audio-ch{channel_idx}", daemon=True).start()
        else:
            _worker()

    def pause_channel(self, channel_idx: int) -> None:
        with self._lock:
            if not self.enabled or self._closed:
                return
            self._paused.add(channel_idx)
            self._emit_control(self._MsgKind.AUDIO_PAUSE, {"ch": int(channel_idx)})

    def unpause_channel(self, channel_idx: int) -> None:
        with self._lock:
            if not self.enabled or self._closed:
                return
            self._paused.discard(channel_idx)
            body = self._deferred.pop(channel_idx, None)
            if body is not None:
                self._emit_control(self._MsgKind.AUDIO_PLAY, body)
            else:
                self._emit_control(self._MsgKind.AUDIO_RESUME, {"ch": int(channel_idx)})

    def stop_channel(self, channel_idx: int) -> None:
        with self._lock:
            self._channel_gen[channel_idx] = self._channel_gen.get(channel_idx, 0) + 1
            self._paused.discard(channel_idx)
            self._deferred.pop(channel_idx, None)
            if self.enabled and not self._closed:
                self._emit_control(self._MsgKind.AUDIO_STOP, {"ch": int(channel_idx)})

    def set_channel_volume(self, channel_idx: int, volume: float) -> None:
        if not self.enabled or self._closed:
            return
        vol = max(0.0, min(1.0, float(volume)))
        self._emit_control(self._MsgKind.AUDIO_VOLUME, {"ch": int(channel_idx), "volume": vol})

    def set_route(self, route: str) -> None:
        if route not in VALID_AUDIO_ROUTES:
            raise ValueError(f"Unsupported audio route: {route!r}")
        if self.route == route:
            return
        self.route = route
        if self.enabled and not self._closed:
            self._emit_control(self._MsgKind.AUDIO_ROUTE, {"route": route})

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            for idx in list(self._channel_gen):
                self._channel_gen[idx] += 1
        with self._has_lock:
            waiters = [ev for lst in self._pending_has.values() for ev in lst]
            self._pending_has.clear()
        for reply in waiters:
            reply.set_result(False)

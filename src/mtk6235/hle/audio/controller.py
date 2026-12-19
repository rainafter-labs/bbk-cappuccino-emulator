from __future__ import annotations

import hashlib
import struct
import time
from typing import Callable

from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_R0

from ...config.schema import AudioConfig
from ...symbols import SymbolTable
from ..hooks import HookManager
from .backend import HostAudioBackend
from .sinks import AudioSink
from .synth import synthesize_dual_tone, synthesize_tone_sequence

_CH_KEYTONE = 0
_CH_TONE = 1
_CH_VIDEO = 2
_CH_MEDIA = 3
_CH_BGM = 4
_CH_SFX0 = 5
_CH_SFX1 = 6
_CH_SND = 7

# 仅选择原厂播放器请求的压缩文件。曲目发现和格式判断仍由固件处理。
_ENCODED_SUFFIXES = (".mp3", ".mp2", ".aac", ".m4a", ".wma", ".amr", ".awb")

_TDMA_TICK_MS = 60_000.0 / 13_000.0

# L1SP_Tones entry size in ARM C (uint16 freq1, freq2, on_ms, off_ms; int8 next_tone; pad)
_TONE_ENTRY_FMT = "<HHHHbB"
_TONE_ENTRY_SIZE = 10


def _play_style_loops(play_style: int) -> int:
    """Convert MTK DEVICE_AUDIO_PLAY_STYLE to pygame loops (-1 = infinite, 0 = once)."""
    return -1 if play_style in (0, 1) else 0


def _repeats_to_loops(repeats: int) -> int:
    """Convert MMA/SND repeat count (0 = infinite, 1 = once, N > 1 = N times) to pygame loops."""
    if repeats <= 0:
        return -1
    if repeats == 1:
        return 0
    return repeats - 1


class AudioController:
    """Coordinates MTK L1Audio tone synthesis and MAUI MDI/MED media, MMA, and video audio."""

    def __init__(
        self,
        read_guest_file: Callable[[str], bytes | None] | None,
        *,
        enable_audio: bool = False,
        config: AudioConfig | None = None,
        get_ticks: Callable[[], int] | None = None,
        sink: AudioSink | None = None,
    ) -> None:
        cfg = config or AudioConfig()
        self._read_guest_file = read_guest_file
        self._get_ticks = get_ticks
        self.backend: AudioSink = (
            sink
            if sink is not None
            else HostAudioBackend(
                enabled=enable_audio,
                sample_rate=cfg.sample_rate,
                soundfont_path=cfg.soundfont_path,
                ffmpeg_bin=cfg.ffmpeg_bin,
                fluidsynth_bin=cfg.fluidsynth_bin,
            )
        )
        self.keytone_volume = cfg.keytone_volume
        self.tone_volume = cfg.tone_volume
        self.media_volume = cfg.media_volume
        self.pending_video_path: str | None = None
        self.events: list[str] = []
        self._last_media_sig: tuple[bytes, int, int] | None = None
        self._last_media_ts: float = 0.0
        # 内置铃声和字符串音频复用 SND 通道，不参与文件播放的计时和去重。
        self._buffer_sig: tuple[int | None, bytes, int] | None = None
        self._buffer_ts = 0.0
        self._media_active: bool = False
        self._media_paused: bool = False
        self._media_path: str | None = None
        self._media_loops: int = 0
        self._media_base_ms: int = 0
        self._media_start_tick: int = 0
        # 固件挂起后台音乐（media_aud_store）时记录的曲目与进度，供通道被覆盖或 stop_all 后恢复。
        self._stored_media: tuple[str, int] | None = None
        self._last_stopped_media: tuple[str, int] | None = None
        self._pending_mma_open: list[tuple[bytes, int]] = []
        self._mma_handles: dict[int, tuple[bytes, int]] = {}
        self._mma_channels: dict[int, int] = {}
        self._sfx_toggle: int = 0

    def _current_tick(self) -> int:
        return int(self._get_ticks()) if self._get_ticks is not None else 0

    def get_media_progress_ms(self) -> int:
        """Return current emulated media playback position in milliseconds."""
        if not self._media_active:
            return 0
        if self._media_paused or self._get_ticks is None:
            return max(0, self._media_base_ms)
        elapsed_ticks = max(0, self._current_tick() - self._media_start_tick)
        return max(0, self._media_base_ms + int(round(elapsed_ticks * _TDMA_TICK_MS)))

    def set_media_progress_ms(self, progress_ms: int) -> None:
        """Seek/update emulated media playback position while preserving pause state."""
        self._media_base_ms = max(0, int(progress_ms))
        self._media_start_tick = self._current_tick()

    def _play_dedup_media(
        self, raw: bytes, *, start_ms: int = 0, end_ms: int = 0, loops: int = 0, encoded: bool = False
    ) -> None:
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
            encoded=encoded,
        )

    def play_keytone(self, freq1: int, freq2: int, duration_ms: int) -> None:
        self.events.append(f"KT_Play({freq1},{freq2},{duration_ms})")
        if self.backend.enabled:
            pcm = synthesize_dual_tone(
                freq1, freq2, duration_ms or 120, gain=0.4, sample_rate=self.backend.sample_rate
            )
            self.backend.play_pcm(_CH_KEYTONE, pcm, volume=self.keytone_volume)

    def stop_keytone(self) -> None:
        self.events.append("KT_Stop")
        self.backend.stop_channel(_CH_KEYTONE)

    def play_tone_sequence(self, entries: list[tuple[int, int, int, int]]) -> None:
        self.events.append(f"TONE_Play({len(entries)})")
        if self.backend.enabled and entries:
            pcm = synthesize_tone_sequence(entries, gain=0.45, sample_rate=self.backend.sample_rate)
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
        start_ms = max(0, int(start_offset))
        end_ms = max(0, int(end_offset))
        if end_ms > 0 and end_ms <= start_ms:
            end_ms = 0
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        self._media_active = True
        self._media_paused = False
        self._media_path = guest_path
        self._media_loops = effective_loops
        self._media_base_ms = start_ms
        self._media_start_tick = self._current_tick()
        self._last_stopped_media = None
        if self._stored_media is not None and self._stored_media[0] == guest_path:
            self._stored_media = None
        if not self.backend.enabled or self._read_guest_file is None:
            return
        raw = self._read_guest_file(guest_path)
        if not raw:
            return
        self._play_dedup_media(
            raw, start_ms=start_ms, end_ms=end_ms, loops=effective_loops,
            encoded=guest_path.lower().endswith(_ENCODED_SUFFIXES),
        )

    def store_media(self) -> None:
        self.events.append("MEDIA_Store")
        if self._media_active:
            pos_ms = self.get_media_progress_ms()
            if self._media_path is not None:
                self._stored_media = (self._media_path, pos_ms)
            self._last_stopped_media = None
            if not self._media_paused:
                self._media_base_ms = pos_ms
                self._media_paused = True
                self.backend.pause_channel(_CH_MEDIA)
            return
        # mdi_audio_suspend_background_play 会先进入 mdi_audio_stop_all，再在回调里调用 media_aud_store。
        if self._last_stopped_media is not None:
            self._stored_media = self._last_stopped_media
            self._last_stopped_media = None

    def restore_media_file(
        self,
        guest_path: str,
        *,
        loops: int = 0,
        loop: bool | None = None,
    ) -> None:
        self.events.append(f"MEDIA_RestoreFile({guest_path})")
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        if (
            self._media_active
            and self._media_paused
            and self._media_path == guest_path
            and self._media_loops == effective_loops
        ):
            self._media_start_tick = self._current_tick()
            self._media_paused = False
            self._stored_media = None
            self._last_stopped_media = None
            self.backend.unpause_channel(_CH_MEDIA)
            return
        start_ms = 0
        if self._stored_media is not None and self._stored_media[0] == guest_path:
            start_ms = self._stored_media[1]
        self._stored_media = None
        self._last_stopped_media = None
        self.play_media_file(guest_path, start_offset=start_ms, end_offset=0, loops=effective_loops)

    def play_media_buffer(
        self, data: bytes, *, sound_id: int | None = None, loops: int = 0, loop: bool | None = None
    ) -> None:
        self.events.append(f"MEDIA_PlayBuffer({len(data)})")
        if not self.backend.enabled or not data:
            return
        effective_loops = (-1 if loop else 0) if loop is not None else loops
        sig = (sound_id, hashlib.sha256(data).digest(), effective_loops)
        now = time.monotonic()
        if sig == self._buffer_sig and now - self._buffer_ts < 0.5:
            return
        self._buffer_sig = sig
        self._buffer_ts = now
        self.backend.play_media_bytes_async(_CH_SND, data, volume=self.media_volume, loops=effective_loops)

    def stop_media_buffer(self, sound_id: int | None = None) -> None:
        # 固件也会清理未实际播放的提示音，例如解锁时的 0x0A。
        if self._buffer_sig is None or self._buffer_sig[0] != sound_id:
            return
        self._buffer_sig = None
        self.events.append(f"MEDIA_StopBuffer({sound_id})")
        self.backend.stop_channel(_CH_SND)

    def pause_media(self) -> None:
        self.events.append("MEDIA_Pause")
        if not self._media_active and self._buffer_sig is not None:
            self.backend.pause_channel(_CH_SND)
            return
        if self._media_active and not self._media_paused:
            self._media_base_ms = self.get_media_progress_ms()
            self._media_paused = True
        self.backend.pause_channel(_CH_MEDIA)

    def resume_media(self) -> None:
        self.events.append("MEDIA_Resume")
        if not self._media_active and self._buffer_sig is not None:
            self.backend.unpause_channel(_CH_SND)
            return
        if self._media_active and self._media_paused:
            self._media_start_tick = self._current_tick()
            self._media_paused = False
        self.backend.unpause_channel(_CH_MEDIA)

    def stop_media(self, *, stop_all: bool = False) -> None:
        self.events.append("MEDIA_StopAll" if stop_all else "MEDIA_Stop")
        if stop_all and self._media_active and self._media_path is not None:
            self._last_stopped_media = (self._media_path, self.get_media_progress_ms())
        else:
            self._last_stopped_media = None
        if stop_all or (self._stored_media is not None and self._media_path == self._stored_media[0]):
            self._stored_media = None
        self._last_media_sig = None
        self._media_active = False
        self._media_paused = False
        self._media_path = None
        self._media_loops = 0
        self._media_base_ms = 0
        self._media_start_tick = 0
        self.backend.stop_channel(_CH_MEDIA)
        if stop_all:
            self._buffer_sig = None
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
            self._buffer_sig = None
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
            self._buffer_sig = None
            self.backend.play_media_bytes_async(
                _CH_SND,
                raw,
                volume=self.media_volume,
                loops=_repeats_to_loops(repeats),
            )

    def stop_snd(self) -> None:
        if self._buffer_sig is not None:
            return
        self.events.append("SND_Stop")
        self.backend.stop_channel(_CH_SND)

    def set_channel_volume(self, channel_idx: int, volume: float) -> None:
        """Adjust active output volume for an audio channel."""
        self.backend.set_channel_volume(channel_idx, volume)

    def set_route(self, route: str) -> None:
        """Switch audio output route (`speaker`, `earpiece`, or `headset`)."""
        self.backend.set_route(route)

    def shutdown(self) -> None:
        self.backend.shutdown()


def _read_guest_wstr(uc: Uc, ptr: int, max_chars: int = 260) -> str:
    if ptr == 0:
        return ""
    try:
        raw = bytes(uc.mem_read(ptr, max_chars * 2))
    except Exception:
        return ""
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
    config: AudioConfig | None = None,
    get_ticks: Callable[[], int] | None = None,
    sink: AudioSink | None = None,
) -> AudioController:
    """Install HLE KeyTone/Tone traps and passthrough media/MMA/video audio observers."""
    ctrl = AudioController(
        read_guest_file,
        enable_audio=enable_audio,
        config=config,
        get_ticks=get_ticks,
        sink=sink,
    )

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

    _reg_hle("KT_Play", lambda uc, _a: ctrl.play_keytone(*hooks.read_args4(uc)[:3]))
    _reg_hle("KT_Stop", lambda _uc, _a: ctrl.stop_keytone())
    _reg_hle("KT_StopAndWait", lambda _uc, _a: ctrl.stop_keytone())
    _patch("KT_IsPlayable", 1)

    def _kt_set_vol(uc: Uc, _a: int) -> None:
        vol, *_ = hooks.read_args4(uc)
        ctrl.keytone_volume = min(1.0, max(0.05, ((vol >> 4) & 0xF) / 15.0 or 0.45))
        ctrl.set_channel_volume(_CH_KEYTONE, ctrl.keytone_volume)

    def _kt_set_amp(uc: Uc, _a: int) -> None:
        amp, *_ = hooks.read_args4(uc)
        if amp > 0:
            ctrl.keytone_volume = min(1.0, max(0.05, (amp & 0xFFFF) / 32768.0))
            ctrl.set_channel_volume(_CH_KEYTONE, ctrl.keytone_volume)

    _reg_hle("KT_SetOutputVolume", _kt_set_vol)
    _reg_hle("KT_SetAmplitude", _kt_set_amp)

    _reg_hle("TONE_Play", lambda uc, _a: ctrl.play_tone_sequence(_read_tone_entries(uc, hooks.read_args4(uc)[0])))
    _reg_hle("TONE_Stop", lambda _uc, _a: ctrl.stop_tone())
    _reg_hle("TONE_StopAndWait", lambda _uc, _a: ctrl.stop_tone())

    def _tone_set_vol(uc: Uc, _a: int) -> None:
        vol, *_ = hooks.read_args4(uc)
        ctrl.tone_volume = min(1.0, max(0.05, ((vol >> 4) & 0xF) / 15.0 or 0.55))
        ctrl.set_channel_volume(_CH_TONE, ctrl.tone_volume)

    _reg_hle("TONE_SetOutputVolume", _tone_set_vol)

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

    pending_restore: tuple[str, int] | None = None

    def _on_audio_play_portion(uc: Uc, _a: int) -> None:
        nonlocal pending_restore
        pending_restore = None
        ptr, start_off, end_off, play_style = hooks.read_args4(uc)
        path = _read_guest_wstr(uc, ptr)
        if path:
            ctrl.play_media_file(
                path,
                start_offset=start_off,
                end_offset=end_off,
                loops=_play_style_loops(play_style),
            )

    def _on_store_media(_uc: Uc, _a: int) -> None:
        nonlocal pending_restore
        pending_restore = None
        ctrl.store_media()

    def _on_restore_file_intent(uc: Uc, _a: int) -> None:
        nonlocal pending_restore
        ptr, play_style, *_ = hooks.read_args4(uc)
        path = _read_guest_wstr(uc, ptr)
        pending_restore = (path, _play_style_loops(play_style)) if path else None

    def _on_media_aud_restore(uc: Uc, _a: int) -> None:
        nonlocal pending_restore
        if pending_restore is not None:
            path, loops = pending_restore
            pending_restore = None
        else:
            _src_mod, req_ptr, *_ = hooks.read_args4(uc)
            if req_ptr == 0:
                return
            try:
                file_ptr = struct.unpack("<I", bytes(uc.mem_read(req_ptr + 4, 4)))[0]
                play_style = uc.mem_read(req_ptr + 8, 1)[0]
            except Exception:
                return
            path = _read_guest_wstr(uc, file_ptr)
            loops = _play_style_loops(play_style)
        if path:
            ctrl.restore_media_file(path, loops=loops)

    _reg_pass("mdi_audio_play_file_portion_with_vol_path", _on_audio_play_portion)
    _reg_pass("mdi_audio_restore_file_with_vol_path", _on_restore_file_intent)
    _reg_pass("media_aud_store", _on_store_media)
    _reg_pass("media_aud_restore", _on_media_aud_restore)

    # 只有进入 MED 旋律播放路径的 ID 才对应后续字节流。MMI 发出的按键音请求可能被过滤。
    melody_id: int | None = None

    def _on_melody_id(uc: Uc, _a: int) -> None:
        nonlocal melody_id
        melody_id = uc.reg_read(UC_ARM_REG_R0)

    def _clear_melody_id(_uc: Uc, _a: int) -> None:
        nonlocal melody_id
        melody_id = None

    _reg_pass("aud_melody_play_by_id", _on_melody_id)
    _reg_pass("aud_melody_play_by_string", _clear_melody_id)
    _reg_pass("aud_melody_play_by_name", _clear_melody_id)

    def _on_med_play_stream(uc: Uc, _a: int) -> None:
        ptr, length, play_style, _ = hooks.read_args4(uc)
        data = _read_guest_buf(uc, ptr, length)
        if data is not None:
            ctrl.play_media_buffer(data, sound_id=melody_id, loops=_play_style_loops(play_style))

    _reg_pass("aud_media_play_byte_stream", _on_med_play_stream)
    _reg_pass("aud_melody_play_smf", _on_med_play_stream)
    _reg_pass("aud_melody_play_imy", _on_med_play_stream)

    def _on_stop_id(uc: Uc, _a: int) -> None:
        nonlocal melody_id
        sound_id = uc.reg_read(UC_ARM_REG_R0)
        ctrl.stop_media_buffer(sound_id)
        if melody_id == sound_id:
            melody_id = None

    def _on_stop_all(_uc: Uc, _a: int) -> None:
        nonlocal melody_id, pending_restore
        melody_id = None
        pending_restore = None
        ctrl.stop_media(stop_all=True)

    _reg_pass("mdi_audio_stop_file", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("mdi_audio_stop_string", lambda _uc, _a: ctrl.stop_media_buffer())
    _reg_pass("mdi_audio_stop_id", _on_stop_id)
    _reg_pass("aud_media_stop_req_hdlr", lambda _uc, _a: ctrl.stop_media(stop_all=False))
    _reg_pass("mdi_audio_stop_all", _on_stop_all)
    _reg_pass("mdi_audio_pause", lambda _uc, _a: ctrl.pause_media())
    _reg_pass("mdi_audio_resume", lambda _uc, _a: ctrl.resume_media())

    def _on_get_progress_time(uc: Uc, _a: int) -> int:
        _src_mod, out_ptr, *_ = hooks.read_args4(uc)
        if out_ptr != 0:
            try:
                uc.mem_write(out_ptr, struct.pack("<I", ctrl.get_media_progress_ms() & 0xFFFFFFFF))
            except Exception:
                pass
        return 0

    def _on_set_progress_time(uc: Uc, _a: int) -> None:
        _src_mod, progress_ms, *_ = hooks.read_args4(uc)
        ctrl.set_media_progress_ms(progress_ms)

    _reg_hle("media_aud_get_progress_time", _on_get_progress_time)
    _reg_pass("media_aud_set_progress_time", _on_set_progress_time)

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

"""Sidecar session orchestration bridging StdioTransport, MachineRunner, and MT6235Machine."""

from __future__ import annotations

import copy
import io
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from ..config.loader import load_config
from ..config.schema import EmulatorConfig
from ..core.boot_skipper import BootAnimSkipper
from ..core.machine import MT6235Machine
from ..core.runner import MachineRunner
from ..mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from .protocol import (
    PIXEL_FMT_RGB24,
    PROTOCOL_VERSION,
    SCREENSHOT_FMT_PNG,
    SCREENSHOT_FMT_RGB24,
    Frame,
    MsgKind,
    ProtocolError,
    decode_camera_frame,
    decode_control,
    negotiate_version,
)
from .transport import StdioTransport

_BOOT_ALLOWED_WITHOUT_BOOT = frozenset({MsgKind.HELLO, MsgKind.BOOT, MsgKind.PING, MsgKind.SHUTDOWN})


def _get_package_version() -> str:
    try:
        return pkg_version("mtk6235-emu")
    except PackageNotFoundError:
        return "0.2.0"


class SidecarSession:
    """State machine managing hello/boot/running/shutdown lifecycle over StdioTransport."""

    def __init__(
        self,
        transport: StdioTransport,
        *,
        machine_cls: type[MT6235Machine] = MT6235Machine,
        stop_flag: Callable[[], bool] | None = None,
    ) -> None:
        self.transport = transport
        self._machine_cls = machine_cls
        self._stop_flag = stop_flag

        self._negotiated = False
        self._audio_wav_chunks = False
        self._audio_encoded = False
        self._booted = False
        self._halted = False
        self._shutdown_requested = False
        self._exit_code = 0

        self._boot_params: dict[str, Any] = {}
        self._cfg: EmulatorConfig | None = None
        self._machine: MT6235Machine | None = None
        self._runner: MachineRunner | None = None
        self._skipper: BootAnimSkipper | None = None
        self._audio_sink: Any = None
        self._camera_source: Any = None

        self._audio_sink_mode = "protocol"
        self._camera_mode = "external"
        self._pending_sd_enabled: bool | None = None
        self._pending_sd_path: Path | None = None
        self._pending_sd_dir: Path | None = None

    def _send_error(self, code: str, message: str, *, ref_seq: int | None = None, fatal: bool = False) -> None:
        body: dict[str, Any] = {"code": code, "message": message, "fatal": fatal}
        if ref_seq is not None:
            body["ref_seq"] = ref_seq
        self.transport.send_control(MsgKind.ERROR, body)

    def _send_fatal(self, code: str, message: str, detail: str | None = None) -> None:
        body: dict[str, Any] = {"code": code, "message": message}
        if detail is not None:
            body["detail"] = detail
        self.transport.send_control(MsgKind.FATAL, body)

    def _send_storage_state(self, *, requires_reset: bool = False) -> None:
        sd_mounted = False
        sd_image: str | None = None
        sd_dir: str | None = None
        if self._machine is not None and self._machine.sd_disk is not None:
            sd_mounted = True
            sd_image = str(self._machine.sd_disk.image_path)
            sd_sync = getattr(self._machine, "_sd_dir_sync", None)
            if sd_sync is not None:
                sd_dir = str(sd_sync.host_dir)
        elif self._cfg is not None and self._cfg.storage.sd.enabled:
            if self._cfg.storage.sd.host_dir is not None:
                sd_dir = str(self._cfg.storage.sd.host_dir)
            if self._cfg.storage.sd.image_path.exists():
                sd_image = str(self._cfg.storage.sd.image_path)

        pending_str: str | None
        pending_dir_str: str | None
        if self._pending_sd_enabled is False:
            pending_str = None
            pending_dir_str = None
        elif self._pending_sd_dir is not None:
            pending_dir_str = str(self._pending_sd_dir)
            pending_str = str(self._pending_sd_path) if self._pending_sd_path is not None else sd_image
        elif self._pending_sd_path is not None:
            pending_str = str(self._pending_sd_path)
            pending_dir_str = None
        else:
            pending_str = sd_image
            pending_dir_str = sd_dir

        self.transport.send_control(
            MsgKind.STORAGE,
            {
                "sd_mounted": sd_mounted,
                "sd_image": sd_image,
                "pending_sd_image": pending_str,
                "sd_dir": sd_dir,
                "pending_sd_dir": pending_dir_str,
                "requires_reset": requires_reset,
            },
        )

    def _build_config_from_boot(self, params: dict[str, Any]) -> EmulatorConfig:
        cli_overrides: dict[str, Any] = {}
        mapping = {
            "firmware_dir": "firmware",
            "nand_img": "nand_img",
            "factory_archive": "factory_archive",
            "factory_config_dir": "factory_config_dir",
            "sd_img": "sd_img",
            "sd_dir": "sd_dir",
            "sd_pack": "sd_pack",
            "soundfont": "soundfont",
            "slice_size": "slice_size",
            "trace_mmio": "trace_mmio",
            "skip_boot_anim": "skip_boot_anim",
        }
        for src_key, dst_key in mapping.items():
            if src_key in params and params[src_key] is not None:
                cli_overrides[dst_key] = params[src_key]

        if params.get("no_sd") is True:
            cli_overrides["no_sd"] = True
        if "virtual_sim" in params and params["virtual_sim"] is not None:
            if bool(params["virtual_sim"]):
                cli_overrides["virtual_sim"] = True
            else:
                cli_overrides["no_sim"] = True
        if "enable_net" in params and params["enable_net"] is not None:
            if bool(params["enable_net"]):
                cli_overrides["net"] = True
            else:
                cli_overrides["no_net"] = True
        if params.get("https_proxy") is False:
            cli_overrides["no_https_proxy"] = True

        config_path = params.get("config_path")
        search_default = not bool(params.get("no_config", False))
        cfg = load_config(
            config_path=config_path,
            cli_overrides=cli_overrides,
            search_default_files=search_default,
        )

        # Apply pending SD card cold switch if requested prior to reset.
        if self._pending_sd_enabled is not None:
            cfg.storage.sd.enabled = self._pending_sd_enabled
            if self._pending_sd_enabled:
                if self._pending_sd_dir is not None:
                    cfg.storage.sd.host_dir = self._pending_sd_dir
                    if self._pending_sd_path is not None:
                        cfg.storage.sd.image_path = self._pending_sd_path
                elif self._pending_sd_path is not None:
                    cfg.storage.sd.host_dir = None
                    cfg.storage.sd.image_path = self._pending_sd_path
                    cfg.storage.sd.auto_build = False
            else:
                cfg.storage.sd.host_dir = None

        audio_sink_mode = str(params.get("audio_sink", "protocol")).lower()
        if audio_sink_mode not in ("protocol", "pygame", "none"):
            raise ValueError(f"Unsupported audio_sink mode: {audio_sink_mode!r}")
        self._audio_sink_mode = audio_sink_mode
        cfg.audio.enabled = audio_sink_mode != "none"

        camera_mode = str(params.get("camera_mode", "external")).lower()
        if camera_mode not in ("external", "host", "synthetic", "none"):
            raise ValueError(f"Unsupported camera_mode: {camera_mode!r}")
        self._camera_mode = camera_mode
        if camera_mode == "none":
            cfg.camera.enabled = False
            cfg.camera.device = None
        elif camera_mode == "synthetic":
            cfg.camera.enabled = True
            cfg.camera.device = "synthetic"
        elif camera_mode == "host":
            cfg.camera.enabled = True
            dev = params.get("camera_device")
            if dev is not None:
                cfg.camera.device = str(dev)
            elif cfg.camera.device is None:
                from ..hle.camera import discover_camera_device

                cfg.camera.device = discover_camera_device(cfg.camera.ffmpeg_bin) or "synthetic"
        else:
            cfg.camera.enabled = True
            cfg.camera.device = "external"

        return cfg

    def _create_audio_sink(self, cfg: EmulatorConfig) -> Any:
        if self._audio_sink_mode == "none":
            try:
                from ..hle.audio.sinks import NullAudioSink

                return NullAudioSink(sample_rate=cfg.audio.sample_rate)
            except ImportError:
                return None
        if self._audio_sink_mode == "protocol":
            try:
                from ..hle.audio.sinks import ProtocolSink

                return ProtocolSink(
                    transport=self.transport,
                    wav_chunks=self._audio_wav_chunks,
                    encoded_audio=self._audio_encoded,
                    sample_rate=cfg.audio.sample_rate,
                    soundfont_path=cfg.audio.soundfont_path,
                    ffmpeg_bin=cfg.audio.ffmpeg_bin,
                    fluidsynth_bin=cfg.audio.fluidsynth_bin,
                )
            except ImportError:
                cfg.audio.enabled = False
                return None
        return None

    def _create_camera_source(self, cfg: EmulatorConfig) -> tuple[Any, Callable[[bool, int, int], None] | None]:
        def _emit_cam_req(active: bool, w: int, h: int) -> None:
            self.transport.send_control(MsgKind.CAMERA_REQUEST, {"active": active, "w": int(w), "h": int(h)})

        if self._camera_mode == "external":
            try:
                from ..hle.camera.external import ExternalFrameSource

                src = ExternalFrameSource(
                    width=cfg.camera.source_width,
                    height=cfg.camera.source_height,
                    on_camera_request=_emit_cam_req,
                )
                return src, _emit_cam_req
            except ImportError:
                cfg.camera.device = "synthetic"
                return None, _emit_cam_req
        return None, None

    def _close_machine(self) -> None:
        self.transport.set_fast_handler(MsgKind.AUDIO_HAS_REPLY, None)
        if self._machine is not None:
            try:
                self._machine.close()
            finally:
                self._machine = None
                self._runner = None
                self._skipper = None
                self._audio_sink = None
                self._camera_source = None

    def _perform_reset(self) -> None:
        """Stop the current machine cleanly before booting a fresh instance."""
        old_runner = self._runner
        if old_runner is not None:
            old_runner.pause()
        self._close_machine()
        self.transport.clear_pending_frame()
        self._booted = False
        try:
            self._boot_machine(self._boot_params)
        except Exception as exc:
            self._close_machine()
            self._booted = False
            self._send_fatal("reset_failed", str(exc))
            self._halted = True
            self._exit_code = 1

    def _handle_transport_eof(self) -> None:
        """Emit a fatal protocol_error and non-zero exit when EOF was caused by a wire read error."""
        if self._shutdown_requested or self._halted:
            return
        err = self.transport.read_error
        if isinstance(err, (ProtocolError, ValueError)):
            self.transport.clear_pending_frame()
            self._send_error("protocol_error", str(err), fatal=True)
            self._halted = True
            self._exit_code = 2

    def _boot_machine(self, params: dict[str, Any]) -> None:
        cfg = self._build_config_from_boot(params)
        if cfg.firmware.dir is None:
            raise ValueError("Firmware directory is not configured in boot message, config, or MTK6235_FIRMWARE_DIR")
        if not cfg.firmware.dir.is_dir():
            raise FileNotFoundError(f"Firmware directory not found: {cfg.firmware.dir}")

        audio_sink = self._create_audio_sink(cfg)
        camera_source, cam_req_cb = self._create_camera_source(cfg)

        def _on_frame(frame_bytes: bytes) -> None:
            self.transport.send_latest_frame(
                frame_bytes,
                width=LCD_WIDTH,
                height=LCD_HEIGHT,
                roi_x=0,
                roi_y=0,
                fmt=PIXEL_FMT_RGB24,
            )

        def _on_milestone(name: str, addr: int) -> None:
            self.transport.send_control(MsgKind.MILESTONE, {"name": name, "addr": int(addr)})

        def _on_device_state(state: dict[str, object]) -> None:
            self.transport.send_control(MsgKind.DEVICE_STATE, dict(state))

        machine = self._machine_cls.from_config(
            copy.deepcopy(cfg),
            on_frame=_on_frame,
            on_milestone=_on_milestone,
            on_device_state=_on_device_state,
            audio_sink=audio_sink,
            camera_source=camera_source,
            on_camera_request=cam_req_cb,
        )
        skipper = BootAnimSkipper(machine) if cfg.runtime.skip_boot_anim else None
        runner = MachineRunner(
            machine,
            throttle=cfg.ui.throttle,
            slice_size=cfg.runtime.slice_size,
            on_step=skipper.step if skipper is not None else None,
        )

        self._cfg = cfg
        self._machine = machine
        self._runner = runner
        self._skipper = skipper
        self._audio_sink = audio_sink
        self._camera_source = camera_source
        self._booted = True

        if hasattr(audio_sink, "resolve_has_reply"):
            def _on_fast_has_reply(frame: Frame) -> None:
                body = decode_control(frame)
                audio_id = body.get("id")
                has_val = body.get("has")
                if isinstance(audio_id, str) and isinstance(has_val, bool):
                    audio_sink.resolve_has_reply(audio_id, has_val)

            self.transport.set_fast_handler(MsgKind.AUDIO_HAS_REPLY, _on_fast_has_reply)
        else:
            self.transport.set_fast_handler(MsgKind.AUDIO_HAS_REPLY, None)

        self.transport.send_control(
            MsgKind.READY,
            {
                "firmware_dir": str(machine.firmware_dir),
                "symbols_count": len(machine.syms),
                "width": LCD_WIDTH,
                "height": LCD_HEIGHT,
                "sd_mounted": machine.sd_disk is not None,
                "audio_sink": self._audio_sink_mode,
                "camera_mode": self._camera_mode,
            },
        )
        self._send_storage_state(requires_reset=False)
        self.transport.send_control(MsgKind.DEVICE_STATE, dict(machine.device_state))

    def _handle_hello(self, frame: Frame) -> bool:
        body = decode_control(frame)
        raw_min = body.get("min_version")
        raw_max = body.get("max_version")
        if (
            not isinstance(raw_min, str)
            or not isinstance(raw_max, str)
            or not raw_min.strip()
            or not raw_max.strip()
        ):
            self._send_error(
                "invalid_hello",
                "hello requires non-empty string min_version and max_version",
                ref_seq=frame.seq,
                fatal=True,
            )
            self._exit_code = 2
            return False
        min_ver = raw_min
        max_ver = raw_max
        try:
            negotiated = negotiate_version(min_ver, max_ver)
        except ProtocolError as exc:
            self._send_error("incompatible_protocol", str(exc), ref_seq=frame.seq, fatal=True)
            self._exit_code = 2
            return False

        self._negotiated = True
        capabilities = body.get("capabilities")
        self._audio_wav_chunks = isinstance(capabilities, list) and "audio_wav_chunks" in capabilities
        self._audio_encoded = isinstance(capabilities, list) and "audio_encoded" in capabilities
        self.transport.send_control(
            MsgKind.HELLO_ACK,
            {
                "protocol_version": negotiated,
                "package_version": _get_package_version(),
                "capabilities": [
                    "audio_protocol",
                    *(["audio_wav_chunks"] if self._audio_wav_chunks else []),
                    *(["audio_encoded"] if self._audio_encoded else []),
                    "camera_external",
                    "power_env",
                    "device_state",
                    "screenshot",
                    "sd_cold_switch",
                ],
            },
        )
        return True

    def _handle_runtime_frame(self, frame: Frame) -> bool:
        """Queue or execute a single inbound frame. Returns True if it represents a key event."""
        kind = frame.kind

        if kind == MsgKind.PING:
            body = decode_control(frame)
            resp: dict[str, Any] = {}
            if "ts" in body:
                resp["ts"] = body["ts"]
            self.transport.send_control(MsgKind.PONG, resp)
            return False

        if kind == MsgKind.SHUTDOWN:
            self._shutdown_requested = True
            self._close_machine()
            self.transport.clear_pending_frame()
            self.transport.send_control(MsgKind.SHUTDOWN_ACK, {"flushed": True})
            return False

        if not self._negotiated:
            if kind == MsgKind.HELLO:
                if not self._handle_hello(frame):
                    self._shutdown_requested = True
                return False
            self._send_error("not_negotiated", f"{kind.name} received before hello", ref_seq=frame.seq)
            return False

        if kind == MsgKind.HELLO:
            self._send_error("already_negotiated", "Duplicate hello received", ref_seq=frame.seq)
            return False

        if kind == MsgKind.BOOT:
            if self._booted:
                self._send_error("already_booted", "Machine already booted; use run_control reset", ref_seq=frame.seq)
                return False
            params = decode_control(frame)
            self._boot_params = dict(params)
            try:
                self._boot_machine(self._boot_params)
            except Exception as exc:
                self._close_machine()
                self._booted = False
                self._send_error("boot_failed", str(exc), ref_seq=frame.seq)
            return False

        if not self._booted or self._machine is None or self._runner is None:
            self._send_error("not_booted", f"{kind.name} rejected before boot completed", ref_seq=frame.seq)
            return False

        machine = self._machine
        runner = self._runner

        if kind == MsgKind.AUDIO_HAS_REPLY:
            body = decode_control(frame)
            audio_id = body.get("id")
            has_val = body.get("has")
            if isinstance(audio_id, str) and isinstance(has_val, bool):
                if hasattr(self._audio_sink, "resolve_has_reply"):
                    self._audio_sink.resolve_has_reply(audio_id, has_val)
            return False

        if kind == MsgKind.KEY:
            body = decode_control(frame)
            code = body.get("code")
            down = body.get("down")
            if not isinstance(code, str) or not isinstance(down, bool):
                self._send_error("invalid_key", "key requires string 'code' and bool 'down'", ref_seq=frame.seq)
                return False
            req_seq = frame.seq

            def _do_key() -> None:
                ok = machine.keypad.press(code) if down else machine.keypad.release(code)
                if not ok:
                    self._send_error("invalid_key", f"Unknown key code: {code!r}", ref_seq=req_seq)

            runner.enqueue(_do_key)
            return down

        if kind == MsgKind.KEY_RELEASE_ALL:
            runner.enqueue(machine.keypad.release_all)
            return True

        if kind == MsgKind.RUN_CONTROL:
            body = decode_control(frame)
            op = body.get("op")
            req_seq = frame.seq
            if op == "pause":

                def _do_pause() -> None:
                    runner.pause()
                    backend = getattr(machine.audio, "backend", None)
                    if backend is not None:
                        for ch in range(8):
                            backend.pause_channel(ch)

                runner.enqueue(_do_pause)
            elif op == "resume":

                def _do_resume() -> None:
                    backend = getattr(machine.audio, "backend", None)
                    if backend is not None:
                        for ch in range(8):
                            backend.unpause_channel(ch)
                    runner.resume()

                runner.enqueue(_do_resume)
            elif op == "speed":
                raw_speed = body.get("speed")
                try:
                    spd = float(raw_speed)
                    if not (0.0 < spd <= 20.0):
                        raise ValueError("speed out of range (0, 20]")
                except (TypeError, ValueError) as exc:
                    self._send_error("invalid_speed", str(exc), ref_seq=req_seq)
                    return False
                runner.enqueue(lambda s=spd: runner.set_speed(s))
            elif op == "reset":
                self._perform_reset()
            else:
                self._send_error("invalid_run_control", f"Unknown run_control op: {op!r}", ref_seq=req_seq)
            return False

        if kind == MsgKind.SD:
            body = decode_control(frame)
            op = body.get("op")
            if op == "insert":
                raw_dir = body.get("dir")
                raw_img = body.get("image")
                if isinstance(raw_dir, str) and raw_dir.strip():
                    dir_path = Path(raw_dir).expanduser()
                    if not dir_path.is_dir():
                        self._send_error("sd_not_found", f"SD directory not found: {dir_path}", ref_seq=frame.seq)
                        return False
                    self._pending_sd_enabled = True
                    self._pending_sd_dir = dir_path
                    self._pending_sd_path = (
                        Path(raw_img).expanduser() if isinstance(raw_img, str) and raw_img.strip() else None
                    )
                    self._send_storage_state(requires_reset=True)
                    return False

                if not isinstance(raw_img, str) or not raw_img.strip():
                    self._send_error(
                        "invalid_sd",
                        "sd insert requires non-empty 'dir' or 'image' path",
                        ref_seq=frame.seq,
                    )
                    return False
                img_path = Path(raw_img).expanduser()
                if not img_path.is_file():
                    self._send_error("sd_not_found", f"SD image not found: {img_path}", ref_seq=frame.seq)
                    return False
                self._pending_sd_enabled = True
                self._pending_sd_dir = None
                self._pending_sd_path = img_path
                self._send_storage_state(requires_reset=True)
            elif op == "eject":
                self._pending_sd_enabled = False
                self._pending_sd_dir = None
                self._pending_sd_path = None
                self._send_storage_state(requires_reset=True)
            else:
                self._send_error("invalid_sd", f"Unknown sd op: {op!r}", ref_seq=frame.seq)
            return False

        if kind == MsgKind.CAMERA_FRAME:
            cam = decode_camera_frame(frame)
            if hasattr(self._camera_source, "push_frame"):
                runner.enqueue(
                    lambda c=cam: self._camera_source.push_frame(c.width, c.height, c.rgb24)
                )
            return False

        if kind == MsgKind.POWER_ENV:
            body = decode_control(frame)
            battery_pct = body.get("battery_pct")
            charger = body.get("charger")
            headset = body.get("headset")
            if battery_pct is not None and (isinstance(battery_pct, bool) or not isinstance(battery_pct, int)):
                self._send_error("invalid_power_env", "battery_pct must be int", ref_seq=frame.seq)
                return False
            if charger is not None and not isinstance(charger, bool):
                self._send_error("invalid_power_env", "charger must be bool", ref_seq=frame.seq)
                return False
            if headset is not None and not isinstance(headset, bool):
                self._send_error("invalid_power_env", "headset must be bool", ref_seq=frame.seq)
                return False

            def _do_power_env() -> None:
                if hasattr(machine, "set_power_env"):
                    machine.set_power_env(battery_pct=battery_pct, charger=charger, headset=headset)

            runner.enqueue(_do_power_env)
            return False

        if kind == MsgKind.SCREENSHOT:
            body = decode_control(frame)
            fmt_str = str(body.get("format", "png")).lower()
            if fmt_str not in ("png", "rgb24"):
                self._send_error("invalid_screenshot_format", f"Unsupported format: {fmt_str!r}", ref_seq=frame.seq)
                return False

            def _do_screenshot() -> None:
                fb = bytes(machine.lcd.framebuffer)
                if fmt_str == "rgb24":
                    self.transport.send_screenshot_data(LCD_WIDTH, LCD_HEIGHT, fb, fmt=SCREENSHOT_FMT_RGB24)
                else:
                    img = Image.frombytes("RGB", (LCD_WIDTH, LCD_HEIGHT), fb)
                    buf = io.BytesIO()
                    img.save(buf, format="PNG")
                    self.transport.send_screenshot_data(
                        LCD_WIDTH, LCD_HEIGHT, buf.getvalue(), fmt=SCREENSHOT_FMT_PNG
                    )

            runner.enqueue(_do_screenshot)
            return False

        self._send_error("unsupported_message", f"Unsupported host message kind: {kind.name}", ref_seq=frame.seq)
        return False

    def run(self) -> int:
        """Run the sidecar event & emulation loop until shutdown, EOF, or fatal error."""
        self.transport.start()
        pending_key_event = False
        try:
            while not self._shutdown_requested and not self._halted:
                if self._stop_flag is not None and self._stop_flag():
                    break

                if not self._booted or self._runner is None or self._runner.paused:
                    frame = self.transport.recv(timeout=0.05)
                    if frame is None:
                        if self.transport.eof:
                            self._handle_transport_eof()
                            break
                        if self._runner is not None:
                            self._runner.drain_commands()
                        continue
                    prev_runner = self._runner
                    try:
                        if self._handle_runtime_frame(frame):
                            pending_key_event = True
                    except ProtocolError as exc:
                        self._send_error("protocol_error", str(exc), ref_seq=frame.seq)
                    if self._runner is not prev_runner:
                        pending_key_event = False
                    if self._runner is not None and not self._shutdown_requested and not self._halted:
                        self._runner.drain_commands()
                    continue

                had_key_event = pending_key_event
                pending_key_event = False
                saw_eof = False
                for item in self.transport.try_recv_all():
                    if item is None:
                        saw_eof = True
                        break
                    prev_runner = self._runner
                    try:
                        if self._handle_runtime_frame(item):
                            had_key_event = True
                    except ProtocolError as exc:
                        self._send_error("protocol_error", str(exc), ref_seq=item.seq)
                    if self._runner is not prev_runner:
                        had_key_event = False
                    if self._shutdown_requested or self._halted:
                        break

                if saw_eof:
                    self._handle_transport_eof()
                    break
                if self._shutdown_requested or self._halted:
                    break

                runner = self._runner
                machine = self._machine
                if runner is not None and machine is not None and not runner.paused:
                    ok = runner.run_frame(had_key_event=had_key_event)
                    if self._runner is not runner or self._machine is not machine or self._halted:
                        continue
                    if not ok:
                        self._exit_code = runner.exit_code or 1
                        self._halted = True
                        self.transport.clear_pending_frame()
                        self._send_fatal(
                            "emulation_halted",
                            "Machine halted during slice execution",
                            detail=machine.diag.fatal_error,
                        )
                        break

                    stats = runner.sample_stats(1.0)
                    if stats is not None:
                        self.transport.send_control(
                            MsgKind.STATS,
                            {
                                "speed": round(stats.speed, 4),
                                "fps": round(stats.fps, 2),
                                "tdma_ticks": stats.tdma_ticks,
                                "total_steps": stats.total_steps,
                                "frame_count": stats.frame_count,
                                "paused": stats.paused,
                            },
                        )

                    # Yield slightly once RTOS real-time pacing is active; stay tight during cold boot.
                    if getattr(machine, "_rtos_started", False) and runner.throttle:
                        next_frame = self.transport.recv(timeout=0.004)
                        if next_frame is None:
                            if self.transport.eof:
                                self._handle_transport_eof()
                                break
                        else:
                            prev_runner = self._runner
                            try:
                                if self._handle_runtime_frame(next_frame):
                                    pending_key_event = True
                            except ProtocolError as exc:
                                self._send_error("protocol_error", str(exc), ref_seq=next_frame.seq)
                            if self._runner is not prev_runner:
                                pending_key_event = False
        except KeyboardInterrupt:
            self._exit_code = 130
        finally:
            self._close_machine()
            self.transport.close(drain=self._shutdown_requested or self._halted)
        return self._exit_code

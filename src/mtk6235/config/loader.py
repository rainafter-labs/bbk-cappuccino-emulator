from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .env import apply_env_overrides, expand_path
from .schema import EmulatorConfig


def _as_opt_path(
    val: Any,
    *,
    base_dir: Path,
    env: Mapping[str, str],
) -> Path | None:
    if val is None or val == "":
        return None
    return expand_path(str(val), base_dir=base_dir, env=env)


def _expand_bin(raw: Any, *, base_dir: Path, env: Mapping[str, str]) -> str:
    text = str(raw).strip()
    if any(ch in text for ch in ("/", "\\", "~", "$", "%")):
        return str(expand_path(text, base_dir=base_dir, env=env))
    return text


def _apply_toml_dict(
    cfg: EmulatorConfig,
    data: dict[str, Any],
    *,
    base_dir: Path,
    env: Mapping[str, str],
) -> None:
    fw = data.get("firmware")
    if isinstance(fw, dict):
        if "dir" in fw:
            cfg.firmware.dir = _as_opt_path(fw["dir"], base_dir=base_dir, env=env)
        for key in ("rom", "secondary_rom", "demand_paging_rom"):
            if key in fw and fw[key] is not None:
                setattr(cfg.firmware, key, str(fw[key]))
        if "symbols" in fw:
            sym = fw["symbols"]
            cfg.firmware.symbols = str(sym) if sym not in (None, "") else None
        for key in ("secondary_rom_offset", "ram_size", "demand_paging_size"):
            if key in fw and fw[key] is not None:
                setattr(cfg.firmware, key, int(fw[key]))

    storage = data.get("storage")
    if isinstance(storage, dict):
        nand = storage.get("nand")
        if isinstance(nand, dict):
            if "image_path" in nand and nand["image_path"]:
                cfg.storage.nand.image_path = expand_path(str(nand["image_path"]), base_dir=base_dir, env=env)
            for key in ("factory_archive", "factory_config_dir", "extra_dir"):
                if key in nand:
                    setattr(cfg.storage.nand, key, _as_opt_path(nand[key], base_dir=base_dir, env=env))
            if "auto_build" in nand:
                cfg.storage.nand.auto_build = bool(nand["auto_build"])
            if "unrar_bin" in nand and nand["unrar_bin"]:
                cfg.storage.nand.unrar_bin = _expand_bin(nand["unrar_bin"], base_dir=base_dir, env=env)

        sd = storage.get("sd")
        if isinstance(sd, dict):
            if "enabled" in sd:
                cfg.storage.sd.enabled = bool(sd["enabled"])
            if "image_path" in sd and sd["image_path"]:
                cfg.storage.sd.image_path = expand_path(str(sd["image_path"]), base_dir=base_dir, env=env)
            for key in ("host_dir", "pack_dir", "extra_tree"):
                if key in sd:
                    setattr(cfg.storage.sd, key, _as_opt_path(sd[key], base_dir=base_dir, env=env))
            for key in ("total_sectors", "sectors_per_cluster"):
                if key in sd and sd[key] is not None:
                    setattr(cfg.storage.sd, key, int(sd[key]))
            if "auto_build" in sd:
                cfg.storage.sd.auto_build = bool(sd["auto_build"])
            if "pack_mappings" in sd and isinstance(sd["pack_mappings"], dict):
                cfg.storage.sd.pack_mappings = {str(k): str(v) for k, v in sd["pack_mappings"].items()}

    sim = data.get("sim")
    if isinstance(sim, dict):
        if "enabled" in sim:
            cfg.sim.enabled = bool(sim["enabled"])
        for key in ("plmn", "spn", "imsi", "iccid"):
            if key in sim and sim[key] is not None:
                setattr(cfg.sim, key, str(sim[key]))
        if "rssi_level" in sim and sim["rssi_level"] is not None:
            cfg.sim.rssi_level = int(sim["rssi_level"])

    audio = data.get("audio")
    if isinstance(audio, dict):
        if "enabled" in audio:
            val = audio["enabled"]
            cfg.audio.enabled = None if val in (None, "auto", "") else bool(val)
        if "soundfont_path" in audio:
            cfg.audio.soundfont_path = _as_opt_path(audio["soundfont_path"], base_dir=base_dir, env=env)
        if "sample_rate" in audio and audio["sample_rate"] is not None:
            cfg.audio.sample_rate = int(audio["sample_rate"])
        for key in ("keytone_volume", "tone_volume", "media_volume"):
            if key in audio and audio[key] is not None:
                setattr(cfg.audio, key, float(audio[key]))
        for key in ("ffmpeg_bin", "fluidsynth_bin"):
            if key in audio and audio[key]:
                setattr(cfg.audio, key, _expand_bin(audio[key], base_dir=base_dir, env=env))

    camera = data.get("camera")
    if isinstance(camera, dict):
        if "enabled" in camera:
            cfg.camera.enabled = bool(camera["enabled"])
        if "device" in camera:
            dev = camera["device"]
            cfg.camera.device = str(dev) if dev not in (None, "") else None
        for key in ("source_width", "source_height", "default_video_fps", "jpeg_min_quality"):
            if key in camera and camera[key] is not None:
                setattr(cfg.camera, key, int(camera[key]))
        if "ffmpeg_bin" in camera and camera["ffmpeg_bin"]:
            cfg.camera.ffmpeg_bin = _expand_bin(camera["ffmpeg_bin"], base_dir=base_dir, env=env)

    network = data.get("network")
    if isinstance(network, dict):
        for key in ("enabled", "https_proxy"):
            if key in network:
                setattr(cfg.network, key, bool(network[key]))
        for key in ("proxy_host", "virtual_local_ip", "virtual_dns_primary", "virtual_dns_secondary"):
            if key in network and network[key]:
                setattr(cfg.network, key, str(network[key]))
        if "timeout" in network and network["timeout"] is not None:
            cfg.network.timeout = float(network["timeout"])
        for key in (
            "proxy_port",
            "max_sockets",
            "max_request_body_bytes",
            "max_response_body_bytes",
            "max_decompressed_bytes",
            "max_image_pixels",
            "max_html_body_bytes",
            "max_image_dim",
        ):
            if key in network and network[key] is not None:
                setattr(cfg.network, key, int(network[key]))
        if "dead_relay_hosts" in network and isinstance(network["dead_relay_hosts"], list):
            cfg.network.dead_relay_hosts = tuple(str(x) for x in network["dead_relay_hosts"])
        if "cmwap_gateways" in network and isinstance(network["cmwap_gateways"], list):
            gateways: list[tuple[str, int]] = []
            for item in network["cmwap_gateways"]:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    gateways.append((str(item[0]), int(item[1])))
            cfg.network.cmwap_gateways = tuple(gateways)

    ui = data.get("ui")
    if isinstance(ui, dict):
        if "scale" in ui and ui["scale"] is not None:
            cfg.ui.scale = int(ui["scale"])
        if "throttle" in ui:
            cfg.ui.throttle = bool(ui["throttle"])
        if "window_title" in ui and ui["window_title"]:
            cfg.ui.window_title = str(ui["window_title"])

    runtime = data.get("runtime")
    if isinstance(runtime, dict):
        for key in ("headless", "trace_mmio", "skip_boot_anim"):
            if key in runtime:
                setattr(cfg.runtime, key, bool(runtime[key]))
        for key in ("max_steps", "slice_size"):
            if key in runtime and runtime[key] is not None:
                setattr(cfg.runtime, key, int(runtime[key]))
        if "dump_fb_dir" in runtime:
            cfg.runtime.dump_fb_dir = _as_opt_path(runtime["dump_fb_dir"], base_dir=base_dir, env=env)


def _apply_cli_overrides(cfg: EmulatorConfig, overrides: Mapping[str, Any]) -> bool:
    """Apply non-None CLI overrides and return True if SIM was explicitly disabled."""
    sim_explicit_false = False
    if overrides.get("firmware") is not None:
        cfg.firmware.dir = expand_path(str(overrides["firmware"]), base_dir=Path.cwd())
    if overrides.get("headless") is not None:
        cfg.runtime.headless = bool(overrides["headless"])
    if overrides.get("max_steps") is not None:
        cfg.runtime.max_steps = int(overrides["max_steps"])
    if overrides.get("slice_size") is not None:
        cfg.runtime.slice_size = int(overrides["slice_size"])
    if overrides.get("trace_mmio") is not None:
        cfg.runtime.trace_mmio = bool(overrides["trace_mmio"])
    if overrides.get("dump_fb") is not None:
        cfg.runtime.dump_fb_dir = expand_path(str(overrides["dump_fb"]), base_dir=Path.cwd())
    if overrides.get("skip_boot_anim") is not None:
        cfg.runtime.skip_boot_anim = bool(overrides["skip_boot_anim"])
    if overrides.get("scale") is not None:
        cfg.ui.scale = int(overrides["scale"])
    if overrides.get("unthrottled") is not None:
        cfg.ui.throttle = not bool(overrides["unthrottled"])

    if overrides.get("nand_img") is not None:
        cfg.storage.nand.image_path = expand_path(str(overrides["nand_img"]), base_dir=Path.cwd())
    if overrides.get("factory_archive") is not None:
        cfg.storage.nand.factory_archive = expand_path(str(overrides["factory_archive"]), base_dir=Path.cwd())
    if overrides.get("factory_config_dir") is not None:
        cfg.storage.nand.factory_config_dir = expand_path(
            str(overrides["factory_config_dir"]), base_dir=Path.cwd()
        )

    if overrides.get("sd_img") is not None:
        cfg.storage.sd.image_path = expand_path(str(overrides["sd_img"]), base_dir=Path.cwd())
    if overrides.get("sd_dir") is not None:
        cfg.storage.sd.host_dir = expand_path(str(overrides["sd_dir"]), base_dir=Path.cwd())
    if overrides.get("sd_pack") is not None:
        cfg.storage.sd.pack_dir = expand_path(str(overrides["sd_pack"]), base_dir=Path.cwd())
    if overrides.get("no_sd"):
        cfg.storage.sd.enabled = False

    if overrides.get("no_sim"):
        cfg.sim.enabled = False
        sim_explicit_false = True
    elif overrides.get("virtual_sim"):
        cfg.sim.enabled = True

    if overrides.get("no_audio"):
        cfg.audio.enabled = False
    if overrides.get("soundfont") is not None:
        cfg.audio.soundfont_path = expand_path(str(overrides["soundfont"]), base_dir=Path.cwd())

    if overrides.get("no_camera"):
        cfg.camera.enabled = False
        cfg.camera.device = None
    elif overrides.get("camera") is not None:
        cfg.camera.enabled = True
        cfg.camera.device = str(overrides["camera"])

    if overrides.get("no_net"):
        cfg.network.enabled = False
    elif overrides.get("net"):
        cfg.network.enabled = True
    if overrides.get("no_https_proxy"):
        cfg.network.https_proxy = False

    return sim_explicit_false


def load_config(
    *,
    config_path: str | Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    search_default_files: bool = True,
) -> EmulatorConfig:
    """Load EmulatorConfig using precedence: defaults < TOML < core path env vars < CLI."""
    cfg = EmulatorConfig()
    base_env = dict(os.environ if environ is None else environ)

    # 1. Resolve and load TOML config (explicit > MTK6235_CONFIG > ./emulator.toml)
    resolved_cfg_path: Path | None = None
    if config_path is not None:
        resolved_cfg_path = expand_path(config_path, base_dir=Path.cwd(), env=base_env)
        if not resolved_cfg_path.is_file():
            raise FileNotFoundError(f"Config file not found: {resolved_cfg_path}")
    elif "MTK6235_CONFIG" in base_env:
        cfg_env_val = base_env["MTK6235_CONFIG"].strip()
        if cfg_env_val:
            resolved_cfg_path = expand_path(cfg_env_val, base_dir=Path.cwd(), env=base_env)
            if not resolved_cfg_path.is_file():
                raise FileNotFoundError(f"Config file from MTK6235_CONFIG not found: {resolved_cfg_path}")
    elif search_default_files:
        default_toml = Path.cwd() / "emulator.toml"
        if default_toml.is_file():
            resolved_cfg_path = default_toml

    if resolved_cfg_path is not None:
        with open(resolved_cfg_path, "rb") as f:
            toml_data = tomllib.load(f)
        _apply_toml_dict(cfg, toml_data, base_dir=resolved_cfg_path.parent, env=base_env)

    # 2. Overlay core asset-path MTK6235_* environment variables
    apply_env_overrides(cfg, base_env, base_dir=Path.cwd())

    # 3. Overlay CLI arguments
    sim_explicit_false = False
    if cli_overrides:
        sim_explicit_false = _apply_cli_overrides(cfg, cli_overrides)

    # 4. Coupled defaults (--net implies virtual SIM unless --no-sim)
    if cfg.network.enabled and not sim_explicit_false:
        cfg.sim.enabled = True

    return cfg

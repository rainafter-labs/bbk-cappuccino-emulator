from __future__ import annotations

import argparse
from collections.abc import Sequence

from .config.loader import load_config
from .core.boot_skipper import BootAnimSkipper
from .core.machine import MT6235Machine
from .hle.camera import discover_camera_device
from .platform import configure_console_io


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="BBK i518B (MT6235B) Unicorn emulator")
    parser.add_argument("--config", default=None, help="Path to TOML configuration file (default: emulator.toml)")
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore default ./emulator.toml discovery",
    )
    parser.add_argument("--firmware", default=None, help="Path to firmware directory")
    parser.add_argument("--headless", action="store_true", default=None, help="Run without GUI window")
    parser.add_argument("--max-steps", type=int, default=None, help="Max instruction slices")
    parser.add_argument("--slice-size", type=int, default=None, help="Instruction count per slice")
    parser.add_argument("--trace-mmio", action="store_true", default=None, help="Log all MMIO accesses")
    parser.add_argument("--dump-fb", default=None, help="Directory to dump LCD PNG frames")
    parser.add_argument("--scale", type=int, default=None, help="GUI window integer scale factor")
    parser.add_argument(
        "--skip-boot-anim",
        action="store_true",
        default=None,
        help="Automatically press OK after boot video starts to enter desktop faster",
    )
    parser.add_argument(
        "--unthrottled",
        action="store_true",
        default=None,
        help="Disable 1.0x real-time RTOS clock pacing in GUI mode",
    )
    parser.add_argument("--nand-img", default=None, help="Path to virtual NAND FAT16 image")
    parser.add_argument("--factory-archive", default=None, help="Path to factory config archive (.rar/.zip)")
    parser.add_argument("--factory-config-dir", default=None, help="Path to pre-extracted factory config directory")
    parser.add_argument("--sd-img", default=None, help="Path to virtual TF/SD card FAT16 image")
    parser.add_argument("--sd-dir", default=None, help="Path to host directory synced bidirectionally as TF/SD card")
    parser.add_argument("--sd-pack", default=None, help="Path to SD card resource pack directory")
    parser.add_argument("--no-sd", action="store_true", default=None, help="Disable virtual TF/SD card (E:\\)")
    parser.add_argument(
        "--virtual-sim",
        action="store_true",
        default=None,
        help="Enable Virtual SIM card with simulated GSM/GPRS network and full signal",
    )
    parser.add_argument("--no-sim", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--no-audio", action="store_true", default=None, help="Disable host audio playback")
    parser.add_argument("--soundfont", default=None, help="Path to SoundFont (.sf2) file for MIDI playback")
    parser.add_argument(
        "--camera",
        default=None,
        help="Host camera device (Linux: /dev/video0, macOS: 0, Windows: video=<name>), 'auto', or 'synthetic' (default: auto-detect in GUI mode)",
    )
    parser.add_argument("--no-camera", action="store_true", default=None, help="Disable camera HLE redirection")
    parser.add_argument(
        "--net",
        action="store_true",
        default=None,
        help="Bridge host network to emulator (auto-enables --virtual-sim)",
    )
    parser.add_argument(
        "--no-https-proxy",
        action="store_true",
        default=None,
        help="Disable transparent HTTP->HTTPS forwarding proxy",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    machine_cls: type[MT6235Machine] = MT6235Machine,
) -> int:
    configure_console_io()
    parser = build_parser()
    args = parser.parse_args(argv)

    cli_overrides = {
        "firmware": args.firmware,
        "headless": args.headless,
        "max_steps": args.max_steps,
        "slice_size": args.slice_size,
        "trace_mmio": args.trace_mmio,
        "dump_fb": args.dump_fb,
        "skip_boot_anim": args.skip_boot_anim,
        "scale": args.scale,
        "unthrottled": args.unthrottled,
        "nand_img": args.nand_img,
        "factory_archive": args.factory_archive,
        "factory_config_dir": args.factory_config_dir,
        "sd_img": args.sd_img,
        "sd_dir": args.sd_dir,
        "sd_pack": args.sd_pack,
        "no_sd": args.no_sd,
        "virtual_sim": args.virtual_sim,
        "no_sim": args.no_sim,
        "no_audio": args.no_audio,
        "soundfont": args.soundfont,
        "camera": args.camera,
        "no_camera": args.no_camera,
        "net": args.net,
        "no_https_proxy": args.no_https_proxy,
    }

    cfg = load_config(
        config_path=args.config,
        cli_overrides=cli_overrides,
        search_default_files=not args.no_config,
    )

    if cfg.firmware.dir is None:
        raise ValueError(
            "Firmware directory is not configured; pass --firmware, set MTK6235_FIRMWARE_DIR, or configure emulator.toml"
        )
    if not cfg.firmware.dir.exists():
        raise FileNotFoundError(f"Firmware directory not found: {cfg.firmware.dir}")

    if not cfg.camera.enabled:
        camera_dev = None
    elif cfg.camera.device is not None:
        camera_dev = cfg.camera.device
    elif not cfg.runtime.headless:
        camera_dev = discover_camera_device(cfg.camera.ffmpeg_bin) or "synthetic"
    else:
        camera_dev = "synthetic"
    cfg.camera.device = camera_dev

    enable_audio = (not cfg.runtime.headless) if cfg.audio.enabled is None else bool(cfg.audio.enabled)
    cfg.audio.enabled = enable_audio

    machine = machine_cls(
        cfg.firmware.dir,
        config=cfg,
        sd_path=str(cfg.storage.sd.image_path) if args.sd_img is not None else None,
        sd_pack_dir=str(cfg.storage.sd.pack_dir) if args.sd_pack is not None else None,
        enable_sd=cfg.storage.sd.enabled,
        enable_virtual_sim=cfg.sim.enabled,
        enable_audio=enable_audio,
        enable_camera=cfg.camera.enabled,
        camera_device=camera_dev,
        enable_net=cfg.network.enabled,
        enable_https_proxy=cfg.network.https_proxy,
        trace_mmio=cfg.runtime.trace_mmio,
        dump_fb=cfg.runtime.dump_fb_dir,
    )
    print(f"Loaded {len(machine.syms)} symbols from {cfg.firmware.dir}")
    if cfg.camera.enabled:
        print(f"[CAMERA] Configured source: {camera_dev}")
    skipper = BootAnimSkipper(machine) if cfg.runtime.skip_boot_anim else None

    if cfg.runtime.headless:
        try:
            if skipper is None:
                if cfg.runtime.slice_size == 250_000:
                    machine.run(max_steps=cfg.runtime.max_steps)
                else:
                    machine.run(max_steps=cfg.runtime.max_steps, slice_size=cfg.runtime.slice_size)
            else:
                steps_done = 0
                while steps_done < cfg.runtime.max_steps:
                    chunk = min(cfg.runtime.slice_size, cfg.runtime.max_steps - steps_done)
                    ok, used = machine.step_slice(chunk)
                    steps_done += used
                    skipper.step()
                    if not ok:
                        break
            print(
                f"Run summary: steps={machine.total_steps}, irqs={machine.irq_injected_count}, "
                f"lcd_frames={machine.lcd.frame_count}, saved_pngs={machine.lcd.saved_count}"
            )
            print("Halted state:")
            print(machine.status_summary())
            return 0 if machine.diag.fatal_error is None else 1
        except KeyboardInterrupt:
            return 130
        finally:
            if hasattr(machine, "close"):
                machine.close()
            else:
                if getattr(machine, "network", None) is not None:
                    machine.network.shutdown()
                if getattr(machine, "camera", None) is not None:
                    machine.camera.shutdown()
                machine.audio.shutdown()
                machine.disk.flush()
                if machine.sd_disk is not None:
                    machine.sd_disk.close()

    try:
        from .ui.sdl_window import run_sdl_loop
    except ImportError as exc:
        raise RuntimeError(
            "GUI mode requires pygame-ce. Install it with `uv sync --extra gui` or `pip install mtk6235-emu[gui]`, "
            "or pass `--headless`."
        ) from exc

    return run_sdl_loop(
        machine,
        scale=cfg.ui.scale,
        on_step=skipper.step if skipper is not None else None,
        throttle=cfg.ui.throttle,
        window_title=cfg.ui.window_title,
    )


if __name__ == "__main__":
    raise SystemExit(main())

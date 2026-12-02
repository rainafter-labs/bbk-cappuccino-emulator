from __future__ import annotations

import argparse
from pathlib import Path

from mtk6235.hle.camera import discover_v4l2_device
from mtk6235.machine import MT6235Machine


class BootAnimSkipper:
    """Automatically presses and releases OK once boot animation key handlers are armed."""

    def __init__(self, machine: MT6235Machine) -> None:
        self._machine = machine
        self._armed = False
        self._pressed = False
        self._released = False
        self._press_tick = 0
        sym = machine.syms.get_symbol("delay_animation_play")
        if sym is not None and not machine.hooks.is_handled(sym.addr):

            def _on_delay(_uc: object, _addr: int) -> None:
                self._armed = True

            machine.hooks.register(
                "BootAnimSkipper.delay_animation_play",
                sym.addr,
                _on_delay,
                return_to_lr=False,
                thumb=(sym.kind == "T"),
                oneshot=True,
            )
        elif sym is not None:
            self._armed = True

    def step(self) -> None:
        if self._released or not self._armed:
            return
        if not self._pressed:
            # Wait until frame 9 so synchronous bootup NVRAM reads finish and won't call ClearKeyEvents
            if self._machine.lcd.frame_count >= 9:
                self._machine.keypad.press("OK")
                self._pressed = True
                self._press_tick = self._machine.tdma_ticks
        elif self._machine.tdma_ticks - self._press_tick >= 30:
            self._machine.keypad.release("OK")
            self._released = True


def main() -> int:
    parser = argparse.ArgumentParser(description="BBK i518B (MT6235B) Unicorn emulator")
    parser.add_argument("--firmware", default="firmware", help="Path to firmware directory")
    parser.add_argument("--headless", action="store_true", help="Run without GUI window")
    parser.add_argument("--max-steps", type=int, default=200_000_000, help="Max instruction slices")
    parser.add_argument("--trace-mmio", action="store_true", help="Log all MMIO accesses")
    parser.add_argument("--dump-fb", default=None, help="Directory to dump LCD PNG frames")
    parser.add_argument("--scale", type=int, default=2, help="GUI window integer scale factor")
    parser.add_argument(
        "--skip-boot-anim",
        action="store_true",
        help="Automatically press OK after boot video starts to enter desktop faster",
    )
    parser.add_argument(
        "--unthrottled",
        action="store_true",
        help="Disable 1.0x real-time RTOS clock pacing in GUI mode",
    )
    parser.add_argument("--sd-img", default=None, help="Path to virtual TF/SD card FAT16 image")
    parser.add_argument("--sd-pack", default=None, help="Path to bbk_i518_pack directory for building SD image")
    parser.add_argument("--no-sd", action="store_true", help="Disable virtual TF/SD card (E:\\)")
    parser.add_argument(
        "--virtual-sim",
        action="store_true",
        help="Enable Virtual SIM card with simulated GSM/GPRS network and full signal",
    )
    parser.add_argument("--no-sim", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-audio", action="store_true", help="Disable host audio playback")
    parser.add_argument(
        "--camera",
        default=None,
        help="Host V4L2 camera device (e.g. /dev/video0), 'auto', or 'synthetic' (default: auto-detect in GUI mode)",
    )
    parser.add_argument("--no-camera", action="store_true", help="Disable camera HLE redirection")
    parser.add_argument(
        "--net",
        action="store_true",
        help="Bridge host network to emulator (auto-enables --virtual-sim)",
    )
    parser.add_argument(
        "--no-https-proxy",
        action="store_true",
        help="Disable transparent HTTP->HTTPS forwarding proxy",
    )
    args = parser.parse_args()

    fw_dir = Path(args.firmware)
    if not fw_dir.exists():
        raise FileNotFoundError(f"Firmware directory not found: {fw_dir}")

    if args.no_camera:
        camera_dev = None
    elif args.camera is not None:
        camera_dev = args.camera
    elif not args.headless:
        camera_dev = discover_v4l2_device() or "synthetic"
    else:
        camera_dev = "synthetic"

    enable_vsim = bool((args.virtual_sim or args.net) and not args.no_sim)
    machine = MT6235Machine(
        fw_dir,
        sd_path=args.sd_img,
        sd_pack_dir=args.sd_pack,
        enable_sd=not args.no_sd,
        enable_virtual_sim=enable_vsim,
        enable_audio=(not args.headless) and (not args.no_audio),
        enable_camera=not args.no_camera,
        camera_device=camera_dev,
        enable_net=args.net,
        enable_https_proxy=not args.no_https_proxy,
        trace_mmio=args.trace_mmio,
        dump_fb=args.dump_fb,
    )
    print(f"Loaded {len(machine.syms)} symbols from {fw_dir}")
    if not args.no_camera:
        print(f"[CAMERA] Configured source: {camera_dev}")
    skipper = BootAnimSkipper(machine) if args.skip_boot_anim else None

    if args.headless:
        try:
            if skipper is None:
                machine.run(max_steps=args.max_steps)
            else:
                steps_done = 0
                while steps_done < args.max_steps:
                    chunk = min(250_000, args.max_steps - steps_done)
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
        finally:
            if getattr(machine, "network", None) is not None:
                machine.network.shutdown()
            if getattr(machine, "camera", None) is not None:
                machine.camera.shutdown()
            machine.audio.shutdown()
            machine.disk.flush()
            if machine.sd_disk is not None:
                machine.sd_disk.close()

    from mtk6235.ui.sdl_window import run_sdl_loop

    return run_sdl_loop(
        machine,
        scale=args.scale,
        on_step=skipper.step if skipper is not None else None,
        throttle=not args.unthrottled,
    )


if __name__ == "__main__":
    raise SystemExit(main())

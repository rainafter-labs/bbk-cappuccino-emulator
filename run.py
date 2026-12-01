from __future__ import annotations

import argparse
from pathlib import Path

from unicorn import UC_HOOK_CODE

from mtk6235.machine import MT6235Machine


class BootAnimSkipper:
    """Automatically presses and releases OK once boot animation key handlers are armed."""

    def __init__(self, machine: MT6235Machine) -> None:
        self._machine = machine
        self._armed = False
        self._pressed = False
        self._released = False
        self._press_step = 0
        self._hook_handle = None
        addr = machine.syms.get("delay_animation_play")
        if addr is not None:
            clean = addr & ~1

            def _on_delay(_uc: object, _addr: int, _size: int, _ud: object) -> None:
                self._armed = True

            self._cb = _on_delay
            self._hook_handle = machine.uc.hook_add(UC_HOOK_CODE, _on_delay, begin=clean, end=clean)

    def step(self) -> None:
        if self._released or not self._armed:
            return
        if not self._pressed:
            # Wait until frame 9 so synchronous bootup NVRAM reads finish and won't call ClearKeyEvents
            if self._machine.lcd.frame_count >= 9:
                self._machine.keypad.press("OK")
                self._pressed = True
                self._press_step = self._machine.total_steps
        elif self._machine.total_steps - self._press_step >= 1_500_000:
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
    args = parser.parse_args()

    fw_dir = Path(args.firmware)
    if not fw_dir.exists():
        raise FileNotFoundError(f"Firmware directory not found: {fw_dir}")

    machine = MT6235Machine(fw_dir, trace_mmio=args.trace_mmio, dump_fb=args.dump_fb)
    print(f"Loaded {len(machine.syms)} symbols from {fw_dir}")
    skipper = BootAnimSkipper(machine) if args.skip_boot_anim else None

    if args.headless:
        if skipper is None:
            machine.run(max_steps=args.max_steps)
        else:
            steps_done = 0
            while steps_done < args.max_steps:
                chunk = min(50_000, args.max_steps - steps_done)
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

    from mtk6235.ui.sdl_window import run_sdl_loop

    return run_sdl_loop(
        machine,
        scale=args.scale,
        on_step=skipper.step if skipper is not None else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
from pathlib import Path

from mtk6235.machine import MT6235Machine


def main() -> int:
    parser = argparse.ArgumentParser(description="BBK i518B (MT6235B) Unicorn emulator")
    parser.add_argument("--firmware", default="firmware", help="Path to firmware directory")
    parser.add_argument("--headless", action="store_true", help="Run without GUI window")
    parser.add_argument("--max-steps", type=int, default=200_000, help="Max instruction slices")
    parser.add_argument("--trace-mmio", action="store_true", help="Log all MMIO accesses")
    parser.add_argument("--dump-fb", default=None, help="Directory to dump LCD PNG frames")
    parser.add_argument("--scale", type=int, default=2, help="GUI window integer scale factor")
    args = parser.parse_args()

    fw_dir = Path(args.firmware)
    if not fw_dir.exists():
        raise FileNotFoundError(f"Firmware directory not found: {fw_dir}")

    machine = MT6235Machine(fw_dir, trace_mmio=args.trace_mmio, dump_fb=args.dump_fb)
    print(f"Loaded {len(machine.syms)} symbols from {fw_dir}")
    if args.headless:
        machine.run(max_steps=args.max_steps)
        print(
            f"Run summary: steps={machine.total_steps}, irqs={machine.irq_injected_count}, "
            f"lcd_frames={machine.lcd.frame_count}, saved_pngs={machine.lcd.saved_count}"
        )
        print("Halted state:")
        print(machine.status_summary())
        return 0 if machine.diag.fatal_error is None else 1

    from mtk6235.ui.sdl_window import run_sdl_loop

    return run_sdl_loop(machine, scale=args.scale)


if __name__ == "__main__":
    raise SystemExit(main())

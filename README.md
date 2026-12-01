# BBK i518B (MT6235B) Unicorn Emulator

Unicorn Engine ARM926EJ-S instruction-level emulator prototype for **BBK i518B** (`MT6235B` / `Nucleus RTOS` / `MAUI`).

## Quick Start

1. Install dependencies (Python >= 3.13, `uv`):

```bash
uv sync
```

2. Ensure `firmware/` points to the extracted `BBK_i518B` firmware directory containing `ROM`, `SECONDARY_ROM`, `DEMAND_PAGING_ROM0`, `i518B_C_4.08.sym`, and `i518B_C_4.08.rar`.

3. Run headless and capture LCD frames (240x320 PNGs):

```bash
uv run python run.py --headless --max-steps 80000000 --dump-fb out_frames/
```

4. Run interactive SDL2/Pygame window (2x scaled 480x640):

```bash
uv run python run.py --scale 2
```

## Key Mapping

| Host Key | Phone Key |
| --- | --- |
| Arrow Keys | D-Pad (`UP` / `DOWN` / `LEFT` / `RIGHT`) |
| `Enter` / `Space` | `OK` / Center Select |
| `Q` / `F1` | Left Soft Key (`LSK`) |
| `E` / `F2` / `Backspace` | Right Soft Key (`RSK`) |
| `0`–`9` (or Numpad) | `0`–`9` |
| `-` / `*` | `*` (`STAR`) |
| `=` / `/` / `#` | `#` (`HASH`) |
| `C` / `F3` | `SEND` (Call) |
| `Esc` / `F4` | `POWER` / End |

## Tests

```bash
uv run pytest
```

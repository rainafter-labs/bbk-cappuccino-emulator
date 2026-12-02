# BBK i518B (MT6235B) Unicorn Emulator

Unicorn Engine ARM926EJ-S instruction-level emulator for **BBK i518B** (`MT6235B` / `Nucleus RTOS` / `MAUI`).

## Project Layout

- `src/mtk6235/`: Emulator package (`config/`, `firmware/`, `storage/`, `core/`, `mmio/`, `hle/`, `ui/`, `cli.py`).
- `emulator.example.toml`: Configuration template (copy to `emulator.toml`, ignored by git).
- `data/`: Local runtime artifacts (ignored by git: `nand_fat.img`, `sd_card.img`, frame dumps).
- `run.py`: Thin backward-compatible launcher forwarding to `mtk6235.cli:main`.
- `tests/`: Unit and integration test suite.

## Quick Start

1. Install dependencies (Python >= 3.13, `uv`):

```bash
uv sync
```

2. Configure firmware, factory package, and SD card paths in `emulator.toml`:

```bash
cp emulator.example.toml emulator.toml
# Edit emulator.toml to point [firmware].dir and [storage.sd].pack_dir to your local assets
```

`emulator.toml` supports `~` and `${VAR}` environment variable interpolation. For CI or quick path overrides, 7 path environment variables are also supported:
`MTK6235_CONFIG`, `MTK6235_FIRMWARE_DIR`, `MTK6235_FACTORY_ARCHIVE`, `MTK6235_FACTORY_CONFIG_DIR`, `MTK6235_NAND_IMAGE`, `MTK6235_SD_IMAGE`, `MTK6235_SD_PACK_DIR`.

Configuration precedence (lowest to highest): defaults < `emulator.toml` < core path env vars (`MTK6235_*`) < CLI arguments.

3. Run headless and capture LCD frames (240x320 PNGs):

```bash
uv run mtk6235 --headless --max-steps 80000000 --dump-fb data/frames/
```

4. Run interactive SDL2/Pygame window (2x scaled 480x640, with virtual SIM + networking):

```bash
uv run mtk6235 --scale 2 --skip-boot-anim --net
```

You can also invoke via `uv run python -m mtk6235` or `uv run python run.py`.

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
uv run pytest -v
```

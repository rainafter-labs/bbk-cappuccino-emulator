# BBK i518B (MT6235B) Unicorn Emulator

Unicorn Engine ARM926EJ-S instruction-level emulator for **BBK i518B** (`MT6235B` / `Nucleus RTOS` / `MAUI`). Runs natively on **Windows 10/11**, **macOS (Intel & Apple Silicon)**, and **Linux**.

## Project Layout

- `src/mtk6235/`: Emulator package (`config/`, `firmware/`, `storage/`, `core/`, `mmio/`, `hle/`, `ui/`, `platform.py`, `cli.py`).
- `emulator.example.toml`: Configuration template (copy to `emulator.toml`, ignored by git).
- `data/`: Local runtime artifacts (ignored by git: `nand_fat.img`, `sd_card.img`, frame dumps, optional `*.sf2` SoundFont).
- `run.py`: Thin backward-compatible launcher forwarding to `mtk6235.cli:main`.
- `tests/`: Unit and integration test suite.

## Quick Start

1. Install Python dependencies (Python >= 3.13, `uv`):

```bash
uv sync
```

2. Configure firmware, factory package, and SD card paths in `emulator.toml`:

- Linux / macOS:
  ```bash
  cp emulator.example.toml emulator.toml
  ```
- Windows (PowerShell):
  ```powershell
  Copy-Item emulator.example.toml emulator.toml
  ```

Edit `emulator.toml` to point `[firmware].dir` and `[storage.sd].pack_dir` to your local assets (forward slashes `/` work on all OSes, including Windows).

`emulator.toml` supports `~`, `${VAR}` / `$VAR`, and Windows `%VAR%` environment variable interpolation. For CI or quick path overrides, 7 path environment variables are also supported:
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

## Cross-Platform Setup & Optional External Tools

Core CPU emulation, SDL2 display, keypad, FAT16 disk storage, virtual SIM, networking, keytone/iMelody synthesis, and synthetic camera preview work out of the box with only `uv sync`.

Optional external tools unlock live webcam capture, MP3/AAC/AMR/MP4 audio decoding, MIDI playback, and `.rar` factory archive extraction (each degrades gracefully if missing):

| Feature | Linux (`apt` / `pacman`) | macOS (Homebrew) | Windows (`winget` / `scoop`) | Fallback when omitted |
| --- | --- | --- | --- | --- |
| Live webcam & MP3/AAC/MP4 audio | `ffmpeg` (`v4l2`) | `brew install ffmpeg` (`avfoundation`) | `winget install Gyan.FFmpeg` or `scoop install ffmpeg` (`dshow`) | Animated synthetic camera test pattern; WAV/tone/iMelody still play |
| MIDI (`.mid`) playback | `fluidsynth` + `fluid-soundfont-gm` | `brew install fluid-synth` + `.sf2` | `scoop install fluidsynth` + `.sf2` | MIDI skipped cleanly; drop any `.sf2` into `data/` or set `--soundfont` |
| Factory `.rar` extraction (first run) | `unrar` or `7z` (`p7zip-full`) | `brew install sevenzip` (or `unar`) | `winget install 7zip.7zip` or WinRAR | Convert factory archive to `.zip` or use `factory_config_dir` |

Notes:
- **macOS**: Grant Camera permission to your terminal/IDE if using live AVFoundation capture; `Cmd+Q` closes the emulator window cleanly.
- **Windows**: `Alt+F4` closes the window without triggering the phone `POWER` key; background tools (`ffmpeg`, `fluidsynth`, `7z`, `unrar`) run without spawning console windows.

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

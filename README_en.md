# BBK i518B Music Phone (MT6235B) Unicorn Emulator

[![Python >= 3.13](https://img.shields.io/badge/Python-%3E%3D3.13-3776ab)](#quick-start)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-14795e)](#cross-platform-setup--optional-external-tools)
[![Engine](https://img.shields.io/badge/Engine-Unicorn%20ARM926EJ--S-orange)](#emulation-principles--architecture)
[![License: GPL-2.0-only](https://img.shields.io/badge/License-GPL--2.0--only-blue.svg)](#license)
[![Chinese README](https://img.shields.io/badge/README-简体中文-blue)](README.md)

[简体中文](README.md) | English

An instruction-level emulator for the **BBK i518B Music Phone** (`MT6235B` / `ARM926EJ-S` / `Nucleus RTOS` / `MAUI`) built on Unicorn Engine, with native support for **Windows 10/11**, **macOS (Intel & Apple Silicon)**, and **Linux**.

Combining **ARM926EJ-S instruction execution, Memory-Mapped I/O (MMIO) peripheral simulation, and High-Level Emulation (HLE) at the RTOS and driver layers**, the emulator boots unmodified retail firmware cleanly to the home screen. It supports 240×320 layered LCD rendering, dual-partition internal NAND and virtual TF/SD FAT16 storage, audio synthesis and decoding, webcam/synthetic camera capture, English dictionary and study apps, and transparent HTTPS web browsing through the host network.

> **Project Scope**: This project is intended strictly as an **educational lab for computer systems & hardware/OS internals** and a **desktop revival of a classic feature phone** (see [Purpose & Educational Value](#purpose--educational-value)). The repository **contains no retail firmware or copyrighted commercial assets**, and is released under `GPL-2.0-only` to prevent closed-source commercial repackaging or misuse (see [Legal Notice & Disclaimer](#legal-notice--disclaimer)).

## Screenshots

| Idle Home Screen | Main Menu (12-Icon Grid) | System Settings | Camera Preview (Synthetic Pattern) |
| :---: | :---: | :---: | :---: |
| <img src="docs/assets/screenshot-idle.png" width="190" alt="Idle Home Screen" /> | <img src="docs/assets/screenshot-main-menu.png" width="190" alt="Main Menu" /> | <img src="docs/assets/screenshot-settings.png" width="190" alt="System Settings" /> | <img src="docs/assets/screenshot-camera.png" width="190" alt="Camera Preview (Synthetic Pattern)" /> |
| **Game: UFO Invasion (幽浮入侵)** | **Game: Magic Match-3 (魔法对对碰)** | **Music Player (陈致逸 - 山雀儿)** | **UC Browser (Mobile Sohu News)** |
| <img src="docs/assets/screenshot-game-ufo.png" width="190" alt="Game: UFO Invasion" /> | <img src="docs/assets/screenshot-game-match3.png" width="190" alt="Game: Magic Match-3" /> | <img src="docs/assets/screenshot-music-player.png" width="190" alt="Music Player (00:45 / 01:58)" /> | <img src="docs/assets/screenshot-uc-sohu.png" width="190" alt="UC Browser Visiting Mobile Sohu" /> |
| **English Hall Main Menu** | **English-Chinese Dictionary (apple)** | **Vocabulary Trainer (CET-6)** | **English Exam (Gaokao Practice)** |
| <img src="docs/assets/screenshot-english-hall.png" width="190" alt="English Hall Main Menu" /> | <img src="docs/assets/screenshot-english-dict.png" width="190" alt="English-Chinese Dictionary Lookup" /> | <img src="docs/assets/screenshot-english-vocab.png" width="190" alt="Vocabulary Trainer CET-6" /> | <img src="docs/assets/screenshot-english-exam.png" width="190" alt="English Exam Practice" /> |

> All screenshots are native `240×320` LCD frames captured while running unmodified BBK i518B Music Phone firmware:
> - **Camera** uses `--camera synthetic` to generate an animated color-bar test pattern without accessing a physical webcam;
> - **Music Player** plays `陈致逸-山雀儿.mp3` from the virtual TF/SD card with an advancing playback timer and progress bar (`00:45 / 01:58`). Reverse-engineering `id3_tag_v2_*_frame_id_list` and `mmi_audply` confirms that the retail firmware only parses text ID3 tags and `.lrc` lyrics without embedded album art support (the center disc graphic is a built-in skin asset);
> - **UC Browser** fetches and transcodes live Mobile Sohu (`m.sohu.com`) news articles over `--net`;
> - **English Study apps** mount and read `.dexp` dictionaries and `.dzd` courseware directly from `E:\系统文件\` on the virtual TF/SD card.

## Purpose & Educational Value

Started from wanting to bring back an old feature phone we used to own, this project also provides an **observable, interactive "Hardware + RTOS + Retail Firmware" lab** dedicated to two non-commercial goals:

1. **Computer Architecture & Systems Education**: Maps textbook concepts from *Principles of Computer Organization* (Tang Shuofei / Yuan Chunfeng), *Computer Operating Systems* (Tang Xiaodan & Tang Ziying), and *Computer Systems: A Programmer's Perspective (CSAPP)* (Randal E. Bryant & David R. O'Hallaron) onto a runnable, debuggable embedded platform (`ARM926EJ-S` + `Nucleus RTOS` + `MAUI`):
   - ***Principles of Computer Organization* (Tang Shuofei / Yuan Chunfeng)**:
     - **Memory Hierarchy & Address Decoding**: Hierarchical memory organization pairing off-chip `32 MiB` LPSDRAM with on-chip SRAM (`SysRAM`, `ITCM`/`DTCM`), alongside unified Memory-Mapped I/O (MMIO) address decoding in `MmioBus` by 64 KiB page number (`0x80000000` APB, `0x90000000` LCD, `0xA0000000` DSP shared window).
     - **Instruction Formats & Machine Encoding**: Fixed 32-bit ARM and 16-bit Thumb compressed instruction encodings in little-endian layout (e.g., `HookManager.patch_return` emitting `BX LR` / `MOV R0, #imm; BX LR` machine code, and the Thumb-1 trampoline sequence at `0x62000000`).
     - **Interrupt System & I/O Interfaces**: `CirqDevice` models interrupt request registers (`pending`), interrupt masks (`mask`), fixed-priority hardware arbitration (lowest set bit first), and `_in_service` nested interrupt masking until EOI; `MT6235Machine._maybe_inject_irq` mirrors CPU interrupt response—checking the `CPSR` I-bit, saving the return address and status word (`LR` / `SPSR`), disabling IRQs, and branching to vector `0x00000018`. Paired with `KeypadDevice` matrix scanning, `GptDevice`/`TdmaBaseDevice` timers, `DspIdmaDevice`/`ShareDspDevice` dual-port RAM handshakes, and `LcdDevice` direct RAM reads / W2M write-back.
   - ***Computer Operating Systems* (Tang Xiaodan & Tang Ziying)**:
     - **CPU Scheduling & Task State Transitions**: Nucleus RTOS multitasking from `INC_Initialize` to `TCT_Schedule`, where reaching `IdleTask.yield` with no ready tasks yields the instruction slice early, advances TDMA ticks, and awaits interrupt or message wakeup.
     - **Mutual Exclusion & Message-Buffer IPC**: `GuestIlmInjector` guards its cross-thread event queue with a mutex (`threading.Lock`) and dispatches message blocks (ILM) via the guest's `allocate_ilm` and `msg_send_ext_queue` routines at `IdleTask` safe points, isolating background host threads (virtual SIM, network bridge, MJPEG recording) from the emulation loop.
     - **Memory Management**: Remapped physical (`0x00000000`) and cached alias (`0xF0000000`) spaces, the `32 MiB` `DEMAND_PAGING_ROM0` (`0xF2000000`) region, and `CP15State` tracking of the translation table base (`TBBR`) and domain access control (`DACR`).
     - **Device Management & FAT16 File System**: HLE device drivers (`FDM5_*` flash driver, `FS_SdDrv`, `HostAudioBackend` buffered mixer, `CameraController`) sit cleanly at the OS device-driver layer; `storage/fat16.py` and `storage/disks.py` construct standard FAT16 layouts (MBR, BPB boot sector, FAT cluster chains, 8.3 SFN and VFAT UTF-16LE LFN directory entries) backing `C:\`, `D:\`, and `E:\` over 512-byte sectors.
   - ***Computer Systems: A Programmer's Perspective (CSAPP)* (Randal E. Bryant & David R. O'Hallaron)**:
     - **Data Representation & Machine-Level Calling Conventions**: Little-endian bitfield encoding (`RGB565`/`ARGB8888` pixel formats, MMIO register bitmasks), `R0`–`R3` argument passing, and register/flag preservation (`r0..r7`, `LR`, `NZCVQ` in the `GuestIlmInjector` trampoline).
     - **Linking & Symbol Resolution**: `SymbolTable` parses `.sym` symbol tables to map firmware function names to runtime addresses and ARM/Thumb modes, paired with `load_firmware_images` loading scatter-loaded `ROM` and `SECONDARY_ROM` segments.
     - **Exceptional Control Flow (ECF)**: Synchronous software traps via `BKPT` + `UC_HOOK_INTR` (including single-step `passthrough` resume) contrasted with asynchronous hardware interrupts via `CirqDevice` and periodic TDMA ticks driving RTOS context switches.
     - **Memory Hierarchy & Concurrent Network Programming**: Dual-alias `uc.mem_map_ptr` mapping backed by a single `32 MiB` buffer with `HookManager.invalidate_cache` keeping dual-side instruction caches coherent across code patches and `cp15_invalidate_icache*`; `hle/network/` implements host Socket bridging, an HTTP/HTTPS proxy, and thread-safe queue synchronization.
2. **Bringing an Old Feature Phone Back to the Desktop**: Physical feature phones inevitably suffer from swollen batteries, worn screens, or missing proprietary cables over time. This project brings a real BBK i518B back to life on modern desktop computers—letting you boot straight to the familiar home screen and 12-icon menu without wrestling with aging hardware, hear the classic keytones as you navigate, look up words in the built-in dictionaries, practice in *English Hall*, play music, or run the pre-installed Java games just as they originally worked.

## Emulation Principles & Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture.svg">
  <img alt="Emulation Principles & Architecture Diagram" src="docs/assets/architecture.svg">
</picture>

### 1. Dual-Alias Memory Map & Lightweight Instrumentation

- **Physical & Cached Alias Mapping**: A single `32 MiB` low-power SDRAM (`ctypes` buffer) is mapped into Unicorn at both physical addresses (`0x00000000..0x02000000`) and cached virtual addresses (`0xF0000000..0xF2000000`). `SECONDARY_ROM` (at `0x0051BB44`) and the `32 MiB` demand-paged region `DEMAND_PAGING_ROM0` (`0xF2000000`) are pre-loaded into RAM after size and overlap checks, alongside SysRAM (`0x40000000` / `0xF8000000`), Instruction TCM (`0x50000000`), Data TCM (`0x50100000`), and the HLE trampoline page (`0x62000000`).
- **Zero Per-Instruction Hook Overhead**: `HookManager` avoids registering global `UC_HOOK_CODE` hooks to eliminate per-instruction callback overhead. Stateless stubs use `patch_return` to write native ARM/Thumb return instructions (`BX LR` or `MOV R0, #imm; BX LR`) directly into guest code, while stateful HLE handlers plant software breakpoints (`BKPT`) that trap into a single `UC_HOOK_INTR` dispatcher supporting return-to-`LR`, `oneshot`, and single-step `passthrough` observation.
- **Dual-Side JIT Instruction Cache Synchronization**: When patching guest code or handling `cp15_invalidate_icache*` calls (e.g., for JBlend JVM dynamic bytecode generation and code relocation), `HookManager.invalidate_cache(addr, size)` invalidates Unicorn's dynamic binary translation (JIT) instruction cache across both `0x00000000` and `0xF0000000` aliases.

### 2. TDMA Frame Pacing & 50-Line Priority-Nested CIRQ

- **TDMA Tick Driving**: Every `500,000` emulated instructions advance one GSM Time-Division Multiple Access (TDMA) frame (`~4.615 ms`), driving DSP shared-memory handshakes, SIM state machines, 32 kHz slow-clock counters, General Purpose Timers (GPT), camera capture/MJPEG recording, and network socket events, while raising CIRQ line `1` (`CTIRQ1`).
- **Nested Hardware IRQs & Idle Fast-Forwarding**: `CirqDevice` (`0x81010000`) models `50` programmable Interrupt Request (IRQ) lines with an `_in_service` priority stack (masking equal- or lower-priority lines until End of Interrupt, EOI). When `CPSR` has IRQs enabled (I-bit cleared), it triggers a standard ARM9 IRQ exception and mode switch. Reaching `IdleTask.yield` terminates the idle slice early and fast-forwards to the next TDMA tick; GUI mode paces TDMA ticks to `1.0x` real time unless `--unthrottled` is set.

### 3. Thread-Safe RTOS Message (ILM) Injection

- Background host threads (virtual SIM registration, network bridge/proxy, and MJPEG recording) never access Unicorn CPU registers or virtual memory directly.
- Events are queued in `GuestIlmInjector` under a mutex and dispatched on the emulator thread only when `IdleTask` yields. Execution jumps to a pre-assembled Thumb-1 trampoline at `0x62000000` that invokes the guest's `construct_int_local_para`, `allocate_ilm`, and `msg_send_ext_queue` routines, then restores `r0..r7` and returns to `IdleTask`.

### 4. Memory-Mapped I/O (MMIO) Peripherals

- A 64 KiB page-aligned `MmioBus` dispatches reads and writes for APB (`0x80000000`), LCD (`0x90000000`), and DSP shared-memory (`0xA0000000`) peripherals:
  - **LCD Controller**: 6-layer hardware compositor (`RGB565`, `BGR24`, `ARGB8888`) supporting ColorKey transparency, per-layer opacity, `LCD_LCON` rotation/flip, partial Region of Interest (ROI) updates, Write-to-Memory (W2M) write-back (including block stride mode), and IRQ `16`.
  - **DSP Dual-Port RAM & SHERIF Handshakes**: Handles dynamic DSP download acknowledgments (`0x8888`), init handshakes (`0x5555`), WAV/AAC/DSPSYN wavetable/PCM audio synchronization, and IRQ `40`.
  - **Core SoC Devices**: 80-bit active-low `KeypadDevice` matrix (IRQ `8`), host-seeded Real-Time Clock (`RtcDevice`), non-blocking NAND Flash Interface (`NfiDevice`), passthrough Security Engine (`SejDevice`), Auxiliary ADC (`AuxAdcDevice`), and `SimDevice` (IRQ `4`).

### 5. High-Level Subsystems & Modern Web Transcoding

- **Virtual Storage (FDM5 & SD)**: `FDM5_*` hooks mount a dual-partition FAT16 NAND (`C:\` & `D:\`) auto-built from factory `.rar`/`.zip` archives, while `FS_SdDrv` + `MSDC_*` hooks mount the virtual TF/SD card (`E:\`) with VFAT UTF-16LE long filenames and `C:`-to-`E:` NVRAM path redirection for English Hall assets.
- **Audio & Media Pipeline**: An 8-channel `pygame.mixer` backend pairs native keytone, dual-tone, and iMelody synthesis with `mdi_audio_*` / `aud_*` hooks backed by `ffmpeg` (MP3/AAC/AMR/MP4) and `fluidsynth` + SoundFont (MIDI), plus TDMA-clocked progress tracking (`media_aud_get_progress_time` / `media_aud_set_progress_time`) so elapsed time and progress bars advance accurately.
- **ISP/JPEG Camera Pipeline**: `CameraController` grabs frames from a host webcam (`v4l2`/`avfoundation`/`dshow`) or the animated SMPTE color-bar generator, applies layer rotation and RGB565 conversion for preview, encodes bounded baseline JPEGs, and feeds AVI/MJPEG recording frames.
- **Network Bridge & HTTPS/XHTML-MP Proxy**: Hooks MTK ABM PDP activation (assigning `10.0.2.15`) and up to `32` concurrent sockets (TCP/UDP/DNS/SMS). `HttpForwardingProxy` handles CMWAP gateways, transparent HTTP-to-HTTPS upgrades, gzip decompression, and transcodes modern HTML5 pages into `XHTML Mobile 1.0` (`<= 220px` baseline JPEG images, `https://` -> `http://` link rewrites) with strict size and pixel bounds.

## Core Features & Implemented Capabilities

| Subsystem | Implemented Behavior | Key Mechanism |
| --- | --- | --- |
| **Boot & Desktop UI** | Cold-boots to the home screen (`--skip-boot-anim` skips startup video); full access to menus, settings, utilities, and text input | ARM926EJ-S dual-alias RAM, `BootAnimSkipper`, 64 KiB `MmioBus`, `KeypadDevice` matrix |
| **240×320 Color Display** | Multi-layer alpha/colorkey compositing, partial ROI, rotation, W2M write-back, and 1.0x scaled SDL2 GUI window | `LcdDevice` 6-layer compositor, `pygame-ce` display loop, deduplicated `--dump-fb` PNG export |
| **Dual FAT16 Storage** | Read/write access on internal NAND (`C:\`, `D:\`) and virtual SD (`E:\`) with Chinese VFAT long filenames | `FDM5_*` / `FS_SdDrv` HLE hooks, pure-Python FAT16 + VFAT image builders |
| **Built-in & Java Games** | Native and JBlend Java games (e.g., *UFO Invasion*, *Magic Match-3*, *Stack Blocks*, *Super Circles*, *QQ Landlords*) run with interactive controls and audio | Dual-side JIT I-Cache invalidation, MMA multi-channel audio, DSPSYN wavetable handshakes |
| **Audio & Music Player** | Keytones, system tones, MIDI, and MP3/AAC/AMR/MP4 playback; Music Player lists SD tracks with ID3 tags and advancing playback timer | Native tone/iMelody synth + `ffmpeg` / `fluidsynth` + 8-channel `HostAudioBackend` + TDMA progress tracking |
| **English Study & Dictionaries** | *New English-Chinese* / *Practical Chinese-English* dictionaries (`.dexp`) and *English Hall* (vocab trainer, Gaokao/CET exams `.dzd`) work end-to-end | `FS_SdDrv` / `MSDC` virtual SD mount + `mmi_langln_util_get_drive` drive redirection |
| **Camera & Recording** | Live preview, JPEG capture to phone album, and MJPEG/AVI video recording with automatic synthetic test pattern fallback | `HostCameraSource` (V4L2 / AVFoundation / DirectShow / Synthetic) + `CameraController` |
| **Virtual SIM & Internet** | Opt-in virtual SIM displays carrier name and full signal bars; `--net` enables live web browsing in UC/QQ Browser | `VirtualSimCard` GSM 11.11 APDUs + `GuestIlmInjector`, `HostNetworkBridge` + `HttpForwardingProxy` |

## Project Layout

- `src/mtk6235/`: Emulator package
  - `config/`: TOML configuration schema (`schema.py`), loader (`loader.py`), and `MTK6235_*` path overrides (`env.py`)
  - `firmware/`: Bounded firmware loading (`loader.py`) and `.sym` symbol table parser (`symbols.py`)
  - `storage/`: FAT16 image builders, virtual NAND/SD block devices, and factory archive / SD pack ingestion
  - `core/`: `MT6235Machine` orchestration, diagnostics, and boot animation skipper
  - `mmio/`: 64 KiB-aligned `MmioBus` and peripherals (`cirq`, `timer`, `dsp_idma`, `lcd`, `keypad`, `sim`, `system`)
  - `hle/`: HLE hook manager, Boot MMU, thread-safe ILM injector, FDM5 storage, virtual SIM, and `audio/`, `camera/`, `network/` subsystems
  - `ui/`: Pygame/SDL2 interactive display loop and PC-to-phone key mapping
  - `server/`: Headless Sidecar service (`mtk6235-sidecar`), big-endian stdio binary protocol `v1`, zero-dependency strict MessagePack codec, and offline firmware/SD helpers
  - `platform.py`, `cli.py`, `__main__.py`: Cross-platform binary/SoundFont discovery and CLI entrypoint
- `docs/protocol/`: MT6235 Sidecar binary protocol `v1` specification and bounds contract.
- `docs/assets/`: Emulator screenshots (`240×320` PNG) and light/dark architecture diagrams (SVG) embedded in the READMEs.
- `packaging/`: Five-platform `mtk6235-sidecar` build, audit, and smoke-test scripts (`build_sidecar.py`).
- `emulator.example.toml`: Configuration template (copy to `emulator.toml`, ignored by git).
- `data/`: Local runtime artifacts (ignored by git: `nand_fat.img`, `sd_card.img`, frame dumps, optional `*.sf2` SoundFont).
- `run.py`: Thin backward-compatible launcher forwarding to `mtk6235.cli:main`.
- `tests/`: Unit and integration test suite.
- [AGENTS.md](AGENTS.md) and `.agents/skills/`: Repository collaboration guidelines, invariants, verification gates, and commit message skills (mirrored via symlinks in `.claude/skills/`).
- [LICENSE](LICENSE): Full text of the `GNU General Public License v2.0` (`GPL-2.0-only`).

## Quick Start

### Prerequisites

- `Python >= 3.13` and [`uv`](https://docs.astral.sh/uv/).
- User-supplied **BBK i518B Music Phone** firmware directory containing `ROM`, `SECONDARY_ROM`, `DEMAND_PAGING_ROM0`, and a `*.sym` symbol table (plus an optional factory `.rar`/`.zip` archive or extracted `config` directory, and an optional SD card resource pack).

### Setup & Run

1. Install Python dependencies:

```bash
uv sync
```

2. Copy `emulator.example.toml` to `emulator.toml` and configure your asset directories:

- **Linux / macOS**:
  ```bash
  cp emulator.example.toml emulator.toml
  ```
- **Windows (PowerShell)**:
  ```powershell
  Copy-Item emulator.example.toml emulator.toml
  ```

Edit `emulator.toml` (forward slashes `/` work natively on Windows, macOS, and Linux; `~`, `${VAR}` / `$VAR`, and `%VAR%` environment variables are expanded, and relative paths resolve against the directory containing `emulator.toml`):

#### `[firmware]` Directory Configuration

- `dir`: Path to the extracted firmware root directory.
- `rom` (default `"ROM"`), `secondary_rom` (default `"SECONDARY_ROM"`, `secondary_rom_offset = 0x0051BB44`), and `demand_paging_rom` (default `"DEMAND_PAGING_ROM0"`): Bounded-checked at load time for non-empty size, upper limits (`ram_size = 32 MiB`, `demand_paging_size = 32 MiB`), and non-overlap between `ROM` and `secondary_rom_offset`.
- `symbols`: Symbol table path; when left empty (`""`), automatically selects the unique `*.sym` file inside `[firmware].dir` (set explicitly if multiple `.sym` files exist).

Expected firmware directory layout:

```text
firmware_i518B/
├── ROM                          # Required: primary image (mapped at 0x00000000)
├── SECONDARY_ROM                # Required: secondary RO code segment (default offset 0x0051BB44)
├── DEMAND_PAGING_ROM0           # Required: demand-paged code & MMI resources (0xF2000000)
├── i518B_C_4.08.sym             # Required: firmware symbol table (auto-detected if unique *.sym)
├── i518B_C_4.08.rar             # Optional: factory asset archive (.rar/.zip; auto-detected if omitted)
└── scat_*.txt / *BOOTLOADER*    # Optional: scatter & bootloader reference files (not loaded at runtime)
```

#### `[storage.nand]` Internal NAND Storage

- `image_path` (default `"data/nand_fat.img"`): Dual-partition FAT16 disk image mounted as `C:\` and `D:\`.
- `factory_archive` / `factory_config_dir`: Used when building `nand_fat.img` on first boot (`auto_build = true`). If both are omitted, the emulator auto-discovers a single `*.rar` / `*.zip` in `[firmware].dir` and extracts its `config/` tree; specifying a pre-extracted `factory_config_dir` removes the need for `unrar`/`7z`.

#### `[storage.sd]` Virtual TF/SD Card

- `enabled` (default `true`): Enables the virtual TF/SD card (`E:\`).
- `image_path` (default `"data/sd_card.img"`): Virtual FAT16B SD card image (`total_sectors = 655360`, ~`320 MiB`).
- `pack_dir`: Host resource pack directory. **Note**: `pack_dir` is only packaged when `image_path` does not yet exist and `auto_build = true` — delete `data/sd_card.img` to rebuild the SD image after adding or updating files.
- `[storage.sd.pack_mappings]`: Maps host subdirectory names under `pack_dir` to root folders on `E:\` (items under `extra_tree` are copied as-is into `E:\`):

```toml
[storage.sd.pack_mappings]
"i518系统文件" = "系统文件"   # -> E:\系统文件 (dictionaries .dexp, English Hall .dzd, Java)
"i518主题" = "主题"           # -> E:\主题 (*.tmc theme packages)
"i518 壁纸" = "壁纸"          # -> E:\壁纸 (standby wallpapers)
"Music" = "我的音乐"          # Optional: expose host Music/ folder as E:\我的音乐
```

Expected virtual SD pack source directory layout:

```text
bbk_i518_pack/
├── i518系统文件/                # -> Mapped to E:\系统文件\
│   ├── config/                  # Factory supplemental assets
│   ├── Englishto/               # English Hall courseware & exams (*.dzd, *.mp3, langln_*.txt)
│   ├── 学习天地/                # Dictionaries (新英汉词典.dexp, 实用汉英词典.dexp)
│   └── ...                      # Built-in ringtones, e-books, etc.
├── i518主题/                    # -> Mapped to E:\主题\ (*.tmc themes)
├── i518 壁纸/                   # -> Mapped to E:\壁纸\ (*.jpg wallpapers)
└── Music/                       # -> Mapped to E:\我的音乐\ (add mapping in pack_mappings)
    └── 陈致逸-山雀儿.mp3        #   MP3/AAC with ID3 tags (plus optional matching .lrc lyrics)
```

#### Environment Variables & Precedence

For CI or quick overrides, 7 core path environment variables are also supported:

- `MTK6235_CONFIG`
- `MTK6235_FIRMWARE_DIR`
- `MTK6235_FACTORY_ARCHIVE`
- `MTK6235_FACTORY_CONFIG_DIR`
- `MTK6235_NAND_IMAGE`
- `MTK6235_SD_IMAGE`
- `MTK6235_SD_PACK_DIR`

Configuration precedence (lowest to highest): `defaults < emulator.toml < core path env vars (MTK6235_*) < CLI arguments`.

3. Run the emulator:

- **Headless run capturing LCD frames (240×320 PNGs)**:
  ```bash
  uv run mtk6235 --headless --max-steps 80000000 --dump-fb data/frames/
  ```
- **Interactive SDL2/Pygame window (2x scaled 480×640, skipping boot animation, with virtual SIM + networking)**:
  ```bash
  uv run mtk6235 --scale 2 --skip-boot-anim --net
  ```

You can also invoke the emulator via `uv run python -m mtk6235` or `uv run python run.py`.

## Common CLI Options

| Flag | Description |
| --- | --- |
| `--config PATH` / `--no-config` | Path to a TOML config file (default: `./emulator.toml`), or skip default config discovery |
| `--firmware DIR` | Path to the extracted firmware directory |
| `--headless` | Run without a GUI window (disables host audio by default and uses synthetic camera) |
| `--max-steps N` / `--slice-size N` | Maximum instruction budget (default `200000000`) and instructions per slice (default `250000`) |
| `--dump-fb DIR` | Dump LCD frames as PNG files into the given directory |
| `--scale N` | Integer scale factor for the GUI window (default `2`) |
| `--skip-boot-anim` | Automatically press `OK` once boot video begins to reach the desktop faster |
| `--unthrottled` | Disable 1.0x real-time RTOS clock pacing in GUI mode |
| `--nand-img PATH` | Path to the virtual NAND FAT16 image |
| `--factory-archive PATH` / `--factory-config-dir DIR` | Path to the factory archive (`.rar`/`.zip`) or pre-extracted `config` directory |
| `--sd-img PATH` / `--sd-pack DIR` / `--no-sd` | Path to virtual TF/SD image or SD pack source directory, or disable virtual SD (`E:\`) |
| `--virtual-sim` | Enable the virtual SIM card with simulated GSM/GPRS registration and signal |
| `--net` / `--no-https-proxy` | Bridge host network to the emulator (auto-enables `--virtual-sim`), or disable HTTP-to-HTTPS proxy |
| `--no-audio` / `--soundfont PATH` | Disable host audio playback, or specify a `.sf2` SoundFont file for MIDI playback |
| `--camera SRC` / `--no-camera` | Camera source (Linux `/dev/video0`, macOS `0`, Windows `video=<name>`), `auto`, `synthetic`, or disable camera HLE |
| `--trace-mmio` | Log all MMIO read/write accesses |

## Cross-Platform Setup & Optional External Tools

Core CPU emulation, SDL2 display, keypad, FAT16 disk storage, virtual SIM, networking, keytone/iMelody synthesis, and synthetic camera preview work out of the box with only `uv sync`.

Optional external tools unlock live webcam capture, MP3/AAC/AMR/MP4 audio decoding, MIDI playback, and `.rar` factory archive extraction (each degrades gracefully if missing):

| Feature | Linux (`apt` / `pacman`) | macOS (Homebrew) | Windows (`winget` / `scoop`) | Fallback when omitted |
| --- | --- | --- | --- | --- |
| Live webcam & MP3/AAC/MP4 audio | `ffmpeg` (`v4l2`) | `brew install ffmpeg` (`avfoundation`) | `winget install Gyan.FFmpeg` or `scoop install ffmpeg` (`dshow`) | Animated synthetic camera test pattern; WAV/tone/iMelody still play |
| MIDI (`.mid`) playback | `fluidsynth` + `fluid-soundfont-gm` | `brew install fluid-synth` + `.sf2` | `scoop install fluidsynth` + `.sf2` | MIDI skipped silently; drop any `.sf2` into `data/` or set `--soundfont` |
| Factory `.rar` extraction (first run) | `unrar` or `7z` (`p7zip-full`) | `brew install sevenzip` (or `unar`) | `winget install 7zip.7zip` or WinRAR | Convert factory archive to `.zip` or use `--factory-config-dir` |

Platform notes:

- **macOS**: Grant Camera permission to your terminal/IDE in System Settings if using live AVFoundation capture; `Cmd+Q` closes the emulator window cleanly.
- **Windows**: `Alt+F4` closes the window without triggering the phone `POWER` key; background tools (`ffmpeg`, `fluidsynth`, `7z`, `unrar`) run without spawning console windows.

## Key Mapping

| Host Key | Phone Key |
| --- | --- |
| Arrow Keys (`↑` `↓` `←` `→`) | D-Pad (`UP` / `DOWN` / `LEFT` / `RIGHT`) |
| `Enter` / `Space` / Numpad `Enter` | `OK` / Center Select |
| `Q` / `F1` | Left Soft Key (`LSK`) |
| `E` / `F2` / `Backspace` | Right Soft Key (`RSK`) |
| `0`–`9` (Main or Numpad) | `0`–`9` |
| `-` / `*` (including Numpad `*`) | `*` (`STAR`) |
| `=` / `/` / `#` | `#` (`HASH`) |
| `C` / `F3` | `SEND` (Call) |
| `Esc` / `F4` | `POWER` / End |

## Tests & Development

Run unit tests that do not require local firmware:

```bash
uv run pytest tests/test_config.py tests/test_firmware_loader.py tests/test_cross_platform.py tests/test_storage.py -v
```

Run the full test suite (includes cold boot and end-to-end integration tests; requires firmware configured in `emulator.toml` or `MTK6235_FIRMWARE_DIR`):

```bash
uv run pytest -v
```

## Role in bbk-cappuccino & Four-Repo Collaboration

This repository works both as a standalone Python CLI/GUI emulator and as the **hardware and firmware emulation engine** of the **bbk-cappuccino** four-repository architecture:

| Repository | Role | Integration with This Repository | License |
| --- | --- | --- | --- |
| **bbk-cappuccino-emulator** (this repo) | MT6235B hardware, RTOS & firmware emulation | Provides the `mtk6235` CLI/GUI and headless `mtk6235-sidecar`; owns the [stdio binary protocol v1](docs/protocol/README.md) spec and 20 golden fixtures in `tests/fixtures/protocol/v1/`, publishing 5-platform sidecar archives | `GPL-2.0-only` |
| [bbk-cappuccino-desktop](https://github.com/rainafter-labs/bbk-cappuccino-desktop) | 3D desktop shell, rendering & audio consumer | Spawns `mtk6235-sidecar` as an isolated child process over big-endian stdio v1 to consume `240×320` frames, 8-channel audio, and device state while sending keypad/peripheral input; declares compatible ranges in `upstreams.toml` | `GPL-3.0-or-later` |
| [bbk-cappuccino-blender](https://github.com/rainafter-labs/bbk-cappuccino-blender) | 1:1 measured 3D phone assets | Provides dual-colorway geometry, `ScreenLCD` placeholder, and key/anchor mappings onto which the desktop shell projects this emulator's display and audio routing | Scripts `GPL-2.0-or-later`; assets `CC-BY-SA-4.0 OR GPL-2.0-or-later`; fonts `OFL-1.1` |
| [bbk-cappuccino](https://github.com/rainafter-labs/bbk-cappuccino) | Multi-repo workspace & product release hub | Orchestrates local co-development (`meta` + `just bootstrap` / `just sync` / `just test-integration`); receives `upstream-release` dispatch notifications when this repo publishes a sidecar tag to run integration checks and build five-platform `release.lock.json` bundles | `GPL-3.0-or-later` |

> **Process boundary**: The desktop communicates with the independent `mtk6235-sidecar` process over stdio. Each component implements the protocol separately.

## Legal Notice & Disclaimer

1. **No Retail Firmware or Proprietary Assets Included**: This repository contains only the emulator source code built atop open-source libraries. It **does not include, provide, or distribute** any BBK/vivo retail firmware binaries (`ROM`, `SECONDARY_ROM`, `DEMAND_PAGING_ROM0`), symbol tables (`.sym`), factory resource archives, dictionaries/English courseware (`.dexp` / `.dzd`), or copyrighted media files. Users must supply firmware legally extracted from hardware they own, strictly for personal study, research, and preservation.
2. **Trademarks & Third-Party Copyrights**: All trademarks and copyrights for "BBK (步步高)", "vivo", and pre-installed or third-party applications (such as UC Browser, QQ Landlords, English Hall, etc.) belong to their respective owners. This project is an independent clean-room simulation of `MT6235B` hardware behavior and standard interfaces, and is neither affiliated with nor endorsed by any original manufacturer or software vendor.
3. **Project purpose**: This project supports computer systems education and hardware preservation. The software license covers only material the authors may license. Third-party firmware, artwork and marks require separate rights.

## License

Build the Sidecar from a clean Git checkout with uv-managed Python and zstd. Packaging verifies SHA-256 hashes against `uv.lock` and the native source pins. Set `BBK_SOURCE_CACHE` to reuse previously downloaded source archives by filename. Distribute `SOURCE.md`, `SOURCES/`, `THIRD-PARTY-NOTICES.md` and `LICENSES/` alongside the binaries.

Copyright (C) 2026 IceTeacher

The source code of this project is licensed under the **[GNU General Public License v2.0 (`GPL-2.0-only`)](LICENSE)**.

- **Use and distribution**: Commercial use, paid distribution and private modification are allowed. Private changes need not be published. When distributing covered modifications, retain copyright and license notices, identify changes and dates, and license the covered work under GPLv2. For binaries, provide complete corresponding source or follow another applicable option under section 3.
- **Protocol exception**: The [specification](docs/protocol/README.md) and [synthetic fixtures and manifest](tests/fixtures/protocol/v1/) are available under the [MIT License](docs/protocol/LICENSE). The emulator, codecs and fixture generator remain `GPL-2.0-only`.
- **Core Third-Party Dependencies**:
  - [Unicorn Engine](https://github.com/unicorn-engine/unicorn): Core engine licensed under `GPL-2.0-only` (`include/` headers under `LGPL-2`, Python bindings under `BSD`); this project adopts `GPL-2.0-only` for full license compatibility with the underlying engine.
  - [pygame-ce](https://github.com/pygame-community/pygame-ce): `LGPL-2.1`.
  - [Pillow](https://github.com/python-pillow/Pillow): `MIT-CMU`.
  - Optional external CLI tools (`ffmpeg`, `fluidsynth`, `7z`/`unrar`) are invoked solely as separate subprocesses and remain governed by their respective upstream licenses.

Before contributing or committing changes, read [AGENTS.md](AGENTS.md) for architecture invariants and verification gates, and use the [commit-message](.agents/skills/commit-message/SKILL.md) and [commit-message-groups](.agents/skills/commit-message-groups/SKILL.md) skills under `.agents/skills/`.

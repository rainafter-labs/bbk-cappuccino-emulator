from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config.schema import FirmwareConfig


@dataclass(frozen=True)
class LoadedFirmware:
    """Validated MT6235 firmware images and resolved metadata ready to map into memory."""

    firmware_dir: Path
    rom: bytes
    secondary_rom: bytes
    demand_paging_rom0: bytes
    symbols_path: Path
    secondary_rom_offset: int
    ram_size: int
    demand_paging_size: int


def _resolve_fw_file(fw_dir: Path, configured: str) -> Path:
    p = Path(configured)
    resolved = p if p.is_absolute() else (fw_dir / p)
    if not resolved.is_file():
        raise FileNotFoundError(f"Firmware file not found: {resolved}")
    return resolved


def resolve_symbols_path(fw_dir: Path, configured: str | None = None) -> Path:
    """Resolve symbol table path from explicit config or unique *.sym in fw_dir."""
    if configured:
        return _resolve_fw_file(fw_dir, configured)
    matches = sorted(p for p in fw_dir.glob("*.sym") if p.is_file())
    if not matches:
        raise FileNotFoundError(f"No .sym symbol table found in firmware directory: {fw_dir}")
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches)
        raise ValueError(
            f"Multiple .sym files found in {fw_dir} ({names}); set firmware.symbols explicitly"
        )
    return matches[0]


def resolve_factory_config_dir(fw_dir: Path | None) -> Path | None:
    """Auto-discover a pre-extracted `config/` directory inside `fw_dir`."""
    if fw_dir is None or not fw_dir.is_dir():
        return None
    direct = fw_dir / "config"
    candidates: list[Path] = [direct] if direct.is_dir() else []
    if not candidates:
        candidates = sorted(
            (p for p in fw_dir.iterdir() if p.is_dir() and p.name.lower() == "config"),
            key=lambda p: p.name,
        )
    for cand in candidates:
        if any(p.is_file() for p in cand.rglob("*")):
            return cand
    return None


def resolve_factory_archive(fw_dir: Path | None) -> Path | None:
    """Best-effort auto-discovery of a single factory archive (*.rar or *.zip) in fw_dir."""
    if fw_dir is None or not fw_dir.is_dir():
        return None
    matches = sorted(
        p for p in fw_dir.iterdir() if p.is_file() and p.suffix.lower() in (".rar", ".zip")
    )
    if len(matches) == 1:
        return matches[0]
    return None


def _read_bounded_firmware_file(path: Path, max_bytes: int, label: str) -> bytes:
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"Firmware file {path.name} ({path}) for {label} is empty (0 bytes)")
    if size > max_bytes:
        raise ValueError(
            f"Firmware file {path.name} ({path}) size {size} bytes exceeds {label} limit {max_bytes} bytes"
        )
    data = path.read_bytes()
    if len(data) == 0:
        raise ValueError(f"Firmware file {path.name} ({path}) for {label} is empty (0 bytes)")
    if len(data) > max_bytes:
        raise ValueError(
            f"Firmware file {path.name} ({path}) size {len(data)} bytes exceeds {label} limit {max_bytes} bytes"
        )
    return data


def load_firmware_images(cfg: FirmwareConfig) -> LoadedFirmware:
    """Validate firmware configuration, bounds, and offsets, then load binary images."""
    if cfg.dir is None:
        raise ValueError(
            "Firmware directory is not configured; set firmware.dir, MTK6235_FIRMWARE_DIR, or --firmware"
        )
    fw_dir = Path(cfg.dir)
    if not fw_dir.is_dir():
        raise FileNotFoundError(f"Firmware directory not found: {fw_dir}")

    if cfg.ram_size <= 0:
        raise ValueError(f"Invalid ram_size: {cfg.ram_size} (must be > 0)")
    if cfg.demand_paging_size <= 0:
        raise ValueError(f"Invalid demand_paging_size: {cfg.demand_paging_size} (must be > 0)")
    if cfg.secondary_rom_offset < 0 or cfg.secondary_rom_offset > cfg.ram_size:
        raise ValueError(
            f"Invalid secondary_rom_offset 0x{cfg.secondary_rom_offset:x}: "
            f"must be within [0, 0x{cfg.ram_size:x}]"
        )

    rom_path = _resolve_fw_file(fw_dir, cfg.rom)
    sec_path = _resolve_fw_file(fw_dir, cfg.secondary_rom)
    dp0_path = _resolve_fw_file(fw_dir, cfg.demand_paging_rom)
    sym_path = resolve_symbols_path(fw_dir, cfg.symbols)

    rom_bytes = _read_bounded_firmware_file(rom_path, cfg.ram_size, "RAM_32MB (ROM)")
    if len(rom_bytes) > cfg.secondary_rom_offset:
        raise ValueError(
            f"Firmware file {rom_path.name} ({len(rom_bytes)} bytes) overlaps "
            f"secondary_rom_offset (0x{cfg.secondary_rom_offset:x} = {cfg.secondary_rom_offset} bytes)"
        )

    sec_max = cfg.ram_size - cfg.secondary_rom_offset
    sec_bytes = _read_bounded_firmware_file(
        sec_path,
        sec_max,
        f"RAM_32MB - SECONDARY_ROM_OFFSET (0x{cfg.secondary_rom_offset:x} + size <= {cfg.ram_size})",
    )
    if cfg.secondary_rom_offset + len(sec_bytes) > cfg.ram_size:
        raise ValueError(
            f"Firmware file {sec_path.name} at offset 0x{cfg.secondary_rom_offset:x} "
            f"({cfg.secondary_rom_offset + len(sec_bytes)} bytes end) exceeds RAM_32MB ({cfg.ram_size} bytes)"
        )

    dp0_bytes = _read_bounded_firmware_file(
        dp0_path, cfg.demand_paging_size, "DEMAND_PAGING_SIZE (DEMAND_PAGING_ROM0)"
    )

    return LoadedFirmware(
        firmware_dir=fw_dir,
        rom=rom_bytes,
        secondary_rom=sec_bytes,
        demand_paging_rom0=dp0_bytes,
        symbols_path=sym_path,
        secondary_rom_offset=cfg.secondary_rom_offset,
        ram_size=cfg.ram_size,
        demand_paging_size=cfg.demand_paging_size,
    )

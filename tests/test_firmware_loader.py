from __future__ import annotations

from pathlib import Path

import pytest

from mtk6235.config import EmulatorConfig, FirmwareConfig
from mtk6235.firmware import load_firmware_images, resolve_factory_config_dir, resolve_symbols_path
from mtk6235.machine import MT6235Machine


def _write_dummy_firmware(
    fw_dir: Path,
    *,
    rom_size: int = 128,
    sec_size: int = 128,
    dp0_size: int = 128,
    sym_names: tuple[str, ...] = ("test.sym",),
) -> Path:
    fw_dir.mkdir(parents=True, exist_ok=True)
    (fw_dir / "ROM").write_bytes(b"\x01" * rom_size)
    (fw_dir / "SECONDARY_ROM").write_bytes(b"\x02" * sec_size)
    (fw_dir / "DEMAND_PAGING_ROM0").write_bytes(b"\x03" * dp0_size)
    for name in sym_names:
        (fw_dir / name).write_text("0x00000000 A Reset\n", encoding="utf-8")
    return fw_dir


def test_load_firmware_images_valid_and_symbol_autodiscovery(tmp_path: Path) -> None:
    fw_dir = _write_dummy_firmware(tmp_path / "fw", rom_size=256, sec_size=512, dp0_size=1024)
    cfg = FirmwareConfig(
        dir=fw_dir,
        secondary_rom_offset=512,
        ram_size=2048,
        demand_paging_size=1024,
    )
    loaded = load_firmware_images(cfg)
    assert len(loaded.rom) == 256
    assert len(loaded.secondary_rom) == 512
    assert len(loaded.demand_paging_rom0) == 1024
    assert loaded.symbols_path == fw_dir / "test.sym"


def test_load_firmware_rejects_oversized_and_overlapping_images(tmp_path: Path) -> None:
    # 1. ROM exceeds ram_size
    fw1 = _write_dummy_firmware(tmp_path / "fw1", rom_size=2049, sec_size=64, dp0_size=64)
    with pytest.raises(ValueError, match=r"ROM.*2049.*exceeds.*2048"):
        load_firmware_images(
            FirmwareConfig(dir=fw1, secondary_rom_offset=2048, ram_size=2048, demand_paging_size=2048)
        )

    # 2. ROM overlaps SECONDARY_ROM offset
    fw2 = _write_dummy_firmware(tmp_path / "fw2", rom_size=600, sec_size=64, dp0_size=64)
    with pytest.raises(ValueError, match=r"ROM.*overlaps.*secondary_rom_offset"):
        load_firmware_images(
            FirmwareConfig(dir=fw2, secondary_rom_offset=512, ram_size=2048, demand_paging_size=2048)
        )

    # 3. SECONDARY_ROM + offset exceeds ram_size
    fw3 = _write_dummy_firmware(tmp_path / "fw3", rom_size=128, sec_size=1600, dp0_size=64)
    with pytest.raises(ValueError, match=r"SECONDARY_ROM.*1600.*exceeds"):
        load_firmware_images(
            FirmwareConfig(dir=fw3, secondary_rom_offset=512, ram_size=2048, demand_paging_size=2048)
        )

    # 4. DEMAND_PAGING_ROM0 exceeds demand_paging_size
    fw4 = _write_dummy_firmware(tmp_path / "fw4", rom_size=128, sec_size=128, dp0_size=2049)
    with pytest.raises(ValueError, match=r"DEMAND_PAGING_ROM0.*2049.*exceeds.*2048"):
        load_firmware_images(
            FirmwareConfig(dir=fw4, secondary_rom_offset=512, ram_size=2048, demand_paging_size=2048)
        )

    # 5. Empty ROM file
    fw5 = _write_dummy_firmware(tmp_path / "fw5", rom_size=0, sec_size=128, dp0_size=128)
    with pytest.raises(ValueError, match=r"ROM.*empty"):
        load_firmware_images(
            FirmwareConfig(dir=fw5, secondary_rom_offset=512, ram_size=2048, demand_paging_size=2048)
        )


def test_resolve_symbols_path_edge_cases(tmp_path: Path) -> None:
    fw_none = _write_dummy_firmware(tmp_path / "none", sym_names=())
    with pytest.raises(FileNotFoundError, match=r"\.sym"):
        resolve_symbols_path(fw_none)

    fw_multi = _write_dummy_firmware(tmp_path / "multi", sym_names=("a.sym", "b.sym"))
    with pytest.raises(ValueError, match=r"Multiple \.sym"):
        resolve_symbols_path(fw_multi)
    assert resolve_symbols_path(fw_multi, "b.sym") == fw_multi / "b.sym"


def test_machine_rejects_oversized_firmware_before_memmove(tmp_path: Path) -> None:
    fw_dir = _write_dummy_firmware(tmp_path / "bad_fw", rom_size=128, sec_size=1600, dp0_size=128)
    cfg = EmulatorConfig(
        firmware=FirmwareConfig(
            dir=fw_dir,
            secondary_rom_offset=512,
            ram_size=2048,
            demand_paging_size=1024,
        )
    )
    cfg.storage.nand.image_path = tmp_path / "nand.img"
    cfg.storage.sd.enabled = False
    with pytest.raises(ValueError, match=r"SECONDARY_ROM"):
        MT6235Machine(cfg)


def test_resolve_factory_config_dir_autodiscovery(tmp_path: Path) -> None:
    fw_dir = _write_dummy_firmware(tmp_path / "fw_with_cfg")
    assert resolve_factory_config_dir(fw_dir) is None

    empty_cfg = fw_dir / "config"
    empty_cfg.mkdir()
    assert resolve_factory_config_dir(fw_dir) is None

    (empty_cfg / "Resource.irf").write_bytes(b"IRF")
    assert resolve_factory_config_dir(fw_dir) == empty_cfg

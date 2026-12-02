from __future__ import annotations

from pathlib import Path

import pytest

from mtk6235.config import load_config
from mtk6235.firmware import resolve_factory_archive
from mtk6235.storage import build_nand_fat_image, build_sd_fat_image


@pytest.fixture(scope="session")
def firmware_dir() -> Path:
    cfg = load_config()
    if cfg.firmware.dir is None or not cfg.firmware.dir.is_dir():
        pytest.fail(
            "Firmware directory not configured or missing; configure emulator.toml or MTK6235_FIRMWARE_DIR"
        )
    return cfg.firmware.dir


@pytest.fixture(scope="session")
def base_nand_image(tmp_path_factory: pytest.TempPathFactory, firmware_dir: Path) -> Path:
    cfg = load_config()
    out = tmp_path_factory.mktemp("base_images") / "nand_fat.img"
    archive = cfg.storage.nand.factory_archive or resolve_factory_archive(firmware_dir)
    build_nand_fat_image(
        out,
        archive_path=archive,
        config_dir=cfg.storage.nand.factory_config_dir,
        extra_dir=cfg.storage.nand.extra_dir,
        unrar_bin=cfg.storage.nand.unrar_bin,
    )
    return out


@pytest.fixture(scope="session")
def base_sd_image(tmp_path_factory: pytest.TempPathFactory) -> Path:
    img_dir = tmp_path_factory.mktemp("base_images")
    sd_src = img_dir / "sd_seed"
    (sd_src / "系统文件").mkdir(parents=True)
    (sd_src / "系统文件" / ".seed").write_bytes(b"SD")
    out = img_dir / "sd_card.img"
    build_sd_fat_image(
        out,
        pack_dir=None,
        extra_tree=sd_src,
        total_sectors=40_000,
        sectors_per_cluster=4,
    )
    return out

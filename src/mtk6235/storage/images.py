from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path

from ..config.schema import DEFAULT_SD_PACK_MAPPINGS
from .fat16 import SECTOR_SIZE, Fat16PartitionBuilder


def _copy_tree_contents(src_dir: Path, dst_dir: Path) -> None:
    for item in src_dir.iterdir():
        dst = dst_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        elif item.is_file():
            shutil.copy2(item, dst)


def _extract_factory_archive(archive_path: Path, staging: Path, *, unrar_bin: str = "unrar") -> None:
    suffix = archive_path.suffix.lower()
    if suffix == ".zip":
        with tempfile.TemporaryDirectory() as td:
            tmp_zip = Path(td) / "zip"
            tmp_zip.mkdir()
            with zipfile.ZipFile(archive_path, "r") as zf:
                for member in zf.infolist():
                    norm = member.filename.replace("\\", "/").lstrip("/")
                    if ".." in Path(norm).parts:
                        continue
                    if norm == "config" or norm.startswith("config/"):
                        zf.extract(member, tmp_zip)
            cfg_dir = tmp_zip / "config"
            if cfg_dir.is_dir():
                _copy_tree_contents(cfg_dir, staging)
        return

    with tempfile.TemporaryDirectory() as td:
        tmp_rar = Path(td) / "rar"
        tmp_rar.mkdir()
        try:
            subprocess.check_call(
                [unrar_bin, "x", "-y", "-idq", str(archive_path), "config/*", str(tmp_rar)]
            )
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Extraction tool {unrar_bin!r} not found for {archive_path}. "
                "Install unrar, configure storage.nand.unrar_bin, or provide storage.nand.factory_config_dir."
            ) from exc
        cfg_dir = tmp_rar / "config"
        if cfg_dir.is_dir():
            _copy_tree_contents(cfg_dir, staging)


def build_nand_fat_image(
    out_path: Path,
    rar_path: Path | None = None,
    extra_dir: Path | None = None,
    *,
    archive_path: Path | None = None,
    config_dir: Path | None = None,
    unrar_bin: str = "unrar",
) -> int:
    """Create a 64 MiB MBR + dual FAT16 disk image populated with factory config/.

    Returns total sector count (512-byte sectors).
    """
    part1_lba = 63
    part1_secs = 65473  # ~32 MiB
    part2_lba = 65536
    part2_secs = 65536  # 32 MiB
    total_sectors = part2_lba + part2_secs

    effective_archive = archive_path or rar_path

    with tempfile.TemporaryDirectory() as td:
        staging = Path(td) / "root"
        staging.mkdir()
        if config_dir is not None:
            if not config_dir.is_dir():
                raise FileNotFoundError(f"Factory config directory not found: {config_dir}")
            _copy_tree_contents(config_dir, staging)
        elif effective_archive is not None and effective_archive.exists():
            _extract_factory_archive(effective_archive, staging, unrar_bin=unrar_bin)

        if extra_dir is not None and extra_dir.exists():
            _copy_tree_contents(extra_dir, staging)

        # BBKCheckForDataCpy checks D:\test.txt to confirm factory data copy completion
        marker = staging / "test.txt"
        if not marker.exists():
            marker.write_bytes(b"BBK_FACTORY_DATA_OK\n")

        p1 = Fat16PartitionBuilder(total_sectors=part1_secs, sectors_per_cluster=4)
        p1.add_host_tree(staging)
        p1_bytes = p1.finalize()

        p2 = Fat16PartitionBuilder(total_sectors=part2_secs, sectors_per_cluster=4)
        p2.add_host_tree(staging)
        p2_bytes = p2.finalize()

    mbr = bytearray(SECTOR_SIZE)
    struct.pack_into("<BBBBBBBBII", mbr, 0x1BE, 0x80, 1, 1, 0, 0x04, 254, 63, 255, part1_lba, part1_secs)
    struct.pack_into("<BBBBBBBBII", mbr, 0x1CE, 0x00, 0, 1, 0, 0x06, 254, 63, 255, part2_lba, part2_secs)
    mbr[510:512] = b"\x55\xAA"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(mbr)
        f.write(b"\x00" * ((part1_lba - 1) * SECTOR_SIZE))
        f.write(p1_bytes)
        f.write(p2_bytes)

    return total_sectors


def build_sd_fat_image(
    out_path: Path,
    pack_dir: Path | None = None,
    *,
    extra_tree: Path | None = None,
    pack_mappings: Mapping[str, str] | None = None,
    total_sectors: int = 655_360,
    sectors_per_cluster: int = 16,
) -> int:
    """Create an MBR + single FAT16B TF/SD card image populated from configured pack_dir mappings."""
    part1_lba = 63
    part1_secs = total_sectors - part1_lba
    mappings = DEFAULT_SD_PACK_MAPPINGS if pack_mappings is None else pack_mappings

    root_items: list[tuple[str, Path]] = []
    if pack_dir is not None and pack_dir.exists():
        for host_name, guest_name in mappings.items():
            src = pack_dir / host_name
            if src.exists():
                root_items.append((guest_name, src))
    if extra_tree is not None and extra_tree.exists():
        for item in sorted(extra_tree.iterdir(), key=lambda p: p.name):
            root_items.append((item.name, item))

    p1 = Fat16PartitionBuilder(total_sectors=part1_secs, sectors_per_cluster=sectors_per_cluster)
    p1.add_mapped_root_entries(root_items)
    p1_bytes = p1.finalize()

    mbr = bytearray(SECTOR_SIZE)
    struct.pack_into("<BBBBBBBBII", mbr, 0x1BE, 0x00, 1, 1, 0, 0x06, 254, 63, 255, part1_lba, part1_secs)
    mbr[510:512] = b"\x55\xAA"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(mbr)
        f.write(b"\x00" * ((part1_lba - 1) * SECTOR_SIZE))
        f.write(p1_bytes)

    return total_sectors

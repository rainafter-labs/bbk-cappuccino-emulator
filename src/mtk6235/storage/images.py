from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import zipfile
from collections.abc import Mapping
from pathlib import Path

from ..config.schema import DEFAULT_SD_PACK_MAPPINGS
from ..platform import WINDOWS_7ZIP_PATHS, WINDOWS_WINRAR_PATHS, resolve_binary, subprocess_kwargs
from .fat16 import SECTOR_SIZE, Fat16PartitionBuilder


def _copy_tree_contents(src_dir: Path, dst_dir: Path) -> None:
    for item in src_dir.iterdir():
        dst = dst_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        elif item.is_file():
            shutil.copy2(item, dst)


def _find_extracted_config_dir(root: Path) -> Path | None:
    direct = root / "config"
    if direct.is_dir():
        return direct
    for item in sorted(root.iterdir(), key=lambda p: p.name):
        if item.is_dir() and item.name.lower() == "config":
            return item
    for item in sorted(root.iterdir(), key=lambda p: p.name):
        if item.is_dir():
            for sub in sorted(item.iterdir(), key=lambda p: p.name):
                if sub.is_dir() and sub.name.lower() == "config":
                    return sub
    return None


def _extract_factory_archive(archive_path: Path, staging: Path, *, unrar_bin: str = "unrar") -> None:
    suffix = archive_path.suffix.lower()
    if suffix == ".zip":
        staging_resolved = staging.resolve()
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                raw_norm = member.filename.replace("\\", "/")
                is_dir_entry = member.is_dir() or raw_norm.endswith("/")
                parts = [p for p in raw_norm.split("/") if p]
                if not parts or parts[0].lower() != "config":
                    continue
                if any(part in (".", "..") or ":" in part for part in parts):
                    continue
                rel_parts = parts[1:]
                if not rel_parts:
                    continue
                dst = staging.joinpath(*rel_parts)
                if not dst.resolve().is_relative_to(staging_resolved):
                    continue
                if is_dir_entry:
                    dst.mkdir(parents=True, exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member, "r") as src_f, open(dst, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
        return

    with tempfile.TemporaryDirectory() as td:
        tmp_rar = Path(td) / "rar"
        tmp_rar.mkdir()
        is_default_unrar = unrar_bin.strip().lower() in ("unrar", "unrar.exe")
        unrar_exe = resolve_binary(
            unrar_bin,
            platform_paths=WINDOWS_WINRAR_PATHS if is_default_unrar else (),
        )
        cmd: list[str] | None = None
        if unrar_exe is not None:
            cmd = [unrar_exe, "x", "-y", "-idq", str(archive_path), "config/*", f"{tmp_rar}{os.sep}"]
        elif is_default_unrar:
            sevenzip_exe = resolve_binary(
                "7z",
                extra_names=("7zz", "7za"),
                platform_paths=WINDOWS_7ZIP_PATHS,
            )
            if sevenzip_exe is not None:
                cmd = [sevenzip_exe, "x", "-y", "-bd", f"-o{tmp_rar}", str(archive_path), "config"]
            else:
                unar_exe = resolve_binary("unar")
                if unar_exe is not None:
                    cmd = [unar_exe, "-quiet", "-force-overwrite", "-o", str(tmp_rar), str(archive_path)]
                else:
                    bsdtar_exe = resolve_binary("bsdtar")
                    if bsdtar_exe is not None:
                        cmd = [bsdtar_exe, "-xf", str(archive_path), "-C", str(tmp_rar)]

        if cmd is None:
            raise FileNotFoundError(
                f"Extraction tool {unrar_bin!r} not found for {archive_path}. "
                "Install unrar, 7z/7zz, unar, or bsdtar; configure storage.nand.unrar_bin; "
                "convert the archive to .zip; or provide storage.nand.factory_config_dir."
            )

        try:
            subprocess.check_call(cmd, **subprocess_kwargs())
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Extraction tool {cmd[0]!r} not found for {archive_path}. "
                "Install unrar, 7z/7zz, unar, or bsdtar; configure storage.nand.unrar_bin; "
                "convert the archive to .zip; or provide storage.nand.factory_config_dir."
            ) from exc

        cfg_dir = _find_extracted_config_dir(tmp_rar)
        if cfg_dir is not None:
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
        nfc_children: dict[str, Path] | None = None
        for host_name, guest_name in mappings.items():
            src = pack_dir / host_name
            if not src.exists():
                if nfc_children is None:
                    nfc_children = {
                        unicodedata.normalize("NFC", item.name): item
                        for item in pack_dir.iterdir()
                    }
                src = nfc_children.get(unicodedata.normalize("NFC", host_name), src)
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

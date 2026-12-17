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
from .fat16 import SECTOR_SIZE, Fat16PartitionBuilder, _should_skip_host_entry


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
        copied = False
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
                    copied = True
        if not copied:
            raise ValueError(f"出厂归档 {archive_path.name} 中缺少 config/ 配置文件")
        return

    default = unrar_bin.strip().lower() in ("unrar", "unrar.exe")
    candidates = [(unrar_bin, resolve_binary(unrar_bin, platform_paths=WINDOWS_WINRAR_PATHS if default else ()))]
    if default:
        candidates.extend([
            ("7z", resolve_binary("7z", extra_names=("7zz", "7za"), platform_paths=WINDOWS_7ZIP_PATHS)),
            ("unar", resolve_binary("unar")),
            ("bsdtar", resolve_binary("bsdtar")),
        ])
    errors = []
    recovery = "请使用兼容工具解压，并将 storage.nand.factory_config_dir 指向解压后的 config 目录。"
    for kind, exe in candidates:
        if exe is None:
            continue
        # Why: 解包器失败可能留下部分文件，每次尝试使用独立的空目录。
        with tempfile.TemporaryDirectory() as td:
            target = Path(td)
            if kind == "7z":
                args = ["x", "-y", "-bd", f"-o{td}", str(archive_path), "config"]
            elif kind == "unar":
                args = ["-quiet", "-force-overwrite", "-o", td, str(archive_path)]
            elif kind == "bsdtar":
                args = ["-xf", str(archive_path), "-C", td]
            else:
                args = ["x", "-y", "-idq", str(archive_path), "config/*", f"{td}{os.sep}"]
            try:
                subprocess.check_call([exe, *args], **subprocess_kwargs())
            except subprocess.CalledProcessError as exc:
                errors.append(f"{exe} 退出码 {exc.returncode}")
                continue
            except FileNotFoundError:
                errors.append(f"找不到 {exe}")
                continue
            config = _find_extracted_config_dir(target)
            if config is None or not any(p.is_file() for p in config.rglob("*")):
                errors.append(f"{exe} 未解出 config/ 配置文件")
                continue
            _copy_tree_contents(config, staging)
            return
    if not errors:
        raise FileNotFoundError(f"找不到出厂归档解包器 {unrar_bin}。{recovery}")
    raise ValueError(f"{archive_path.name} 解包失败（{'，'.join(errors)}）。{recovery}")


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
    fat_attrs: Mapping[str, int] | None = None,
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
            if _should_skip_host_entry(item.name) or item.is_symlink():
                continue
            root_items.append((item.name, item))

    p1 = Fat16PartitionBuilder(
        total_sectors=part1_secs,
        sectors_per_cluster=sectors_per_cluster,
        fat_attrs=fat_attrs,
    )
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

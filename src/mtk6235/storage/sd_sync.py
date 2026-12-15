"""宿主机文件夹与虚拟 FAT16B SD 镜像之间的双向打包与安全写回同步。"""

from __future__ import annotations

import os
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .disks import VirtualBlockDisk
from .fat16 import (
    SECTOR_SIZE,
    _should_skip_host_entry,
    choose_fat16_spc,
    detect_fat16_geometry,
    export_fat16_tree,
)
from .images import build_sd_fat_image

_PART1_LBA = 63
_DEFAULT_MIN_SECTORS = 655_360  # 320 MiB
_MAX_FAT16B_TOTAL_SECTORS = 4_190_000  # ~2045 MiB (spc=64 时总簇数 < 65525)
_MAX_USABLE_BYTES = 1_950 * 1024 * 1024  # 为 FAT/目录表和运行期写入预留安全余量
_HEADROOM_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class SdDirSyncState:
    """记录本次启动时从宿主机目录导入虚拟 SD 卡的文件快照，用于关机增量回写。"""

    host_dir: Path
    image_path: Path
    initial_files: dict[str, Path]
    initial_dirs: dict[str, Path]


def _norm_key(rel_parts: tuple[str, ...]) -> str:
    return "/".join(unicodedata.normalize("NFC", p).casefold() for p in rel_parts)


def _scan_host_dir(host_dir: Path) -> tuple[dict[str, Path], dict[str, Path], int]:
    """扫描宿主机目录中的非隐藏、非符号链接文件与子目录，返回快照与预估占用字节数。"""
    if not host_dir.exists():
        raise FileNotFoundError(f"SD 目录不存在: {host_dir}")
    if not host_dir.is_dir():
        raise NotADirectoryError(f"SD 路径不是文件夹: {host_dir}")

    files: dict[str, Path] = {}
    dirs: dict[str, Path] = {}
    estimated_bytes = 0

    def _walk(cur: Path, rel_parts: tuple[str, ...]) -> None:
        nonlocal estimated_bytes
        for child in sorted(cur.iterdir(), key=lambda p: p.name):
            if _should_skip_host_entry(child.name) or child.is_symlink():
                continue
            child_parts = (*rel_parts, child.name)
            key = _norm_key(child_parts)
            if child.is_dir():
                dirs[key] = child
                estimated_bytes += 32 * 1024
                _walk(child, child_parts)
            elif child.is_file():
                files[key] = child
                size = child.stat().st_size
                # 按最大 32 KiB 簇对齐预估，避免大量小文件在 FAT16 打包时溢出。
                aligned = ((size + 32767) // 32768) * 32768 if size > 0 else 0
                estimated_bytes += aligned

    _walk(host_dir, ())
    return files, dirs, estimated_bytes


def _choose_sd_geometry(
    estimated_bytes: int,
    *,
    min_total_sectors: int = _DEFAULT_MIN_SECTORS,
    preferred_spc: int = 16,
) -> tuple[int, int]:
    if estimated_bytes > _MAX_USABLE_BYTES:
        mb = estimated_bytes / (1024 * 1024)
        raise ValueError(f"SD 目录内容过大（约 {mb:.1f} MiB），超出 FAT16B 单分区上限（约 1950 MiB）")

    # Why: 为手机拍照、录像与存档预留至少 25% + 32 MiB 写入空间，并受 FAT16B 最大扇区上限保护。
    desired_bytes = int(estimated_bytes * 1.25) + _HEADROOM_BYTES
    desired_sectors = max(min_total_sectors, (desired_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE)
    total_sectors = min(desired_sectors, _MAX_FAT16B_TOTAL_SECTORS)

    try:
        spc = choose_fat16_spc(total_sectors, part_lba=_PART1_LBA, preferred=preferred_spc)
    except ValueError:
        spc = choose_fat16_spc(total_sectors, part_lba=_PART1_LBA)
    return total_sectors, spc


def pack_host_dir_to_sd_image(
    host_dir: Path,
    image_path: Path,
    *,
    min_total_sectors: int = _DEFAULT_MIN_SECTORS,
    preferred_spc: int = 16,
) -> SdDirSyncState:
    """将宿主机目录原样打包为托管 FAT16B SD 镜像（原子落盘），返回同步快照状态。"""
    resolved_dir = host_dir.expanduser().resolve()
    resolved_img = image_path.expanduser()
    initial_files, initial_dirs, estimated_bytes = _scan_host_dir(resolved_dir)
    total_sectors, spc = _choose_sd_geometry(
        estimated_bytes,
        min_total_sectors=min_total_sectors,
        preferred_spc=preferred_spc,
    )

    resolved_img.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=resolved_img.parent, prefix=".tmp_sd_dir_", suffix=".img")
    os.close(fd)
    tmp_img = Path(tmp_name)
    try:
        build_sd_fat_image(
            tmp_img,
            pack_dir=None,
            extra_tree=resolved_dir,
            total_sectors=total_sectors,
            sectors_per_cluster=spc,
        )
        os.replace(tmp_img, resolved_img)
    finally:
        if tmp_img.exists():
            tmp_img.unlink(missing_ok=True)

    return SdDirSyncState(
        host_dir=resolved_dir,
        image_path=resolved_img,
        initial_files=initial_files,
        initial_dirs=initial_dirs,
    )


def _write_file_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp_sd_sync_")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _resolve_target_path(
    host_root: Path,
    rel_parts: tuple[str, ...],
    dir_map: dict[str, Path],
    file_map: dict[str, Path] | None = None,
) -> Path:
    key = _norm_key(rel_parts)
    if file_map is not None and key in file_map:
        return file_map[key]
    if file_map is None and key in dir_map:
        return dir_map[key]

    cur = host_root
    prefix: list[str] = []
    for idx, part in enumerate(rel_parts):
        prefix.append(part)
        prefix_key = _norm_key(tuple(prefix))
        is_last = idx == len(rel_parts) - 1
        if not is_last and prefix_key in dir_map:
            cur = dir_map[prefix_key]
        else:
            cur = cur / part
    return cur


def sync_sd_image_to_host_dir(disk: VirtualBlockDisk, state: SdDirSyncState) -> dict[str, int]:
    """将虚拟 SD 镜像中的新增、修改与删除安全回写到宿主机目录，并保护隐藏文件。"""
    host_root = state.host_dir.resolve()
    if not host_root.is_dir():
        return {"written": 0, "skipped": 0, "deleted_files": 0, "deleted_dirs": 0}

    stats = {"written": 0, "skipped": 0, "deleted_files": 0, "deleted_dirs": 0}
    geom = detect_fat16_geometry(disk)

    with tempfile.TemporaryDirectory(prefix="mtk6235_sd_sync_") as td:
        exported_root = Path(td)
        export_fat16_tree(disk, geom.part_lba, exported_root)

        exported_files: dict[str, tuple[tuple[str, ...], Path]] = {}
        exported_dirs: dict[str, tuple[str, ...]] = {}

        def _collect_exported(cur: Path, rel_parts: tuple[str, ...]) -> None:
            for child in sorted(cur.iterdir(), key=lambda p: p.name):
                child_parts = (*rel_parts, child.name)
                key = _norm_key(child_parts)
                if child.is_dir():
                    exported_dirs[key] = child_parts
                    _collect_exported(child, child_parts)
                elif child.is_file():
                    exported_files[key] = (child_parts, child)

        _collect_exported(exported_root, ())

        # 先确保目标目录存在，保留已有宿主机目录大小写。
        dir_lookup = dict(state.initial_dirs)
        for key in sorted(exported_dirs, key=lambda k: len(exported_dirs[k])):
            rel_parts = exported_dirs[key]
            target_dir = _resolve_target_path(host_root, rel_parts, dir_lookup)
            if not target_dir.resolve().is_relative_to(host_root):
                raise ValueError(f"拒绝越界目录写回: {target_dir}")
            target_dir.mkdir(parents=True, exist_ok=True)
            dir_lookup[key] = target_dir

        # 增量原子写回有变更或新增的文件。
        for key, (rel_parts, src_file) in exported_files.items():
            target_file = _resolve_target_path(host_root, rel_parts, dir_lookup, state.initial_files)
            if not target_file.parent.resolve().is_relative_to(host_root):
                raise ValueError(f"拒绝越界文件写回: {target_file}")
            new_bytes = src_file.read_bytes()
            if target_file.is_file() and not target_file.is_symlink():
                try:
                    if target_file.stat().st_size == len(new_bytes) and target_file.read_bytes() == new_bytes:
                        stats["skipped"] += 1
                        continue
                except OSError:
                    pass
            _write_file_atomic(target_file, new_bytes)
            stats["written"] += 1

        # 仅删除启动时已导入但在手机内被删掉的文件，绝不触碰宿主机隐藏文件或未导入项。
        for key, orig_file in state.initial_files.items():
            if key in exported_files:
                continue
            if orig_file.is_file() and not orig_file.is_symlink():
                if orig_file.resolve().is_relative_to(host_root):
                    orig_file.unlink(missing_ok=True)
                    stats["deleted_files"] += 1

        # 自底向上清理被手机删除且已为空的目录（若内含隐藏文件，rmdir 会自动跳过）。
        for key in sorted(state.initial_dirs, key=lambda k: k.count("/"), reverse=True):
            if key in exported_dirs:
                continue
            orig_dir = state.initial_dirs[key]
            if orig_dir.is_dir() and not orig_dir.is_symlink():
                if orig_dir.resolve().is_relative_to(host_root):
                    try:
                        orig_dir.rmdir()
                        stats["deleted_dirs"] += 1
                    except OSError:
                        pass

    return stats

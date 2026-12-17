"""宿主机文件夹与虚拟 FAT16B SD 镜像之间的双向打包与安全写回同步。"""

from __future__ import annotations

import ctypes
import json
import os
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .disks import VirtualBlockDisk
from .fat16 import (
    FAT_ATTR_ARCHIVE,
    FAT_ATTR_DIRECTORY,
    FAT_ATTR_HIDDEN,
    SECTOR_SIZE,
    _should_skip_host_entry,
    choose_fat16_spc,
    default_firmware_fat_attr,
    detect_fat16_geometry,
    export_fat16_tree,
    normalize_fat_rel_key,
)
from .images import build_sd_fat_image

_PART1_LBA = 63
_DEFAULT_MIN_SECTORS = 655_360  # 320 MiB
_MAX_FAT16B_TOTAL_SECTORS = 4_190_000  # ~2045 MiB (spc=64 时总簇数 < 65525)
_MAX_USABLE_BYTES = 1_950 * 1024 * 1024  # 为 FAT/目录表和运行期写入预留安全余量
_HEADROOM_BYTES = 32 * 1024 * 1024
FAT_ATTRS_METADATA_FILENAME = ".bbk-fat-attrs.json"
_FREEDESKTOP_HIDDEN_FILENAME = ".hidden"
_WIN_FILE_ATTRIBUTE_HIDDEN = 0x02
_WIN_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


@dataclass(frozen=True)
class SdDirSyncState:
    """记录本次启动时从宿主机目录导入虚拟 SD 卡的文件快照，用于关机增量回写。"""

    host_dir: Path
    image_path: Path
    initial_files: dict[str, Path]
    initial_dirs: dict[str, Path]
    initial_attrs: dict[str, int] = field(default_factory=dict)
    initial_managed_hidden: dict[str, list[str]] = field(default_factory=dict)


def _norm_key(rel_parts: tuple[str, ...]) -> str:
    return normalize_fat_rel_key(rel_parts)


def _load_fat_attrs_metadata(host_dir: Path) -> tuple[dict[str, int], dict[str, list[str]]]:
    """读取宿主机目录中持久化的 FAT16 属性与托管隐藏清单；缺失或损坏时安全回退为空。"""
    meta_path = host_dir / FAT_ATTRS_METADATA_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        return {}, {}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}

    attrs: dict[str, int] = {}
    raw_attrs = raw.get("attrs")
    if isinstance(raw_attrs, dict):
        for k, v in raw_attrs.items():
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 0xFF:
                norm_k = normalize_fat_rel_key(k)
                if norm_k:
                    attrs[norm_k] = v

    managed_hidden: dict[str, list[str]] = {}
    raw_hidden = raw.get("managed_hidden")
    if isinstance(raw_hidden, dict):
        for k, names in raw_hidden.items():
            if not isinstance(k, str) or not isinstance(names, list):
                continue
            norm_k = normalize_fat_rel_key(k) if k else ""
            cleaned = [n for n in names if isinstance(n, str) and n and "/" not in n and "\\" not in n]
            if cleaned:
                managed_hidden[norm_k] = cleaned

    return attrs, managed_hidden


def _set_windows_hidden(path: Path, hidden: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        path_str = str(path)
        current = int(kernel32.GetFileAttributesW(path_str))
        if current == _WIN_INVALID_FILE_ATTRIBUTES:
            return
        updated = (current | _WIN_FILE_ATTRIBUTE_HIDDEN) if hidden else (current & ~_WIN_FILE_ATTRIBUTE_HIDDEN)
        if updated != current:
            kernel32.SetFileAttributesW(path_str, updated)
    except (AttributeError, OSError):
        pass


def _set_macos_hidden(path: Path, hidden: bool) -> None:
    if sys.platform != "darwin":
        return
    uf_hidden = int(getattr(stat, "UF_HIDDEN", 0))
    chflags = getattr(os, "chflags", None)
    if not uf_hidden or chflags is None:
        return
    try:
        st = path.stat()
        current = int(getattr(st, "st_flags", 0))
        updated = (current | uf_hidden) if hidden else (current & ~uf_hidden)
        if updated != current:
            chflags(path, updated)
    except OSError:
        pass


def _save_fat_attrs_metadata(
    host_dir: Path,
    persisted_attrs: dict[str, int],
    managed_hidden: dict[str, list[str]],
) -> None:
    meta_path = host_dir / FAT_ATTRS_METADATA_FILENAME
    if not persisted_attrs and not managed_hidden:
        if meta_path.is_file() and not meta_path.is_symlink():
            meta_path.unlink(missing_ok=True)
        return
    payload: dict[str, object] = {
        "version": 1,
        "attrs": dict(sorted(persisted_attrs.items())),
    }
    if managed_hidden:
        payload["managed_hidden"] = {k: managed_hidden[k] for k in sorted(managed_hidden)}
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")
    _write_file_atomic(meta_path, encoded)
    _set_windows_hidden(meta_path, True)


def _sync_freedesktop_hidden_files(
    host_root: Path,
    current_hidden_by_dir: dict[str, list[str]],
    prev_managed_hidden: dict[str, list[str]],
    dir_lookup: dict[str, Path],
    initial_dirs: dict[str, Path],
    exported_dirs: dict[str, tuple[str, ...]],
) -> dict[str, list[str]]:
    """在 Linux 桌面文件管理器中通过 `.hidden` 同步 FAT 隐藏项，保留用户自定义条目。"""
    new_managed: dict[str, list[str]] = {}
    all_dir_keys = set(prev_managed_hidden) | set(current_hidden_by_dir)
    for dir_key in sorted(all_dir_keys):
        if dir_key == "":
            parent_dir = host_root
        else:
            parent_dir = dir_lookup.get(dir_key) or initial_dirs.get(dir_key)
        if parent_dir is None or not parent_dir.is_dir() or parent_dir.is_symlink():
            continue
        if not parent_dir.resolve().is_relative_to(host_root):
            continue

        hidden_file = parent_dir / _FREEDESKTOP_HIDDEN_FILENAME
        existing_lines: list[str] = []
        if hidden_file.is_file() and not hidden_file.is_symlink():
            try:
                existing_lines = [line for line in hidden_file.read_text(encoding="utf-8").splitlines() if line]
            except OSError:
                existing_lines = []

        prev_set = set(prev_managed_hidden.get(dir_key, ()))
        cur_list = sorted(set(current_hidden_by_dir.get(dir_key, ())))
        kept_user_lines = [line for line in existing_lines if line not in prev_set]

        dir_still_present = dir_key == "" or dir_key in exported_dirs
        merged = list(kept_user_lines)
        if dir_still_present:
            for name in cur_list:
                if name not in merged:
                    merged.append(name)

        if merged:
            content = ("\n".join(merged) + "\n").encode("utf-8")
            if not hidden_file.is_file() or hidden_file.read_bytes() != content:
                _write_file_atomic(hidden_file, content)
        elif hidden_file.is_file() and not hidden_file.is_symlink() and prev_set:
            hidden_file.unlink(missing_ok=True)

        if dir_still_present and cur_list:
            new_managed[dir_key] = cur_list

    return new_managed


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
    initial_attrs, initial_managed_hidden = _load_fat_attrs_metadata(resolved_dir)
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
            fat_attrs=initial_attrs or None,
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
        initial_attrs=initial_attrs,
        initial_managed_hidden=initial_managed_hidden,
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
        exported_attrs: dict[str, int] = {}
        export_fat16_tree(disk, geom.part_lba, exported_root, attrs_out=exported_attrs)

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
        file_lookup: dict[str, Path] = {}
        for key, (rel_parts, src_file) in exported_files.items():
            target_file = _resolve_target_path(host_root, rel_parts, dir_lookup, state.initial_files)
            if not target_file.parent.resolve().is_relative_to(host_root):
                raise ValueError(f"拒绝越界文件写回: {target_file}")
            file_lookup[key] = target_file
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

        # 收集需要持久化的 FAT16 属性与宿主机侧隐藏状态（在清理空目录前先处理托管的 `.hidden`）。
        persisted_attrs: dict[str, int] = {}
        current_hidden_by_dir: dict[str, list[str]] = {}
        prev_hidden_keys = {k for k, v in state.initial_attrs.items() if v & FAT_ATTR_HIDDEN}

        def _record_entry_attr(key: str, rel_parts: tuple[str, ...], target_path: Path, *, is_dir: bool) -> None:
            default_std = FAT_ATTR_DIRECTORY if is_dir else FAT_ATTR_ARCHIVE
            attr = exported_attrs.get(key, default_std)
            fw_default = default_firmware_fat_attr(rel_parts, is_dir=is_dir)
            if attr != default_std or (fw_default is not None and attr != fw_default):
                persisted_attrs[key] = attr

            want_hidden = bool(attr & FAT_ATTR_HIDDEN)
            if want_hidden:
                parent_key = _norm_key(rel_parts[:-1]) if len(rel_parts) > 1 else ""
                current_hidden_by_dir.setdefault(parent_key, []).append(target_path.name)
            if want_hidden or key in prev_hidden_keys:
                _set_windows_hidden(target_path, want_hidden)
                _set_macos_hidden(target_path, want_hidden)

        for key, rel_parts in exported_dirs.items():
            _record_entry_attr(key, rel_parts, dir_lookup[key], is_dir=True)
        for key, (rel_parts, _src_file) in exported_files.items():
            _record_entry_attr(key, rel_parts, file_lookup[key], is_dir=False)

        new_managed_hidden: dict[str, list[str]] = {}
        if sys.platform.startswith("linux"):
            new_managed_hidden = _sync_freedesktop_hidden_files(
                host_root,
                current_hidden_by_dir,
                state.initial_managed_hidden,
                dir_lookup,
                state.initial_dirs,
                exported_dirs,
            )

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

        _save_fat_attrs_metadata(host_root, persisted_attrs, new_managed_hidden)

    return stats

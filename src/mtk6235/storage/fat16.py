from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import stat
import struct
import unicodedata
from pathlib import Path
from typing import Any, Protocol

SECTOR_SIZE = 512
FAT_ATTR_READ_ONLY = 0x01
FAT_ATTR_HIDDEN = 0x02
FAT_ATTR_SYSTEM = 0x04
FAT_ATTR_VOLUME_ID = 0x08
FAT_ATTR_DIRECTORY = 0x10
FAT_ATTR_ARCHIVE = 0x20
_FAT_PRESERVED_ATTR_MASK = (
    FAT_ATTR_READ_ONLY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM | FAT_ATTR_ARCHIVE
)
_DEFAULT_HIDDEN_ROOT_FILES = frozenset({"deviceinfo.xml", "mobileinfo.ini"})
_IGNORED_HOST_NAMES = frozenset({"thumbs.db", "desktop.ini", "icon\r"})


def _should_skip_host_entry(name: str) -> bool:
    return name.startswith(".") or name.lower() in _IGNORED_HOST_NAMES


def normalize_fat_rel_key(rel_path: str | tuple[str, ...]) -> str:
    """将 FAT16 相对路径归一化为大小写不敏感、NFC 标准的 `/` 键。"""
    if isinstance(rel_path, str):
        parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    else:
        parts = [p for p in rel_path if p]
    return "/".join(unicodedata.normalize("NFC", p).casefold() for p in parts)


def default_firmware_fat_attr(rel_parts: tuple[str, ...], *, is_dir: bool) -> int | None:
    """为缺失元数据的已知 MTK/BBK 根目录系统项提供默认 FAT16 隐藏属性兜底。"""
    if len(rel_parts) != 1:
        return None
    name_cf = unicodedata.normalize("NFC", rel_parts[0]).casefold()
    if is_dir:
        if name_cf == "@java":
            return FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM
        if name_cf.startswith("@"):
            return FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN
        return None
    if name_cf in _DEFAULT_HIDDEN_ROOT_FILES:
        return FAT_ATTR_HIDDEN
    return None


def _sanitize_fat_attr(attr: int, *, is_dir: bool) -> int:
    # Why: 强制保持目录位与真实条目类型一致并剥离 VOLUME_ID/LFN 位，防止损坏 FAT16 目录项结构。
    preserved = int(attr) & _FAT_PRESERVED_ATTR_MASK
    if is_dir:
        return preserved | FAT_ATTR_DIRECTORY
    return preserved


def _read_host_fat_attr(path: Path, *, is_dir: bool) -> int | None:
    """按需继承宿主机文件系统的隐藏/只读属性（Windows 文件属性或 macOS UF_HIDDEN）。"""
    try:
        st = path.stat()
    except OSError:
        return None

    win_attrs = int(getattr(st, "st_file_attributes", 0))
    if win_attrs:
        extra = 0
        if win_attrs & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x02):
            extra |= FAT_ATTR_HIDDEN
        if win_attrs & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x01):
            extra |= FAT_ATTR_READ_ONLY
        if extra:
            return (FAT_ATTR_DIRECTORY | extra) if is_dir else (FAT_ATTR_ARCHIVE | extra)

    uf_hidden = int(getattr(stat, "UF_HIDDEN", 0))
    st_flags = int(getattr(st, "st_flags", 0))
    if uf_hidden and (st_flags & uf_hidden):
        return (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN) if is_dir else (FAT_ATTR_ARCHIVE | FAT_ATTR_HIDDEN)
    return None


def _sfn_checksum(sfn11: bytes) -> int:
    s = 0
    for b in sfn11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _make_sfn(name: str, existing: set[bytes]) -> bytes:
    """Create a unique 11-byte uppercase 8.3 DOS short filename."""
    upper = name.upper()
    if "." in upper and not upper.startswith("."):
        base, ext = upper.rsplit(".", 1)
    else:
        base, ext = upper, ""

    valid = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~")
    clean_base = "".join(c if c in valid else "_" for c in base) or "_"
    clean_ext = "".join(c if c in valid else "_" for c in ext)[:3]

    needs_tilde = (
        len(clean_base) > 8
        or len(ext) > 3
        or any(c not in valid for c in base)
        or any(c not in valid for c in ext)
    )
    if not needs_tilde:
        cand = clean_base.ljust(8, " ").encode("ascii") + clean_ext.ljust(3, " ").encode("ascii")
        if cand not in existing:
            existing.add(cand)
            return cand

    for idx in range(1, 9999):
        suffix = f"~{idx}"
        stem = clean_base[: 8 - len(suffix)] + suffix
        cand = stem.ljust(8, " ").encode("ascii") + clean_ext.ljust(3, " ").encode("ascii")
        if cand not in existing:
            existing.add(cand)
            return cand
    raise RuntimeError(f"Cannot generate SFN for {name}")


def _lfn_entries(long_name: str, sfn11: bytes) -> bytes:
    """Generate VFAT Long File Name directory entries (in reverse order before SFN)."""
    try:
        ascii_name = long_name.encode("ascii").decode("ascii")
        is_plain_83 = (
            ascii_name == ascii_name.upper()
            and ascii_name.encode("ascii")[:8] != b""
            and len(ascii_name.split(".")) <= 2
            and len(ascii_name.split(".")[0]) <= 8
            and (len(ascii_name.split(".")) == 1 or len(ascii_name.split(".")[1]) <= 3)
            and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~." for c in ascii_name)
        )
        if is_plain_83:
            return b""
    except UnicodeEncodeError:
        pass

    u16 = long_name.encode("utf-16le") + b"\x00\x00"
    while len(u16) % 26 != 0:
        u16 += b"\xff\xff"
    chunks = [u16[i : i + 26] for i in range(0, len(u16), 26)]
    csum = _sfn_checksum(sfn11)
    out = bytearray()
    total = len(chunks)
    for idx in range(total, 0, -1):
        chunk = chunks[idx - 1]
        seq = idx | (0x40 if idx == total else 0)
        entry = (
            struct.pack("<B", seq)
            + chunk[0:10]
            + struct.pack("<BBB", 0x0F, 0x00, csum)
            + chunk[10:22]
            + struct.pack("<H", 0)
            + chunk[22:26]
        )
        out.extend(entry)
    return bytes(out)


class Fat16PartitionBuilder:
    """Pure-Python FAT16 partition builder (compatible with RTFiles-32)."""

    def __init__(
        self,
        total_sectors: int = 65473,
        sectors_per_cluster: int = 4,
        *,
        fat_attrs: Mapping[str, int] | None = None,
    ) -> None:
        self.total_sectors = total_sectors
        self.spc = sectors_per_cluster
        self._fat_attrs: dict[str, int] = (
            {normalize_fat_rel_key(k): int(v) for k, v in fat_attrs.items()}
            if fat_attrs
            else {}
        )
        self.reserved_sectors = 4
        self.num_fats = 2
        self.root_entries = 512
        self.root_sectors = (self.root_entries * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE

        data_approx = total_sectors - self.reserved_sectors - self.root_sectors
        clusters_approx = data_approx // self.spc + 2
        self.fat_sectors = (clusters_approx * 2 + SECTOR_SIZE - 1) // SECTOR_SIZE
        self.data_start_sector = self.reserved_sectors + self.num_fats * self.fat_sectors + self.root_sectors
        self.total_clusters = (total_sectors - self.data_start_sector) // self.spc
        assert 4085 <= self.total_clusters < 65525, f"Not FAT16 cluster count: {self.total_clusters}"

        self.image = bytearray(total_sectors * SECTOR_SIZE)
        self.fat = [0] * (self.total_clusters + 2)
        self.fat[0] = 0xFFF8
        self.fat[1] = 0xFFFF
        self._next_cluster = 2
        self._root_dir = bytearray(self.root_sectors * SECTOR_SIZE)
        self._root_offset = 0
        self._root_sfns: set[bytes] = set()

        self._write_bpb()

    def _write_bpb(self) -> None:
        bpb = bytearray(SECTOR_SIZE)
        bpb[0:3] = b"\xEB\x3C\x90"
        bpb[3:11] = b"MSDOS5.0"
        struct.pack_into(
            "<HBHBHHBHHHII",
            bpb,
            11,
            SECTOR_SIZE,
            self.spc,
            self.reserved_sectors,
            self.num_fats,
            self.root_entries,
            self.total_sectors if self.total_sectors < 65536 else 0,
            0xF8,
            self.fat_sectors,
            63,
            255,
            0,
            0 if self.total_sectors < 65536 else self.total_sectors,
        )
        bpb[36] = 0x80
        bpb[38] = 0x29
        struct.pack_into("<I", bpb, 39, 0x20120601)
        bpb[43:54] = b"BBKI518B   "
        bpb[54:62] = b"FAT16   "
        bpb[510:512] = b"\x55\xAA"
        self.image[0:SECTOR_SIZE] = bpb

    def _alloc_chain(self, data: bytes) -> tuple[int, int]:
        if not data:
            return 0, 0
        cluster_bytes = self.spc * SECTOR_SIZE
        n_clusters = (len(data) + cluster_bytes - 1) // cluster_bytes
        if self._next_cluster + n_clusters > len(self.fat):
            raise RuntimeError("FAT16 partition out of space")
        first = self._next_cluster
        for i in range(n_clusters):
            c = self._next_cluster
            self._next_cluster += 1
            self.fat[c] = (c + 1) if (i + 1 < n_clusters) else 0xFFFF
            chunk = data[i * cluster_bytes : (i + 1) * cluster_bytes]
            sector = self.data_start_sector + (c - 2) * self.spc
            off = sector * SECTOR_SIZE
            self.image[off : off + len(chunk)] = chunk
        return first, len(data)

    def _make_dirent(self, sfn11: bytes, attr: int, first_cluster: int, size: int) -> bytes:
        return struct.pack(
            "<11sBBBHHHHHHHI",
            sfn11,
            attr,
            0,
            0,
            0x56A0,
            0x40C1,
            0x40C1,
            0,
            0x56A0,
            0x40C1,
            first_cluster,
            size,
        )

    def _resolve_entry_attr(self, child: Path, rel_parts: tuple[str, ...], *, is_dir: bool) -> int:
        key = normalize_fat_rel_key(rel_parts)
        if key in self._fat_attrs:
            return _sanitize_fat_attr(self._fat_attrs[key], is_dir=is_dir)
        fw_default = default_firmware_fat_attr(rel_parts, is_dir=is_dir)
        if fw_default is not None:
            return fw_default
        host_attr = _read_host_fat_attr(child, is_dir=is_dir)
        if host_attr is not None:
            return host_attr
        return FAT_ATTR_DIRECTORY if is_dir else FAT_ATTR_ARCHIVE

    def _populate_dir(
        self,
        host_dir: Path,
        is_root: bool,
        dir_sfns: set[bytes],
        rel_parts: tuple[str, ...] = (),
    ) -> tuple[bytearray, list[int]]:
        entries = bytearray()
        child_dotdot_offsets: list[int] = []
        if not is_root:
            entries.extend(self._make_dirent(b".          ", 0x10, 0, 0))
            entries.extend(self._make_dirent(b"..         ", 0x10, 0, 0))

        for child in sorted(host_dir.iterdir(), key=lambda p: p.name):
            if _should_skip_host_entry(child.name) or child.is_symlink():
                continue
            self._append_host_child(
                child,
                entries,
                child_dotdot_offsets,
                dir_sfns,
                parent_parts=rel_parts,
            )
        return entries, child_dotdot_offsets

    def _append_host_child(
        self,
        child: Path,
        entries: bytearray,
        child_dotdot_offsets: list[int],
        dir_sfns: set[bytes],
        *,
        entry_name: str | None = None,
        parent_parts: tuple[str, ...] = (),
    ) -> None:
        name = unicodedata.normalize("NFC", entry_name or child.name)
        child_parts = (*parent_parts, name)
        sfn = _make_sfn(name, dir_sfns)
        lfn = _lfn_entries(name, sfn)
        if child.is_dir():
            entries.extend(lfn)
            sub_bytes, grand_dotdots = self._populate_dir(child, False, set(), child_parts)
            sub_cluster, _ = self._alloc_chain(bytes(sub_bytes))
            sec = self.data_start_sector + (sub_cluster - 2) * self.spc
            off = sec * SECTOR_SIZE
            struct.pack_into("<H", self.image, off + 26, sub_cluster)
            for gd_off in grand_dotdots:
                struct.pack_into("<H", self.image, gd_off, sub_cluster)
            child_dotdot_offsets.append(off + 32 + 26)
            attr = self._resolve_entry_attr(child, child_parts, is_dir=True)
            entries.extend(self._make_dirent(sfn, attr, sub_cluster, 0))
        elif child.is_file():
            data = child.read_bytes()
            fc, sz = self._alloc_chain(data)
            entries.extend(lfn)
            attr = self._resolve_entry_attr(child, child_parts, is_dir=False)
            entries.extend(self._make_dirent(sfn, attr, fc, sz))

    def add_host_tree(self, src_dir: Path) -> None:
        if not src_dir.exists():
            return
        root_bytes, _ = self._populate_dir(src_dir, True, self._root_sfns)
        if len(root_bytes) > len(self._root_dir):
            raise RuntimeError(f"Root directory exceeds {self.root_entries} entries")
        self._root_dir[0 : len(root_bytes)] = root_bytes

    def add_mapped_root_entries(self, items: list[tuple[str, Path]]) -> None:
        """Populate root directory from explicit (guest_name, host_path) pairs without staging copies."""
        entries = bytearray()
        dotdots: list[int] = []
        for guest_name, host_path in items:
            if host_path.exists():
                self._append_host_child(host_path, entries, dotdots, self._root_sfns, entry_name=guest_name)
        if len(entries) > len(self._root_dir):
            raise RuntimeError(f"Root directory exceeds {self.root_entries} entries")
        self._root_dir[0 : len(entries)] = entries

    def finalize(self) -> bytes:
        fat_bytes = struct.pack(f"<{len(self.fat)}H", *self.fat)
        for f_idx in range(self.num_fats):
            off = (self.reserved_sectors + f_idx * self.fat_sectors) * SECTOR_SIZE
            self.image[off : off + len(fat_bytes)] = fat_bytes
        root_off = (self.reserved_sectors + self.num_fats * self.fat_sectors) * SECTOR_SIZE
        self.image[root_off : root_off + len(self._root_dir)] = self._root_dir
        return bytes(self.image)


class SectorReadable(Protocol):
    def read_sectors(self, sector: int, count: int) -> bytes | None: ...


def _parse_fat_dir(raw: bytes) -> list[tuple[str, str, int, int, int]]:
    """Return [(lfn_or_sfn, sfn, attr, first_cluster, size)] for valid entries."""
    out: list[tuple[str, str, int, int, int]] = []
    lfn_parts: list[tuple[int, bytes]] = []
    for off in range(0, len(raw), 32):
        ent = raw[off : off + 32]
        if len(ent) < 32 or ent[0] == 0x00:
            break
        if ent[0] == 0xE5:
            lfn_parts.clear()
            continue
        attr = ent[11]
        if attr == 0x0F:
            seq = ent[0] & 0x1F
            part = ent[1:11] + ent[14:26] + ent[28:32]
            lfn_parts.append((seq, part))
            continue
        if attr & 0x08:
            lfn_parts.clear()
            continue
        stem = ent[0:8].decode("ascii", errors="ignore").rstrip()
        ext = ent[8:11].decode("ascii", errors="ignore").rstrip()
        sfn = f"{stem}.{ext}" if ext else stem
        first_cluster, size = struct.unpack_from("<HI", ent, 26)
        if lfn_parts:
            ordered = b"".join(p for _, p in sorted(lfn_parts, key=lambda x: x[0]))
            u16 = ordered.split(b"\x00\x00", 1)[0]
            if len(u16) % 2:
                u16 += b"\x00"
            lfn = u16.decode("utf-16le", errors="ignore")
            lfn_parts.clear()
        else:
            lfn = sfn
        out.append((lfn, sfn, attr, first_cluster, size))
    return out


def _read_disk_sectors(
    disk: SectorReadable | bytes | bytearray | memoryview,
    lba: int,
    cnt: int,
) -> bytes | None:
    if hasattr(disk, "read_sectors"):
        return disk.read_sectors(lba, cnt)  # type: ignore[union-attr]
    start = lba * SECTOR_SIZE
    end = start + cnt * SECTOR_SIZE
    raw_buf = bytes(disk[start:end])  # type: ignore[index]
    return raw_buf if len(raw_buf) == cnt * SECTOR_SIZE else None


@dataclass(frozen=True)
class Fat16Geometry:
    """Resolved FAT16 partition offset and BPB layout metrics."""

    part_lba: int
    total_sectors: int
    sectors_per_cluster: int
    reserved_sectors: int
    num_fats: int
    fat_sectors: int
    root_entries: int
    fat_lba: int
    root_lba: int
    root_sectors: int
    data_lba: int


def _parse_bpb_geometry(
    disk: SectorReadable | bytes | bytearray | memoryview,
    part_lba: int,
) -> Fat16Geometry | None:
    bpb = _read_disk_sectors(disk, part_lba, 1)
    if bpb is None or len(bpb) < 62:
        return None
    bps, spc, rsv, nfats, root_ents, tot16, _media, fat_secs = struct.unpack_from("<HBHBHHBH", bpb, 11)
    tot32 = struct.unpack_from("<I", bpb, 32)[0]
    total_sectors = tot16 if tot16 != 0 else tot32
    if bps != SECTOR_SIZE or spc == 0 or rsv == 0 or nfats == 0 or fat_secs == 0 or root_ents == 0:
        return None
    if (spc & (spc - 1)) != 0 or total_sectors == 0:
        return None
    fat_lba = part_lba + rsv
    root_lba = fat_lba + nfats * fat_secs
    root_secs = (root_ents * 32 + bps - 1) // bps
    data_lba = root_lba + root_secs
    return Fat16Geometry(
        part_lba=part_lba,
        total_sectors=total_sectors,
        sectors_per_cluster=spc,
        reserved_sectors=rsv,
        num_fats=nfats,
        fat_sectors=fat_secs,
        root_entries=root_ents,
        fat_lba=fat_lba,
        root_lba=root_lba,
        root_sectors=root_secs,
        data_lba=data_lba,
    )


def detect_fat16_geometry(
    disk: SectorReadable | bytes | bytearray | memoryview,
    *,
    fallback_part_lba: int = 63,
) -> Fat16Geometry:
    """Detect FAT16 partition LBA from MBR (falling back to superfloppy or `fallback_part_lba`)."""
    mbr = _read_disk_sectors(disk, 0, 1)
    if mbr is None or len(mbr) < SECTOR_SIZE:
        raise ValueError("Unable to read sector 0 / MBR from disk image")

    candidates: list[int] = []
    if mbr[510:512] == b"\x55\xAA":
        part_type = mbr[0x1BE + 4]
        part1_lba = struct.unpack_from("<I", mbr, 0x1BE + 8)[0]
        if part_type != 0 and part1_lba > 0:
            candidates.append(part1_lba)
    if mbr[54:62].startswith(b"FAT16") or mbr[54:62].startswith(b"FAT"):
        candidates.append(0)
    if fallback_part_lba not in candidates:
        candidates.append(fallback_part_lba)

    for cand in candidates:
        geom = _parse_bpb_geometry(disk, cand)
        if geom is not None:
            return geom
    raise ValueError("No valid FAT16 BPB found in MBR partition 1 or fallback offset")


def choose_fat16_spc(
    total_sectors: int,
    *,
    part_lba: int = 63,
    preferred: int | None = None,
) -> int:
    """Pick or validate a sectors_per_cluster value yielding a valid FAT16 cluster count."""
    part_secs = total_sectors - part_lba
    if part_secs <= 0:
        raise ValueError(f"total_sectors ({total_sectors}) must exceed part_lba ({part_lba})")

    def _is_valid_spc(spc: int) -> bool:
        if spc not in (1, 2, 4, 8, 16, 32, 64):
            return False
        reserved = 4
        root_secs = 32
        data_approx = part_secs - reserved - root_secs
        if data_approx <= 0:
            return False
        clusters_approx = data_approx // spc + 2
        fat_secs = (clusters_approx * 2 + SECTOR_SIZE - 1) // SECTOR_SIZE
        data_start = reserved + 2 * fat_secs + root_secs
        if part_secs <= data_start:
            return False
        total_clusters = (part_secs - data_start) // spc
        return 4085 <= total_clusters < 65525

    if preferred is not None:
        if not _is_valid_spc(preferred):
            raise ValueError(
                f"sectors_per_cluster={preferred} does not produce a valid FAT16 volume "
                f"for {total_sectors} total sectors (part_lba={part_lba})"
            )
        return preferred

    for cand in (16, 8, 4, 2, 1, 32, 64):
        if _is_valid_spc(cand):
            return cand
    raise ValueError(f"No valid FAT16 sectors_per_cluster for {total_sectors} total sectors")


def _validate_guest_entry_name(name: str) -> str:
    if not name or name in (".", ".."):
        raise ValueError(f"Illegal FAT entry name: {name!r}")
    if any(ch in name for ch in ("/", "\\", "\x00", ":")):
        raise ValueError(f"Path separator or invalid character in FAT entry name: {name!r}")
    return name


def _split_guest_rel_path(rel_path: str) -> list[str]:
    text = rel_path.strip()
    if not text:
        return []
    if text.startswith(("/", "\\")) or ":" in text or "\x00" in text:
        raise ValueError(f"Absolute path or drive prefix is not allowed: {rel_path!r}")
    parts: list[str] = []
    for raw in text.replace("\\", "/").split("/"):
        if not raw:
            continue
        if raw in (".", ".."):
            raise ValueError(f"Relative path traversal segment {raw!r} is not allowed in {rel_path!r}")
        parts.append(raw)
    return parts


class _Fat16Reader:
    def __init__(
        self,
        disk: SectorReadable | bytes | bytearray | memoryview,
        geom: Fat16Geometry,
        fat16: tuple[int, ...],
    ) -> None:
        self.disk = disk
        self.geom = geom
        self.fat16 = fat16

    @classmethod
    def open(
        cls,
        disk: SectorReadable | bytes | bytearray | memoryview,
        part_lba: int,
    ) -> _Fat16Reader | None:
        geom = _parse_bpb_geometry(disk, part_lba)
        if geom is None:
            return None
        fat_raw = _read_disk_sectors(disk, geom.fat_lba, geom.fat_sectors)
        if fat_raw is None:
            return None
        fat16 = struct.unpack(f"<{len(fat_raw) // 2}H", fat_raw)
        return cls(disk, geom, fat16)

    def read_chain(self, first_clus: int, limit_bytes: int | None = None) -> bytes:
        buf = bytearray()
        cur = first_clus
        seen: set[int] = set()
        max_clus = len(self.fat16)
        while 2 <= cur < 0xFFF8 and cur < max_clus and cur not in seen:
            seen.add(cur)
            sec = _read_disk_sectors(
                self.disk,
                self.geom.data_lba + (cur - 2) * self.geom.sectors_per_cluster,
                self.geom.sectors_per_cluster,
            )
            if sec is None:
                break
            buf.extend(sec)
            if limit_bytes is not None and len(buf) >= limit_bytes:
                return bytes(buf[:limit_bytes])
            cur = self.fat16[cur]
        return bytes(buf[:limit_bytes] if limit_bytes is not None else buf)

    def read_root_raw(self) -> bytes | None:
        return _read_disk_sectors(self.disk, self.geom.root_lba, self.geom.root_sectors)


def list_fat16_entries(
    disk: SectorReadable | bytes | bytearray | memoryview,
    part_lba: int,
    rel_dir: str = "",
) -> list[dict[str, Any]]:
    """List directory entries inside a FAT16 partition at `part_lba`."""
    reader = _Fat16Reader.open(disk, part_lba)
    if reader is None:
        raise ValueError(f"Invalid FAT16 partition at LBA {part_lba}")
    dir_bytes = reader.read_root_raw()
    if dir_bytes is None:
        raise ValueError("Failed to read FAT16 root directory")

    parts = _split_guest_rel_path(rel_dir)
    for part in parts:
        needle = part.casefold()
        matched_clus: int | None = None
        for lfn, sfn, attr, clus, _size in _parse_fat_dir(dir_bytes):
            if attr & 0x10 and lfn == sfn and sfn in (".", ".."):
                continue
            if lfn.casefold() == needle or sfn.casefold() == needle:
                if not (attr & 0x10) or clus < 2:
                    raise ValueError(f"Guest path segment {part!r} is not a directory")
                matched_clus = clus
                break
        if matched_clus is None:
            raise FileNotFoundError(f"Guest directory not found: {rel_dir!r}")
        dir_bytes = reader.read_chain(matched_clus)

    results: list[dict[str, Any]] = []
    for lfn, sfn, attr, clus, size in _parse_fat_dir(dir_bytes):
        if attr & 0x10 and lfn == sfn and sfn in (".", ".."):
            continue
        _validate_guest_entry_name(lfn)
        results.append(
            {
                "name": lfn,
                "sfn": sfn,
                "is_dir": bool(attr & FAT_ATTR_DIRECTORY),
                "attr": attr,
                "hidden": bool(attr & FAT_ATTR_HIDDEN),
                "system": bool(attr & FAT_ATTR_SYSTEM),
                "size": size,
                "first_cluster": clus,
            }
        )
    return results


def export_fat16_tree(
    disk: SectorReadable | bytes | bytearray | memoryview,
    part_lba: int,
    out_dir: Path,
    rel_path: str = "",
    *,
    attrs_out: dict[str, int] | None = None,
) -> dict[str, int]:
    """Export a directory tree or single file from FAT16 partition into `out_dir` safely."""
    reader = _Fat16Reader.open(disk, part_lba)
    if reader is None:
        raise ValueError(f"Invalid FAT16 partition at LBA {part_lba}")
    root_bytes = reader.read_root_raw()
    if root_bytes is None:
        raise ValueError("Failed to read FAT16 root directory")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_resolved = out_dir.resolve()
    parts = _split_guest_rel_path(rel_path)

    target_dir_bytes: bytes = root_bytes
    single_file: tuple[str, int, int, int] | None = None
    visited_dirs: set[int] = set()

    for idx, part in enumerate(parts):
        needle = part.casefold()
        matched: tuple[str, int, int, int] | None = None
        for lfn, sfn, attr, clus, size in _parse_fat_dir(target_dir_bytes):
            if attr & 0x10 and lfn == sfn and sfn in (".", ".."):
                continue
            if lfn.casefold() == needle or sfn.casefold() == needle:
                _validate_guest_entry_name(lfn)
                matched = (lfn, attr, clus, size)
                break
        if matched is None:
            raise FileNotFoundError(f"Guest path not found in FAT16 image: {rel_path!r}")
        entry_name, attr, clus, size = matched
        is_last = idx == len(parts) - 1
        if attr & 0x10:
            if clus < 2:
                raise ValueError(f"Directory {entry_name!r} has invalid cluster {clus}")
            if clus in visited_dirs:
                raise ValueError(f"Cycle detected while traversing FAT16 directory cluster {clus}")
            visited_dirs.add(clus)
            target_dir_bytes = reader.read_chain(clus)
        else:
            if not is_last:
                raise NotADirectoryError(f"Guest path segment {entry_name!r} is a file, not a directory")
            single_file = (entry_name, attr, clus, size)

    if single_file is not None:
        fname, attr, clus, size = single_file
        _validate_guest_entry_name(fname)
        dst = out_dir / fname
        if not dst.resolve().is_relative_to(out_resolved):
            raise ValueError(f"Unsafe output path rejected: {dst}")
        data = b"" if (size == 0 or clus < 2) else reader.read_chain(clus, size)
        dst.write_bytes(data)
        if attrs_out is not None:
            attrs_out[normalize_fat_rel_key((fname,))] = attr
        return {"files": 1, "dirs": 0, "bytes": len(data)}

    stats = {"files": 0, "dirs": 0, "bytes": 0}

    def _walk_dir(raw_dir: bytes, host_dir: Path, rel_parts: tuple[str, ...] = ()) -> None:
        host_dir.mkdir(parents=True, exist_ok=True)
        for lfn, sfn, attr, clus, size in _parse_fat_dir(raw_dir):
            if attr & 0x10 and lfn == sfn and sfn in (".", ".."):
                continue
            safe_name = _validate_guest_entry_name(lfn)
            child_parts = (*rel_parts, safe_name)
            dst = host_dir / safe_name
            if not dst.resolve().is_relative_to(out_resolved):
                raise ValueError(f"Path traversal rejected while exporting {safe_name!r}")
            if attrs_out is not None:
                attrs_out[normalize_fat_rel_key(child_parts)] = attr
            if attr & 0x10:
                stats["dirs"] += 1
                if clus < 2:
                    dst.mkdir(parents=True, exist_ok=True)
                    continue
                if clus in visited_dirs:
                    raise ValueError(f"Cycle detected while exporting directory cluster {clus}")
                visited_dirs.add(clus)
                _walk_dir(reader.read_chain(clus), dst, child_parts)
            else:
                data = b"" if (size == 0 or clus < 2) else reader.read_chain(clus, size)
                dst.write_bytes(data)
                stats["files"] += 1
                stats["bytes"] += len(data)

    _walk_dir(target_dir_bytes, out_dir)
    return stats


def read_fat16_file_from_disk(
    disk: SectorReadable | bytes | bytearray | memoryview,
    part_lba: int,
    rel_path: str,
) -> bytes | None:
    """Read a guest file by relative path from a FAT16 partition starting at `part_lba`."""
    reader = _Fat16Reader.open(disk, part_lba)
    if reader is None:
        return None
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        return None
    dir_bytes = reader.read_root_raw()
    if dir_bytes is None:
        return None

    for idx, part in enumerate(parts):
        needle = part.casefold()
        matched = None
        for lfn, sfn, attr, clus, size in _parse_fat_dir(dir_bytes):
            if lfn.casefold() == needle or sfn.casefold() == needle:
                matched = (attr, clus, size)
                break
        if matched is None:
            return None
        attr, clus, size = matched
        is_last = idx == len(parts) - 1
        if is_last:
            if attr & 0x10:
                return None
            if size == 0 or clus < 2:
                return b""
            return reader.read_chain(clus, size)
        if not (attr & 0x10) or clus < 2:
            return None
        dir_bytes = reader.read_chain(clus)
    return None

from __future__ import annotations

from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from typing import Protocol

SECTOR_SIZE = 512
DEFAULT_SD_PACK_DIR = Path(
    "/home/IceTeacher/.t3/scratch/2026-12-01-d5ac680b-aa91-46de-bc70-f703d8eccc55-e1542f53/bbk_i518_pack"
)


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
    # Only emit LFN if name is not a strict uppercase 8.3 ASCII name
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

    def __init__(self, total_sectors: int = 65473, sectors_per_cluster: int = 4) -> None:
        self.total_sectors = total_sectors
        self.spc = sectors_per_cluster
        self.reserved_sectors = 4
        self.num_fats = 2
        self.root_entries = 512
        self.root_sectors = (self.root_entries * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE

        # Compute FAT16 sectors per FAT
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
        struct.pack_into("<HBHBHHBHHHII", bpb, 11,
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
        # DOS time 10:53:00 -> 0x56A0, date 2012-06-01 -> ((2012-1980)<<9)|(6<<5)|1 = 0x40C1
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

    def _populate_dir(
        self,
        host_dir: Path,
        is_root: bool,
        dir_sfns: set[bytes],
    ) -> tuple[bytearray, list[int]]:
        entries = bytearray()
        child_dotdot_offsets: list[int] = []
        if not is_root:
            entries.extend(self._make_dirent(b".          ", 0x10, 0, 0))
            entries.extend(self._make_dirent(b"..         ", 0x10, 0, 0))

        for child in sorted(host_dir.iterdir(), key=lambda p: p.name):
            if child.name.startswith("."):
                continue
            self._append_host_child(child, entries, child_dotdot_offsets, dir_sfns)
        return entries, child_dotdot_offsets

    def _append_host_child(
        self,
        child: Path,
        entries: bytearray,
        child_dotdot_offsets: list[int],
        dir_sfns: set[bytes],
        *,
        entry_name: str | None = None,
    ) -> None:
        name = entry_name or child.name
        sfn = _make_sfn(name, dir_sfns)
        lfn = _lfn_entries(name, sfn)
        if child.is_dir():
            entries.extend(lfn)
            sub_bytes, grand_dotdots = self._populate_dir(child, False, set())
            sub_cluster, _ = self._alloc_chain(bytes(sub_bytes))
            sec = self.data_start_sector + (sub_cluster - 2) * self.spc
            off = sec * SECTOR_SIZE
            struct.pack_into("<H", self.image, off + 26, sub_cluster)
            for gd_off in grand_dotdots:
                struct.pack_into("<H", self.image, gd_off, sub_cluster)
            child_dotdot_offsets.append(off + 32 + 26)
            entries.extend(self._make_dirent(sfn, 0x10, sub_cluster, 0))
        elif child.is_file():
            data = child.read_bytes()
            fc, sz = self._alloc_chain(data)
            entries.extend(lfn)
            entries.extend(self._make_dirent(sfn, 0x20, fc, sz))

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
        # Write FAT1 and FAT2
        fat_bytes = struct.pack(f"<{len(self.fat)}H", *self.fat)
        for f_idx in range(self.num_fats):
            off = (self.reserved_sectors + f_idx * self.fat_sectors) * SECTOR_SIZE
            self.image[off : off + len(fat_bytes)] = fat_bytes
        # Write root directory
        root_off = (self.reserved_sectors + self.num_fats * self.fat_sectors) * SECTOR_SIZE
        self.image[root_off : root_off + len(self._root_dir)] = self._root_dir
        return bytes(self.image)


def build_nand_fat_image(
    out_path: Path,
    rar_path: Path | None = None,
    extra_dir: Path | None = None,
) -> int:
    """Create a 64 MiB MBR + dual FAT16 disk image populated with factory config/.

    Returns total sector count (512-byte sectors).
    """
    part1_lba = 63
    part1_secs = 65473  # ~32 MiB
    part2_lba = 65536
    part2_secs = 65536  # 32 MiB
    total_sectors = part2_lba + part2_secs

    with tempfile.TemporaryDirectory() as td:
        staging = Path(td) / "root"
        staging.mkdir()
        if rar_path is not None and rar_path.exists():
            tmp_rar = Path(td) / "rar"
            tmp_rar.mkdir()
            subprocess.check_call(
                ["unrar", "x", "-y", "-idq", str(rar_path), "config/*", str(tmp_rar)]
            )
            cfg_dir = tmp_rar / "config"
            if cfg_dir.exists():
                for item in cfg_dir.iterdir():
                    dst = staging / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, dst)
        if extra_dir is not None and extra_dir.exists():
            for item in extra_dir.iterdir():
                dst = staging / item.name
                if item.is_dir():
                    shutil.copytree(item, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, dst)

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
    # Partition 1 entry @ 0x1BE (FAT16 <=32MB type 0x04 / >32MB 0x06)
    struct.pack_into("<BBBBBBBBII", mbr, 0x1BE, 0x80, 1, 1, 0, 0x04, 254, 63, 255, part1_lba, part1_secs)
    # Partition 2 entry @ 0x1CE (System/Public drive)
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
    total_sectors: int = 655_360,
    sectors_per_cluster: int = 16,
) -> int:
    """Create an MBR + single FAT16B TF/SD card image populated with bbk_i518_pack data."""
    part1_lba = 63
    part1_secs = total_sectors - part1_lba

    root_items: list[tuple[str, Path]] = []
    if pack_dir is not None and pack_dir.exists():
        for host_name, guest_name in (
            ("i518系统文件", "系统文件"),
            ("i518主题", "主题"),
            ("i518 壁纸", "壁纸"),
        ):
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


def read_fat16_file_from_disk(
    disk: SectorReadable | bytes | bytearray | memoryview,
    part_lba: int,
    rel_path: str,
) -> bytes | None:
    """Read a guest file by relative path from a FAT16 partition starting at `part_lba`."""

    def _read_sec(lba: int, cnt: int) -> bytes | None:
        if hasattr(disk, "read_sectors"):
            return disk.read_sectors(lba, cnt)  # type: ignore[union-attr]
        start = lba * SECTOR_SIZE
        end = start + cnt * SECTOR_SIZE
        raw_buf = bytes(disk[start:end])  # type: ignore[index]
        return raw_buf if len(raw_buf) == cnt * SECTOR_SIZE else None

    bpb = _read_sec(part_lba, 1)
    if bpb is None or len(bpb) < 62:
        return None
    bps, spc, rsv, nfats, root_ents, _, _, fat_secs = struct.unpack_from("<HBHBHHBH", bpb, 11)
    if bps != SECTOR_SIZE or spc == 0 or fat_secs == 0:
        return None

    fat_lba = part_lba + rsv
    root_lba = fat_lba + nfats * fat_secs
    root_secs = (root_ents * 32 + bps - 1) // bps
    data_lba = root_lba + root_secs

    fat_raw = _read_sec(fat_lba, fat_secs)
    if fat_raw is None:
        return None
    fat16 = struct.unpack(f"<{len(fat_raw) // 2}H", fat_raw)

    def _read_chain(first_clus: int, limit_bytes: int | None = None) -> bytes:
        buf = bytearray()
        cur = first_clus
        seen = 0
        max_clus = len(fat16)
        while 2 <= cur < 0xFFF8 and cur < max_clus and seen < max_clus:
            sec = _read_sec(data_lba + (cur - 2) * spc, spc)
            if sec is None:
                break
            buf.extend(sec)
            if limit_bytes is not None and len(buf) >= limit_bytes:
                return bytes(buf[:limit_bytes])
            cur = fat16[cur]
            seen += 1
        return bytes(buf[:limit_bytes] if limit_bytes is not None else buf)

    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        return None

    dir_bytes = _read_sec(root_lba, root_secs)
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
            return _read_chain(clus, size)
        if not (attr & 0x10) or clus < 2:
            return None
        dir_bytes = _read_chain(clus)
    return None

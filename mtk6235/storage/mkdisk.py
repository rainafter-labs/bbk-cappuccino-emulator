from __future__ import annotations

import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

SECTOR_SIZE = 512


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
            sfn = _make_sfn(child.name, dir_sfns)
            lfn = _lfn_entries(child.name, sfn)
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
        return entries, child_dotdot_offsets

    def add_host_tree(self, src_dir: Path) -> None:
        if not src_dir.exists():
            return
        root_bytes, _ = self._populate_dir(src_dir, True, self._root_sfns)
        if len(root_bytes) > len(self._root_dir):
            raise RuntimeError(f"Root directory exceeds {self.root_entries} entries")
        self._root_dir[0 : len(root_bytes)] = root_bytes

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

from __future__ import annotations

import struct
from pathlib import Path

from unicorn import Uc

from ..symbols import SymbolTable
from .hooks import HookManager

SECTOR_SIZE = 512


class VirtualNandDisk:
    """Sector-backed virtual NAND disk hooked at RTFiles-32 FDM5_* driver level."""

    def __init__(self, image_path: str | Path) -> None:
        self.image_path = Path(image_path)
        self.data = bytearray(self.image_path.read_bytes())
        assert len(self.data) % SECTOR_SIZE == 0
        self.total_sectors = len(self.data) // SECTOR_SIZE
        self.mounted = False

    def read_sectors(self, sector: int, count: int) -> bytes | None:
        if sector < 0 or sector + count > self.total_sectors:
            return None
        start = sector * SECTOR_SIZE
        return bytes(self.data[start : start + count * SECTOR_SIZE])

    def write_sectors(self, sector: int, count: int, buf: bytes) -> bool:
        if sector < 0 or sector + count > self.total_sectors:
            return False
        if len(buf) != count * SECTOR_SIZE:
            return False
        start = sector * SECTOR_SIZE
        self.data[start : start + len(buf)] = buf
        return True

    def flush(self) -> None:
        self.image_path.write_bytes(self.data)


def install_fdm5_hooks(hooks: HookManager, syms: SymbolTable, disk: VirtualNandDisk) -> None:
    def _mount(uc: Uc, _a: int) -> int:
        drive_data, dev_num, dev_type, flags = hooks.read_args4(uc)
        disk.mounted = True
        if drive_data:
            # DriveData[0] = total sectors, DriveData[1] = 0 (no error/override)
            uc.mem_write(drive_data, struct.pack("<II", disk.total_sectors, 0))
        print(
            f"[FDM5] MountDevice(drive=0x{drive_data:08x}, dev={dev_num}, type={dev_type}, flags=0x{flags:x})"
            f" -> 512 ({disk.total_sectors} sectors)"
        )
        return SECTOR_SIZE

    def _shutdown(uc: Uc, _a: int) -> int:
        disk.flush()
        return 0

    def _read_sectors(uc: Uc, _a: int) -> int:
        _drive_data, sector, count, buf_ptr = hooks.read_args4(uc)
        raw = disk.read_sectors(sector, count)
        if raw is None:
            return 0xFFFFFFF7  # RTF_SECTOR_NOT_FOUND (-9)
        uc.mem_write(buf_ptr, raw)
        return 0

    def _write_sectors(uc: Uc, _a: int) -> int:
        _drive_data, sector, count, buf_ptr = hooks.read_args4(uc)
        raw = bytes(uc.mem_read(buf_ptr, count * SECTOR_SIZE))
        if not disk.write_sectors(sector, count, raw):
            return 0xFFFFFFF7
        return 0

    def _get_disk_geometry(uc: Uc, _a: int) -> int:
        _drive_data, geom_ptr, media_ptr, _ = hooks.read_args4(uc)
        # FS_PartitionRecord (16 bytes): BootIndicator=0, StartHead=0, StartSector=1, ..., Sectors=total_sectors
        geom = bytearray(16)
        geom[2] = 1
        struct.pack_into("<I", geom, 12, disk.total_sectors)
        uc.mem_write(geom_ptr, bytes(geom))
        if media_ptr:
            uc.mem_write(media_ptr, b"\xF8")
        return 0

    def _reg(name: str, cb) -> None:
        sym = syms.get_symbol(name)
        if sym is None:
            raise KeyError(f"Symbol not found: {name}")
        hooks.register(name, sym.addr, cb, thumb=(sym.kind == "T"))

    def _patch0(name: str) -> None:
        sym = syms.get_symbol(name)
        if sym is None:
            raise KeyError(f"Symbol not found: {name}")
        hooks.patch_return(name, sym.addr, retval=0, thumb=(sym.kind == "T"))

    _reg("FDM5_MountDevice", _mount)
    _reg("FDM5_ShutDown", _shutdown)
    _reg("FDM5_ReadSectors", _read_sectors)
    _reg("FDM5_WriteSectors", _write_sectors)
    _patch0("FDM5_MediaChanged")
    _reg("FDM5_GetDiskGeometry", _get_disk_geometry)
    _patch0("FDM5_LowLevelFormat")

    mr = syms.get_symbol("MountRemovableDevice")
    if mr is not None:
        hooks.patch_return("MountRemovableDevice", mr.addr, retval=0, thumb=(mr.kind == "T"))

from __future__ import annotations

import mmap
import struct
from pathlib import Path
from typing import Callable

from unicorn import Uc

from ..symbols import SymbolTable
from .hooks import HookManager

SECTOR_SIZE = 512

# RTFiles-32 FS_SdDrv table entries in primary ROM (verified at 0xf05083d0)
_SD_DRV_MOUNT_DEVICE = 0x001045B4
_SD_DRV_SHUTDOWN = 0x0015D270
_SD_DRV_READ_SECTORS = 0x0011B8A0
_SD_DRV_WRITE_SECTORS = 0x0016C760
_SD_DRV_MEDIA_CHANGED = 0x001041B0
_SD_DRV_DISCARD_SECTORS = 0x00047D9C
_SD_DRV_GET_GEOMETRY = 0x0006E990


class VirtualNandDisk:
    """Sector-backed virtual NAND disk hooked at RTFiles-32 FDM5_* driver level."""

    def __init__(self, image_path: str | Path) -> None:
        self.image_path = Path(image_path)
        self.data = bytearray(self.image_path.read_bytes())
        assert len(self.data) % SECTOR_SIZE == 0
        self.total_sectors = len(self.data) // SECTOR_SIZE
        self.mounted = False

    def read_sectors(self, sector: int, count: int) -> bytes | None:
        if sector < 0 or count < 0 or sector + count > self.total_sectors:
            return None
        start = sector * SECTOR_SIZE
        return bytes(self.data[start : start + count * SECTOR_SIZE])

    def write_sectors(self, sector: int, count: int, buf: bytes) -> bool:
        if sector < 0 or count < 0 or sector + count > self.total_sectors:
            return False
        if len(buf) != count * SECTOR_SIZE:
            return False
        start = sector * SECTOR_SIZE
        self.data[start : start + len(buf)] = buf
        return True

    def flush(self) -> None:
        self.image_path.write_bytes(self.data)


class VirtualBlockDisk:
    """mmap-backed 512-byte sector virtual disk suitable for large TF/SD card images."""

    def __init__(self, image_path: str | Path) -> None:
        self.image_path = Path(image_path)
        self._file = open(self.image_path, "r+b")
        self._mm = mmap.mmap(self._file.fileno(), 0)
        self.size = len(self._mm)
        assert self.size % SECTOR_SIZE == 0
        self.total_sectors = self.size // SECTOR_SIZE
        self.mounted = False

    def read_sectors(self, sector: int, count: int) -> bytes | None:
        if sector < 0 or count < 0 or sector + count > self.total_sectors or self._mm.closed:
            return None
        start = sector * SECTOR_SIZE
        return self._mm[start : start + count * SECTOR_SIZE]

    def write_sectors(self, sector: int, count: int, buf: bytes) -> bool:
        if sector < 0 or count < 0 or sector + count > self.total_sectors or self._mm.closed:
            return False
        if len(buf) != count * SECTOR_SIZE:
            return False
        start = sector * SECTOR_SIZE
        self._mm[start : start + len(buf)] = buf
        return True

    def flush(self) -> None:
        if not self._mm.closed:
            self._mm.flush()

    def close(self) -> None:
        if not self._mm.closed:
            self._mm.flush()
            self._mm.close()
        if not self._file.closed:
            self._file.close()


def _fill_partition_geometry(uc: Uc, total_sectors: int, geom_ptr: int, media_ptr: int) -> None:
    geom = bytearray(16)
    geom[2] = 1
    struct.pack_into("<I", geom, 12, total_sectors)
    uc.mem_write(geom_ptr, bytes(geom))
    if media_ptr:
        uc.mem_write(media_ptr, b"\xF8")


def install_fdm5_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    disk: VirtualNandDisk,
    *,
    enable_sd: bool = False,
) -> None:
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
        _fill_partition_geometry(uc, disk.total_sectors, geom_ptr, media_ptr)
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

    if not enable_sd:
        mr = syms.get_symbol("MountRemovableDevice")
        if mr is not None:
            hooks.patch_return("MountRemovableDevice", mr.addr, retval=0, thumb=(mr.kind == "T"))


def install_sd_card_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    sd_disk: VirtualBlockDisk,
    *,
    read_guest_file: Callable[[str], bytes | None] | None = None,
) -> None:
    """Mount virtual TF/SD card (`E:\\`) at RTFiles-32 FS_SdDrv + MSDC driver level."""

    def _sd_mount(uc: Uc, _a: int) -> int:
        drive_data, dev_num, dev_type, flags = hooks.read_args4(uc)
        sd_disk.mounted = True
        print(
            f"[SD] MountDevice(drive=0x{drive_data:08x}, dev={dev_num}, type={dev_type}, flags=0x{flags:x})"
            f" -> 512 ({sd_disk.total_sectors} sectors)"
        )
        return SECTOR_SIZE

    def _sd_shutdown(uc: Uc, _a: int) -> int:
        sd_disk.flush()
        return 0

    def _sd_read(uc: Uc, _a: int) -> int:
        _drive_data, sector, count, buf_ptr = hooks.read_args4(uc)
        raw = sd_disk.read_sectors(sector, count)
        if raw is None:
            return 0xFFFFFFF7
        uc.mem_write(buf_ptr, raw)
        return 0

    def _sd_write(uc: Uc, _a: int) -> int:
        _drive_data, sector, count, buf_ptr = hooks.read_args4(uc)
        raw = bytes(uc.mem_read(buf_ptr, count * SECTOR_SIZE))
        if not sd_disk.write_sectors(sector, count, raw):
            return 0xFFFFFFF7
        return 0

    def _sd_geom(uc: Uc, _a: int) -> int:
        _drive_data, geom_ptr, media_ptr, _ = hooks.read_args4(uc)
        _fill_partition_geometry(uc, sd_disk.total_sectors, geom_ptr, media_ptr)
        return 0

    hooks.register("SD_MountDevice", _SD_DRV_MOUNT_DEVICE, _sd_mount, thumb=True)
    hooks.register("SD_ShutDown", _SD_DRV_SHUTDOWN, _sd_shutdown, thumb=True)
    hooks.register("SD_ReadSectors", _SD_DRV_READ_SECTORS, _sd_read, thumb=True)
    hooks.register("SD_WriteSectors", _SD_DRV_WRITE_SECTORS, _sd_write, thumb=True)
    hooks.patch_return("SD_MediaChanged", _SD_DRV_MEDIA_CHANGED, retval=0, thumb=True)
    hooks.patch_return("SD_DiscardSectors", _SD_DRV_DISCARD_SECTORS, retval=0, thumb=True)
    hooks.register("SD_GetDiskGeometry", _SD_DRV_GET_GEOMETRY, _sd_geom, thumb=True)

    for sym_name, retval in (
        ("MSDC_GetCardStatus", 0),
        ("MSDC_Initialize", None),
        ("MSDC_GetMediaChanged", 0),
    ):
        sym = syms.get_symbol(sym_name)
        if sym is not None and not hooks.is_handled(sym.addr):
            hooks.patch_return(sym_name, sym.addr, retval=retval, thumb=(sym.kind == "T"))

    # Redirect pre-existing NVRAM 'C:' drive setting to 'E:' when English Hall data lives on SD card.
    if read_guest_file is not None:
        has_sd_eng = (
            read_guest_file(r"E:\系统文件\Englishto\dzd.cfg") is not None
            or read_guest_file(r"E:\系统文件\Englishto\langln_wk_list.txt") is not None
        )
        has_nand_eng = (
            read_guest_file(r"C:\系统文件\Englishto\dzd.cfg") is not None
            or read_guest_file(r"C:\系统文件\Englishto\langln_wk_list.txt") is not None
        )
        if has_sd_eng and not has_nand_eng:
            sym_get_drv = syms.get_symbol("mmi_langln_util_get_drive")
            ctx_sym = syms.get_symbol("g_langln_context_p")
            if sym_get_drv is not None and not hooks.is_handled(sym_get_drv.addr):

                def _get_eng_drive(uc: Uc, _a: int) -> int:
                    if ctx_sym is not None:
                        try:
                            ctx = struct.unpack("<I", bytes(uc.mem_read(ctx_sym.addr, 4)))[0]
                            if ctx != 0:
                                uc.mem_write(ctx + 0x93BE, b"E")
                        except Exception:
                            pass
                    return ord("E")

                hooks.register(
                    "mmi_langln_util_get_drive",
                    sym_get_drv.addr,
                    _get_eng_drive,
                    thumb=(sym_get_drv.kind == "T"),
                )

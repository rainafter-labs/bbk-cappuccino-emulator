from __future__ import annotations

import mmap
from pathlib import Path
from typing import Self

from .fat16 import SECTOR_SIZE


class VirtualNandDisk:
    """Sector-backed virtual NAND disk hooked at RTFiles-32 FDM5_* driver level."""

    def __init__(self, image_path: str | Path) -> None:
        self.image_path = Path(image_path)
        self.data = bytearray(self.image_path.read_bytes())
        assert len(self.data) % SECTOR_SIZE == 0
        self.total_sectors = len(self.data) // SECTOR_SIZE
        self.mounted = False
        self._closed = False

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
        if not self._closed:
            self.image_path.write_bytes(self.data)

    def close(self) -> None:
        if not self._closed:
            self.flush()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()


class VirtualBlockDisk:
    """mmap-backed 512-byte sector virtual disk suitable for large TF/SD card images."""

    def __init__(self, image_path: str | Path) -> None:
        self.image_path = Path(image_path)
        self._file = open(self.image_path, "r+b")
        self._mm: mmap.mmap | None = None
        try:
            self._mm = mmap.mmap(self._file.fileno(), 0)
            self.size = len(self._mm)
            if self.size == 0 or self.size % SECTOR_SIZE != 0:
                raise ValueError(
                    f"Block disk image {self.image_path} size ({self.size} bytes) "
                    f"must be a non-zero multiple of {SECTOR_SIZE}"
                )
            self.total_sectors = self.size // SECTOR_SIZE
            self.mounted = False
            self.dirty = False
        except Exception:
            if self._mm is not None and not self._mm.closed:
                self._mm.close()
            if not self._file.closed:
                self._file.close()
            raise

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
        self.dirty = True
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

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

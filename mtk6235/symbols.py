from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
import re


_SYM_LINE_RE = re.compile(r"^0x([0-9a-fA-F]+)\s+(\S+)\s+(.+)$")


@dataclass(frozen=True)
class Symbol:
    addr: int
    kind: str
    name: str


class SymbolTable:
    """Fast bidirectional lookup for ARM ADS1.2 SYMDEFS tables."""

    def __init__(self, symbols: list[Symbol]) -> None:
        # Sort by address; preserve order for identical addresses
        self._sorted = sorted(symbols, key=lambda s: s.addr)
        self._addrs = [s.addr for s in self._sorted]
        self._by_name: dict[str, list[Symbol]] = {}
        for s in self._sorted:
            self._by_name.setdefault(s.name, []).append(s)

    @classmethod
    def from_file(cls, path: str | Path) -> SymbolTable:
        syms: list[Symbol] = []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                m = _SYM_LINE_RE.match(line)
                if m:
                    syms.append(Symbol(int(m.group(1), 16), m.group(2), m.group(3)))
        return cls(syms)

    def __len__(self) -> int:
        return len(self._sorted)

    def get(self, name: str) -> int | None:
        entries = self._by_name.get(name)
        if not entries:
            return None
        return entries[0].addr

    def get_symbol(self, name: str) -> Symbol | None:
        entries = self._by_name.get(name)
        return entries[0] if entries else None

    def is_thumb(self, name: str) -> bool:
        sym = self.get_symbol(name)
        return sym is not None and sym.kind == "T"

    def require(self, name: str) -> int:
        addr = self.get(name)
        if addr is None:
            raise KeyError(f"Symbol not found: {name}")
        return addr

    def find_prefix(self, prefix: str) -> list[Symbol]:
        return [s for s in self._sorted if s.name.startswith(prefix)]

    def lookup(self, addr: int) -> tuple[Symbol | None, int]:
        """Return (nearest symbol <= addr, offset)."""
        idx = bisect_right(self._addrs, addr) - 1
        if idx < 0:
            return None, addr
        sym = self._sorted[idx]
        # Prefer code/exact match if multiple symbols share the exact address
        if sym.addr == addr:
            j = idx
            while j > 0 and self._sorted[j - 1].addr == addr:
                j -= 1
            for k in range(j, idx + 1):
                if self._sorted[k].kind in ("T", "A"):
                    sym = self._sorted[k]
                    break
        return sym, addr - sym.addr

    def format_addr(self, addr: int) -> str:
        sym, off = self.lookup(addr)
        if sym is None or off > 0x40000:
            return f"0x{addr:08x}"
        if off == 0:
            return f"0x{addr:08x} ({sym.name})"
        return f"0x{addr:08x} ({sym.name}+0x{off:x})"

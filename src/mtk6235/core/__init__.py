from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .runner import TDMA_TICK_SECONDS, MachineRunner, RunnerStats

if TYPE_CHECKING:
    from .boot_skipper import BootAnimSkipper
    from .diagnostics import Diagnostics, dump_stack, format_regs, read_cstr
    from .machine import (
        CTIRQ1_STEP_INTERVAL,
        DEMAND_PAGING_BASE,
        DEMAND_PAGING_SIZE,
        IRQ_VECTOR_ADDR,
        RAM_32MB,
        SECONDARY_ROM_OFFSET,
        MT6235Machine,
    )

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "BootAnimSkipper": (".boot_skipper", "BootAnimSkipper"),
    "Diagnostics": (".diagnostics", "Diagnostics"),
    "dump_stack": (".diagnostics", "dump_stack"),
    "format_regs": (".diagnostics", "format_regs"),
    "read_cstr": (".diagnostics", "read_cstr"),
    "CTIRQ1_STEP_INTERVAL": (".machine", "CTIRQ1_STEP_INTERVAL"),
    "DEMAND_PAGING_BASE": (".machine", "DEMAND_PAGING_BASE"),
    "DEMAND_PAGING_SIZE": (".machine", "DEMAND_PAGING_SIZE"),
    "IRQ_VECTOR_ADDR": (".machine", "IRQ_VECTOR_ADDR"),
    "MT6235Machine": (".machine", "MT6235Machine"),
    "RAM_32MB": (".machine", "RAM_32MB"),
    "SECONDARY_ROM_OFFSET": (".machine", "SECONDARY_ROM_OFFSET"),
}

__all__ = [
    "BootAnimSkipper",
    "CTIRQ1_STEP_INTERVAL",
    "DEMAND_PAGING_BASE",
    "DEMAND_PAGING_SIZE",
    "Diagnostics",
    "IRQ_VECTOR_ADDR",
    "MT6235Machine",
    "MachineRunner",
    "RAM_32MB",
    "RunnerStats",
    "SECONDARY_ROM_OFFSET",
    "TDMA_TICK_SECONDS",
    "dump_stack",
    "format_regs",
    "read_cstr",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name, __name__)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val

from __future__ import annotations

from .core.machine import (
    CTIRQ1_STEP_INTERVAL,
    DEMAND_PAGING_BASE,
    DEMAND_PAGING_SIZE,
    IRQ_VECTOR_ADDR,
    RAM_32MB,
    SECONDARY_ROM_OFFSET,
    TDMA_TICK_SECONDS,
    MT6235Machine,
)

__all__ = [
    "CTIRQ1_STEP_INTERVAL",
    "DEMAND_PAGING_BASE",
    "DEMAND_PAGING_SIZE",
    "IRQ_VECTOR_ADDR",
    "MT6235Machine",
    "RAM_32MB",
    "SECONDARY_ROM_OFFSET",
    "TDMA_TICK_SECONDS",
]

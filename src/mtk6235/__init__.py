"""MediaTek MT6235B (BBK i518B / MAUI) Unicorn emulator package."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import EmulatorConfig, load_config
    from .core import BootAnimSkipper, MT6235Machine

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "EmulatorConfig": (".config", "EmulatorConfig"),
    "load_config": (".config", "load_config"),
    "BootAnimSkipper": (".core", "BootAnimSkipper"),
    "MT6235Machine": (".core", "MT6235Machine"),
}

__all__ = [
    "BootAnimSkipper",
    "EmulatorConfig",
    "MT6235Machine",
    "load_config",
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

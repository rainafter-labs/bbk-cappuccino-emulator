from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from mtk6235.cli import main as _cli_main
from mtk6235.core.boot_skipper import BootAnimSkipper
from mtk6235.core.machine import MT6235Machine


def main() -> int:
    return _cli_main(machine_cls=MT6235Machine)


__all__ = ["BootAnimSkipper", "MT6235Machine", "main"]


if __name__ == "__main__":
    raise SystemExit(main())

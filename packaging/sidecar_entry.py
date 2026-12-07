"""PyInstaller frozen entry point for `mtk6235-sidecar`."""

from __future__ import annotations

import os

# Keep stdio protocol channel completely free of pygame/SDL stdout banners.
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

from mtk6235.server.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())

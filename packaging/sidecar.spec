# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for the headless `mtk6235-sidecar` onedir bundle."""

from __future__ import annotations

from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

SPEC_DIR = Path(SPECPATH).resolve()
ROOT_DIR = SPEC_DIR.parent

datas = []
datas += collect_data_files("unicorn", includes=["lib/*.so*", "lib/*.dylib", "lib/*.dll"])
datas += copy_metadata("mtk6235-emu")

binaries = []
binaries += collect_dynamic_libs("unicorn")

hiddenimports = []
hiddenimports += collect_submodules("mtk6235")
hiddenimports += collect_submodules("unicorn")

a = Analysis(
    [str(SPEC_DIR / "sidecar_entry.py")],
    pathex=[str(ROOT_DIR / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Exclude optional PyAV (official PyPI wheels ship GPLv3/LGPLv3 FFmpeg libs
    # incompatible with GPL-2.0-only) as well as test and desktop-only tooling.
    excludes=["pytest", "_pytest", "tests", "av", "tkinter", "pydoc"],
    noarchive=False,
)

pyz = PYZ(a.pure)

# 无头模式只使用像素和音频接口，去除 pygame 钩子默认收集的未使用字体。
a.datas = [item for item in a.datas if Path(item[0]).name.lower() != "freesansbold.ttf"]

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="mtk6235-sidecar",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="mtk6235-sidecar",
)

# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for the slim headless `mtk6235-sidecar` onedir bundle."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from PyInstaller.utils.hooks import (
    collect_submodules,
    copy_metadata,
)

SPEC_DIR = Path(SPECPATH).resolve()
ROOT_DIR = SPEC_DIR.parent

if sys.platform == "darwin":
    _UNICORN_LIB_NAME = "libunicorn.2.dylib"
elif sys.platform in ("win32", "cygwin"):
    _UNICORN_LIB_NAME = "unicorn.dll"
else:
    _UNICORN_LIB_NAME = "libunicorn.so.2"


def _resolve_unicorn_binary() -> tuple[str, str]:
    """解析单个 Unicorn 运行时动态库，优先使用构建脚本编译的纯 ARM 版本。"""
    override = os.environ.get("MTK6235_UNICORN_LIB")
    if override:
        lib_path = Path(override).resolve()
        if not lib_path.is_file():
            raise FileNotFoundError(f"MTK6235_UNICORN_LIB not found: {lib_path}")
        return (str(lib_path), "unicorn/lib")

    import unicorn

    lib_dir = Path(unicorn.__file__).resolve().parent / "lib"
    for candidate in (lib_dir / _UNICORN_LIB_NAME, lib_dir / "libunicorn.so"):
        if candidate.is_file():
            return (str(candidate), "unicorn/lib")
    raise FileNotFoundError(f"Unicorn shared library {_UNICORN_LIB_NAME} not found in {lib_dir}")


datas = []
datas += copy_metadata("mtk6235-emu")

binaries = [_resolve_unicorn_binary()]

hiddenimports = []
hiddenimports += collect_submodules(
    "mtk6235",
    filter=lambda name: name != "mtk6235.ui" and not name.startswith("mtk6235.ui."),
)
hiddenimports += collect_submodules(
    "unicorn",
    filter=lambda name: name != "unicorn.unicorn_py2",
)

# 排除无头 Sidecar 不需要的 GUI/音频/编解码/测试与大型标准库模块：
# - pygame / mtk6235.ui: 无头 LCD 与相机已改为纯 Pillow 实现，彻底剥离 SDL2 全家桶
# - av: PyPI wheel 携带 GPLv3/LGPLv3 FFmpeg，与 GPL-2.0-only 不兼容
# - PIL._avif / _imagingft / _imagingcms / _imagingtk 等: Sidecar 仅需基础 RGB/JPEG/PNG/WebP
_EXCLUDES = [
    "pytest",
    "_pytest",
    "tests",
    "test",
    "av",
    "pygame",
    "mtk6235.ui",
    "mtk6235.ui.sdl_window",
    "unicorn.unicorn_py2",
    # Pillow 未使用插件与大型原生扩展
    "PIL._avif",
    "PIL.AvifImagePlugin",
    "PIL._imagingft",
    "PIL._imagingcms",
    "PIL.ImageCms",
    "PIL._imagingtk",
    "PIL.ImageTk",
    "PIL._imagingmorph",
    "PIL.ImageMorph",
    "PIL.ImageQt",
    "PIL.ImageShow",
    "PIL.ImageGrab",
    # 未使用的标准库与构建工具
    "tkinter",
    "_tkinter",
    "pydoc",
    "unittest",
    "doctest",
    "pdb",
    "difflib",
    "curses",
    "_curses",
    "readline",
    "sqlite3",
    "_sqlite3",
    "lzma",
    "_lzma",
    "bz2",
    "_bz2",
    "multiprocessing",
    "asyncio",
    # Why: ProtocolSink 使用 concurrent.futures.Future 跨线程等待音频查询结果，仅排除未使用的进程池子模块。
    "concurrent.futures.process",
    "ftplib",
    "imaplib",
    "poplib",
    "smtplib",
    "nntplib",
    "telnetlib",
    "turtle",
    "turtledemo",
    "idlelib",
    "lib2to3",
    "ensurepip",
    "venv",
    "pip",
    "setuptools",
    "pkg_resources",
    "distutils",
    "wheel",
    "packaging",
    "xmlrpc",
    # 保留 _codecs_cn（GB18030/GBK 中文网页转码），剔除未使用的日/韩/港/台编码表
    "_codecs_jp",
    "_codecs_hk",
    "_codecs_kr",
    "_codecs_tw",
    "_codecs_iso2022",
]

a = Analysis(
    [str(SPEC_DIR / "sidecar_entry.py")],
    pathex=[str(ROOT_DIR / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=_EXCLUDES,
    noarchive=False,
)

# 兜底过滤钩子可能隐式带入的排除扩展及静态库。
_DROP_BINARY_PREFIXES = (
    "_avif",
    "_imagingft",
    "_imagingcms",
    "_imagingtk",
    "_imagingmorph",
    "libavif",
    "libfreetype",
    "libharfbuzz",
    "liblcms2",
    "libpng16",
    "libbrotli",
    "libstdc++",
    "libncurses",
    "libtinfo",
    "libreadline",
    "libsdl2",
    "libfluidsynth",
    "libsndfile",
    "libmpg123",
    "libxmp",
    "libunicorn.a",
)


def _should_keep_entry(entry: tuple[str, ...]) -> bool:
    dest = Path(entry[0])
    parts_lower = [part.lower() for part in dest.parts]
    name_lower = dest.name.lower()
    if any(p in ("pygame", "pygame_ce.libs") for p in parts_lower):
        return False
    if name_lower == "freesansbold.ttf":
        return False
    if any(name_lower.startswith(prefix) for prefix in _DROP_BINARY_PREFIXES):
        return False
    return True


a.binaries = [item for item in a.binaries if _should_keep_entry(item)]
a.datas = [item for item in a.datas if _should_keep_entry(item)]

pyz = PYZ(a.pure)

# Linux 启用 strip 裁剪 ELF 符号表；macOS/Windows 保持 False 以避免影响 codesign 或触发不支持的 strip 路径。
_ENABLE_STRIP = sys.platform.startswith("linux")

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="mtk6235-sidecar",
    debug=False,
    bootloader_ignore_signals=False,
    strip=_ENABLE_STRIP,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=_ENABLE_STRIP,
    upx=False,
    upx_exclude=[],
    name="mtk6235-sidecar",
)

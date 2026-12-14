# SPDX-License-Identifier: GPL-2.0-only
"""从构建环境、锁定的源码包和实际收集的动态库生成 Sidecar 许可声明与独立源码交付物。"""

from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
import urllib.request

SOURCE_INPUTS = [
    "src",
    "packaging",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    ".gitignore",
    "emulator.example.toml",
    "run.py",
    "LICENSE",
    "docs/protocol",
    "tests/fixtures/protocol",
]

_FORBIDDEN_NATIVE_PREFIXES = (
    "libsdl2",
    "sdl2",
    "libfluidsynth",
    "fluidsynth",
    "libsndfile",
    "sndfile",
    "libmpg123",
    "mpg123",
    "libxmp",
    "_avif",
    "libavif",
    "_imagingft",
    "libfreetype",
    "libharfbuzz",
    "_imagingcms",
    "liblcms2",
    "_imagingtk",
)


def copy_source(url: str, digest: str, dest: Path) -> None:
    """可离线使用同名缓存。先校验再写入，不覆盖或信任未经验证的缓存。"""
    cache = os.getenv("BBK_SOURCE_CACHE")
    if cache and (Path(cache) / dest.name).is_file():
        data = (Path(cache) / dest.name).read_bytes()
    else:
        with urllib.request.urlopen(url, timeout=90) as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"源码 SHA-256 校验失败 {dest.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def resolve_locked_sdist(root: Path, name: str) -> tuple[str, str, str]:
    """从 uv.lock 读取已安装版本的上游 sdist URL 与 SHA-256 摘要。"""
    version = metadata.version(name)
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    package = next(
        (p for p in lock["package"] if p["name"] == name and p["version"] == version),
        None,
    )
    if package is None or "sdist" not in package:
        raise ValueError(f"uv.lock 中未找到 {name} {version} 的 sdist 锁定记录")
    sdist = package["sdist"]
    return version, str(sdist["url"]), str(sdist["hash"]).removeprefix("sha256:")


def ensure_unicorn_sdist(root: Path, dest_dir: Path) -> tuple[str, str, str, Path]:
    """下载或从缓存读取并校验 Unicorn 上游源码包，返回 (version, url, sha256, path)。"""
    version, url, digest = resolve_locked_sdist(root, "unicorn")
    archive = dest_dir / Path(url).name
    if not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        copy_source(url, digest, archive)
    return version, url, digest, archive


def copy_runtime_licenses(licenses: Path) -> list[str]:
    python_license = next(
        (
            p
            for p in (
                Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
                Path(sys.base_prefix) / "LICENSE.txt",
                Path(sys.base_prefix) / "LICENSE",
            )
            if p.is_file()
        ),
        None,
    )
    if python_license is None:
        raise FileNotFoundError("构建解释器缺少 Python 许可文件，请使用 uv 管理的 CPython")
    shutil.copyfile(python_license, licenses / "Python.txt")
    lines = [f"- CPython {platform.python_version()}（PSF，见 LICENSES/Python.txt）"]
    for name in ("pillow", "pyinstaller"):
        dist = metadata.distribution(name)
        lines.append(f"- {name} {dist.version}（见 LICENSES/{name}/）")
        for file in dist.files or []:
            if re.fullmatch(r"(license|copying|notice)(\..*)?", file.name, re.I):
                if ".." in file.parts or file.is_absolute():
                    raise ValueError(f"非法许可路径 {file}")
                target = licenses / name / str(file)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dist.locate_file(file), target)
        if not (licenses / name).is_dir():
            raise FileNotFoundError(f"{name} 缺少许可文件")
    return lines


def extract_notices(archive: Path, licenses: Path, name: str, members: set[str]) -> None:
    # 只读指定的纯文件，不解包上游目录、链接或可执行文件。
    remaining = set(members)
    with tarfile.open(archive) as source:
        for item in source:
            relative = item.name.partition("/")[2]
            if not item.isfile() or relative not in remaining:
                continue
            target = licenses / name / Path(relative).name
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = source.extractfile(item)
            if extracted is None:
                continue
            target.write_bytes(extracted.read())
            remaining.discard(relative)
    if remaining:
        raise ValueError(f"{name} 源码包缺少声明 {sorted(remaining)}")


def check_native_files(files: list[Path]) -> list[str]:
    """校验实际收集的原生模块中不包含已裁剪的 pygame/SDL2/Pillow 冗余库。"""
    violations: list[str] = []
    for path in files:
        name_lower = path.name.lower()
        parts_lower = [part.lower() for part in path.parts]
        if any(p in ("pygame", "pygame_ce.libs") for p in parts_lower):
            violations.append(path.as_posix())
            continue
        if any(name_lower.startswith(prefix) for prefix in _FORBIDDEN_NATIVE_PREFIXES):
            violations.append(path.as_posix())
    return violations


def verify_bundle(bundle: Path) -> None:
    required = (
        "LICENSE",
        "LICENSES/Python.txt",
        "LICENSES/unicorn/COPYING",
        "LICENSES/unicorn/COPYING.LIB",
        "LICENSES/unicorn/LICENSE",
        "THIRD-PARTY-NOTICES.md",
        "SOURCE.md",
    )
    for file in required:
        path = bundle / file
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Sidecar 缺少 {file}")
    if (bundle / "SOURCES").exists():
        raise ValueError("Sidecar 运行包内不应重复内嵌 SOURCES/ 源码归档，请改为随 Release 单独提供")


def archive_source(root: Path, output: Path, commit: str) -> None:
    # 保留供测试或离线源码归档使用：从提交对象取构建输入。
    subprocess.run(
        ["git", "archive", "--format=tar.gz", "-o", str(output), commit, "--", *SOURCE_INPUTS],
        cwd=root,
        check=True,
    )


def write_bundle(
    root: Path,
    bundle: Path,
    commit: str,
    *,
    unicorn_sdist: Path | None = None,
    release_source_dir: Path | None = None,
    allow_dirty: bool = False,
) -> Path:
    """在 Sidecar onedir 目录写入精简许可与源码说明，并可选导出独立 Unicorn 源码包供 Release 发布。"""
    shutil.copyfile(root / "LICENSE", bundle / "LICENSE")
    licenses = bundle / "LICENSES"
    licenses.mkdir(exist_ok=True)
    files = sorted(
        p
        for p in bundle.rglob("*")
        if p.is_file()
        and not p.is_symlink()
        and re.search(r"\.(so(\.\d+)*|dylib|dll|pyd|ttf)$", p.name, re.I)
    )
    native_violations = check_native_files(files)
    if native_violations:
        raise ValueError(f"Sidecar 包含已裁剪的原生依赖: {native_violations}")

    if not allow_dirty and subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", *SOURCE_INPUTS],
        cwd=root,
    ):
        raise ValueError("Sidecar 构建输入有未提交修改，无法生成同版本源码")

    lines = copy_runtime_licenses(licenses)
    uc_version, uc_url, uc_digest = resolve_locked_sdist(root, "unicorn")
    uc_filename = Path(uc_url).name

    if unicorn_sdist is not None and unicorn_sdist.is_file():
        if hashlib.sha256(unicorn_sdist.read_bytes()).hexdigest() != uc_digest:
            raise ValueError(f"源码 SHA-256 校验失败 {unicorn_sdist.name}")
        resolved_sdist = unicorn_sdist
        if release_source_dir is not None:
            release_source_dir.mkdir(parents=True, exist_ok=True)
            dst_sdist = release_source_dir / uc_filename
            if dst_sdist.resolve() != resolved_sdist.resolve():
                shutil.copyfile(resolved_sdist, dst_sdist)
            resolved_sdist = dst_sdist
    else:
        target_dir = release_source_dir or (bundle.parent / "_sources_tmp")
        target_dir.mkdir(parents=True, exist_ok=True)
        _, _, _, resolved_sdist = ensure_unicorn_sdist(root, target_dir)

    extract_notices(
        resolved_sdist,
        licenses,
        "unicorn",
        {"src/qemu/COPYING", "src/qemu/COPYING.LIB", "src/qemu/LICENSE"},
    )
    lines.append(
        f"- unicorn {uc_version}（GPL-2.0-only / LGPL-2.1，见 LICENSES/unicorn/）"
        f" [上游源码]({uc_url})（`sha256:{uc_digest}`）"
    )

    lines += ["", "## 实际打包的原生模块与动态库", ""]
    lines += [f"- {p.relative_to(bundle).as_posix()}" for p in files]
    (bundle / "THIRD-PARTY-NOTICES.md").write_text(
        "# Sidecar 第三方声明\n\n" + "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    (bundle / "SOURCE.md").write_text(
        f"# Sidecar 对应源码 / Corresponding Source\n\n"
        f"- **mtk6235-emu**（`GPL-2.0-only`）：提交 `{commit}`。"
        f"GitHub Release 页面已随版提供完整 `Source code (zip)` 与 `Source code (tar.gz)`，"
        f"亦可直接检出：https://github.com/rainafter-labs/bbk-cappuccino-emulator/tree/{commit}\n"
        f"- **Unicorn {uc_version}**（`GPL-2.0-only` / `LGPL-2.1`）：同页 Release 附件 `{uc_filename}`"
        f" 或上游源码 {uc_url}（`sha256:{uc_digest}`）。\n"
        "- 版本、实际打包的原生动态库与完整第三方许可见 `THIRD-PARTY-NOTICES.md` 与 `LICENSES/`。\n\n"
        "## 从对应源码重建\n\n"
        "检出该提交后安装 `uv`、`cmake` 与 `zstd`（Linux/macOS 建议同时安装 `ninja`）：\n"
        "- Linux / macOS：\n"
        "  1. `uv sync --frozen --no-dev --extra packaging`\n"
        "  2. `uv run --frozen --no-sync python packaging/build_sidecar.py --unicorn-arch arm`\n"
        "- Windows（需编译无 CFG 的 PyInstaller bootloader 以兼容 Unicorn `setjmp`/`longjmp`）：\n"
        "  1. 设置 `PYINSTALLER_COMPILE_BOOTLOADER=1` 与 `PYINSTALLER_BOOTLOADER_WAF_ARGS=--no-cfg`\n"
        "  2. `uv sync --frozen --no-dev --extra packaging --no-binary-package pyinstaller --reinstall-package pyinstaller --no-cache`\n"
        "  3. `uv run --frozen --no-sync python packaging/build_sidecar.py --unicorn-arch arm`\n\n"
        f"离线构建时可将 `{uc_filename}` 放入 `BBK_SOURCE_CACHE` 环境变量指定的目录。\n"
        "可自行替换 `_internal` 下的兼容动态库，或用修改后的源码重新构建。\n",
        encoding="utf-8",
    )
    verify_bundle(bundle)
    return resolved_sdist

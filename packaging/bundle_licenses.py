# SPDX-License-Identifier: GPL-2.0-only
"""从构建环境、锁定的源码包和实际收集的动态库生成 Sidecar 分发材料。"""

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

# pygame-ce 2.5.8 的 Linux 和 macOS wheel。文件名中的 ABI 号与上游版本不同。
NATIVE = {
    "fluidsynth": (
        "2.5.7", "https://codeload.github.com/FluidSynth/fluidsynth/tar.gz/refs/tags/v2.5.7",
        "ce27840221ab00dd59bf27e85ecbba480c6c2a7c9fbec4243658f68f59c07f4a", "LICENSE",
    ),
    "sndfile": (
        "1.2.2", "https://codeload.github.com/libsndfile/libsndfile/tar.gz/refs/tags/1.2.2",
        "ffe12ef8add3eaca876f04087734e6e8e029350082f3251f565fa9da55b52121", "COPYING",
    ),
    "mpg123": (
        "1.33.7", "https://www.mpg123.de/download/mpg123-1.33.7.tar.bz2",
        "31d0e35a4ca567ec9b5ebda6c3062bb4435d6d3eacd6ef0d95cadd7854dc03ee", "COPYING",
    ),
}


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
    dest.write_bytes(data)


def native_sources(files: list[Path]) -> set[str]:
    found = set()
    for path in files:
        for name, (version, *_) in NATIVE.items():
            if re.match(rf"^(lib)?{name}[-.]", path.name.lower()):
                if version.encode() + b"\0" not in path.read_bytes():
                    raise ValueError(f"请审核 {name} 的实际版本并更新源码锁定值")
                found.add(name)
    return found


def copy_runtime_licenses(licenses: Path) -> list[str]:
    python_license = next((p for p in (
        Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
        Path(sys.base_prefix) / "LICENSE.txt",
        Path(sys.base_prefix) / "LICENSE",
    ) if p.is_file()), None)
    if python_license is None:
        raise FileNotFoundError("构建解释器缺少 Python 许可文件，请使用 uv 管理的 CPython")
    shutil.copyfile(python_license, licenses / "Python.txt")
    lines = [f"- CPython {platform.python_version()}（PSF，见 LICENSES/Python.txt）"]
    for name in ("pillow", "pyinstaller", "setuptools", "packaging"):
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
    with tarfile.open(archive) as source:
        for item in source:
            relative = item.name.partition("/")[2]
            if not item.isfile() or not (relative in members or (
                name == "pygame-ce" and relative.startswith("docs/licenses/LICENSE.")
            )):
                continue
            target = licenses / name / Path(relative).name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(source.extractfile(item).read())
            members.discard(relative)
    if members:
        raise ValueError(f"{name} 源码包缺少声明 {sorted(members)}")


def verify_bundle(bundle: Path) -> None:
    for file in ("LICENSE", "LICENSES/Python.txt", "LICENSES/pygame-ce/LGPL.txt",
                 "LICENSES/unicorn/COPYING", "THIRD-PARTY-NOTICES.md", "SOURCE.md",
                 "SOURCES/emulator.tar.gz", "SOURCES/SHA256SUMS"):
        path = bundle / file
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Sidecar 缺少 {file}")


SOURCE_INPUTS = ["src", "packaging", "pyproject.toml", "uv.lock", ".python-version", ".gitignore",
                 "emulator.example.toml", "run.py", "LICENSE", "docs/protocol", "tests/fixtures/protocol"]


def archive_source(root: Path, output: Path, commit: str) -> None:
    # 从提交对象取构建输入。保留忽略规则，避免重建时把字节码当作未提交的构建输入。
    subprocess.run(["git", "archive", "--format=tar.gz", "-o", str(output),
                    commit, "--", *SOURCE_INPUTS], cwd=root, check=True)


def write_bundle(root: Path, bundle: Path, commit: str) -> None:
    shutil.copyfile(root / "LICENSE", bundle / "LICENSE")
    licenses = bundle / "LICENSES"
    sources = bundle / "SOURCES"
    licenses.mkdir()
    sources.mkdir()
    files = sorted(p for p in bundle.rglob("*") if p.is_file() and not p.is_symlink()
                   and re.search(r"\.(so(\.\d+)*|dylib|dll|pyd|ttf)$", p.name, re.I))
    lines = copy_runtime_licenses(licenses)
    for path in files:
        if path.name.lower().startswith("libxmp"):
            pins = {
                "4.6.3": "f34309e37033bd4da61f5448d18b7a1280336b00eb18d5e4165c1c509a9c318c",
                "4.7.2": "caa07d94f957b93108e599508d39dbe763cf32e29b75970ff08de66b1a8d1996",
            }
            data = path.read_bytes()
            version = next((v for v in pins if v.encode() + b"\0" in data), None)
            if not version:
                raise ValueError("未审核的 libxmp 版本")
            url = f"https://raw.githubusercontent.com/libxmp/libxmp/libxmp-{version}/docs/COPYING"
            copy_source(url, pins[version], licenses / f"libxmp-{version}.txt")
            lines.append(f"- libxmp {version}（见 LICENSES/libxmp-{version}.txt）")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all", "--", *SOURCE_INPUTS], cwd=root):
        raise ValueError("Sidecar 构建输入有未提交修改，无法生成同版本源码")
    archive_source(root, sources / "emulator.tar.gz", commit)
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    for name, members in (
        ("unicorn", {"src/qemu/COPYING", "src/qemu/COPYING.LIB", "src/qemu/LICENSE"}),
        ("pygame-ce", {"docs/LGPL.txt", "docs/licenses/LICENSE.sdl2.txt"}),
    ):
        version = metadata.version(name)
        package = next(p for p in lock["package"] if p["name"] == name and p["version"] == version)
        if name == "pygame-ce" and version != "2.5.8":
            raise ValueError("升级 pygame-ce 后须重新审核 wheel 的原生依赖")
        sdist = package["sdist"]
        archive = sources / Path(sdist["url"]).name
        copy_source(sdist["url"], sdist["hash"].removeprefix("sha256:"), archive)
        extract_notices(archive, licenses, name, members)
        lines.append(f"- {name} {version}（见 LICENSES/{name}/） [上游源码]({sdist['url']})")
    for name in sorted(native_sources(files)):
        version, url, digest, member = NATIVE[name]
        suffix = ".tar.bz2" if url.endswith(".bz2") else ".tar.gz"
        archive = sources / f"{name}-{version}{suffix}"
        copy_source(url, digest, archive)
        extract_notices(archive, licenses, name, {member})
        lines.append(f"- {name} {version}（见 LICENSES/{name}/） [上游源码]({url})")

    hashes = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in sorted(sources.iterdir())]
    (sources / "SHA256SUMS").write_text("\n".join(hashes) + "\n", encoding="utf-8", newline="\n")
    lines += ["", "## 实际打包的原生模块、动态库与字体", ""]
    lines += [f"- {p.relative_to(bundle).as_posix()}" for p in files]
    (bundle / "THIRD-PARTY-NOTICES.md").write_text(
        "# Sidecar 第三方声明\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
    (bundle / "SOURCE.md").write_text(
        f"# Sidecar 源码\n\n模拟器提交 {commit}（GPL-2.0-only）。SOURCES/emulator.tar.gz 包含源代码、"
        "构建脚本及依赖锁。SOURCES 同时提供 Unicorn、pygame-ce 及随包收集的 FluidSynth、"
        "libsndfile、mpg123 的对应源码，校验值见 SHA256SUMS。版本与许可见 THIRD-PARTY-NOTICES.md。\n\n"
        "在原平台检出该提交，或解压 emulator.tar.gz 后将源码提交到本地 Git 仓库。安装 uv 和 zstd，"
        "Windows 平台先设置 PYINSTALLER_COMPILE_BOOTLOADER=1 与 PYINSTALLER_BOOTLOADER_WAF_ARGS=--no-cfg"
        "并执行 `uv sync --frozen --extra packaging --no-binary-package pyinstaller --reinstall-package pyinstaller --no-cache`"
        "以编译无 CFG 的 PyInstaller bootloader，再运行 `uv run --frozen --no-sync python packaging/build_sidecar.py`"
        "（Linux/macOS 可直接运行 `uv run --frozen --extra packaging python packaging/build_sidecar.py`）。"
        "将上游源码包放入 BBK_SOURCE_CACHE 指定的目录即可离线读取。"
        "可自行替换 _internal 下的兼容动态库，或用修改后的源码重建。\n", encoding="utf-8")
    verify_bundle(bundle)

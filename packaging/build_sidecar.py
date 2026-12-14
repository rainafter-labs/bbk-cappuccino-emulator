"""Build, audit, smoke-test, and archive the slim `mtk6235-sidecar` onedir distribution."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "packaging"))
from bundle_licenses import ensure_unicorn_sdist, write_bundle

SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mtk6235.platform import resolve_binary
from mtk6235.server.protocol import PROTOCOL_VERSION, MsgKind, decode_control, encode_control, read_frame

SUPPORTED_TARGET_TRIPLES: tuple[str, ...] = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-apple-darwin",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
)

_FORBIDDEN_EXACT_NAMES = frozenset(
    {
        "emulator.toml",
        ".env",
        "rom",
        "secondary_rom",
        "demand_paging_rom0",
        "nand_fat.img",
        "sd_card.img",
        "freesansbold.ttf",
        "libunicorn.a",
        "unicorn.lib",
    }
)
_FORBIDDEN_SUFFIXES = (".sym", ".img", ".rar")
_FORBIDDEN_DIR_NAMES = frozenset({"av", "av.libs", "pygame", "pygame_ce.libs", "sources"})
_FORBIDDEN_BINARY_PREFIXES = (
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
IMAGE_DLLCHARACTERISTICS_GUARD_CF = 0x4000
_PE32_MAGIC = 0x10B
_PE32PLUS_MAGIC = 0x20B
_UNICORN_ARCH_CONSTS = (
    ("arm", "UC_ARCH_ARM"),
    ("arm64", "UC_ARCH_ARM64"),
    ("x86", "UC_ARCH_X86"),
    ("mips", "UC_ARCH_MIPS"),
    ("sparc", "UC_ARCH_SPARC"),
    ("m68k", "UC_ARCH_M68K"),
    ("ppc", "UC_ARCH_PPC"),
    ("riscv", "UC_ARCH_RISCV"),
    ("s390x", "UC_ARCH_S390X"),
    ("tricore", "UC_ARCH_TRICORE"),
)


def detect_target_triple() -> str:
    """Detect the Rust/Tauri target triple for the current host platform."""
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        arch = machine or "unknown"

    if sys.platform.startswith("linux"):
        return f"{arch}-unknown-linux-gnu"
    if sys.platform == "darwin":
        return f"{arch}-apple-darwin"
    if sys.platform in ("win32", "cygwin"):
        return f"{arch}-pc-windows-msvc"
    return f"{arch}-unknown-{sys.platform}"


def detect_unicorn_archs() -> list[str]:
    """Return list of CPU architectures enabled in the installed Unicorn library."""
    try:
        unicorn_mod = importlib.import_module("unicorn")
    except ImportError:
        return []

    supported: list[str] = []
    uc_arch_supported = getattr(unicorn_mod, "uc_arch_supported", None)
    if callable(uc_arch_supported):
        for name, const_name in _UNICORN_ARCH_CONSTS:
            const_val = getattr(unicorn_mod, const_name, None)
            if const_val is not None:
                try:
                    if uc_arch_supported(const_val):
                        supported.append(name)
                except Exception:
                    continue
    if not supported:
        return ["arm"]
    return supported


def detect_unicorn_archs_from_lib(lib_path: Path) -> list[str]:
    """在独立子进程中加载指定 Unicorn 动态库并探测启用的 CPU 架构，避免 Windows 残留 DLL 文件锁。"""
    probe_code = (
        "import ctypes, json, sys, unicorn.unicorn_const as uc; "
        f"consts = {_UNICORN_ARCH_CONSTS!r}; "
        "lib = ctypes.CDLL(sys.argv[1]); "
        "fn = lib.uc_arch_supported; "
        "fn.argtypes = [ctypes.c_int32]; "
        "fn.restype = ctypes.c_bool; "
        "print(json.dumps([n for n, c in consts if (v := getattr(uc, c, None)) is not None and fn(v)]))"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe_code, str(lib_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"无法探测 Unicorn 动态库架构 {lib_path} (rc={res.returncode}): {res.stderr.strip()}"
        )
    return list(json.loads(res.stdout.strip()))


def verify_macos_macho_arch(binary_path: Path, target_triple: str, *, require_thin: bool = False) -> None:
    """校验 macOS Mach-O 二进制包含目标平台架构，防止 Rosetta 交叉构建误打包错位架构。"""
    if not binary_path.is_file():
        raise FileNotFoundError(f"Mach-O binary not found: {binary_path}")
    expected_arch = "arm64" if target_triple.startswith("aarch64-") else "x86_64"
    lipo_bin = resolve_binary("lipo")
    if lipo_bin is None:
        return
    res = subprocess.run(
        [lipo_bin, "-archs", str(binary_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"无法读取 Mach-O 架构 {binary_path}: {res.stderr.strip()}")
    archs = res.stdout.strip().split()
    if require_thin:
        if archs != [expected_arch]:
            raise RuntimeError(f"Mach-O 单架构校验失败 {binary_path}: 期望 [{expected_arch!r}]，实际 {archs!r}")
    elif expected_arch not in archs:
        raise RuntimeError(f"Mach-O 架构不匹配 {binary_path}: 期望包含 {expected_arch!r}，实际 {archs!r}")


def unicorn_library_filename(target_triple: str) -> str:
    """返回目标平台 Unicorn 动态库的标准文件名。"""
    if "apple-darwin" in target_triple:
        return "libunicorn.2.dylib"
    if "windows" in target_triple:
        return "unicorn.dll"
    return "libunicorn.so.2"


def build_unicorn_arm_lib(unicorn_sdist: Path, work_dir: Path, target_triple: str) -> Path:
    """从锁定的 Unicorn 源码包编译单架构（仅 ARM）动态库，大幅缩减 Sidecar 体积。"""
    cmake_bin = resolve_binary("cmake")
    if cmake_bin is None:
        raise RuntimeError(
            "未找到 cmake，无法编译单架构 ARM Unicorn。请安装 cmake，或传入 --unicorn-arch installed 进行本地调试。"
        )

    extract_dir = work_dir / "unicorn_src"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(unicorn_sdist) as tf:
        tf.extractall(extract_dir, filter="data")

    cmake_files = sorted(extract_dir.glob("unicorn-*/src/CMakeLists.txt"))
    if not cmake_files:
        raise FileNotFoundError(f"Unicorn 源码包缺少 src/CMakeLists.txt: {unicorn_sdist}")
    src_dir = cmake_files[0].parent
    build_dir = work_dir / "unicorn_build"
    build_dir.mkdir(parents=True, exist_ok=True)

    is_windows = "windows" in target_triple or sys.platform in ("win32", "cygwin")
    is_macos = "apple-darwin" in target_triple or sys.platform == "darwin"

    cmake_args = [
        cmake_bin,
        "-S",
        str(src_dir),
        "-B",
        str(build_dir),
        "-DCMAKE_BUILD_TYPE=Release",
        "-DUNICORN_ARCH=arm",
        "-DUNICORN_BUILD_TESTS=OFF",
        "-DUNICORN_INSTALL=OFF",
        "-DBUILD_SHARED_LIBS=ON",
        "-DUNICORN_LEGACY_STATIC_ARCHIVE=OFF",
    ]
    env = os.environ.copy()

    if is_windows:
        arch_flag = "ARM64" if target_triple.startswith("aarch64-") else "x64"
        cmake_args += ["-A", arch_flag]
    else:
        ninja_bin = resolve_binary("ninja")
        if ninja_bin is not None:
            cmake_args += ["-G", "Ninja"]
        if is_macos:
            osx_arch = "arm64" if target_triple.startswith("aarch64-") else "x86_64"
            # Why: Unicorn CMakeLists.txt 在未设置 ARCHFLAGS 时会强制覆盖为 x86_64;arm64 双架构胖库，体积翻倍。
            env["ARCHFLAGS"] = f"-arch {osx_arch}"
            cmake_args += [
                f"-DCMAKE_OSX_ARCHITECTURES={osx_arch}",
                "-DCMAKE_OSX_DEPLOYMENT_TARGET=12.0",
            ]

    subprocess.check_call(cmake_args, env=env)

    build_cmd = [cmake_bin, "--build", str(build_dir), "--target", "unicorn", "--parallel"]
    if is_windows:
        build_cmd += ["--config", "Release"]
    subprocess.check_call(build_cmd, env=env)

    lib_name = unicorn_library_filename(target_triple)
    candidates = [
        build_dir / lib_name,
        build_dir / "Release" / lib_name,
    ]
    built_lib = next((p for p in candidates if p.is_file()), None)
    if built_lib is None:
        found = sorted(build_dir.rglob(lib_name))
        built_lib = next((p for p in found if p.is_file()), None)
    if built_lib is None:
        raise FileNotFoundError(f"编译完成但未找到 {lib_name}（构建目录：{build_dir}）")

    # 复制到独立目录并按平台安全 strip（去除符号表）
    out_dir = work_dir / "unicorn_arm_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    final_lib = out_dir / lib_name
    shutil.copy2(built_lib, final_lib)

    strip_bin = resolve_binary("strip")
    if strip_bin is not None and not is_windows:
        strip_flag = "-x" if is_macos else "--strip-unneeded"
        subprocess.check_call([strip_bin, strip_flag, str(final_lib)])

    if is_windows:
        verify_windows_pe_no_cfg(final_lib)

    probed_archs = detect_unicorn_archs_from_lib(final_lib)
    if probed_archs != ["arm"]:
        raise RuntimeError(f"单架构 Unicorn 编译校验失败：期望 ['arm']，实际 {probed_archs!r}")

    return final_lib


def get_package_version(pyproject_path: Path | None = None) -> str:
    path = pyproject_path or (ROOT_DIR / "pyproject.toml")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return str(data["project"]["version"])


def get_git_sha(repo_root: Path | None = None) -> str:
    root = repo_root or ROOT_DIR
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return "unknown"


def build_sidecar_manifest(
    *,
    version: str,
    protocol_version: str,
    target_triple: str,
    unicorn_archs: Sequence[str],
    python_version: str,
    git_sha: str,
    built_at: str | None = None,
) -> dict[str, Any]:
    """Construct `sidecar.json` metadata conforming to upstream Contract #2."""
    timestamp = built_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "version": str(version),
        "protocol": str(protocol_version),
        "target_triple": str(target_triple),
        "unicorn_archs": list(unicorn_archs),
        "python": str(python_version),
        "built_at": str(timestamp),
        "git_sha": str(git_sha),
    }


def audit_bundle_dir(bundle_dir: Path) -> list[str]:
    """Scan onedir bundle recursively and return relative paths violating asset/license/size policies."""
    violations: list[str] = []
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"Bundle directory not found: {bundle_dir}")

    for item in sorted(bundle_dir.rglob("*")):
        rel = item.relative_to(bundle_dir)
        rel_posix = rel.as_posix()
        parts_lower = [part.lower() for part in rel.parts]
        name_lower = item.name.lower()

        if any(
            p in _FORBIDDEN_DIR_NAMES
            or (p.startswith(("av-", "pygame_ce-", "pygame-")) and p.endswith(".dist-info"))
            for p in parts_lower
        ):
            violations.append(rel_posix)
            continue

        if item.is_file():
            if (
                name_lower in _FORBIDDEN_EXACT_NAMES
                or name_lower.endswith(_FORBIDDEN_SUFFIXES)
                or any(name_lower.startswith(prefix) for prefix in _FORBIDDEN_BINARY_PREFIXES)
            ):
                violations.append(rel_posix)
                continue
    return violations


def read_pe_dll_characteristics(exe_path: Path) -> int:
    """读取 Windows PE 可执行文件的 OptionalHeader.DllCharacteristics 字段。"""
    data = exe_path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"Not a valid PE file (missing MZ header): {exe_path}")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        raise ValueError(f"Not a valid PE file (missing PE signature): {exe_path}")
    opt_offset = pe_offset + 24
    opt_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    if opt_size < 72 or opt_offset + 72 > len(data):
        raise ValueError(f"PE OptionalHeader too small ({opt_size} bytes): {exe_path}")
    magic = struct.unpack_from("<H", data, opt_offset)[0]
    if magic not in (_PE32_MAGIC, _PE32PLUS_MAGIC):
        raise ValueError(f"Unsupported PE OptionalHeader magic 0x{magic:x}: {exe_path}")
    return int(struct.unpack_from("<H", data, opt_offset + 70)[0])


def verify_windows_pe_no_cfg(exe_path: Path) -> None:
    """校验 Windows Sidecar 可执行文件未启用 Control Flow Guard (GUARD_CF)。"""
    if not exe_path.is_file():
        raise FileNotFoundError(f"Packaged executable not found: {exe_path}")
    dll_chars = read_pe_dll_characteristics(exe_path)
    if dll_chars & IMAGE_DLLCHARACTERISTICS_GUARD_CF:
        raise RuntimeError(
            f"Windows Sidecar 可执行文件启用了 Control Flow Guard (DllCharacteristics=0x{dll_chars:04x})，"
            "与 Unicorn 的 setjmp/longjmp 冲突并会导致 0xC0000409 崩溃。"
            "请设置 PYINSTALLER_COMPILE_BOOTLOADER=1 与 PYINSTALLER_BOOTLOADER_WAF_ARGS=--no-cfg，"
            "并使用 --no-binary-package pyinstaller --reinstall-package pyinstaller 重建 bootloader。"
        )


def _compress_tar_to_zst(tar_path: Path, archive_path: Path) -> None:
    zstd_cli = resolve_binary("zstd")
    if zstd_cli is not None:
        subprocess.check_call(
            [zstd_cli, "-q", "-f", "-19", "-o", str(archive_path), str(tar_path)],
            timeout=120,
        )
        return

    try:
        zstandard = importlib.import_module("zstandard")
        cctx = zstandard.ZstdCompressor(level=19)
        with open(tar_path, "rb") as src, open(archive_path, "wb") as dst:
            cctx.copy_stream(src, dst)
        return
    except ImportError:
        pass

    try:
        comp_zstd = importlib.import_module("compression.zstd")
        with open(tar_path, "rb") as src, open(archive_path, "wb") as dst:
            dst.write(comp_zstd.compress(src.read()))
        return
    except ImportError as exc:
        raise RuntimeError(
            "Neither 'zstd' CLI nor Python 'zstandard' package is available to create .tar.zst"
        ) from exc


def pack_tar_zst(source_dir: Path, archive_path: Path, *, root_name: str) -> Path:
    """Create `<archive_path>` (.tar.zst) containing `<root_name>/...` from `source_dir`."""
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source bundle directory not found: {source_dir}")
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as td:
        tar_path = Path(td) / "bundle.tar"
        with tarfile.open(tar_path, "w") as tf:
            tf.add(source_dir, arcname=root_name, recursive=True)
        _compress_tar_to_zst(tar_path, archive_path)
    return archive_path


def write_sha256sums(files: Sequence[Path], out_path: Path) -> Path:
    """Write standard `sha256sum`-compatible checksums for `files`."""
    lines: list[str] = []
    for path in files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}\n")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes("".join(lines).encode("utf-8"))
    return out_path


def smoke_test_bundle(
    exe_path: Path,
    *,
    expected_protocol: str = PROTOCOL_VERSION,
    expected_unicorn_archs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run cold-start stdio `hello` handshake and offline tool `--help`/selftest smoke checks."""
    if not exe_path.is_file():
        raise FileNotFoundError(f"Packaged executable not found: {exe_path}")

    proc = subprocess.Popen(
        [str(exe_path), "--protocol", "stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    timer = threading.Timer(15.0, proc.kill)
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(
            encode_control(
                MsgKind.HELLO,
                1,
                {"min_version": expected_protocol, "max_version": "1.999", "client": "sidecar-smoke"},
            )
        )
        proc.stdin.flush()

        ack_frame = read_frame(proc.stdout)
        if ack_frame is None or ack_frame.kind != MsgKind.HELLO_ACK:
            stderr_txt = proc.stderr.read().decode("utf-8", "replace")
            raise RuntimeError(f"Expected binary HELLO_ACK first frame, got {ack_frame!r}; stderr={stderr_txt}")
        ack = decode_control(ack_frame)
        if ack.get("protocol_version") != expected_protocol:
            raise RuntimeError(f"Protocol version mismatch in hello_ack: {ack}")

        proc.stdin.write(encode_control(MsgKind.SHUTDOWN, 2, {}))
        proc.stdin.flush()
        proc.stdin.close()

        shutdown_frame = read_frame(proc.stdout)
        if shutdown_frame is None or shutdown_frame.kind != MsgKind.SHUTDOWN_ACK:
            raise RuntimeError(f"Expected SHUTDOWN_ACK, got {shutdown_frame!r}")

        rc = proc.wait(timeout=10)
        if rc != 0:
            stderr_txt = proc.stderr.read().decode("utf-8", "replace")
            raise RuntimeError(f"Sidecar exited with non-zero code {rc}: {stderr_txt}")
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    for sub_args in (["sd", "--help"], ["firmware", "probe", "--help"]):
        res = subprocess.run(
            [str(exe_path), *sub_args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Tool subcommand {sub_args} failed ({res.returncode}): {res.stderr}")

    selftest_res = subprocess.run(
        [str(exe_path), "selftest", "--json"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if selftest_res.returncode != 0:
        raise RuntimeError(
            f"Sidecar Unicorn selftest failed (rc={selftest_res.returncode}): "
            f"stdout={selftest_res.stdout!r}, stderr={selftest_res.stderr!r}"
        )
    try:
        selftest_payload = json.loads(selftest_res.stdout.strip())
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid JSON from sidecar selftest: {selftest_res.stdout!r}; stderr={selftest_res.stderr!r}"
        ) from exc
    if (
        not selftest_payload.get("ok")
        or not selftest_payload.get("unicorn_bkpt_trap")
        or not selftest_payload.get("pillow_codecs_ok")
        or selftest_payload.get("pygame_loaded")
    ):
        raise RuntimeError(f"Unexpected sidecar selftest result: {selftest_payload!r}")
    if expected_unicorn_archs is not None:
        actual_archs = selftest_payload.get("unicorn_archs")
        if list(actual_archs or []) != list(expected_unicorn_archs):
            raise RuntimeError(
                f"Sidecar Unicorn architectures mismatch: expected {list(expected_unicorn_archs)!r}, "
                f"got {actual_archs!r}"
            )
    return selftest_payload


def build_sidecar(
    *,
    version: str,
    target_triple: str,
    dist_dir: Path,
    skip_smoke: bool = False,
    unicorn_arch: str = "arm",
    allow_dirty: bool = False,
) -> tuple[Path, Path, Path]:
    """Run PyInstaller, audit outputs, smoke-test executable, and emit `.tar.zst` + `SHA256SUMS`."""
    spec_path = ROOT_DIR / "packaging" / "sidecar.spec"
    if not spec_path.is_file():
        raise FileNotFoundError(f"PyInstaller spec not found: {spec_path}")

    # 始终使用当前解释器运行 PyInstaller，确保 Rosetta x86_64 或隔离 venv 不会误调其他环境的 pyinstaller。
    base_cmd = [sys.executable, "-m", "PyInstaller"]

    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_stem = f"mtk6235-sidecar-{version}-{target_triple}"
    archive_path = dist_dir / f"{archive_stem}.tar.zst"
    sums_path = dist_dir / "SHA256SUMS"
    manifest_out = dist_dir / f"{archive_stem}.sidecar.json"

    # 先拉取并校验 Unicorn 上游源码包（复用于单架构编译与 Release 独立源码附件）。
    _, _, _, unicorn_sdist = ensure_unicorn_sdist(ROOT_DIR, dist_dir)

    with tempfile.TemporaryDirectory(prefix="mtk6235_pyi_", ignore_cleanup_errors=True) as td:
        tmp_root = Path(td)
        tmp_dist = tmp_root / "dist"
        tmp_work = tmp_root / "work"
        pyi_env = os.environ.copy()

        expected_archs: list[str] | None = None
        if unicorn_arch == "arm":
            arm_lib = build_unicorn_arm_lib(unicorn_sdist, tmp_root, target_triple)
            pyi_env["MTK6235_UNICORN_LIB"] = str(arm_lib)
            expected_archs = ["arm"]
            manifest_archs = ["arm"]
        elif unicorn_arch == "installed":
            pyi_env.pop("MTK6235_UNICORN_LIB", None)
            manifest_archs = detect_unicorn_archs()
        else:
            raise ValueError(f"Unsupported unicorn_arch mode: {unicorn_arch!r}")

        cmd = [
            *base_cmd,
            "--noconfirm",
            "--clean",
            "--distpath",
            str(tmp_dist),
            "--workpath",
            str(tmp_work),
            str(spec_path),
        ]
        subprocess.check_call(cmd, cwd=str(ROOT_DIR), env=pyi_env)

        bundle_dir = tmp_dist / "mtk6235-sidecar"
        if not bundle_dir.is_dir():
            raise RuntimeError(f"Expected PyInstaller onedir at {bundle_dir}")

        commit = get_git_sha()
        write_bundle(
            ROOT_DIR,
            bundle_dir,
            commit,
            unicorn_sdist=unicorn_sdist,
            release_source_dir=dist_dir,
            allow_dirty=allow_dirty,
        )

        is_windows_target = "windows" in target_triple or os.name == "nt"
        is_macos_target = "apple-darwin" in target_triple
        exe_name = "mtk6235-sidecar.exe" if is_windows_target else "mtk6235-sidecar"
        exe_path = bundle_dir / exe_name
        if is_windows_target:
            verify_windows_pe_no_cfg(exe_path)
        elif is_macos_target and sys.platform == "darwin":
            verify_macos_macho_arch(exe_path, target_triple)
            verify_macos_macho_arch(
                bundle_dir / "_internal" / "unicorn" / "lib" / unicorn_library_filename(target_triple),
                target_triple,
                require_thin=True,
            )

        if not skip_smoke:
            selftest_payload = smoke_test_bundle(
                exe_path,
                expected_protocol=PROTOCOL_VERSION,
                expected_unicorn_archs=expected_archs,
            )
            if selftest_payload.get("unicorn_archs"):
                manifest_archs = list(selftest_payload["unicorn_archs"])

        manifest = build_sidecar_manifest(
            version=version,
            protocol_version=PROTOCOL_VERSION,
            target_triple=target_triple,
            unicorn_archs=manifest_archs,
            python_version=platform.python_version(),
            git_sha=commit,
        )
        manifest_text = json.dumps(manifest, indent=2) + "\n"
        (bundle_dir / "sidecar.json").write_bytes(manifest_text.encode("utf-8"))
        manifest_out.write_bytes(manifest_text.encode("utf-8"))

        violations = audit_bundle_dir(bundle_dir)
        if violations:
            raise RuntimeError(f"Bundle audit failed; forbidden files detected: {violations}")

        pack_tar_zst(bundle_dir, archive_path, root_name=archive_stem)
        write_sha256sums([archive_path], sums_path)

    return archive_path, sums_path, manifest_out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and verify slim mtk6235-sidecar release bundle")
    parser.add_argument("--version", default=None, help="Package version (default: from pyproject.toml)")
    parser.add_argument("--target-triple", default=None, help="Target triple (default: auto-detected host)")
    parser.add_argument("--dist-dir", default=str(ROOT_DIR / "dist"), help="Output directory")
    parser.add_argument(
        "--unicorn-arch",
        default="arm",
        choices=("arm", "installed"),
        help="Build single-architecture ARM Unicorn from locked sdist ('arm', default) or reuse venv Unicorn ('installed')",
    )
    parser.add_argument("--skip-smoke", action="store_true", help="Skip cold-start smoke test")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow dirty working tree (for local development verification only)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    version = args.version or get_package_version()
    target_triple = args.target_triple or detect_target_triple()
    dist_dir = Path(args.dist_dir).expanduser()

    archive_path, sums_path, manifest_out = build_sidecar(
        version=version,
        target_triple=target_triple,
        dist_dir=dist_dir,
        skip_smoke=args.skip_smoke,
        unicorn_arch=args.unicorn_arch,
        allow_dirty=args.allow_dirty,
    )
    print(
        json.dumps(
            {
                "ok": True,
                "archive": str(archive_path),
                "sha256sums": str(sums_path),
                "manifest": str(manifest_out),
                "bytes": archive_path.stat().st_size,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

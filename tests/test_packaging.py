from __future__ import annotations

import hashlib
import importlib.util
import os
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


def _load_build_sidecar():
    mod_path = Path(__file__).resolve().parent.parent / "packaging" / "build_sidecar.py"
    spec = importlib.util.spec_from_file_location("mtk6235_build_sidecar", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mtk6235_build_sidecar"] = mod
    spec.loader.exec_module(mod)
    return mod


_build_sidecar = _load_build_sidecar()
SUPPORTED_TARGET_TRIPLES = _build_sidecar.SUPPORTED_TARGET_TRIPLES
audit_bundle_dir = _build_sidecar.audit_bundle_dir
build_sidecar_manifest = _build_sidecar.build_sidecar_manifest
detect_unicorn_archs = _build_sidecar.detect_unicorn_archs
get_package_version = _build_sidecar.get_package_version
pack_tar_zst = _build_sidecar.pack_tar_zst
read_pe_dll_characteristics = _build_sidecar.read_pe_dll_characteristics
verify_windows_pe_no_cfg = _build_sidecar.verify_windows_pe_no_cfg
write_sha256sums = _build_sidecar.write_sha256sums


def test_sidecar_manifest_and_unicorn_archs() -> None:
    assert len(SUPPORTED_TARGET_TRIPLES) == 5
    assert "arm" in detect_unicorn_archs()
    manifest = build_sidecar_manifest(
        version=get_package_version(),
        protocol_version="1.0",
        target_triple="x86_64-unknown-linux-gnu",
        unicorn_archs=["arm", "arm64"],
        python_version="3.13.15",
        git_sha="0123456789abcdef",
        built_at="2026-12-07T00:00:00Z",
    )
    assert manifest == {
        "version": "0.2.7",
        "protocol": "1.0",
        "target_triple": "x86_64-unknown-linux-gnu",
        "unicorn_archs": ["arm", "arm64"],
        "python": "3.13.15",
        "built_at": "2026-12-07T00:00:00Z",
        "git_sha": "0123456789abcdef",
    }


def test_audit_bundle_dir_allows_clean_bundle_and_blocks_forbidden_assets(tmp_path: Path) -> None:
    bundle = tmp_path / "mtk6235-sidecar"
    (bundle / "_internal" / "unicorn" / "lib").mkdir(parents=True)
    (bundle / "mtk6235-sidecar").write_bytes(b"\x7fELF")
    (bundle / "sidecar.json").write_text("{}", encoding="utf-8")
    (bundle / "LICENSE").write_text("GPL-2.0-only", encoding="utf-8")
    (bundle / "_internal" / "unicorn" / "lib" / "libunicorn.so.2").write_bytes(b"\x7fELF")

    assert audit_bundle_dir(bundle) == []

    # Drop every forbidden asset class into clean copies and ensure detection
    forbidden_samples = [
        "emulator.toml",
        ".env",
        "ROM",
        "_internal/SECONDARY_ROM",
        "DEMAND_PAGING_ROM0",
        "foo.sym",
        "nand_fat.img",
        "sd_card.img",
        "backup.rar",
        "_internal/av/_core.abi3.so",
        "_internal/av.libs/libavcodec.so.63",
        "_internal/pygame/surface.cpython-313-x86_64-linux-gnu.so",
        "_internal/pygame_ce.libs/libSDL2-2.so.0",
        "_internal/PIL/_avif.cpython-313-x86_64-linux-gnu.so",
        "_internal/PIL/_imagingft.cpython-313-x86_64-linux-gnu.so",
        "_internal/unicorn/lib/libunicorn.a",
        "SOURCES/emulator.tar.gz",
    ]
    for rel in forbidden_samples:
        bad_dir = tmp_path / f"bad_{rel.replace('/', '_')}"
        bad_dir.mkdir(parents=True)
        target = bad_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"forbidden")
        hits = audit_bundle_dir(bad_dir)
        assert hits, f"Expected audit_bundle_dir to reject {rel}"


def test_pack_tar_zst_and_sha256sums_roundtrip(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle_src"
    (bundle / "nested").mkdir(parents=True)
    exe = bundle / "mtk6235-sidecar"
    exe.write_bytes(b"SIDECAR_EXE")
    os.chmod(exe, 0o755)
    (bundle / "sidecar.json").write_text('{"version":"0.2.0"}\n', encoding="utf-8")
    (bundle / "nested" / "data.bin").write_bytes(b"\x01\x02\x03\x04")

    archive = tmp_path / "out" / "mtk6235-sidecar-0.2.0-x86_64-unknown-linux-gnu.tar.zst"
    pack_tar_zst(bundle, archive, root_name="mtk6235-sidecar-0.2.0-x86_64-unknown-linux-gnu")
    assert archive.is_file() and archive.stat().st_size > 0

    sums = tmp_path / "out" / "SHA256SUMS"
    write_sha256sums([archive], sums)
    expected_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    raw_sums = sums.read_bytes()
    assert b"\r" not in raw_sums
    assert raw_sums == f"{expected_digest}  {archive.name}\n".encode("utf-8")

    # Decompress archive and verify layout matches root_name/...
    unpacked_tar = tmp_path / "unpacked.tar"
    zstd_res = subprocess.run(["zstd", "-d", "-q", "-f", str(archive), "-o", str(unpacked_tar)], check=False)
    if zstd_res.returncode != 0:
        pytest.skip("zstd CLI unavailable to decompress archive")
    with tarfile.open(unpacked_tar, "r") as tf:
        names = set(tf.getnames())
    assert "mtk6235-sidecar-0.2.0-x86_64-unknown-linux-gnu/sidecar.json" in names
    assert "mtk6235-sidecar-0.2.0-x86_64-unknown-linux-gnu/nested/data.bin" in names


def test_release_workflow_matrix_and_gates() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    wf_text = (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    spec_text = (repo_root / "packaging" / "sidecar.spec").read_text(encoding="utf-8")

    for triple in SUPPORTED_TARGET_TRIPLES:
        assert triple in wf_text, f"Missing target triple {triple} in release.yml"
    assert "fail-fast: false" in wf_text
    assert "uv sync --frozen --no-dev --extra packaging" in wf_text
    assert "SHA256SUMS" in wf_text
    assert "MTK6235_FIRMWARE_DIR: /nonexistent" in wf_text
    assert "unsigned" in wf_text.lower()
    assert "macos-14" not in wf_text
    assert "macos-15-intel" not in wf_text
    assert "macos-26" in wf_text
    assert "install-rosetta" in wf_text
    assert "arch -x86_64" in wf_text
    assert "cpython-3.13-macos-x86_64-none" in wf_text
    assert "actions/checkout@v7" in wf_text
    assert "actions/upload-artifact@v7" in wf_text
    assert "actions/download-artifact@v8" in wf_text
    assert "astral-sh/setup-uv@v10.4.2" in wf_text
    assert "softprops/action-gh-release@v3" in wf_text
    assert "shell: bash" in wf_text
    assert "PYINSTALLER_COMPILE_BOOTLOADER" in wf_text
    assert "--no-cfg" in wf_text
    assert "--no-binary-package pyinstaller" in wf_text
    assert "uv run --frozen --no-sync python packaging/build_sidecar.py" in wf_text
    assert "--unicorn-arch arm" in wf_text
    assert "unicorn-*.tar.gz" in wf_text

    # Ensure GPL-2.0-only exclusion of PyAV and slimming exclusions are encoded in sidecar.spec
    assert '"av"' in spec_text or "'av'" in spec_text
    assert '"pygame"' in spec_text or "'pygame'" in spec_text
    assert '"PIL._avif"' in spec_text
    assert '"PIL._imagingft"' in spec_text
    assert "MTK6235_UNICORN_LIB" in spec_text
    assert "unicorn" in spec_text


def _make_minimal_pe64(dll_characteristics: int) -> bytes:
    pe_offset = 0x80
    opt_size = 0xF0
    buf = bytearray(pe_offset + 24 + opt_size)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_offset)
    buf[pe_offset : pe_offset + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_offset + 20, opt_size)
    opt_offset = pe_offset + 24
    struct.pack_into("<H", buf, opt_offset, 0x20B)  # PE32+
    struct.pack_into("<H", buf, opt_offset + 70, dll_characteristics)
    return bytes(buf)


def test_verify_windows_pe_no_cfg_accepts_non_cfg_and_rejects_cfg(tmp_path: Path) -> None:
    clean_exe = tmp_path / "mtk6235-sidecar-nocfg.exe"
    clean_exe.write_bytes(_make_minimal_pe64(0x8160))
    assert read_pe_dll_characteristics(clean_exe) == 0x8160
    verify_windows_pe_no_cfg(clean_exe)

    cfg_exe = tmp_path / "mtk6235-sidecar-cfg.exe"
    cfg_exe.write_bytes(_make_minimal_pe64(0xC160))
    assert read_pe_dll_characteristics(cfg_exe) == 0xC160
    with pytest.raises(RuntimeError, match="Control Flow Guard"):
        verify_windows_pe_no_cfg(cfg_exe)

    bad_exe = tmp_path / "not-pe.exe"
    bad_exe.write_bytes(b"\x7fELF" + b"\x00" * 64)
    with pytest.raises(ValueError, match="Not a valid PE file"):
        verify_windows_pe_no_cfg(bad_exe)


def test_detect_unicorn_archs_from_lib_via_subprocess() -> None:
    import unicorn

    lib_dir = Path(unicorn.__file__).resolve().parent / "lib"
    lib_name = _build_sidecar.unicorn_library_filename(_build_sidecar.detect_target_triple())
    lib_path = lib_dir / lib_name
    if not lib_path.is_file():
        pytest.skip(f"Unicorn shared library not found at {lib_path}")
    archs = _build_sidecar.detect_unicorn_archs_from_lib(lib_path)
    assert "arm" in archs

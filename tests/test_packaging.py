from __future__ import annotations

import hashlib
import importlib.util
import os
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
        "version": "0.2.1",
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
    assert "uv sync --frozen" in wf_text
    assert "SHA256SUMS" in wf_text
    assert "MTK6235_FIRMWARE_DIR: /nonexistent" in wf_text
    assert "unsigned" in wf_text.lower()
    assert "macos-14" not in wf_text
    assert "macos-15" in wf_text
    assert "actions/checkout@v7" in wf_text
    assert "actions/upload-artifact@v7" in wf_text
    assert "actions/download-artifact@v8" in wf_text
    assert "astral-sh/setup-uv@v10.4.2" in wf_text
    assert "softprops/action-gh-release@v3" in wf_text
    assert "shell: bash" in wf_text

    # Ensure GPL-2.0-only exclusion of PyAV is encoded in sidecar.spec
    assert '"av"' in spec_text or "'av'" in spec_text
    assert "unicorn" in spec_text

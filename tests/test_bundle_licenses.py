# SPDX-License-Identifier: GPL-2.0-only
import hashlib
import tarfile
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
import bundle_licenses as notices


def test_sources_reject_wrong_hash_and_keep_existing_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("BBK_SOURCE_CACHE", str(cache))
    (cache / "lib.tar.gz").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        notices.copy_source("https://example.invalid/lib.tar.gz", "0" * 64, tmp_path / "lib.tar.gz")
    assert not (tmp_path / "lib.tar.gz").exists()
    assert (cache / "lib.tar.gz").read_bytes() == b"corrupt"


def test_pinned_cached_source(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("BBK_SOURCE_CACHE", str(cache))
    (cache / "lib.tar.gz").write_bytes(b"source")
    dest = tmp_path / "lib.tar.gz"
    notices.copy_source("https://example.invalid/lib.tar.gz", hashlib.sha256(b"source").hexdigest(), dest)
    assert dest.read_bytes() == b"source"


def test_missing_legal_files_block_packaging(tmp_path):
    with pytest.raises(ValueError, match="LICENSE"):
        notices.verify_bundle(tmp_path)


def test_verify_bundle_accepts_slim_layout_and_rejects_embedded_sources(tmp_path):
    for rel in (
        "LICENSE",
        "LICENSES/Python.txt",
        "LICENSES/unicorn/COPYING",
        "LICENSES/unicorn/COPYING.LIB",
        "LICENSES/unicorn/LICENSE",
        "THIRD-PARTY-NOTICES.md",
        "SOURCE.md",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok", encoding="utf-8")
    notices.verify_bundle(tmp_path)

    (tmp_path / "SOURCES").mkdir()
    with pytest.raises(ValueError, match="SOURCES"):
        notices.verify_bundle(tmp_path)


def test_check_native_files_blocks_stripped_pygame_and_pillow_bloat(tmp_path):
    clean = [
        tmp_path / "_internal/unicorn/lib/libunicorn.so.2",
        tmp_path / "_internal/PIL/_imaging.cpython-313-x86_64-linux-gnu.so",
    ]
    assert notices.check_native_files(clean) == []

    bad = [
        tmp_path / "_internal/pygame/surface.cpython-313-x86_64-linux-gnu.so",
        tmp_path / "_internal/pygame_ce.libs/libSDL2-2.so.0",
        tmp_path / "_internal/PIL/_avif.cpython-313-x86_64-linux-gnu.so",
        tmp_path / "_internal/pillow.libs/libavif-1234.so.16",
        tmp_path / "_internal/PIL/_imagingft.cpython-313-x86_64-linux-gnu.so",
        tmp_path / "_internal/pillow.libs/libharfbuzz-1234.so.0",
    ]
    violations = notices.check_native_files(bad)
    assert len(violations) == len(bad)


def test_source_archive_includes_rebuild_inputs_without_local_files(tmp_path):
    root = Path(__file__).resolve().parents[1]
    notices.archive_source(root, tmp_path / "source.tar.gz", "HEAD")
    with tarfile.open(tmp_path / "source.tar.gz") as archive:
        names = set(archive.getnames())
        assert {".gitignore", "uv.lock", "packaging/sidecar.spec", "packaging/bundle_licenses.py"} <= names
        assert not any(p.startswith(("data/", "firmware/")) or p == "emulator.toml" for p in names)

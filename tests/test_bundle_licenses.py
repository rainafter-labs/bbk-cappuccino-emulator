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


def test_reject_unknown_native_version(tmp_path):
    (tmp_path / "libmpg123.so.0").write_bytes(b"1.42.0\x00")
    with pytest.raises(ValueError, match="mpg123"):
        notices.native_sources([tmp_path / "libmpg123.so.0"])


def test_native_version_uses_library_contents(tmp_path):
    path = tmp_path / "libfluidsynth-abc.so.3.5.6"
    path.write_bytes(b"2.5.7\x00")
    assert "fluidsynth" in notices.native_sources([path])


def test_source_archive_includes_rebuild_inputs_without_local_files(tmp_path):
    root = Path(__file__).resolve().parents[1]
    notices.archive_source(root, tmp_path / "source.tar.gz", "HEAD")
    with tarfile.open(tmp_path / "source.tar.gz") as archive:
        names = set(archive.getnames())
        assert {".gitignore", "uv.lock", "packaging/sidecar.spec", "packaging/bundle_licenses.py"} <= names
        assert not any(p.startswith(("data/", "firmware/")) or p == "emulator.toml" for p in names)

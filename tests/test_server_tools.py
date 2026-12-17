from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from mtk6235.server.tools import run_tools_cli
from mtk6235.storage.disks import VirtualBlockDisk
from mtk6235.storage.fat16 import (
    SECTOR_SIZE,
    choose_fat16_spc,
    detect_fat16_geometry,
    export_fat16_tree,
    list_fat16_entries,
)


def _run_tool_json(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict[str, object]]:
    capsys.readouterr()
    rc = run_tools_cli(argv)
    captured = capsys.readouterr()
    return rc, json.loads(captured.out)


def test_sd_create_export_and_import_roundtrip_with_chinese_lfn(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_dir = tmp_path / "seed"
    (seed_dir / "音乐" / "华语").mkdir(parents=True)
    (seed_dir / "音乐" / "华语" / "卡布奇诺主题曲.mp3").write_bytes(b"MP3_SEED_DATA_" * 40)
    (seed_dir / "空目录").mkdir()
    (seed_dir / "notes.txt").write_bytes(b"hello-i518")

    sd_img = tmp_path / "sd_16m.img"
    rc, res_create = _run_tool_json(
        capsys,
        [
            "sd",
            "create",
            "--output",
            str(sd_img),
            "--size-mb",
            "16",
            "--from-dir",
            str(seed_dir),
            "--json",
        ],
    )
    assert rc == 0
    assert res_create["ok"] is True
    assert res_create["total_sectors"] == (16 * 1024 * 1024) // SECTOR_SIZE
    assert res_create["sectors_per_cluster"] == 4

    # Export full tree and verify exact roundtrip
    export_all = tmp_path / "export_all"
    rc, res_export = _run_tool_json(
        capsys,
        ["sd", "export", "--image", str(sd_img), "--output", str(export_all), "--json"],
    )
    assert rc == 0
    assert res_export["ok"] is True
    assert res_export["files"] == 2
    assert (export_all / "音乐" / "华语" / "卡布奇诺主题曲.mp3").read_bytes() == b"MP3_SEED_DATA_" * 40
    assert (export_all / "notes.txt").read_bytes() == b"hello-i518"
    assert (export_all / "空目录").is_dir()

    # Export single file by guest path
    export_one = tmp_path / "export_one"
    rc, res_one = _run_tool_json(
        capsys,
        [
            "sd",
            "export",
            "--image",
            str(sd_img),
            "--output",
            str(export_one),
            "--path",
            "音乐/华语/卡布奇诺主题曲.mp3",
            "--json",
        ],
    )
    assert rc == 0
    assert res_one["files"] == 1
    assert (export_one / "卡布奇诺主题曲.mp3").read_bytes() == b"MP3_SEED_DATA_" * 40

    # Import single file into nested subdir -> new output image, preserving existing contents & geometry
    new_song = tmp_path / "bonus_track.wav"
    new_song.write_bytes(b"RIFFWAVE_BONUS")
    sd_img_v2 = tmp_path / "sd_v2.img"
    rc, res_import1 = _run_tool_json(
        capsys,
        [
            "sd",
            "import",
            "--image",
            str(sd_img),
            "--source",
            str(new_song),
            "--dest",
            "音乐/",
            "--output",
            str(sd_img_v2),
            "--json",
        ],
    )
    assert rc == 0
    assert res_import1["ok"] is True
    assert res_import1["total_sectors"] == res_create["total_sectors"]
    assert res_import1["sectors_per_cluster"] == 4

    # In-place directory import onto sd_img_v2
    extra_dir = tmp_path / "extra_photos"
    extra_dir.mkdir()
    (extra_dir / "photo_01.jpg").write_bytes(b"\xff\xd8\xff\xe0JPEGDATA")
    rc, res_import2 = _run_tool_json(
        capsys,
        [
            "sd",
            "import",
            "--image",
            str(sd_img_v2),
            "--source",
            str(extra_dir),
            "--dest",
            "相册",
            "--json",
        ],
    )
    assert rc == 0
    assert res_import2["ok"] is True

    export_v2 = tmp_path / "export_v2"
    rc, res_export_v2 = _run_tool_json(
        capsys,
        ["sd", "export", "--image", str(sd_img_v2), "--output", str(export_v2), "--json"],
    )
    assert rc == 0
    assert (export_v2 / "音乐" / "华语" / "卡布奇诺主题曲.mp3").read_bytes() == b"MP3_SEED_DATA_" * 40
    assert (export_v2 / "音乐" / "bonus_track.wav").read_bytes() == b"RIFFWAVE_BONUS"
    assert (export_v2 / "相册" / "photo_01.jpg").read_bytes() == b"\xff\xd8\xff\xe0JPEGDATA"
    assert (export_v2 / "notes.txt").read_bytes() == b"hello-i518"

    with VirtualBlockDisk(sd_img_v2) as disk:
        geom = detect_fat16_geometry(disk)
        assert geom.sectors_per_cluster == 4
        entries = list_fat16_entries(disk, geom.part_lba, "音乐")
        assert {e["name"] for e in entries} == {"华语", "bonus_track.wav"}


def test_sd_import_preserves_existing_fat_attributes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mtk6235.storage.fat16 import (
        FAT_ATTR_DIRECTORY,
        FAT_ATTR_HIDDEN,
        FAT_ATTR_SYSTEM,
    )
    from mtk6235.storage.images import build_sd_fat_image

    seed = tmp_path / "seed"
    (seed / "@JAVA").mkdir(parents=True)
    (seed / "@JAVA" / "0.jar").write_bytes(b"JAR")
    (seed / "SAT").mkdir()
    (seed / "DeviceInfo.xml").write_bytes(b"<dev/>")

    sd_img = tmp_path / "sd.img"
    build_sd_fat_image(
        sd_img,
        extra_tree=seed,
        fat_attrs={
            "@java": FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM,
            "sat": FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN,
            "deviceinfo.xml": FAT_ATTR_HIDDEN,
        },
        total_sectors=40_000,
        sectors_per_cluster=4,
    )

    new_file = tmp_path / "readme.txt"
    new_file.write_bytes(b"hello")
    rc, res = _run_tool_json(
        capsys,
        ["sd", "import", "--image", str(sd_img), "--source", str(new_file), "--json"],
    )
    assert rc == 0
    assert res["ok"] is True

    with VirtualBlockDisk(sd_img) as disk:
        geom = detect_fat16_geometry(disk)
        root = {e["name"]: e for e in list_fat16_entries(disk, geom.part_lba)}
        assert root["@JAVA"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM)
        assert root["SAT"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN)
        assert root["DeviceInfo.xml"]["attr"] == FAT_ATTR_HIDDEN
        assert root["readme.txt"]["hidden"] is False


def test_sd_tools_reject_path_traversal_and_malformed_fat_entries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "legit.txt").write_bytes(b"ok")
    sd_img = tmp_path / "sd.img"
    rc, _ = _run_tool_json(
        capsys,
        ["sd", "create", "--output", str(sd_img), "--size-mb", "16", "--from-dir", str(seed_dir)],
    )
    assert rc == 0

    host_file = tmp_path / "inject.txt"
    host_file.write_bytes(b"payload")
    for bad_dest in ("../escape", "/abs/path", "C:/drive", "sub/../escape"):
        rc, err = _run_tool_json(
            capsys,
            ["sd", "import", "--image", str(sd_img), "--source", str(host_file), "--dest", bad_dest],
        )
        assert rc == 1
        assert err["ok"] is False

    # Construct a malformed FAT16 image containing a crafted LFN '../evil.txt' entry
    raw = bytearray(sd_img.read_bytes())
    geom = detect_fat16_geometry(raw)
    root_off = geom.root_lba * SECTOR_SIZE
    evil_lfn = "../evil.txt"
    u16 = (evil_lfn.encode("utf-16le") + b"\x00\x00").ljust(26, b"\xff")
    lfn_entry = (
        struct.pack("<B", 0x41)
        + u16[0:10]
        + struct.pack("<BBB", 0x0F, 0x00, raw[root_off + 32 + 13])
        + u16[10:22]
        + struct.pack("<H", 0)
        + u16[22:26]
    )
    raw[root_off : root_off + 32] = lfn_entry

    export_parent = tmp_path / "parent"
    export_target = export_parent / "sandbox"
    with pytest.raises(ValueError):
        export_fat16_tree(raw, geom.part_lba, export_target)
    assert not (export_parent / "evil.txt").exists()


def test_choose_fat16_spc_validation() -> None:
    assert choose_fat16_spc(655_360) == 16
    assert choose_fat16_spc(32_768) == 4
    with pytest.raises(ValueError):
        choose_fat16_spc(32_768, preferred=16)


def test_firmware_probe_synthetic_valid_and_invalid_cases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fw_dir = tmp_path / "fw"
    fw_dir.mkdir()
    rom_bytes = b"ROM_DATA_" * 16
    sec_bytes = b"SEC_DATA_" * 8
    dp0_bytes = b"DP0_DATA_" * 32
    sym_text = (
        "0x00000000 A INT_Initialize\n"
        "0x00100000 T MMI_task\n"
        "0x00200000 T EntryIdleScreen\n"
    )
    (fw_dir / "ROM").write_bytes(rom_bytes)
    (fw_dir / "SECONDARY_ROM").write_bytes(sec_bytes)
    (fw_dir / "DEMAND_PAGING_ROM0").write_bytes(dp0_bytes)
    (fw_dir / "bbk.sym").write_text(sym_text, encoding="utf-8")
    (fw_dir / "factory.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    (fw_dir / "config").mkdir()
    (fw_dir / "config" / "Resource.irf").write_bytes(b"IRF")

    rc, res = _run_tool_json(capsys, ["firmware", "probe", "--firmware", str(fw_dir), "--no-config", "--json"])
    assert rc == 0
    assert res["ok"] is True
    assert res["images"]["rom"]["bytes"] == len(rom_bytes)  # type: ignore[index]
    assert res["images"]["rom"]["sha256"] == hashlib.sha256(rom_bytes).hexdigest()  # type: ignore[index]
    assert res["images"]["symbols"]["count"] == 3  # type: ignore[index]
    assert res["milestones"]["EntryIdleScreen"] == "0x00200000"  # type: ignore[index]
    assert res["milestones"]["IdleTask"] is None  # type: ignore[index]
    assert res["factory_archive"] == str(fw_dir / "factory.zip")
    assert res["factory_config_dir"] == str(fw_dir / "config")

    # Empty ROM must be explicitly rejected
    (fw_dir / "ROM").write_bytes(b"")
    rc_empty, err_empty = _run_tool_json(
        capsys, ["firmware", "probe", "--firmware", str(fw_dir), "--no-config"]
    )
    assert rc_empty == 1
    assert err_empty["ok"] is False
    assert "empty" in str(err_empty["error"]).lower()

    # Oversized ROM overlapping SECONDARY_ROM offset (0x0051BB44) must fail explicitly
    with open(fw_dir / "ROM", "wb") as f:
        f.truncate(0x0051BB45)
    rc_overlap, err_overlap = _run_tool_json(
        capsys, ["firmware", "probe", "--firmware", str(fw_dir), "--no-config"]
    )
    assert rc_overlap == 1
    assert err_overlap["ok"] is False
    assert "overlaps" in str(err_overlap["error"]).lower()


def test_sidecar_tools_cli_help_subcommands() -> None:
    for sub_args in (["sd", "--help"], ["firmware", "probe", "--help"], ["selftest", "--help"]):
        proc = subprocess.run(
            [sys.executable, "-m", "mtk6235.server", *sub_args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_sidecar_selftest_exercises_unicorn_bkpt_and_reports_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, res = _run_tool_json(capsys, ["selftest", "--json"])
    assert rc == 0
    assert res["ok"] is True
    assert res["op"] == "selftest"
    assert res["unicorn_bkpt_trap"] is True
    assert res["r0"] == 43
    assert res["windows_cfg_enabled"] is False

    proc = subprocess.run(
        [sys.executable, "-m", "mtk6235.server", "selftest", "--json"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_res = json.loads(proc.stdout.strip())
    assert cli_res["ok"] is True
    assert cli_res["unicorn_bkpt_trap"] is True

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

import pytest

from mtk6235.firmware import resolve_factory_archive
from mtk6235.hle.storage_fdm5 import SECTOR_SIZE, VirtualBlockDisk, VirtualNandDisk
from mtk6235.storage.mkdisk import build_nand_fat_image, build_sd_fat_image, read_fat16_file_from_disk


def _parse_fat_entries(raw: bytes) -> dict[str, tuple[int, int, int]]:
    """Return {name: (attr, first_cluster, size)} for non-deleted FAT directory entries."""
    entries: dict[str, tuple[int, int, int]] = {}
    lfn_parts: list[tuple[int, bytes]] = []
    for off in range(0, len(raw), 32):
        ent = raw[off : off + 32]
        if len(ent) < 32 or ent[0] == 0x00:
            break
        if ent[0] == 0xE5:
            lfn_parts.clear()
            continue
        attr = ent[11]
        if attr == 0x0F:
            seq = ent[0] & 0x1F
            part = ent[1:11] + ent[14:26] + ent[28:32]
            lfn_parts.append((seq, part))
            continue
        if attr & 0x08:  # volume label
            lfn_parts.clear()
            continue
        sfn_stem = ent[0:8].decode("ascii", errors="ignore").rstrip()
        sfn_ext = ent[8:11].decode("ascii", errors="ignore").rstrip()
        sfn = f"{sfn_stem}.{sfn_ext}" if sfn_ext else sfn_stem
        first_cluster, size = struct.unpack_from("<HI", ent, 26)
        if lfn_parts:
            ordered = b"".join(p for _, p in sorted(lfn_parts, key=lambda x: x[0]))
            u16 = ordered.split(b"\x00\x00", 1)[0]
            if len(u16) % 2:
                u16 += b"\x00"
            name = u16.decode("utf-16le", errors="ignore")
            lfn_parts.clear()
        else:
            name = sfn
        entries[name] = (attr, first_cluster, size)
    return entries


def test_build_nand_fat_image_and_virtual_disk(tmp_path: Path, firmware_dir: Path) -> None:
    img_path = tmp_path / "test_nand.img"
    rar_path = resolve_factory_archive(firmware_dir)
    assert rar_path is not None
    total_sectors = build_nand_fat_image(img_path, rar_path=rar_path)
    assert total_sectors == 65536 + 65536

    disk = VirtualNandDisk(img_path)
    assert disk.total_sectors == total_sectors

    # Check MBR partition entries
    mbr = disk.read_sectors(0, 1)
    assert mbr is not None and mbr[510:512] == b"\x55\xAA"
    p1_type, p1_lba, p1_secs = mbr[0x1BE + 4], *struct.unpack_from("<II", mbr, 0x1BE + 8)
    p2_type, p2_lba, p2_secs = mbr[0x1CE + 4], *struct.unpack_from("<II", mbr, 0x1CE + 8)
    assert p1_type == 0x04 and p1_lba == 63 and p1_secs == 65473
    assert p2_type == 0x06 and p2_lba == 65536 and p2_secs == 65536

    # Check Partition 1 & Partition 2 BPB + root directory contents
    for part_lba in (p1_lba, p2_lba):
        bpb = disk.read_sectors(part_lba, 1)
        assert bpb is not None
        assert bpb[54:62] == b"FAT16   "
        bps, spc, rsv, nfats, root_ents, _, _, fat_secs = struct.unpack_from("<HBHBHHBH", bpb, 11)
        assert bps == SECTOR_SIZE and spc == 4
        root_lba = part_lba + rsv + nfats * fat_secs
        root_secs = (root_ents * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE
        root_raw = disk.read_sectors(root_lba, root_secs)
        assert root_raw is not None
        entries = _parse_fat_entries(root_raw)
        assert {"@Java", "@hwp", "POWERONOFF.mp4", "Resource.irf", "test.txt"}.issubset(entries.keys())

        # Follow @Java subdirectory cluster chain and verify ENCRKEY + jars exist inside
        java_attr, java_cluster, _ = entries["@Java"]
        assert java_attr & 0x10
        fat1_raw = disk.read_sectors(part_lba + rsv, fat_secs)
        assert fat1_raw is not None
        fat16 = struct.unpack(f"<{len(fat1_raw) // 2}H", fat1_raw)
        data_lba = root_lba + root_secs
        java_buf = bytearray()
        cur = java_cluster
        while 2 <= cur < 0xFFF8:
            sec = disk.read_sectors(data_lba + (cur - 2) * spc, spc)
            assert sec is not None
            java_buf.extend(sec)
            cur = fat16[cur]
        java_entries = _parse_fat_entries(bytes(java_buf))
        assert {".", "..", "ENCRKEY", "0.jar"}.issubset(java_entries.keys())

    # Check VirtualNandDisk write/read round-trip on an unused sector
    scratch_sector = 10
    payload = b"BBKI518B" * 64
    assert disk.write_sectors(scratch_sector, 1, payload)
    assert disk.read_sectors(scratch_sector, 1) == payload
    assert disk.read_sectors(total_sectors, 1) is None


def test_sd_fat_image_and_guest_file_reader(tmp_path: Path) -> None:
    sd_src = tmp_path / "sd_src"
    (sd_src / "系统文件" / "Englishto").mkdir(parents=True)
    p1 = b"DZD_DIALOGUE_PAYLOAD_" + bytes(range(64))
    p2 = b"PHONENUM_QUERY_DATA_" * 16
    (sd_src / "系统文件" / "Englishto" / "1在餐厅中（1）.dzd").write_bytes(p1)
    (sd_src / "系统文件" / "PhoneNumberQuery.dat").write_bytes(p2)

    sd_img = tmp_path / "sd.img"
    total_secs = build_sd_fat_image(
        sd_img,
        pack_dir=None,
        extra_tree=sd_src,
        total_sectors=40_000,
        sectors_per_cluster=4,
    )
    assert total_secs == 40_000

    with VirtualBlockDisk(sd_img) as sd:
        assert read_fat16_file_from_disk(sd, 63, r"系统文件\Englishto\1在餐厅中（1）.dzd") == p1
        assert read_fat16_file_from_disk(sd, 63, "系统文件/PhoneNumberQuery.dat") == p2
        assert read_fat16_file_from_disk(sd, 63, "系统文件/missing.bin") is None

        buf = b"SDTEST01" * 64
        assert sd.write_sectors(12, 1, buf)
        assert sd.read_sectors(12, 1) == buf
        sd.flush()


def test_build_nand_from_config_dir_and_zip_and_custom_sd_mappings(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "extracted_cfg"
    (cfg_dir / "@Java").mkdir(parents=True)
    (cfg_dir / "@Java" / "ENCRKEY").write_bytes(b"KEY123")
    (cfg_dir / "Resource.irf").write_bytes(b"IRF_PAYLOAD")

    nand_from_dir = tmp_path / "dir_nand.img"
    build_nand_fat_image(nand_from_dir, config_dir=cfg_dir)
    with VirtualNandDisk(nand_from_dir) as d1:
        assert read_fat16_file_from_disk(d1, 63, "@Java/ENCRKEY") == b"KEY123"
        assert read_fat16_file_from_disk(d1, 65536, "Resource.irf") == b"IRF_PAYLOAD"
        assert read_fat16_file_from_disk(d1, 65536, "test.txt") == b"BBK_FACTORY_DATA_OK\n"
        from mtk6235.storage.fat16 import FAT_ATTR_DIRECTORY, FAT_ATTR_HIDDEN, FAT_ATTR_SYSTEM, list_fat16_entries

        nand_root = {e["name"]: e for e in list_fat16_entries(d1, 63)}
        assert nand_root["@Java"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM)

    zip_path = tmp_path / "factory.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("config/@Java/0.jar", b"JAR_DATA")
        zf.writestr("config/systemring.dat", b"RING")
    nand_from_zip = tmp_path / "zip_nand.img"
    build_nand_fat_image(nand_from_zip, archive_path=zip_path)
    with VirtualNandDisk(nand_from_zip) as d2:
        assert read_fat16_file_from_disk(d2, 63, "@Java/0.jar") == b"JAR_DATA"
        assert read_fat16_file_from_disk(d2, 65536, "systemring.dat") == b"RING"

    pack_dir = tmp_path / "custom_pack"
    (pack_dir / "src_music").mkdir(parents=True)
    (pack_dir / "src_music" / "song.mp3").write_bytes(b"MP3BYTES")
    sd_img = tmp_path / "mapped_sd.img"
    build_sd_fat_image(
        sd_img,
        pack_dir=pack_dir,
        pack_mappings={"src_music": "音乐"},
        total_sectors=40_000,
        sectors_per_cluster=4,
    )
    with VirtualBlockDisk(sd_img) as sd:
        assert read_fat16_file_from_disk(sd, 63, "音乐/song.mp3") == b"MP3BYTES"


def test_sd_host_dir_pack_and_bidirectional_sync(tmp_path: Path) -> None:
    from mtk6235.storage.sd_sync import (
        _choose_sd_geometry,
        pack_host_dir_to_sd_image,
        sync_sd_image_to_host_dir,
    )

    host_dir = tmp_path / "sd_folder"
    (host_dir / "音乐").mkdir(parents=True)
    (host_dir / "音乐" / "hello.mp3").write_bytes(b"ORIGINAL_MP3")
    (host_dir / "OldDir").mkdir()
    (host_dir / "OldDir" / "drop.txt").write_bytes(b"WILL_DELETE")
    (host_dir / ".hidden_keep").write_bytes(b"PROTECTED_DOTFILE")
    (host_dir / "OldDir" / ".DS_Store").write_bytes(b"PROTECTED_NESTED")

    work_img = tmp_path / "cache" / "work_sd.img"
    state = pack_host_dir_to_sd_image(host_dir, work_img, min_total_sectors=40_000, preferred_spc=4)
    assert work_img.is_file()

    with VirtualBlockDisk(work_img) as disk:
        assert disk.dirty is False
        assert read_fat16_file_from_disk(disk, 63, "音乐/hello.mp3") == b"ORIGINAL_MP3"
        assert read_fat16_file_from_disk(disk, 63, "OldDir/drop.txt") == b"WILL_DELETE"
        # 隐藏文件不应被打包进 FAT16 镜像。
        assert read_fat16_file_from_disk(disk, 63, ".hidden_keep") is None

    # 模拟手机侧在 SD 镜像中：新增照片、修改音乐、删除 OldDir/drop.txt。
    guest_stage = tmp_path / "guest_stage"
    (guest_stage / "音乐").mkdir(parents=True)
    (guest_stage / "音乐" / "hello.mp3").write_bytes(b"UPDATED_MP3_DATA")
    (guest_stage / "Photos").mkdir()
    (guest_stage / "Photos" / "IMG0001.JPG").write_bytes(b"\xff\xd8\xff\xd9")
    build_sd_fat_image(work_img, extra_tree=guest_stage, total_sectors=40_000, sectors_per_cluster=4)

    with VirtualBlockDisk(work_img) as disk:
        # 写入扇区后必须置位 dirty。
        sec0 = disk.read_sectors(0, 1)
        assert sec0 is not None
        assert disk.write_sectors(0, 1, sec0) is True
        assert disk.dirty is True

        stats = sync_sd_image_to_host_dir(disk, state)
        assert stats["written"] == 2
        assert stats["deleted_files"] == 1

    assert (host_dir / "音乐" / "hello.mp3").read_bytes() == b"UPDATED_MP3_DATA"
    assert (host_dir / "Photos" / "IMG0001.JPG").read_bytes() == b"\xff\xd8\xff\xd9"
    assert not (host_dir / "OldDir" / "drop.txt").exists()
    # 隐藏文件及其所在的非空父目录必须受到保护。
    assert (host_dir / ".hidden_keep").read_bytes() == b"PROTECTED_DOTFILE"
    assert (host_dir / "OldDir" / ".DS_Store").read_bytes() == b"PROTECTED_NESTED"

    # 验证大容量自动扩容与超限拒绝。
    total_secs, spc = _choose_sd_geometry(600 * 1024 * 1024)
    assert total_secs > 655_360
    assert spc in (32, 64)
    with pytest.raises(ValueError, match="FAT16B"):
        _choose_sd_geometry(2_100 * 1024 * 1024)


def test_sd_host_dir_preserves_fat_hidden_and_system_attributes(tmp_path: Path) -> None:
    import sys

    from mtk6235.storage.fat16 import (
        FAT_ATTR_ARCHIVE,
        FAT_ATTR_DIRECTORY,
        FAT_ATTR_HIDDEN,
        FAT_ATTR_READ_ONLY,
        FAT_ATTR_SYSTEM,
        detect_fat16_geometry,
        list_fat16_entries,
    )
    from mtk6235.storage.sd_sync import (
        FAT_ATTRS_METADATA_FILENAME,
        pack_host_dir_to_sd_image,
        sync_sd_image_to_host_dir,
    )

    # 1. 历史已被“洗白”的宿主机目录（无 .bbk-fat-attrs.json）：打包时应自动兜底恢复已知隐藏属性。
    host_dir = tmp_path / "legacy_sd"
    (host_dir / "@CIDB").mkdir(parents=True)
    (host_dir / "@CIDB" / "CIDB").write_bytes(b"CIDB_DATA")
    (host_dir / "@JAVA").mkdir()
    (host_dir / "@Playlists").mkdir()
    (host_dir / "@Playlists" / "audio_play_list.lis").write_bytes(b"LIST")
    (host_dir / "我的音乐").mkdir()
    (host_dir / "我的音乐" / "song.mp3").write_bytes(b"MP3")
    (host_dir / "DeviceInfo.xml").write_bytes(b"<dev/>")
    (host_dir / "MobileInfo.Ini").write_bytes(b"[info]")
    if sys.platform.startswith("linux"):
        (host_dir / ".hidden").write_text("user_custom_hidden\n", encoding="utf-8")

    work_img = tmp_path / "cache" / "work_sd.img"
    state = pack_host_dir_to_sd_image(host_dir, work_img, min_total_sectors=40_000, preferred_spc=4)
    with VirtualBlockDisk(work_img) as disk:
        geom = detect_fat16_geometry(disk)
        root_entries = {e["name"]: e for e in list_fat16_entries(disk, geom.part_lba)}
        assert root_entries["@CIDB"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN)
        assert root_entries["@JAVA"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM)
        assert root_entries["@Playlists"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN)
        assert root_entries["DeviceInfo.xml"]["attr"] == FAT_ATTR_HIDDEN
        assert root_entries["MobileInfo.Ini"]["attr"] == FAT_ATTR_HIDDEN
        assert root_entries["我的音乐"]["attr"] == FAT_ATTR_DIRECTORY
        assert FAT_ATTRS_METADATA_FILENAME not in root_entries

    # 2. 模拟手机运行期创建任意非 @ 隐藏目录（如 SAT）与只读/隐藏嵌套文件，同时把 @CIDB 显式取消隐藏。
    guest_stage = tmp_path / "guest_stage"
    (guest_stage / "@CIDB").mkdir(parents=True)
    (guest_stage / "@CIDB" / "CIDB").write_bytes(b"CIDB_DATA")
    (guest_stage / "@JAVA").mkdir()
    (guest_stage / "@Playlists").mkdir()
    (guest_stage / "@Playlists" / "audio_play_list.lis").write_bytes(b"LIST_V2")
    (guest_stage / "SAT").mkdir()
    (guest_stage / "SAT" / "secret.bin").write_bytes(b"SEC")
    (guest_stage / "我的音乐").mkdir()
    (guest_stage / "我的音乐" / "song.mp3").write_bytes(b"MP3")
    (guest_stage / "DeviceInfo.xml").write_bytes(b"<dev/>")
    (guest_stage / "MobileInfo.Ini").write_bytes(b"[info]")

    custom_attrs = {
        "@cidb": FAT_ATTR_DIRECTORY,  # 显式取消隐藏，后续重打包不得再被兜底规则重新隐藏
        "@java": FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM,
        "@playlists": FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN,
        "@playlists/audio_play_list.lis": FAT_ATTR_ARCHIVE | FAT_ATTR_HIDDEN,
        "sat": FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN,
        "sat/secret.bin": FAT_ATTR_READ_ONLY | FAT_ATTR_HIDDEN,
        "deviceinfo.xml": FAT_ATTR_HIDDEN,
        "mobileinfo.ini": FAT_ATTR_HIDDEN,
    }
    build_sd_fat_image(
        work_img,
        extra_tree=guest_stage,
        fat_attrs=custom_attrs,
        total_sectors=40_000,
        sectors_per_cluster=4,
    )

    with VirtualBlockDisk(work_img) as disk:
        sec0 = disk.read_sectors(0, 1)
        assert sec0 is not None
        assert disk.write_sectors(0, 1, sec0) is True
        sync_sd_image_to_host_dir(disk, state)

    assert (host_dir / FAT_ATTRS_METADATA_FILENAME).is_file()
    if sys.platform.startswith("linux"):
        hidden_lines = (host_dir / ".hidden").read_text(encoding="utf-8").splitlines()
        assert "user_custom_hidden" in hidden_lines
        assert "@JAVA" in hidden_lines
        assert "@Playlists" in hidden_lines
        assert "SAT" in hidden_lines
        assert "DeviceInfo.xml" in hidden_lines
        assert "MobileInfo.Ini" in hidden_lines
        assert "@CIDB" not in hidden_lines

    # 3. 再次开机打包：必须精确还原所有 FAT16 属性，且不得将元数据文件或 .hidden 打包进镜像。
    work_img2 = tmp_path / "cache" / "work_sd_2.img"
    state2 = pack_host_dir_to_sd_image(host_dir, work_img2, min_total_sectors=40_000, preferred_spc=4)
    with VirtualBlockDisk(work_img2) as disk:
        geom = detect_fat16_geometry(disk)
        root_entries = {e["name"]: e for e in list_fat16_entries(disk, geom.part_lba)}
        assert root_entries["@CIDB"]["attr"] == FAT_ATTR_DIRECTORY
        assert root_entries["@JAVA"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN | FAT_ATTR_SYSTEM)
        assert root_entries["@Playlists"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN)
        assert root_entries["SAT"]["attr"] == (FAT_ATTR_DIRECTORY | FAT_ATTR_HIDDEN)
        assert root_entries["DeviceInfo.xml"]["attr"] == FAT_ATTR_HIDDEN
        assert root_entries["MobileInfo.Ini"]["attr"] == FAT_ATTR_HIDDEN
        assert FAT_ATTRS_METADATA_FILENAME not in root_entries
        assert ".hidden" not in root_entries

        pl_entries = {e["name"]: e for e in list_fat16_entries(disk, geom.part_lba, "@Playlists")}
        assert pl_entries["audio_play_list.lis"]["attr"] == (FAT_ATTR_ARCHIVE | FAT_ATTR_HIDDEN)
        sat_entries = {e["name"]: e for e in list_fat16_entries(disk, geom.part_lba, "SAT")}
        assert sat_entries["secret.bin"]["attr"] == (FAT_ATTR_READ_ONLY | FAT_ATTR_HIDDEN)

    # 4. 模拟手机删除整个 SAT 隐藏目录：宿主机清理时应先移走托管的 .hidden 并成功 rmdir SAT。
    guest_stage2 = tmp_path / "guest_stage2"
    (guest_stage2 / "我的音乐").mkdir(parents=True)
    (guest_stage2 / "我的音乐" / "song.mp3").write_bytes(b"MP3")
    build_sd_fat_image(work_img2, extra_tree=guest_stage2, total_sectors=40_000, sectors_per_cluster=4)
    with VirtualBlockDisk(work_img2) as disk:
        sec0 = disk.read_sectors(0, 1)
        assert sec0 is not None
        assert disk.write_sectors(0, 1, sec0) is True
        sync_sd_image_to_host_dir(disk, state2)

    assert not (host_dir / "SAT").exists()
    assert not (host_dir / FAT_ATTRS_METADATA_FILENAME).exists()
    if sys.platform.startswith("linux"):
        hidden_lines_after = (host_dir / ".hidden").read_text(encoding="utf-8").splitlines()
        assert hidden_lines_after == ["user_custom_hidden"]

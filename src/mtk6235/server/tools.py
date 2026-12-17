"""Offline SD image management and firmware validation CLI tools (`sd`, `firmware probe`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..config.loader import load_config
from ..firmware.loader import load_firmware_images, resolve_factory_archive, resolve_factory_config_dir
from ..firmware.symbols import SymbolTable
from ..platform import ensure_unicorn_windows_cfg_compatible, is_windows_cfg_enabled
from ..storage.disks import VirtualBlockDisk
from ..storage.fat16 import (
    SECTOR_SIZE,
    _split_guest_rel_path,
    _validate_guest_entry_name,
    choose_fat16_spc,
    detect_fat16_geometry,
    export_fat16_tree,
)
from ..storage.images import build_sd_fat_image

_MILESTONE_PROBE_SYMBOLS = ("INT_Initialize", "MMI_task", "IdleTask", "EntryIdleScreen")


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cmd_sd_create(args: argparse.Namespace) -> int:
    out_path = Path(args.output).expanduser()
    if args.total_sectors is not None:
        total_sectors = int(args.total_sectors)
    else:
        size_mb = int(args.size_mb if args.size_mb is not None else 320)
        if size_mb <= 0:
            raise ValueError(f"--size-mb must be positive, got {size_mb}")
        total_sectors = (size_mb * 1024 * 1024) // SECTOR_SIZE

    spc = choose_fat16_spc(
        total_sectors,
        part_lba=63,
        preferred=int(args.sectors_per_cluster) if args.sectors_per_cluster is not None else None,
    )

    from_dir = Path(args.from_dir).expanduser() if args.from_dir else None
    if from_dir is not None and not from_dir.is_dir():
        raise FileNotFoundError(f"Source directory not found: {from_dir}")

    pack_dir = Path(args.pack_dir).expanduser() if args.pack_dir else None
    if pack_dir is not None and not pack_dir.is_dir():
        raise FileNotFoundError(f"Pack directory not found: {pack_dir}")

    written_sectors = build_sd_fat_image(
        out_path,
        pack_dir=pack_dir,
        extra_tree=from_dir,
        total_sectors=total_sectors,
        sectors_per_cluster=spc,
    )
    _emit_json(
        {
            "ok": True,
            "op": "sd.create",
            "output": str(out_path),
            "total_sectors": written_sectors,
            "sectors_per_cluster": spc,
            "bytes": out_path.stat().st_size,
        }
    )
    return 0


def _cmd_sd_export(args: argparse.Namespace) -> int:
    image_path = Path(args.image).expanduser()
    if not image_path.is_file():
        raise FileNotFoundError(f"SD image not found: {image_path}")
    out_dir = Path(args.output).expanduser()
    rel_path = args.path or ""

    with VirtualBlockDisk(image_path) as disk:
        geom = detect_fat16_geometry(disk)
        stats = export_fat16_tree(disk, geom.part_lba, out_dir, rel_path=rel_path)

    _emit_json(
        {
            "ok": True,
            "op": "sd.export",
            "image": str(image_path),
            "output": str(out_dir),
            "path": rel_path,
            "part_lba": geom.part_lba,
            **stats,
        }
    )
    return 0


def _cmd_sd_import(args: argparse.Namespace) -> int:
    image_path = Path(args.image).expanduser()
    if not image_path.is_file():
        raise FileNotFoundError(f"SD image not found: {image_path}")
    source_path = Path(args.source).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f"Import source not found: {source_path}")

    out_path = Path(args.output).expanduser() if args.output else image_path
    dest_raw = args.dest or ""
    dest_parts = _split_guest_rel_path(dest_raw)

    with tempfile.TemporaryDirectory() as td:
        staging = Path(td) / "staging"
        preserved_attrs: dict[str, int] = {}
        with VirtualBlockDisk(image_path) as disk:
            orig_total_sectors = disk.total_sectors
            geom = detect_fat16_geometry(disk)
            export_fat16_tree(disk, geom.part_lba, staging, attrs_out=preserved_attrs)

        staging_resolved = staging.resolve()
        dest_base = staging.joinpath(*dest_parts) if dest_parts else staging
        if not dest_base.resolve().is_relative_to(staging_resolved):
            raise ValueError(f"Unsafe guest destination path rejected: {dest_raw!r}")

        if source_path.is_file():
            _validate_guest_entry_name(source_path.name)
            if not dest_parts:
                dst_file = staging / source_path.name
            elif dest_raw.endswith(("/", "\\")) or dest_base.is_dir():
                dst_file = dest_base / source_path.name
            else:
                dst_file = dest_base
            if not dst_file.resolve().is_relative_to(staging_resolved):
                raise ValueError(f"Unsafe destination file path rejected: {dst_file}")
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, dst_file)
        elif source_path.is_dir():
            dest_base.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source_path, dest_base, dirs_exist_ok=True)
        else:
            raise ValueError(f"Unsupported source path type: {source_path}")

        try:
            target_spc = choose_fat16_spc(
                orig_total_sectors,
                part_lba=63,
                preferred=geom.sectors_per_cluster,
            )
        except ValueError:
            target_spc = choose_fat16_spc(orig_total_sectors, part_lba=63)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, prefix=".tmp_sd_", suffix=".img")
        os.close(fd)
        tmp_img = Path(tmp_name)
        try:
            build_sd_fat_image(
                tmp_img,
                pack_dir=None,
                extra_tree=staging,
                fat_attrs=preserved_attrs,
                total_sectors=orig_total_sectors,
                sectors_per_cluster=target_spc,
            )
            os.replace(tmp_img, out_path)
        finally:
            if tmp_img.exists():
                tmp_img.unlink(missing_ok=True)

    _emit_json(
        {
            "ok": True,
            "op": "sd.import",
            "image": str(image_path),
            "output": str(out_path),
            "total_sectors": orig_total_sectors,
            "sectors_per_cluster": target_spc,
            "bytes": out_path.stat().st_size,
        }
    )
    return 0


def _cmd_firmware_probe(args: argparse.Namespace) -> int:
    cli_overrides: dict[str, Any] = {}
    if args.firmware is not None:
        cli_overrides["firmware"] = args.firmware

    cfg = load_config(
        config_path=args.config,
        cli_overrides=cli_overrides,
        search_default_files=not args.no_config,
    )
    if args.rom is not None:
        cfg.firmware.rom = args.rom
    if args.secondary_rom is not None:
        cfg.firmware.secondary_rom = args.secondary_rom
    if args.demand_paging_rom is not None:
        cfg.firmware.demand_paging_rom = args.demand_paging_rom
    if args.symbols is not None:
        cfg.firmware.symbols = args.symbols

    loaded = load_firmware_images(cfg.firmware)
    sym_table = SymbolTable.from_file(loaded.symbols_path)
    sym_bytes = loaded.symbols_path.read_bytes()
    archive_path = resolve_factory_archive(loaded.firmware_dir)
    config_dir = resolve_factory_config_dir(loaded.firmware_dir)

    milestones = {
        name: (f"0x{addr:08x}" if (addr := sym_table.get(name)) is not None else None)
        for name in _MILESTONE_PROBE_SYMBOLS
    }
    _emit_json(
        {
            "ok": True,
            "op": "firmware.probe",
            "firmware_dir": str(loaded.firmware_dir),
            "secondary_rom_offset": f"0x{loaded.secondary_rom_offset:08x}",
            "ram_size": loaded.ram_size,
            "demand_paging_size": loaded.demand_paging_size,
            "images": {
                "rom": {
                    "name": cfg.firmware.rom,
                    "bytes": len(loaded.rom),
                    "sha256": _sha256_bytes(loaded.rom),
                },
                "secondary_rom": {
                    "name": cfg.firmware.secondary_rom,
                    "bytes": len(loaded.secondary_rom),
                    "sha256": _sha256_bytes(loaded.secondary_rom),
                },
                "demand_paging_rom0": {
                    "name": cfg.firmware.demand_paging_rom,
                    "bytes": len(loaded.demand_paging_rom0),
                    "sha256": _sha256_bytes(loaded.demand_paging_rom0),
                },
                "symbols": {
                    "name": loaded.symbols_path.name,
                    "bytes": len(sym_bytes),
                    "sha256": _sha256_bytes(sym_bytes),
                    "count": len(sym_table),
                },
            },
            "factory_archive": str(archive_path) if archive_path is not None else None,
            "factory_config_dir": str(config_dir) if config_dir is not None else None,
            "milestones": milestones,
        }
    )
    return 0


def _cmd_selftest(_args: argparse.Namespace) -> int:
    """不依赖私有固件，自检 Windows CFG 状态及 Unicorn ARM926 BKPT/emu_stop 控制流退出路径。"""
    ensure_unicorn_windows_cfg_compatible()

    from unicorn import UC_ARCH_ARM, UC_HOOK_INTR, UC_MODE_ARM, Uc
    from unicorn.arm_const import UC_ARM_REG_R0, UC_CPU_ARM_926

    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.ctl_set_cpu_model(UC_CPU_ARM_926)
    base = 0x10000
    uc.mem_map(base, 0x1000)
    # MOV R0, #42 ; BKPT #0 ; NOP
    code = struct.pack("<III", 0xE3A0002A, 0xE1200070, 0xE1A00000)
    uc.mem_write(base, code)

    hook_hits: list[tuple[int, int]] = []

    def _on_intr(emu: Uc, intno: int, _user_data: object) -> None:
        r0_before = int(emu.reg_read(UC_ARM_REG_R0))
        hook_hits.append((int(intno), r0_before))
        emu.reg_write(UC_ARM_REG_R0, r0_before + 1)
        # 触发 Unicorn 内部 cpu_loop_exit -> setjmp/longjmp 路径，直接暴露 Windows CFG 冲突。
        emu.emu_stop()

    uc.hook_add(UC_HOOK_INTR, _on_intr)
    uc.emu_start(base, base + len(code), count=16)
    r0_after = int(uc.reg_read(UC_ARM_REG_R0))
    if len(hook_hits) != 1 or hook_hits[0][1] != 42 or r0_after != 43:
        raise RuntimeError(f"Unicorn BKPT trap selftest failed: hits={hook_hits!r}, r0={r0_after}")

    # 额外验证指令计数切片退出路径（NOP）。
    uc.emu_start(base + 8, base + 12, count=1)

    import io
    import sys

    from PIL import Image
    import unicorn as _uc_mod

    from ..hle.camera.imaging import encode_jpeg, image_to_rgb565, rgb565_to_image

    # 验证精简打包后的 Pillow 核心编解码（PNG/JPEG/WebP）与纯 Pillow RGB565 互转均可用且不触发 pygame 导入。
    sample = Image.new("RGB", (16, 16), (248, 128, 32))
    raw565 = image_to_rgb565(sample)
    restored = rgb565_to_image(raw565, 16, 16)
    if restored.size != (16, 16):
        raise RuntimeError(f"RGB565 roundtrip size mismatch: {restored.size}")
    for fmt in ("PNG", "WEBP"):
        buf = io.BytesIO()
        sample.save(buf, format=fmt)
        with Image.open(io.BytesIO(buf.getvalue())) as decoded:
            decoded.load()
            if decoded.size != (16, 16):
                raise RuntimeError(f"Pillow {fmt} roundtrip size mismatch: {decoded.size}")
    jpg = encode_jpeg(sample)
    with Image.open(io.BytesIO(jpg)) as decoded_jpg:
        decoded_jpg.load()
        if decoded_jpg.size != (16, 16):
            raise RuntimeError(f"Pillow JPEG roundtrip size mismatch: {decoded_jpg.size}")
    pygame_loaded = "pygame" in sys.modules

    _arch_consts = (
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
    unicorn_archs = [
        name
        for name, const_name in _arch_consts
        if (const_val := getattr(_uc_mod, const_name, None)) is not None
        and _uc_mod.uc_arch_supported(const_val)
    ]

    _emit_json(
        {
            "ok": True,
            "op": "selftest",
            "windows_cfg_enabled": is_windows_cfg_enabled(),
            "unicorn_bkpt_trap": True,
            "unicorn_archs": unicorn_archs,
            "pillow_codecs_ok": True,
            "pygame_loaded": pygame_loaded,
            "r0": r0_after,
        }
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mtk6235-sidecar",
        description="Offline SD FAT16 image and MT6235 firmware validation tools",
    )
    top_sub = parser.add_subparsers(dest="group", required=True)

    # sd ...
    sd_parser = top_sub.add_parser("sd", help="Create, export, or import FAT16 SD card images")
    sd_sub = sd_parser.add_subparsers(dest="sd_op", required=True)

    sd_create = sd_sub.add_parser("create", help="Create a formatted FAT16B SD card image")
    sd_create.add_argument("--output", required=True, help="Destination image path")
    size_group = sd_create.add_mutually_exclusive_group()
    size_group.add_argument("--size-mb", type=int, default=None, help="Image size in MiB (default: 320)")
    size_group.add_argument("--total-sectors", type=int, default=None, help="Exact 512-byte sector count")
    sd_create.add_argument("--sectors-per-cluster", type=int, default=None, help="FAT16 sectors per cluster")
    sd_create.add_argument("--from-dir", default=None, help="Copy directory contents into SD root")
    sd_create.add_argument("--pack-dir", default=None, help="Populate mapped BBK resource directories")
    sd_create.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    sd_create.set_defaults(handler=_cmd_sd_create)

    sd_export = sd_sub.add_parser("export", help="Export files or directories from an SD image")
    sd_export.add_argument("--image", required=True, help="Source FAT16 SD image path")
    sd_export.add_argument("--output", required=True, help="Host directory to write exported files")
    sd_export.add_argument("--path", default="", help="Relative guest directory or file path to export")
    sd_export.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    sd_export.set_defaults(handler=_cmd_sd_export)

    sd_import = sd_sub.add_parser("import", help="Import host files into an SD image safely")
    sd_import.add_argument("--image", required=True, help="Existing FAT16 SD image path")
    sd_import.add_argument("--source", required=True, help="Host file or directory to import")
    sd_import.add_argument("--dest", default="", help="Relative guest destination path inside SD image")
    sd_import.add_argument("--output", default=None, help="Write rebuilt image here instead of overwriting --image")
    sd_import.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    sd_import.set_defaults(handler=_cmd_sd_import)

    # firmware ...
    fw_parser = top_sub.add_parser("firmware", help="Inspect and validate MT6235 firmware directories")
    fw_sub = fw_parser.add_subparsers(dest="fw_op", required=True)

    fw_probe = fw_sub.add_parser("probe", help="Validate firmware binaries, symbol table, and offsets")
    fw_probe.add_argument("--firmware", default=None, help="Firmware directory path")
    fw_probe.add_argument("--config", default=None, help="Optional emulator.toml path")
    fw_probe.add_argument("--no-config", action="store_true", help="Skip default emulator.toml discovery")
    fw_probe.add_argument("--rom", default=None, help="Override ROM filename")
    fw_probe.add_argument("--secondary-rom", default=None, help="Override SECONDARY_ROM filename")
    fw_probe.add_argument("--demand-paging-rom", default=None, help="Override DEMAND_PAGING_ROM0 filename")
    fw_probe.add_argument("--symbols", default=None, help="Override .sym filename")
    fw_probe.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    fw_probe.set_defaults(handler=_cmd_firmware_probe)

    # selftest
    selftest_parser = top_sub.add_parser(
        "selftest",
        help="Run firmware-free Unicorn ARM926 execution and Windows CFG compatibility self-test",
    )
    selftest_parser.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    selftest_parser.set_defaults(handler=_cmd_selftest)

    return parser


def run_tools_cli(argv: Sequence[str]) -> int:
    """Run offline `sd` or `firmware` CLI subcommands and return exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        code = exc.code
        return 0 if code is None else int(code)

    sub_op = getattr(args, "sd_op", None) or getattr(args, "fw_op", None)
    op_name = f"{args.group}.{sub_op}" if sub_op else str(args.group)
    try:
        return int(args.handler(args))
    except Exception as exc:
        _emit_json({"ok": False, "op": op_name, "error": str(exc)})
        return 1

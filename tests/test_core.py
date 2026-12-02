from __future__ import annotations

import ctypes
import struct
from pathlib import Path

import pytest
from unicorn import UC_ARCH_ARM, UC_MODE_ARM, UC_PROT_ALL, Uc
from unicorn.arm_const import UC_ARM_REG_CPSR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_CPU_ARM_926

from mtk6235.firmware import resolve_symbols_path
from mtk6235.hle.hooks import HookManager
from mtk6235.machine import MT6235Machine
from mtk6235.mmio.dsp_idma import ShareDspDevice
from mtk6235.mmio.system import SejDevice
from mtk6235.symbols import SymbolTable


def test_symbol_table_loads_and_resolves(firmware_dir: Path) -> None:
    syms = SymbolTable.from_file(resolve_symbols_path(firmware_dir))
    assert len(syms) > 70_000
    assert syms.require("INT_Initialize") == 0x000000A8
    assert syms.require("Application_Initialize") == 0x0002B48C
    assert syms.require("MMI_task") == 0x000F40A0
    assert "INT_Initialize" in syms.format_addr(0x000000AC)


def test_hook_manager_arm_and_thumb_interworking() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.ctl_set_cpu_model(UC_CPU_ARM_926)
    buf = ctypes.create_string_buffer(0x10000)
    uc.mem_map_ptr(0x00000000, 0x10000, UC_PROT_ALL, ctypes.addressof(buf))

    # ARM caller at 0x0000: MOV R0, #5; BL 0x0100; MOV R1, #99; B .
    uc.mem_write(0x0000, struct.pack("<IIII", 0xE3A00005, 0xEB00003D, 0xE3A01063, 0xEAFFFFFE))
    # Thumb caller at 0x0200: MOVS R2, #3; LSLS R2, #8; BLX R2 (0x300); MOVS R1, #77; B .
    uc.mem_write(0x0200, struct.pack("<HHHHH", 0x2203, 0x0212, 0x4790, 0x214D, 0xE7FE))
    # Poison bodies at 0x0100 and 0x0300 that would overwrite R0 with 0x77 if executed
    uc.mem_write(0x0100, struct.pack("<II", 0xE3A00077, 0xE12FFF1E))
    uc.mem_write(0x0300, struct.pack("<II", 0xE3A00077, 0xE12FFF1E))

    hooks = HookManager(uc)
    hooks.stub_return("arm_stub", 0x0100, retval=0x1234)
    hooks.stub_return("thumb_stub", 0x0300, retval=0x5678)

    def run_to(start: int, stop: int) -> None:
        pc = start
        for _ in range(5):
            hooks.pending_resume_pc = None
            uc.emu_start(pc, stop, count=20)
            if hooks.pending_resume_pc is None:
                break
            pc = hooks.pending_resume_pc

    run_to(0x0000, 0x000C)
    assert uc.reg_read(UC_ARM_REG_R0) == 0x1234
    assert uc.reg_read(UC_ARM_REG_R1) == 99
    assert (uc.reg_read(UC_ARM_REG_CPSR) & 0x20) == 0

    uc.reg_write(UC_ARM_REG_R0, 0)
    uc.reg_write(UC_ARM_REG_R1, 0)
    run_to(0x0201, 0x0208)
    assert uc.reg_read(UC_ARM_REG_R0) == 0x5678
    assert uc.reg_read(UC_ARM_REG_R1) == 77
    assert uc.reg_read(UC_ARM_REG_PC) == 0x0208
    assert (uc.reg_read(UC_ARM_REG_CPSR) & 0x20) == 0x20


def test_hook_manager_patch_return_and_oneshot_bkpt() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.ctl_set_cpu_model(UC_CPU_ARM_926)
    buf = ctypes.create_string_buffer(0x10000)
    uc.mem_map_ptr(0x00000000, 0x10000, UC_PROT_ALL, ctypes.addressof(buf))

    # ARM caller at 0x0000: MOV R0, #11; BL 0x0100 (void); MOV R1, R0; BL 0x0140 (ret 42); B .
    uc.mem_write(
        0x0000,
        struct.pack("<IIIII", 0xE3A0000B, 0xEB00003D, 0xE1A01000, 0xEB00004B, 0xEAFFFFFE),
    )
    # Poison callees that return 0x99 unless patched
    uc.mem_write(0x0100, struct.pack("<II", 0xE3A00099, 0xE12FFF1E))
    uc.mem_write(0x0140, struct.pack("<II", 0xE3A00099, 0xE12FFF1E))

    # Thumb caller at 0x0200: MOVS R0, #19; BL 0x0300 (void); MOVS R1, R0; BL 0x0340 (ret 7); B .
    uc.mem_write(
        0x0200,
        struct.pack("<HHHHHHH", 0x2013, 0xF000, 0xF87D, 0x1C01, 0xF000, 0xF89A, 0xE7FE),
    )
    uc.mem_write(0x0300, struct.pack("<HH", 0x2099, 0x4770))
    uc.mem_write(0x0340, struct.pack("<HH", 0x2099, 0x4770))

    hooks = HookManager(uc)
    hooks.patch_return("arm_void", 0x0100, retval=None, thumb=False)
    hooks.patch_return("arm_val", 0x0140, retval=42, thumb=False)
    hooks.patch_return("thumb_void", 0x0300, retval=None, thumb=True)
    hooks.patch_return("thumb_val", 0x0340, retval=7, thumb=True)

    # One-shot ARM trap at 0x0400: MOV R0, #5; ADD R0, R0, #8; B .
    uc.mem_write(0x0400, struct.pack("<III", 0xE3A00005, 0xE2800008, 0xEAFFFFFE))
    arm_hits: list[int] = []
    hooks.register("oneshot_arm", 0x0400, lambda u, a: arm_hits.append(a), return_to_lr=False, thumb=False, oneshot=True)

    # One-shot Thumb trap inside loop at 0x0500: MOVS R2, #0; loop: ADDS R2, #3; CMP R2, #9; BLT loop
    uc.mem_write(0x0500, struct.pack("<HHHH", 0x2200, 0x3203, 0x2A09, 0xDBFC))
    thumb_hits: list[int] = []
    hooks.register("oneshot_thumb", 0x0502, lambda u, a: thumb_hits.append(a), return_to_lr=False, thumb=True, oneshot=True)

    def run_to(start: int, stop: int) -> None:
        pc = start
        for _ in range(10):
            hooks.pending_resume_pc = None
            uc.emu_start(pc, stop, count=40)
            if hooks.pending_resume_pc is None:
                break
            pc = hooks.pending_resume_pc

    run_to(0x0000, 0x0010)
    assert uc.reg_read(UC_ARM_REG_R1) == 11
    assert uc.reg_read(UC_ARM_REG_R0) == 42

    uc.reg_write(UC_ARM_REG_R0, 0)
    uc.reg_write(UC_ARM_REG_R1, 0)
    run_to(0x0201, 0x020C)
    assert uc.reg_read(UC_ARM_REG_R1) == 19
    assert uc.reg_read(UC_ARM_REG_R0) == 7

    uc.reg_write(UC_ARM_REG_R0, 0)
    run_to(0x0400, 0x0408)
    assert arm_hits == [0x0400]
    assert uc.reg_read(UC_ARM_REG_R0) == 13

    run_to(0x0501, 0x0508)
    assert thumb_hits == [0x0502]
    assert uc.reg_read(UC_ARM_REG_R0 + 2) == 9  # R2 incremented 3 times across restored instruction


def test_hook_manager_passthrough_bkpt() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.ctl_set_cpu_model(UC_CPU_ARM_926)
    buf = ctypes.create_string_buffer(0x10000)
    uc.mem_map_ptr(0x00000000, 0x10000, UC_PROT_ALL, ctypes.addressof(buf))

    # Caller at 0x0000: MOVS R0, #1; BL 0x0200; BL 0x0200; B .
    uc.mem_write(0x0000, struct.pack("<HHHHHH", 0x2001, 0xF000, 0xF8FD, 0xF000, 0xF8FB, 0xE7FE))
    # Thumb callee at 0x0200: ADDS R0, #10; BX LR
    uc.mem_write(0x0200, struct.pack("<HH", 0x300A, 0x4770))

    hooks = HookManager(uc)
    observed: list[int] = []
    hooks.register(
        "pass_add10",
        0x0200,
        lambda u, _a: observed.append(u.reg_read(UC_ARM_REG_R0)),
        thumb=True,
        passthrough=True,
    )

    pc = 0x0001
    for _ in range(10):
        hooks.pending_resume_pc = None
        hooks.pending_step_over = None
        uc.emu_start(pc, 0x000A, count=50)
        if hooks.pending_step_over is not None:
            pc = hooks.complete_step_over()
        elif hooks.pending_resume_pc is not None:
            pc = hooks.pending_resume_pc
        else:
            break

    assert observed == [1, 11]
    assert uc.reg_read(UC_ARM_REG_R0) == 21
    assert hooks.hit_counts["pass_add10"] == 2


def test_machine_dual_alias_and_dp0_loaded(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "core_nand.img", enable_sd=False) as m:
        # Dual-alias test on unused RAM offset in upper 32MB
        m.uc.mem_write(0x01E00000, b"\xDE\xAD\xBE\xEF")
        assert bytes(m.uc.mem_read(0xF1E00000, 4)) == b"\xDE\xAD\xBE\xEF"
        # ROM vector and DEMAND_PAGING_ROM0 loaded
        assert bytes(m.uc.mem_read(0x00000000, 4)) == b"\x18\xF0\x9F\xE5"
        assert bytes(m.uc.mem_read(0xF2000000, 4)) == b"\x00\xC0\x9F\xE5"


def test_unhandled_intr_updates_total_steps_and_run_accounting(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "intr_nand.img", enable_sd=False) as m:
        # Place an unhandled BKPT #0 at an unhooked RAM scratch address and jump there.
        code_addr = 0x01E00100
        m.uc.mem_write(code_addr, struct.pack("<I", 0xE1200070))  # ARM BKPT #0
        m.pc = code_addr

        ok, used = m.step_slice(1000)
        assert ok is False
        assert used == 64
        assert m.total_steps == 64
        assert m.pc == code_addr
        assert m.diag.fatal_error is not None
        assert "Unhandled interrupt" in m.diag.fatal_error

        # run() must also advance total_steps consistently when encountering unhandled_intr
        m.diag.fatal_error = None
        m.pc = code_addr
        before = m.total_steps
        m.run(max_steps=1000, slice_size=250)
        assert m.total_steps == before + 64


def test_machine_context_manager_and_idempotent_close(
    tmp_path: Path, firmware_dir: Path, base_sd_image: Path
) -> None:
    import shutil

    sd_img = tmp_path / "close_sd.img"
    shutil.copy2(base_sd_image, sd_img)
    with MT6235Machine(
        firmware_dir,
        disk_path=tmp_path / "close_nand.img",
        sd_path=sd_img,
        enable_sd=True,
        enable_camera=True,
        camera_device="synthetic",
        enable_net=True,
    ) as m:
        assert m.sd_disk is not None
        assert not m.sd_disk._mm.closed
        assert m.network.proxy is not None

    assert m._closed is True
    assert m.sd_disk is not None and m.sd_disk._mm.closed
    assert m.network._shutting_down is True
    assert m.camera.powered is False
    # Calling close() again must be a safe no-op
    m.close()


def test_sej_encrypt_decrypt_passthrough() -> None:
    sej = SejDevice()
    sample = 0xA55A1234
    sej.write(0x00C4, 4, sample)
    assert sej.read(0x00CC, 4) == sample
    assert sej.read(0x00D0, 4) == sample


def test_share_dsp_aac_handshake() -> None:
    dsp = ShareDspDevice()
    dsp.write(0x0100041E, 2, 0x0006)
    assert dsp.read(0x0100041E, 2) == 0x0006
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0002

    dsp.write(0x0100041E, 2, 0x000E)
    assert dsp.read(0x0100041E, 2) == 0x000E
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000

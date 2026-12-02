from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Callable

from unicorn import UC_ARCH_ARM, UC_MODE_ARM, UC_PROT_ALL, Uc, UcError
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_SPSR,
    UC_CPU_ARM_926,
)

from .diagnostics import Diagnostics, format_regs
from .hle.audio import AudioController, install_audio_hooks
from .hle.boot_mmu import install_boot_mmu_hooks
from .hle.camera import CameraController, install_camera_hooks
from .hle.hooks import HookManager
from .hle.ilm import HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, GuestIlmInjector
from .hle.network import HostNetworkBridge, install_network_hooks
from .hle.storage_fdm5 import VirtualBlockDisk, VirtualNandDisk, install_fdm5_hooks, install_sd_card_hooks
from .hle.virtual_sim import VirtualSimCard, install_virtual_sim_hooks
from .mmio.bus import MmioBus
from .mmio.cirq import CirqDevice
from .mmio.dsp_idma import DspIdmaDevice, ShareDspDevice
from .mmio.keypad import KeypadDevice
from .mmio.lcd import LcdDevice
from .mmio.sim import SimDevice
from .mmio.system import create_system_devices
from .mmio.timer import GptDevice, RtcDevice, TdmaBaseDevice
from .storage.mkdisk import (
    DEFAULT_SD_PACK_DIR,
    build_nand_fat_image,
    build_sd_fat_image,
    read_fat16_file_from_disk,
)
from .symbols import SymbolTable

RAM_32MB = 32 * 1024 * 1024
SECONDARY_ROM_OFFSET = 0x0051BB44
DEMAND_PAGING_BASE = 0xF2000000
DEMAND_PAGING_SIZE = 32 * 1024 * 1024
CTIRQ1_STEP_INTERVAL = 500_000
TDMA_TICK_SECONDS = 0.0046153846  # ~4.615ms GSM TDMA frame
IRQ_VECTOR_ADDR = 0x00000018

_MILESTONE_NAMES = [
    "INT_Initialize",
    "INT_InitRegions",
    "INC_Initialize",
    "Application_Initialize",
    "Drv_Init_Phase1",
    "PW_PowerInit",
    "NFB_InitThirdROM",
    "NFB_LoadingSecondaryMAUI",
    "Drv_Init_Phase2",
    "mainp",
    "TCT_Schedule",
    "L1D_WIN_Init",
    "bmt_task_main",
    "nvram_init",
    "MMI_task",
    "EntryIdleScreen",
    "EntryScrnSimErrorScreen",
    "DRV_POWEROFF",
]


class MT6235Machine:
    """Unicorn ARM926EJ-S machine model for BBK i518B (MT6235B / MAUI)."""

    def __init__(
        self,
        firmware_dir: str | Path,
        *,
        disk_path: str | Path | None = None,
        sd_path: str | Path | None = None,
        sd_pack_dir: str | Path | None = None,
        enable_sd: bool = True,
        enable_virtual_sim: bool = False,
        enable_audio: bool = False,
        enable_camera: bool = True,
        camera_device: str | None = None,
        enable_net: bool = False,
        enable_https_proxy: bool = True,
        trace_mmio: bool = False,
        dump_fb: str | Path | None = None,
        on_frame: Callable[[bytes], None] | None = None,
    ) -> None:
        self.firmware_dir = Path(firmware_dir)
        self._dump_fb = dump_fb
        self._on_frame = on_frame
        self.syms = SymbolTable.from_file(self.firmware_dir / "i518B_C_4.08.sym")

        explicit_disk = disk_path is not None
        if disk_path is None:
            disk_path = self.firmware_dir.parent / "nand_fat.img"
        disk_path = Path(disk_path)
        if not disk_path.exists():
            rar = self.firmware_dir / "i518B_C_4.08.rar"
            build_nand_fat_image(disk_path, rar_path=rar if rar.exists() else None)
        self.disk = VirtualNandDisk(disk_path)

        self.sd_disk: VirtualBlockDisk | None = None
        if enable_sd:
            resolved_sd: Path | None = None
            resolved_pack: Path | None = Path(sd_pack_dir) if sd_pack_dir is not None else None
            if sd_path is not None:
                resolved_sd = Path(sd_path)
                if not resolved_sd.exists() and resolved_pack is not None and resolved_pack.exists():
                    print(f"[SD] Building virtual TF card image at {resolved_sd} from {resolved_pack}...")
                    build_sd_fat_image(resolved_sd, pack_dir=resolved_pack)
            elif not explicit_disk:
                resolved_sd = self.firmware_dir.parent / "sd_card.img"
                if resolved_pack is None:
                    local_pack = self.firmware_dir.parent / "sd_pack"
                    if local_pack.exists():
                        resolved_pack = local_pack
                    elif DEFAULT_SD_PACK_DIR.exists():
                        resolved_pack = DEFAULT_SD_PACK_DIR
                if not resolved_sd.exists() and resolved_pack is not None and resolved_pack.exists():
                    print(f"[SD] Building 320 MiB virtual TF card image at {resolved_sd} from {resolved_pack}...")
                    build_sd_fat_image(resolved_sd, pack_dir=resolved_pack)
            if resolved_sd is not None and resolved_sd.exists():
                self.sd_disk = VirtualBlockDisk(resolved_sd)

        self.uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
        self.uc.ctl_set_cpu_model(UC_CPU_ARM_926)

        # Keep ctypes buffers alive on self for the entire lifetime of Uc.
        self._ram_buf = ctypes.create_string_buffer(RAM_32MB)
        self._dp0_buf = ctypes.create_string_buffer(DEMAND_PAGING_SIZE)
        self._sysram_buf = ctypes.create_string_buffer(64 * 1024)
        self._itcm_buf = ctypes.create_string_buffer(64 * 1024)
        self._dtcm_buf = ctypes.create_string_buffer(128 * 1024)

        self._map_memory()
        self._load_firmware()

        self.hooks = HookManager(self.uc)
        self.diag = Diagnostics(self.uc, self.syms, self.hooks)
        self.diag.install()

        self.apb_bus = MmioBus(0x80000000, 0x06000000, trace=trace_mmio)
        self.lcd_bus = MmioBus(0x90000000, 0x00010000, trace=trace_mmio)
        self.share_bus = MmioBus(0xA0000000, 0x02000000, trace=trace_mmio)
        self._dsp_idma_hi = ctypes.create_string_buffer(0x02000000)
        self.uc.mem_map_ptr(0xA2000000, 0x02000000, UC_PROT_ALL, ctypes.addressof(self._dsp_idma_hi))
        self._register_devices()
        self.apb_bus.attach(self.uc)
        self.lcd_bus.attach(self.uc)
        self.share_bus.attach(self.uc)

        self.cp15 = install_boot_mmu_hooks(self.hooks, self.syms)
        self.ilm_injector = GuestIlmInjector(self.uc, self.hooks, self.syms)
        install_fdm5_hooks(self.hooks, self.syms, self.disk, enable_sd=(self.sd_disk is not None))
        if self.sd_disk is not None:
            install_sd_card_hooks(self.hooks, self.syms, self.sd_disk, read_guest_file=self.read_guest_file)
        if enable_net:
            enable_virtual_sim = True
        self.virtual_sim: VirtualSimCard | None = (
            install_virtual_sim_hooks(self.hooks, self.syms, ilm_injector=self.ilm_injector)
            if enable_virtual_sim
            else None
        )
        self.audio: AudioController = install_audio_hooks(
            self.hooks,
            self.syms,
            self.read_guest_file,
            enable_audio=enable_audio,
        )
        self.camera: CameraController = install_camera_hooks(
            self.hooks,
            self.syms,
            self.lcd,
            self.uc,
            ilm_injector=self.ilm_injector,
            camera_device=camera_device,
            enable_camera=enable_camera,
        )
        self.network: HostNetworkBridge = install_network_hooks(
            self.hooks,
            self.syms,
            self.uc,
            self.ilm_injector,
            enable_net=enable_net,
            enable_https_proxy=enable_https_proxy,
        )

        self.pc = 0x00000000
        self.total_steps = 0
        self.irq_injected_count = 0
        self.tdma_ticks = 0
        self._steps_since_tick = 0
        self._rtos_started = False
        self._yielded_in_idle = False

        self.milestones_hit: list[str] = []
        self._itcm_milestones: list[tuple[str, int, bool]] = []
        self._install_milestones()

    @property
    def virtual_time_s(self) -> float:
        return self.tdma_ticks * TDMA_TICK_SECONDS

    def read_guest_file(self, guest_path: str) -> bytes | None:
        """Read a guest file by MTK drive path (`C:\\...`, `D:\\...`, `E:\\...`) from virtual disks."""
        cleaned = guest_path.strip().replace("/", "\\")
        if len(cleaned) < 3 or cleaned[1] != ":":
            return None
        drive = cleaned[0].upper()
        rel = cleaned[2:].lstrip("\\")
        if not rel:
            return None
        if drive == "C":
            return read_fat16_file_from_disk(self.disk, 63, rel)
        if drive == "D":
            data = read_fat16_file_from_disk(self.disk, 65536, rel)
            return data if data is not None else read_fat16_file_from_disk(self.disk, 63, rel)
        if drive == "E" and self.sd_disk is not None:
            return read_fat16_file_from_disk(self.sd_disk, 63, rel)
        return None

    def _register_devices(self) -> None:
        for base, size, dev in create_system_devices():
            self.apb_bus.register(base, size, dev)
        self.cirq = CirqDevice()
        self.rtc = RtcDevice()
        self.gpt = GptDevice(cirq=self.cirq)
        self.tdma = TdmaBaseDevice()
        self.dsp_share = ShareDspDevice(cirq=self.cirq)
        self.dsp_idma = DspIdmaDevice(dsp_share=self.dsp_share)
        self.keypad = KeypadDevice(cirq=self.cirq)
        self.sim = SimDevice(cirq=self.cirq)
        self.lcd = LcdDevice(
            ram_buf=self._ram_buf,
            sysram_buf=self._sysram_buf,
            cirq=self.cirq,
            dump_dir=self._dump_fb,
            on_frame=self._on_frame,
        )
        self.apb_bus.register(0x81010000, 0x10000, self.cirq)
        self.apb_bus.register(0x81060000, 0x10000, self.gpt)
        self.apb_bus.register(0x81080000, 0x10000, self.keypad)
        self.apb_bus.register(0x810A0000, 0x10000, self.sim)
        self.apb_bus.register(0x810C0000, 0x10000, self.rtc)
        self.apb_bus.register(0x82000000, 0x10000, self.tdma)
        self.apb_bus.register(0x820A0000, 0x60000, self.dsp_idma)
        self.lcd_bus.register(0x90000000, 0x10000, self.lcd)
        self.share_bus.register(0xA0000000, 0x02000000, self.dsp_share)

    def _record_milestone(self, name: str, addr: int) -> None:
        self.milestones_hit.append(name)
        print(f"[MILESTONE] {name} @ 0x{addr:08x}")

    def _register_milestone_trap(self, name: str, addr: int, is_thumb: bool) -> None:
        def _on_hit(_uc: Uc, a: int, nm: str = name) -> None:
            self._record_milestone(nm, a)
            if nm == "INC_Initialize":
                self._install_itcm_traps()
            elif nm == "TCT_Schedule":
                self._rtos_started = True

        self.hooks.register(
            f"milestone:{name}",
            addr,
            _on_hit,
            return_to_lr=False,
            thumb=is_thumb,
            oneshot=True,
        )

    def _install_milestones(self) -> None:
        for name in _MILESTONE_NAMES:
            sym = self.syms.get_symbol(name)
            if sym is None or self.hooks.is_handled(sym.addr):
                continue
            is_thumb = sym.kind == "T"
            if sym.addr >= 0x50000000:
                # ITCM is copied from ROM by INT_InitRegions; defer traps until INC_Initialize.
                self._itcm_milestones.append((name, sym.addr, is_thumb))
            else:
                self._register_milestone_trap(name, sym.addr, is_thumb)

    def _install_itcm_traps(self) -> None:
        for name, addr, is_thumb in self._itcm_milestones:
            if not self.hooks.is_handled(addr):
                self._register_milestone_trap(name, addr, is_thumb)
        self._itcm_milestones.clear()

        # IdleTask (0x50000ef0) enters its IRQ-enabled idle wait loop at +0x1a (0x50000f0a).
        idle_addr = self.syms.get("IdleTask")
        if idle_addr is not None:
            yield_pc = (idle_addr & ~1) + 0x1A
            if not self.hooks.is_handled(yield_pc):

                def _on_idle_yield(uc: Uc, _addr: int) -> None:
                    self._yielded_in_idle = True
                    self.hooks.pending_resume_pc = yield_pc | 1
                    uc.emu_stop()

                self.hooks.register(
                    "IdleTask.yield",
                    yield_pc,
                    _on_idle_yield,
                    return_to_lr=False,
                    thumb=True,
                    oneshot=False,
                )

    def _map_memory(self) -> None:
        ram_ptr = ctypes.addressof(self._ram_buf)
        # Dual-alias 32MB LPSDRAM: PA (0x00000000) and Cached VA (0xF0000000) share backing RAM
        self.uc.mem_map_ptr(0x00000000, RAM_32MB, UC_PROT_ALL, ram_ptr)
        self.uc.mem_map_ptr(0xF0000000, RAM_32MB, UC_PROT_ALL, ram_ptr)

        # DEMAND_PAGING_ROM0 pre-mapped at 0xF2000000 (eliminates NAND swap-in overhead)
        self.uc.mem_map_ptr(DEMAND_PAGING_BASE, DEMAND_PAGING_SIZE, UC_PROT_ALL, ctypes.addressof(self._dp0_buf))

        # On-chip SRAM / TCM (SysRAM dual-aliased at PA 0x40000000 and cached VA 0xF8000000)
        sysram_ptr = ctypes.addressof(self._sysram_buf)
        self.uc.mem_map_ptr(0x40000000, 64 * 1024, UC_PROT_ALL, sysram_ptr)
        self.uc.mem_map_ptr(0xF8000000, 64 * 1024, UC_PROT_ALL, sysram_ptr)
        self.uc.mem_map_ptr(0x50000000, 64 * 1024, UC_PROT_ALL, ctypes.addressof(self._itcm_buf))
        self.uc.mem_map_ptr(0x50100000, 128 * 1024, UC_PROT_ALL, ctypes.addressof(self._dtcm_buf))

        # UART VFIFO / RMMI DMA ring buffer window (prevents unmapped write faults on AT output)
        self._uart_vfifo_buf = ctypes.create_string_buffer(64 * 1024)
        self.uc.mem_map_ptr(0x61000000, 64 * 1024, UC_PROT_ALL, ctypes.addressof(self._uart_vfifo_buf))

        # HLE scratch/trampoline page for injecting Nucleus ILMs from IdleTask
        self._trampoline_buf = ctypes.create_string_buffer(HLE_TRAMPOLINE_SIZE)
        self.uc.mem_map_ptr(HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, UC_PROT_ALL, ctypes.addressof(self._trampoline_buf))

    def _load_firmware(self) -> None:
        rom_bytes = (self.firmware_dir / "ROM").read_bytes()
        sec_bytes = (self.firmware_dir / "SECONDARY_ROM").read_bytes()
        dp0_bytes = (self.firmware_dir / "DEMAND_PAGING_ROM0").read_bytes()

        ctypes.memmove(ctypes.addressof(self._ram_buf), rom_bytes, len(rom_bytes))
        ctypes.memmove(ctypes.addressof(self._ram_buf) + SECONDARY_ROM_OFFSET, sec_bytes, len(sec_bytes))
        ctypes.memmove(ctypes.addressof(self._dp0_buf), dp0_bytes, len(dp0_bytes))

    def _advance_timers(self, steps: int) -> None:
        if not self._rtos_started and "TCT_Schedule" in self.milestones_hit:
            self._rtos_started = True
        if not self._rtos_started:
            return
        self._steps_since_tick += steps
        while self._steps_since_tick >= CTIRQ1_STEP_INTERVAL:
            self._steps_since_tick -= CTIRQ1_STEP_INTERVAL
            self.tdma_ticks += 1
            # ~4.615ms GSM TDMA frame tick: DSP watchdog ack + SIM + 32kHz tick + CTIRQ1 + GPT tick
            self.dsp_share.on_frame_tick()
            self.sim.on_frame_tick()
            self.tdma.tick_32k(150)
            self.cirq.raise_code(1)
            self.gpt.tick(ticks=5)
            self.camera.on_frame_tick(self.tdma_ticks)
            self.network.on_frame_tick()

    def _is_idle_pc(self, pc: int) -> bool:
        clean = pc & ~1
        return (0x50000690 <= clean <= 0x500006B0) or (0x50000EF0 <= clean <= 0x50000FA0)

    def _maybe_inject_irq(self) -> bool:
        if not self.cirq.has_pending_irq():
            return False
        raw_cpsr = self.uc.reg_read(UC_ARM_REG_CPSR)
        if raw_cpsr & 0x80:  # CPSR.I set -> IRQs disabled
            return False
        # Sync CPSR.T with self.pc bit 0 (needed if returning from an HLE hook across ARM/Thumb)
        old_cpsr = (raw_cpsr & ~0x20) | (0x20 if (self.pc & 1) else 0)
        old_pc = self.pc & ~1
        self.uc.reg_write(UC_ARM_REG_CPSR, (old_cpsr & ~0x3F) | 0x92)
        self.uc.reg_write(UC_ARM_REG_SPSR, old_cpsr)
        self.uc.reg_write(UC_ARM_REG_LR, old_pc + 4)
        self.pc = IRQ_VECTOR_ADDR
        self.irq_injected_count += 1
        return True

    def step_slice(self, count: int = 50_000) -> tuple[bool, int]:
        """Execute up to `count` instructions; return (ok, estimated_steps_used)."""
        if self._rtos_started:
            self._maybe_inject_irq()
        self.hooks.pending_resume_pc = None
        self.hooks.pending_step_over = None
        self.hooks.unhandled_intr = None
        self._yielded_in_idle = False
        start_pc = self.pc
        try:
            self.uc.emu_start(start_pc, 0xFFFFFFFE, count=count)
        except UcError as exc:
            used = 64 if (self.hooks.pending_resume_pc is not None or self.hooks.pending_step_over is not None) else count
            self.total_steps += used
            if self.diag.fatal_error is None:
                self.diag.fatal_error = f"UcError at PC=0x{self.pc:08x}: {exc}"
            return False, used

        if self.hooks.unhandled_intr is not None:
            intno, intr_pc = self.hooks.unhandled_intr
            if self.diag.fatal_error is None:
                self.diag.fatal_error = f"Unhandled interrupt {intno} at PC=0x{intr_pc:08x}"
            return False, 64

        if self.diag.fatal_error is not None:
            used = 64 if (self.hooks.pending_resume_pc is not None or self.hooks.pending_step_over is not None) else count
            self.total_steps += used
            return False, used

        if self.hooks.pending_step_over is not None:
            try:
                self.pc = self.hooks.complete_step_over()
            except UcError as exc:
                self.total_steps += 64
                if self.diag.fatal_error is None:
                    self.diag.fatal_error = f"UcError during step-over at PC=0x{self.pc:08x}: {exc}"
                return False, 64
            if self.diag.fatal_error is not None:
                self.total_steps += 64
                return False, 64
            used = 64
            self.total_steps += used
            self._advance_timers(used)
            return True, used

        if self._yielded_in_idle:
            assert self.hooks.pending_resume_pc is not None
            tramp_pc = self.ilm_injector.maybe_dispatch(self.uc, self.hooks.pending_resume_pc)
            if tramp_pc is not None:
                used = 64
                self.total_steps += used
                self.pc = tramp_pc
                return True, used
            used = min(count, 50_000)
            self.total_steps += used
            self.pc = self.hooks.pending_resume_pc
            if self._rtos_started and not self.cirq.has_pending_irq():
                self._advance_timers(CTIRQ1_STEP_INTERVAL)
            return True, used

        if self.hooks.pending_resume_pc is not None:
            used = 64
            self.total_steps += used
            self.pc = self.hooks.pending_resume_pc
            self._advance_timers(used)
            return True, used

        used = count
        self.total_steps += used
        raw_pc = self.uc.reg_read(UC_ARM_REG_PC) & ~1
        thumb = bool(self.uc.reg_read(UC_ARM_REG_CPSR) & 0x20)
        self.pc = raw_pc | (1 if thumb else 0)
        self._advance_timers(used)

        # Fallback idle-loop acceleration (e.g. TCT_Schedule wait loop when not on BKPT)
        if (
            self._rtos_started
            and not self.cirq.has_pending_irq()
            and self._is_idle_pc(self.pc)
            and (self.uc.reg_read(UC_ARM_REG_CPSR) & 0x80) == 0
        ):
            self._advance_timers(CTIRQ1_STEP_INTERVAL)

        return True, used

    def run(self, max_steps: int = 1_000_000, slice_size: int = 250_000) -> None:
        steps_done = 0
        hook_exits = 0
        max_hook_exits = max_steps
        while steps_done < max_steps and hook_exits < max_hook_exits:
            chunk = min(slice_size, max_steps - steps_done)
            ok, used = self.step_slice(chunk)
            steps_done += used
            if self.hooks.pending_resume_pc is not None:
                hook_exits += 1
            if not ok:
                break

    def status_summary(self) -> str:
        return format_regs(self.uc, self.syms)

from __future__ import annotations

import copy
import ctypes
import struct
from pathlib import Path
from typing import Any, Callable, Self

from unicorn import UC_ARCH_ARM, UC_MODE_ARM, UC_PROT_ALL, Uc, UcError
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_SPSR,
    UC_CPU_ARM_926,
)

from ..config.schema import EmulatorConfig
from ..firmware.loader import (
    LoadedFirmware,
    load_firmware_images,
    resolve_factory_archive,
    resolve_factory_config_dir,
)
from ..firmware.symbols import SymbolTable
from ..hle.audio import AudioController, install_audio_hooks
from ..hle.boot_mmu import install_boot_mmu_hooks
from ..hle.camera import CameraController, install_camera_hooks
from ..hle.hooks import HookManager
from ..hle.ilm import HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, GuestIlmInjector
from ..hle.network import HostNetworkBridge, install_network_hooks
from ..hle.storage_fdm5 import install_fdm5_hooks, install_sd_card_hooks
from ..hle.virtual_sim import VirtualSimCard, install_virtual_sim_hooks
from ..mmio.bus import MmioBus
from ..mmio.cirq import CirqDevice
from ..mmio.dsp_idma import DspIdmaDevice, ShareDspDevice
from ..mmio.keypad import KeypadDevice
from ..mmio.lcd import LcdDevice
from ..mmio.sim import SimDevice
from ..mmio.system import create_system_devices
from ..mmio.timer import GptDevice, RtcDevice, TdmaBaseDevice
from ..platform import ensure_unicorn_windows_cfg_compatible
from ..storage.disks import VirtualBlockDisk, VirtualNandDisk
from ..storage.fat16 import read_fat16_file_from_disk
from ..storage.images import build_nand_fat_image, build_sd_fat_image
from ..storage.sd_sync import SdDirSyncState, pack_host_dir_to_sd_image, sync_sd_image_to_host_dir
from .diagnostics import Diagnostics, format_regs
from .runner import TDMA_TICK_SECONDS

RAM_32MB = 32 * 1024 * 1024
SECONDARY_ROM_OFFSET = 0x0051BB44
DEMAND_PAGING_BASE = 0xF2000000
DEMAND_PAGING_SIZE = 32 * 1024 * 1024
CTIRQ1_STEP_INTERVAL = 500_000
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
        firmware_dir: str | Path | EmulatorConfig | None = None,
        *,
        config: EmulatorConfig | None = None,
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
        on_milestone: Callable[[str, int], None] | None = None,
        on_device_state: Callable[[dict[str, object]], None] | None = None,
        audio_sink: Any | None = None,
        camera_source: Any | None = None,
        on_camera_request: Callable[[bool, int, int], None] | None = None,
    ) -> None:
        using_config = isinstance(firmware_dir, EmulatorConfig) or config is not None
        if isinstance(firmware_dir, EmulatorConfig):
            cfg = copy.deepcopy(firmware_dir)
        elif config is not None:
            cfg = copy.deepcopy(config)
            if firmware_dir is not None:
                cfg.firmware.dir = Path(firmware_dir)
        else:
            cfg = EmulatorConfig()
            if firmware_dir is not None:
                cfg.firmware.dir = Path(firmware_dir)
            if disk_path is not None:
                cfg.storage.nand.image_path = Path(disk_path)
            if sd_path is not None:
                cfg.storage.sd.image_path = Path(sd_path)
            elif disk_path is not None and sd_pack_dir is None:
                # Preserve test/caller isolation when an explicit temporary NAND disk is given without an SD path.
                enable_sd = False
            if sd_pack_dir is not None:
                cfg.storage.sd.pack_dir = Path(sd_pack_dir)
            cfg.storage.sd.enabled = enable_sd
            cfg.sim.enabled = enable_virtual_sim
            cfg.audio.enabled = enable_audio
            cfg.camera.enabled = enable_camera
            cfg.camera.device = camera_device
            cfg.network.enabled = enable_net
            cfg.network.https_proxy = enable_https_proxy
            cfg.runtime.trace_mmio = trace_mmio
            if dump_fb is not None:
                cfg.runtime.dump_fb_dir = Path(dump_fb)

        self.config = cfg
        self._closed = False
        self._dump_fb = cfg.runtime.dump_fb_dir if using_config else (dump_fb or cfg.runtime.dump_fb_dir)
        self._on_frame = on_frame
        self._on_milestone = on_milestone
        self._on_device_state = on_device_state
        self._on_camera_request = on_camera_request
        self.device_state: dict[str, object] = {
            "backlight": 0.0,
            "backlight_level": 0,
            "keypad_led": 0.0,
            "vibrator": False,
        }
        self._charger_connected = False
        self._headset_connected = False

        loaded_fw = load_firmware_images(cfg.firmware)
        self.firmware_dir = loaded_fw.firmware_dir
        self._ram_size = loaded_fw.ram_size
        self._dp0_size = loaded_fw.demand_paging_size
        self._secondary_rom_offset = loaded_fw.secondary_rom_offset
        self.syms = SymbolTable.from_file(loaded_fw.symbols_path)

        nand_cfg = cfg.storage.nand
        nand_path = Path(disk_path) if disk_path is not None else Path(nand_cfg.image_path)
        if not nand_path.exists():
            if not nand_cfg.auto_build:
                raise FileNotFoundError(f"NAND FAT image not found and auto_build disabled: {nand_path}")
            config_dir = nand_cfg.factory_config_dir or resolve_factory_config_dir(self.firmware_dir)
            archive = (
                None
                if config_dir is not None
                else (nand_cfg.factory_archive or resolve_factory_archive(self.firmware_dir))
            )
            if config_dir is None and archive is None:
                print(
                    f"[NAND] Warning: no factory config/ or archive found in {self.firmware_dir}; "
                    "built-in Java/UC/QQ apps may lack preinstalled data."
                )
            build_nand_fat_image(
                nand_path,
                archive_path=archive,
                config_dir=config_dir,
                extra_dir=nand_cfg.extra_dir,
                unrar_bin=nand_cfg.unrar_bin,
            )
        self.disk = VirtualNandDisk(nand_path)

        sd_cfg = cfg.storage.sd
        self.sd_disk: VirtualBlockDisk | None = None
        self._sd_dir_sync: SdDirSyncState | None = None
        if sd_cfg.enabled:
            resolved_sd = Path(sd_path) if sd_path is not None else Path(sd_cfg.image_path)
            resolved_pack = Path(sd_pack_dir) if sd_pack_dir is not None else sd_cfg.pack_dir
            if sd_cfg.host_dir is not None:
                # Why: 宿主机目录模式每次启动都以用户文件夹为真源原子打包至托管镜像，关机时再增量回写修改。
                print(f"[SD] Packing host directory {sd_cfg.host_dir} -> {resolved_sd}...")
                self._sd_dir_sync = pack_host_dir_to_sd_image(
                    sd_cfg.host_dir,
                    resolved_sd,
                    min_total_sectors=sd_cfg.total_sectors,
                    preferred_spc=sd_cfg.sectors_per_cluster,
                )
            elif not resolved_sd.exists() and sd_cfg.auto_build:
                has_pack = resolved_pack is not None and resolved_pack.exists()
                has_extra = sd_cfg.extra_tree is not None and sd_cfg.extra_tree.exists()
                if has_pack or has_extra:
                    print(f"[SD] Building virtual TF card image at {resolved_sd}...")
                    build_sd_fat_image(
                        resolved_sd,
                        pack_dir=resolved_pack,
                        extra_tree=sd_cfg.extra_tree,
                        pack_mappings=sd_cfg.pack_mappings,
                        total_sectors=sd_cfg.total_sectors,
                        sectors_per_cluster=sd_cfg.sectors_per_cluster,
                    )
            if resolved_sd.exists():
                self.sd_disk = VirtualBlockDisk(resolved_sd)

        ensure_unicorn_windows_cfg_compatible()
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
        self.uc.ctl_set_cpu_model(UC_CPU_ARM_926)

        # Keep ctypes buffers alive on self for the entire lifetime of Uc.
        self._ram_buf = ctypes.create_string_buffer(self._ram_size)
        self._dp0_buf = ctypes.create_string_buffer(self._dp0_size)
        self._sysram_buf = ctypes.create_string_buffer(64 * 1024)
        self._itcm_buf = ctypes.create_string_buffer(64 * 1024)
        self._dtcm_buf = ctypes.create_string_buffer(128 * 1024)

        self._map_memory()
        self._load_firmware(loaded_fw)

        self.hooks = HookManager(self.uc)
        self.diag = Diagnostics(self.uc, self.syms, self.hooks)
        self.diag.install()

        mmio_trace = cfg.runtime.trace_mmio
        self.apb_bus = MmioBus(0x80000000, 0x06000000, trace=mmio_trace)
        self.lcd_bus = MmioBus(0x90000000, 0x00010000, trace=mmio_trace)
        self.share_bus = MmioBus(0xA0000000, 0x02000000, trace=mmio_trace)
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

        effective_net = bool(cfg.network.enabled)
        effective_vsim = bool(cfg.sim.enabled or effective_net)
        self.virtual_sim: VirtualSimCard | None = (
            install_virtual_sim_hooks(
                self.hooks, self.syms, ilm_injector=self.ilm_injector, config=cfg.sim
            )
            if effective_vsim
            else None
        )
        self.pc = 0x00000000
        self.total_steps = 0
        self.irq_injected_count = 0
        self.tdma_ticks = 0
        self._steps_since_tick = 0
        self._rtos_started = False
        self._yielded_in_idle = False

        effective_audio = bool(cfg.audio.enabled) if cfg.audio.enabled is not None else False
        self.audio: AudioController = install_audio_hooks(
            self.hooks,
            self.syms,
            self.read_guest_file,
            enable_audio=effective_audio,
            config=cfg.audio,
            get_ticks=lambda: self.tdma_ticks,
            sink=audio_sink,
        )
        self.camera: CameraController = install_camera_hooks(
            self.hooks,
            self.syms,
            self.lcd,
            self.uc,
            ilm_injector=self.ilm_injector,
            camera_device=cfg.camera.device,
            enable_camera=cfg.camera.enabled,
            config=cfg.camera,
            source=camera_source,
            on_camera_request=on_camera_request,
        )
        self.network: HostNetworkBridge = install_network_hooks(
            self.hooks,
            self.syms,
            self.uc,
            self.ilm_injector,
            enable_net=effective_net,
            enable_https_proxy=cfg.network.https_proxy,
            config=cfg.network,
        )

        self.milestones_hit: list[str] = []
        self._itcm_milestones: list[tuple[str, int, bool]] = []
        self._install_milestones()
        self._install_device_state_hooks()

    @classmethod
    def from_config(
        cls,
        config: EmulatorConfig,
        *,
        on_frame: Callable[[bytes], None] | None = None,
        on_milestone: Callable[[str, int], None] | None = None,
        on_device_state: Callable[[dict[str, object]], None] | None = None,
        audio_sink: Any | None = None,
        camera_source: Any | None = None,
        on_camera_request: Callable[[bool, int, int], None] | None = None,
    ) -> MT6235Machine:
        """Instantiate an MT6235Machine directly from an EmulatorConfig."""
        return cls(
            config=config,
            on_frame=on_frame,
            on_milestone=on_milestone,
            on_device_state=on_device_state,
            audio_sink=audio_sink,
            camera_source=camera_source,
            on_camera_request=on_camera_request,
        )

    def close(self) -> None:
        """Idempotently shut down background HLE resources and flush virtual disks."""
        if self._closed:
            return
        self._closed = True
        if getattr(self, "network", None) is not None:
            self.network.shutdown()
        if getattr(self, "camera", None) is not None:
            self.camera.shutdown()
        if getattr(self, "audio", None) is not None:
            self.audio.shutdown()
        if getattr(self, "disk", None) is not None:
            self.disk.close()
        if getattr(self, "sd_disk", None) is not None:
            sd_disk = self.sd_disk
            sd_sync = getattr(self, "_sd_dir_sync", None)
            try:
                sd_disk.flush()
                if sd_sync is not None and sd_disk.dirty:
                    stats = sync_sd_image_to_host_dir(sd_disk, sd_sync)
                    print(
                        f"[SD] Synced host directory {sd_sync.host_dir}: "
                        f"written={stats['written']} deleted_files={stats['deleted_files']}"
                    )
            finally:
                sd_disk.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    @property
    def virtual_time_s(self) -> float:
        return self.tdma_ticks * TDMA_TICK_SECONDS

    def set_power_env(
        self,
        *,
        battery_pct: int | None = None,
        charger: bool | None = None,
        headset: bool | None = None,
    ) -> None:
        """Update simulated battery percentage, charger detection/VCHARGER, and headset audio/UI state."""
        if battery_pct is not None and self.auxadc is not None:
            self.auxadc.set_battery_percent(battery_pct)
            clamped = self.auxadc.battery_pct
            if self._rtos_started and self.syms.get_symbol("uembmt_adc_measure_done_cnf_hdlr") is not None:
                try:
                    # Why: 待机态 UEM 周期采样间隔约 60s（ADC_IDLE_EVAL_PERIOD=2166 * COUNT=6）且带防抖滞回；
                    # 置位首次测量直通标志 0xF13C8274 并主动向 MOD_UEM (13) 投递 MSG_ID_BMT_ADC_MEASURE_DONE_CONF (0x1EBF)，
                    # 同时按 Battery_Level_Info (3.55V..3.87V) 线性映射至 3.56V..3.95V（高于 3.35V 关机阈值），实现电量条即时响应。
                    vbat_uv = 3_560_000 + round((clamped / 100.0) * (3_950_000 - 3_560_000))
                    vchr_uv = 5_000_000 if self._charger_connected else 0
                    self.uc.mem_write(0xF13C8274, b"\x01")
                    self.ilm_injector.enqueue(
                        47,
                        13,
                        122,
                        0x1EBF,
                        payload=struct.pack("<IIII", 0, vbat_uv, 0, vchr_uv),
                    )
                except UcError:
                    pass

        if charger is not None:
            connected = bool(charger)
            changed = connected != self._charger_connected
            self._charger_connected = connected
            if self.auxadc is not None:
                self.auxadc.set_charger_connected(connected)
            if self.pmu is not None:
                self.pmu.set_charger_detected(connected)
            if changed and self._rtos_started and self.syms.get_symbol("bmt_set_chr_status") is not None:
                try:
                    # Why: 经反汇编 CHRDET_HISR @ 0x0003868c 与 bmt_set_chr_status @ 0x001bac2c 确认，
                    # 0xF14755D4 = 0x00 表示 CHARGER_PLUG_IN（插入），0x01 表示 CHARGER_PLUG_OUT（拔出）。
                    self.uc.mem_write(0xF14755D4, b"\x00" if connected else b"\x01")
                    pending_flag = self.uc.mem_read(0xF14755D5, 1)[0]
                    if pending_flag == 0:
                        self.uc.mem_write(0xF14755D5, b"\x01")
                        self.ilm_injector.enqueue(58, 47, 122, 0x1EBB)
                except UcError:
                    pass

        if headset is not None:
            hs = bool(headset)
            if hs != self._headset_connected:
                self._headset_connected = hs
                backend = getattr(self.audio, "backend", None)
                if backend is not None and hasattr(backend, "set_route"):
                    backend.set_route("headset" if hs else "speaker")
                if self._rtos_started and self.syms.get_symbol("uemdrv_aux_id_hdlr") is not None:
                    try:
                        # Why: 经反汇编 aux_poll_read_result @ 0x001b18b8 与 uemdrv_aux_id_hdlr @ 0x00744e20 确认，
                        # MOD_UEM (13) 接收 MSG_ID_AUX_ID (0x1EC9) 时 local_para[4] = 2 为耳机插入、0 为耳机拔出，
                        # 同步翻转 aux_state @ 0xF0507B62（0=插入，1=拔出）以联动弹窗与状态栏耳机图标。
                        self.uc.mem_write(0xF0507B62, b"\x00" if hs else b"\x01")
                        self.ilm_injector.enqueue(48, 13, 122, 0x1EC9, payload=b"\x02\x00" if hs else b"\x00\x00")
                    except UcError:
                        pass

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
        self.auxadc: Any = None
        self.pmu: Any = None
        for base, size, dev in create_system_devices():
            self.apb_bus.register(base, size, dev)
            if getattr(dev, "name", None) == "AUXADC":
                self.auxadc = dev
            elif getattr(dev, "name", None) == "PMU":
                self.pmu = dev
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
        if self._on_milestone is not None:
            self._on_milestone(name, addr)

    def _update_device_state(self, dev_type: int, level: int) -> None:
        changed = False
        if dev_type == 0:
            lvl = max(0, int(level))
            norm = round(min(1.0, lvl / 5.0), 4)
            if self.device_state["backlight"] != norm or self.device_state["backlight_level"] != lvl:
                self.device_state["backlight"] = norm
                self.device_state["backlight_level"] = lvl
                changed = True
        elif dev_type == 5:
            lvl = max(0, int(level))
            norm = round(min(1.0, lvl / 5.0), 4)
            if self.device_state["keypad_led"] != norm:
                self.device_state["keypad_led"] = norm
                changed = True
        elif dev_type == 6:
            vib = bool(level)
            if self.device_state["vibrator"] != vib:
                self.device_state["vibrator"] = vib
                changed = True
        if changed and self._on_device_state is not None:
            self._on_device_state(dict(self.device_state))

    def _install_device_state_hooks(self) -> None:
        sym = self.syms.get_symbol("custom_cfg_gpio_set_level")
        if sym is None or self.hooks.is_handled(sym.addr):
            return

        def _on_gpio_set_level(uc: Uc, _addr: int) -> None:
            dev_type, level, *_ = self.hooks.read_args4(uc)
            self._update_device_state(dev_type, level)

        self.hooks.register(
            "custom_cfg_gpio_set_level",
            sym.addr,
            _on_gpio_set_level,
            thumb=(sym.kind == "T"),
            passthrough=True,
        )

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
                self._itcm_milestones.append((name, sym.addr, is_thumb))
            else:
                self._register_milestone_trap(name, sym.addr, is_thumb)

    def _install_itcm_traps(self) -> None:
        for name, addr, is_thumb in self._itcm_milestones:
            if not self.hooks.is_handled(addr):
                self._register_milestone_trap(name, addr, is_thumb)
        self._itcm_milestones.clear()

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
        self.uc.mem_map_ptr(0x00000000, self._ram_size, UC_PROT_ALL, ram_ptr)
        self.uc.mem_map_ptr(0xF0000000, self._ram_size, UC_PROT_ALL, ram_ptr)

        self.uc.mem_map_ptr(DEMAND_PAGING_BASE, self._dp0_size, UC_PROT_ALL, ctypes.addressof(self._dp0_buf))

        sysram_ptr = ctypes.addressof(self._sysram_buf)
        self.uc.mem_map_ptr(0x40000000, 64 * 1024, UC_PROT_ALL, sysram_ptr)
        self.uc.mem_map_ptr(0xF8000000, 64 * 1024, UC_PROT_ALL, sysram_ptr)
        self.uc.mem_map_ptr(0x50000000, 64 * 1024, UC_PROT_ALL, ctypes.addressof(self._itcm_buf))
        self.uc.mem_map_ptr(0x50100000, 128 * 1024, UC_PROT_ALL, ctypes.addressof(self._dtcm_buf))

        self._uart_vfifo_buf = ctypes.create_string_buffer(64 * 1024)
        self.uc.mem_map_ptr(0x61000000, 64 * 1024, UC_PROT_ALL, ctypes.addressof(self._uart_vfifo_buf))

        self._trampoline_buf = ctypes.create_string_buffer(HLE_TRAMPOLINE_SIZE)
        self.uc.mem_map_ptr(
            HLE_TRAMPOLINE_BASE, HLE_TRAMPOLINE_SIZE, UC_PROT_ALL, ctypes.addressof(self._trampoline_buf)
        )

    def _load_firmware(self, loaded_fw: LoadedFirmware) -> None:
        ctypes.memmove(ctypes.addressof(self._ram_buf), loaded_fw.rom, len(loaded_fw.rom))
        ctypes.memmove(
            ctypes.addressof(self._ram_buf) + self._secondary_rom_offset,
            loaded_fw.secondary_rom,
            len(loaded_fw.secondary_rom),
        )
        ctypes.memmove(
            ctypes.addressof(self._dp0_buf),
            loaded_fw.demand_paging_rom0,
            len(loaded_fw.demand_paging_rom0),
        )

    def _advance_timers(self, steps: int) -> None:
        if not self._rtos_started and "TCT_Schedule" in self.milestones_hit:
            self._rtos_started = True
        if not self._rtos_started:
            return
        self._steps_since_tick += steps
        while self._steps_since_tick >= CTIRQ1_STEP_INTERVAL:
            self._steps_since_tick -= CTIRQ1_STEP_INTERVAL
            self.tdma_ticks += 1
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
        if raw_cpsr & 0x80:
            return False
        old_cpsr = (raw_cpsr & ~0x20) | (0x20 if (self.pc & 1) else 0)
        old_pc = self.pc & ~1
        self.uc.reg_write(UC_ARM_REG_CPSR, (old_cpsr & ~0x3F) | 0x92)
        self.uc.reg_write(UC_ARM_REG_SPSR, old_cpsr)
        self.uc.reg_write(UC_ARM_REG_LR, old_pc + 4)
        self.pc = IRQ_VECTOR_ADDR
        self.irq_injected_count += 1
        return True

    def _sync_pc_from_uc(self) -> None:
        try:
            raw_pc = self.uc.reg_read(UC_ARM_REG_PC) & ~1
            thumb = bool(self.uc.reg_read(UC_ARM_REG_CPSR) & 0x20)
            self.pc = raw_pc | (1 if thumb else 0)
        except UcError:
            pass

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
            self._sync_pc_from_uc()
            if self.diag.fatal_error is None:
                self.diag.fatal_error = f"UcError at PC=0x{self.pc:08x}: {exc}"
                print(f"[FATAL] {self.diag.fatal_error}\n{format_regs(self.uc, self.syms)}")
            return False, used

        if self.hooks.unhandled_intr is not None:
            intno, intr_pc = self.hooks.unhandled_intr
            used = 64
            self.total_steps += used
            self.pc = intr_pc
            if self.diag.fatal_error is None:
                self.diag.fatal_error = f"Unhandled interrupt {intno} at PC=0x{intr_pc:08x}"
                print(f"[FATAL] {self.diag.fatal_error}\n{format_regs(self.uc, self.syms)}")
            return False, used

        if self.diag.fatal_error is not None:
            used = 64 if (self.hooks.pending_resume_pc is not None or self.hooks.pending_step_over is not None) else count
            self.total_steps += used
            return False, used

        if self.hooks.pending_step_over is not None:
            try:
                self.pc = self.hooks.complete_step_over()
            except UcError as exc:
                self.total_steps += 64
                self._sync_pc_from_uc()
                if self.diag.fatal_error is None:
                    self.diag.fatal_error = f"UcError during step-over at PC=0x{self.pc:08x}: {exc}"
                    print(f"[FATAL] {self.diag.fatal_error}\n{format_regs(self.uc, self.syms)}")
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
            if self.network.enabled:
                self.network.flush_pending_ilms()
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
        self._sync_pc_from_uc()
        self._advance_timers(used)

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

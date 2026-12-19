from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SD_PACK_MAPPINGS: dict[str, str] = {
    "i518系统文件": "系统文件",
    "i518主题": "主题",
    "i518 壁纸": "壁纸",
}


@dataclass
class FirmwareConfig:
    """Firmware directory, binary filenames, and target RAM region bounds."""

    dir: Path | None = None
    rom: str = "ROM"
    secondary_rom: str = "SECONDARY_ROM"
    secondary_rom_offset: int = 0x0051BB44
    demand_paging_rom: str = "DEMAND_PAGING_ROM0"
    symbols: str | None = None
    ram_size: int = 32 * 1024 * 1024
    demand_paging_size: int = 32 * 1024 * 1024


@dataclass
class NandStorageConfig:
    """Internal NAND FAT16 image location and factory resource sources."""

    image_path: Path = Path("data/nand_fat.img")
    factory_archive: Path | None = None
    factory_config_dir: Path | None = None
    extra_dir: Path | None = None
    auto_build: bool = True
    unrar_bin: str = "unrar"


@dataclass
class SdStorageConfig:
    """Virtual TF/SD card image configuration and host folder/pack directory mapping."""

    enabled: bool = True
    image_path: Path = Path("data/sd_card.img")
    host_dir: Path | None = None
    pack_dir: Path | None = None
    extra_tree: Path | None = None
    total_sectors: int = 655_360
    sectors_per_cluster: int = 16
    auto_build: bool = True
    pack_mappings: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SD_PACK_MAPPINGS))


@dataclass
class StorageConfig:
    """Combined NAND and SD virtual storage settings."""

    nand: NandStorageConfig = field(default_factory=NandStorageConfig)
    sd: SdStorageConfig = field(default_factory=SdStorageConfig)


@dataclass
class SimConfig:
    """Virtual GSM SIM card identity and radio status parameters."""

    enabled: bool = False
    plmn: str = "46000"
    spn: str = "BBK SIM"
    imsi: str = "084906001234567890"
    iccid: str = "98680012345678901234"
    rssi_level: int = 28


@dataclass
class AudioConfig:
    """Host audio synthesis, MIDI/media decoding, and playback settings."""

    enabled: bool | None = None
    soundfont_path: Path | None = None
    sample_rate: int = 44_100
    keytone_volume: float = 0.45
    tone_volume: float = 0.55
    media_volume: float = 0.85
    ffmpeg_bin: str = "ffmpeg"
    fluidsynth_bin: str = "fluidsynth"


@dataclass
class CameraConfig:
    """Camera HLE source, capture geometry, and JPEG/MJPEG encoder limits."""

    enabled: bool = True
    device: str | None = None
    source_width: int = 640
    source_height: int = 480
    default_video_fps: int = 15
    jpeg_min_quality: int = 10
    ffmpeg_bin: str = "ffmpeg"


@dataclass
class NetworkConfig:
    """Host ABM/SOC bridge and HTTP->HTTPS transcoding proxy settings & bounds."""

    enabled: bool = False
    https_proxy: bool = True
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 0
    timeout: float = 8.0
    max_sockets: int = 32
    max_request_body_bytes: int = 4 * 1024 * 1024
    max_response_body_bytes: int = 16 * 1024 * 1024
    max_decompressed_bytes: int = 16 * 1024 * 1024
    max_image_pixels: int = 16_000_000
    max_html_body_bytes: int = 40_000
    max_image_dim: int = 220
    dead_relay_hosts: tuple[str, ...] = (
        "mttbro.3g.qq.com",
        "mtt.3g.qq.com",
        "117.135.128.161",
        "qqbs.3g.qq.com",
        "qqbconf.3g.qq.com",
    )
    cmwap_gateways: tuple[tuple[str, int], ...] = (("10.0.0.172", 80), ("10.0.0.200", 80))
    virtual_local_ip: str = "10.0.2.15"
    virtual_dns_primary: str = "8.8.8.8"
    virtual_dns_secondary: str = "8.8.4.4"


@dataclass
class UiConfig:
    """Interactive SDL/Pygame window configuration."""

    scale: int = 2
    throttle: bool = True
    window_title: str = "BBK i518B (MT6235B) Emulator"


@dataclass
class RuntimeConfig:
    """Execution loop and diagnostics configuration."""

    headless: bool = False
    max_steps: int = 200_000_000
    slice_size: int = 250_000
    trace_mmio: bool = False
    dump_fb_dir: Path | None = None
    skip_boot_anim: bool = False


@dataclass
class EmulatorConfig:
    """Top-level configuration aggregating all emulator subsystems."""

    firmware: FirmwareConfig = field(default_factory=FirmwareConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    sim: SimConfig = field(default_factory=SimConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)

from __future__ import annotations

import io
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pygame
import pytest

from mtk6235 import platform as plat
from mtk6235.config import expand_path, load_config
from mtk6235.hle.audio import SAMPLE_RATE, _find_soundfont, _pcm_to_wav, decode_media_to_wav, synthesize_dual_tone
from mtk6235.hle.audio.decoders import _decode_ffmpeg_to_wav
from mtk6235.hle.camera import (
    HostCameraSource,
    discover_avfoundation_device,
    discover_camera_device,
    discover_dshow_device,
    discover_v4l2_device,
)
from mtk6235.hle.camera.capture import _parse_avfoundation_devices, _parse_dshow_devices
from mtk6235.hle.network import (
    MSG_ID_APP_SOC_NOTIFY_IND,
    SOC_ASYNC,
    SOC_READ,
    SOC_SOCK_DGRAM,
    SOC_SOCK_STREAM,
    SOC_SUCCESS,
)
from mtk6235.hle.network.bridge import HostNetworkBridge
from mtk6235.storage.disks import VirtualBlockDisk
from mtk6235.storage.fat16 import SECTOR_SIZE, Fat16PartitionBuilder, read_fat16_file_from_disk
from mtk6235.storage.images import _extract_factory_archive, build_sd_fat_image
from mtk6235.ui.sdl_window import process_sdl_event


def test_platform_predicates_subprocess_kwargs_and_console_io(monkeypatch: pytest.MonkeyPatch) -> None:
    assert plat.is_windows("win32") is True
    assert plat.is_macos("win32") is False
    assert plat.is_linux("linux") is True
    assert plat.is_macos("darwin") is True

    monkeypatch.setattr(sys, "platform", "win32")
    kw_win = plat.subprocess_kwargs()
    assert "creationflags" in kw_win
    assert plat.subprocess_kwargs(platform="linux") == {}
    assert plat.subprocess_kwargs(platform="darwin") == {}

    called: list[str] = []

    class _FakeStream:
        def reconfigure(self, *, errors: str) -> None:
            called.append(errors)

    monkeypatch.setattr(sys, "stdout", _FakeStream())
    monkeypatch.setattr(sys, "stderr", _FakeStream())
    plat.configure_console_io()
    assert called == ["replace", "replace"]


def test_platform_resolve_binary_paths_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Explicit path with env var expansion
    custom_bin = tmp_path / "tools" / "mytool"
    custom_bin.parent.mkdir(parents=True)
    custom_bin.write_bytes(b"bin")
    assert plat.resolve_binary("${TOOL_DIR}/mytool", env={"TOOL_DIR": str(custom_bin.parent)}) == str(custom_bin)
    assert plat.resolve_binary("%TOOL_DIR%/mytool", env={"TOOL_DIR": str(custom_bin.parent)}) == str(custom_bin)
    # Explicit missing path must NOT fall back to PATH
    assert plat.resolve_binary(str(tmp_path / "missing" / "ffmpeg")) is None

    # 2. Bare command resolved via PATH
    monkeypatch.setattr(plat.shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "ffmpeg" else None)
    assert plat.resolve_binary("ffmpeg") == "/usr/bin/ffmpeg"

    # 3. Windows .exe search inside platform_paths directory
    monkeypatch.setattr(plat.shutil, "which", lambda _cmd: None)
    win_dir = tmp_path / "win_tools"
    win_dir.mkdir()
    ff_exe = win_dir / "ffmpeg.exe"
    ff_exe.write_bytes(b"MZ")
    assert plat.resolve_binary("ffmpeg", platform_paths=[win_dir], platform="win32") == str(ff_exe)

    # 4. macOS Homebrew search dir
    hb_dir = tmp_path / "homebrew" / "bin"
    hb_dir.mkdir(parents=True)
    hb_ff = hb_dir / "ffmpeg"
    hb_ff.write_bytes(b"macho")
    monkeypatch.setattr(plat, "_MACOS_BIN_DIRS", (str(hb_dir),))
    assert plat.resolve_binary("ffmpeg", platform="darwin") == str(hb_ff)


def test_platform_soundfont_search_paths_and_ssl_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_data = tmp_path / "data"
    local_data.mkdir()
    custom_sf = local_data / "custom_gm.sf2"
    custom_sf.write_bytes(b"SF2")

    fs_dir = tmp_path / "FluidSynth" / "bin"
    (fs_dir.parent / "share" / "soundfonts").mkdir(parents=True)
    rel_sf = fs_dir.parent / "share" / "soundfonts" / "FluidR3_GM.sf2"
    rel_sf.write_bytes(b"SF2")

    paths_win = plat.soundfont_search_paths(
        fluidsynth_exe=fs_dir / "fluidsynth.exe",
        platform="win32",
        cwd=tmp_path,
        env={"LOCALAPPDATA": str(tmp_path / "local"), "USERPROFILE": str(tmp_path / "user")},
    )
    assert paths_win[0] == custom_sf
    assert rel_sf in paths_win

    paths_mac = plat.soundfont_search_paths(platform="darwin", cwd=tmp_path)
    assert any("Audio/Sounds/Banks" in p.as_posix() for p in paths_mac)

    monkeypatch.chdir(tmp_path)
    assert _find_soundfont() == str(custom_sf)

    # Verify create_default_ssl_context fallback when trust store reports zero CAs
    ca_pem = tmp_path / "ca.pem"
    ca_pem.write_text("dummy", encoding="ascii")
    loaded_files: list[str] = []

    class _EmptyCtx:
        def __init__(self) -> None:
            self._ca_count = 0

        def cert_store_stats(self) -> dict[str, int]:
            return {"x509_ca": self._ca_count}

        def load_verify_locations(self, *, cafile: str) -> None:
            loaded_files.append(cafile)
            self._ca_count = 1

    monkeypatch.setattr(ssl, "create_default_context", lambda: _EmptyCtx())
    monkeypatch.setitem(sys.modules, "certifi", SimpleNamespace(where=lambda: str(ca_pem)))
    ctx = plat.create_default_ssl_context()
    assert isinstance(ctx, _EmptyCtx)
    assert loaded_files == [str(ca_pem)]


def test_camera_cross_platform_discovery_and_capture_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    import mtk6235.hle.camera.capture as cap_mod

    # 1. V4L2 discovery returns None safely without fcntl or on Windows
    monkeypatch.setattr(cap_mod, "fcntl", None)
    assert discover_v4l2_device("ffmpeg") is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert discover_v4l2_device("ffmpeg") is None

    # 2. macOS AVFoundation parsing & physical camera preference over screen capture
    av_out = (
        "[AVFoundation indev @ 0x7f] AVFoundation video devices:\n"
        "[AVFoundation indev @ 0x7f] [0] Capture screen 0\n"
        "[AVFoundation indev @ 0x7f] [1] FaceTime HD Camera\n"
        "[AVFoundation indev @ 0x7f] AVFoundation audio devices:\n"
        "[AVFoundation indev @ 0x7f] [0] MacBook Pro Microphone\n"
    )
    assert _parse_avfoundation_devices(av_out) == [
        (0, "Capture screen 0"),
        (1, "FaceTime HD Camera"),
    ]
    monkeypatch.setattr(cap_mod, "resolve_binary", lambda *_a, **_kw: "/opt/homebrew/bin/ffmpeg")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stderr=av_out, stdout="", returncode=1),
    )
    assert discover_avfoundation_device("ffmpeg") == "1"
    assert discover_camera_device("ffmpeg", platform="darwin") == "1"

    # 3. Windows DirectShow parsing (modern + legacy) & virtual camera deprioritization
    dshow_modern = (
        '[dshow @ 000001] "OBS Virtual Camera" (video)\n'
        '[dshow @ 000001]   Alternative name "@device_sw_{...}"\n'
        '[dshow @ 000001] "Integrated Webcam" (video)\n'
        '[dshow @ 000001]   Alternative name "@device_pnp_\\\\?\\usb#vid_0000"\n'
        '[dshow @ 000001] "Microphone Array" (audio)\n'
    )
    assert _parse_dshow_devices(dshow_modern) == ["OBS Virtual Camera", "Integrated Webcam"]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stderr=dshow_modern, stdout="", returncode=1),
    )
    assert discover_dshow_device("ffmpeg") == "video=Integrated Webcam"
    assert discover_camera_device("ffmpeg", platform="win32") == "video=Integrated Webcam"

    dshow_legacy = (
        "[dshow @ 000001] DirectShow video devices (some video and audio devices)\n"
        '[dshow @ 000001]  "USB2.0 HD UVC WebCam"\n'
        '[dshow @ 000001]     Alternative name "@device_pnp_..."\n'
        "[dshow @ 000001] DirectShow audio devices\n"
        '[dshow @ 000001]  "Microphone"\n'
    )
    assert _parse_dshow_devices(dshow_legacy) == ["USB2.0 HD UVC WebCam"]

    # 4. Command builders and non-filesystem device acceptance on macOS / Windows
    src_mac = HostCameraSource("1", width=640, height=480)
    mac_cmds = src_mac._build_capture_cmds("1", "/opt/homebrew/bin/ffmpeg", platform="darwin")
    assert mac_cmds[0][:7] == ["/opt/homebrew/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "avfoundation", "-framerate"]
    assert "1:none" in mac_cmds[0]

    src_win = HostCameraSource("Integrated Webcam", width=640, height=480)
    win_cmds = src_win._build_capture_cmds("Integrated Webcam", "C:/ffmpeg/bin/ffmpeg.exe", platform="win32")
    assert win_cmds[0][:7] == ["C:/ffmpeg/bin/ffmpeg.exe", "-nostdin", "-loglevel", "error", "-f", "dshow", "-video_size"]
    assert "video=Integrated Webcam" in win_cmds[0]

    assert src_mac._resolve_camera_device(platform="darwin") == "1"
    assert src_win._resolve_camera_device(platform="win32") == "Integrated Webcam"
    assert HostCameraSource("/dev/video999")._resolve_camera_device(platform="linux") is None
    monkeypatch.setattr(cap_mod, "resolve_binary", lambda *_a, **_kw: None)
    assert src_win._resolve_camera_device(platform="win32") is None


def test_audio_wav_slicing_without_ffmpeg_and_closed_temp_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_1500ms = _pcm_to_wav(synthesize_dual_tone(440, 0, 1500))
    sliced = decode_media_to_wav(
        wav_1500ms,
        start_ms=250,
        end_ms=750,
        ffmpeg_bin="definitely_missing_ffmpeg_binary_xyz",
    )
    assert sliced is not None
    with wave.open(io.BytesIO(sliced), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        dur_s = wf.getnframes() / wf.getframerate()
    assert 0.45 <= dur_s <= 0.55

    # Verify _decode_ffmpeg_to_wav closes the temp file before invoking ffmpeg (Windows lock safety)
    seen_payloads: list[bytes] = []

    def _fake_run(cmd: list[str], **_kw: object) -> SimpleNamespace:
        in_idx = cmd.index("-i") + 1
        in_path = Path(cmd[in_idx])
        # Simulate exclusive read/rename check
        seen_payloads.append(in_path.read_bytes())
        return SimpleNamespace(returncode=0, stdout=_pcm_to_wav(synthesize_dual_tone(520, 0, 100)))

    monkeypatch.setattr("mtk6235.hle.audio.decoders.resolve_binary", lambda *_a, **_kw: "/fake/ffmpeg")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    out = _decode_ffmpeg_to_wav(b"FAKE_MP3_PAYLOAD", ffmpeg_bin="ffmpeg")
    assert out is not None and out[:4] == b"RIFF"
    assert seen_payloads == [b"FAKE_MP3_PAYLOAD"]


def test_factory_archive_failure_reports_tool_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(cmd: list[str], **_kw: object) -> None:
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr("mtk6235.storage.images.resolve_binary", lambda name, **_: name if name == "bsdtar" else None)
    monkeypatch.setattr(subprocess, "check_call", fail)
    with pytest.raises(ValueError, match=r"bsdtar.*1.*factory_config_dir"):
        _extract_factory_archive(tmp_path / "factory.rar", tmp_path)
    with zipfile.ZipFile(tmp_path / "factory.zip", "w") as archive:
        archive.writestr("readme.txt", "demo")
    with pytest.raises(ValueError, match="config/"):
        _extract_factory_archive(tmp_path / "factory.zip", tmp_path)


def test_storage_zip_rar_fallback_nfc_and_block_disk_error_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Zip with Windows backslash separators & unsafe traversal entries
    zpath = tmp_path / "win_factory.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("config\\@Java\\0.jar", b"WIN_JAR")
        zf.writestr("config\\sub\\ok.txt", b"OK")
        zf.writestr("../evil.txt", b"BAD1")
        zf.writestr("config/../../evil2.txt", b"BAD2")
        zf.writestr("config/C:/evil3.txt", b"BAD3")

    staging_zip = tmp_path / "staging_zip"
    staging_zip.mkdir()
    _extract_factory_archive(zpath, staging_zip)
    assert (staging_zip / "@Java" / "0.jar").read_bytes() == b"WIN_JAR"
    assert (staging_zip / "sub" / "ok.txt").read_bytes() == b"OK"
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "evil2.txt").exists()

    # 2. RAR fallback to 7z when default unrar is missing
    rar_dummy = tmp_path / "dummy.rar"
    rar_dummy.write_bytes(b"Rar!")
    invoked_cmds: list[list[str]] = []

    def _fake_resolve(name: str, **_kw: object) -> str | None:
        if name == "7z":
            return "/usr/bin/7z"
        return None

    def _fake_check_call(cmd: list[str], **_kw: object) -> int:
        invoked_cmds.append(cmd)
        out_flag = next(arg for arg in cmd if arg.startswith("-o"))
        out_dir = Path(out_flag[2:])
        (out_dir / "Config" / "@Java").mkdir(parents=True)
        (out_dir / "Config" / "@Java" / "ENCRKEY").write_bytes(b"FROM_7Z")
        return 0

    monkeypatch.setattr("mtk6235.storage.images.resolve_binary", _fake_resolve)
    monkeypatch.setattr(subprocess, "check_call", _fake_check_call)
    staging_7z = tmp_path / "staging_7z"
    staging_7z.mkdir()
    _extract_factory_archive(rar_dummy, staging_7z, unrar_bin="unrar")
    assert invoked_cmds and invoked_cmds[0][0] == "/usr/bin/7z"
    assert (staging_7z / "@Java" / "ENCRKEY").read_bytes() == b"FROM_7Z"

    # 3. Skip OS junk files & normalize macOS NFD filenames to NFC
    host_tree = tmp_path / "host_tree"
    host_tree.mkdir()
    (host_tree / "Thumbs.db").write_bytes(b"junk")
    (host_tree / "desktop.ini").write_bytes(b"junk")
    (host_tree / ".DS_Store").write_bytes(b"junk")
    nfd_name = unicodedata.normalize("NFD", "café.txt")
    (host_tree / nfd_name).write_bytes(b"ESPRESSO")
    builder = Fat16PartitionBuilder(total_sectors=65473, sectors_per_cluster=4)
    builder.add_host_tree(host_tree)
    part_bytes = builder.finalize()
    nfc_name = unicodedata.normalize("NFC", "café.txt")
    assert read_fat16_file_from_disk(part_bytes, 0, nfc_name) == b"ESPRESSO"
    assert read_fat16_file_from_disk(part_bytes, 0, "Thumbs.db") is None
    assert read_fat16_file_from_disk(part_bytes, 0, "desktop.ini") is None

    # 4. SD pack_mappings matches macOS NFD host folder against NFC mapping key
    sd_pack = tmp_path / "sd_pack"
    sd_pack.mkdir()
    nfd_dir = unicodedata.normalize("NFD", "壁纸_é")
    nfc_dir = unicodedata.normalize("NFC", "壁纸_é")
    (sd_pack / nfd_dir).mkdir()
    (sd_pack / nfd_dir / "wall.bin").write_bytes(b"WALL")
    sd_img = tmp_path / "sd_nfc.img"
    build_sd_fat_image(
        sd_img,
        pack_dir=sd_pack,
        pack_mappings={nfc_dir: "壁纸"},
        total_sectors=40_000,
        sectors_per_cluster=4,
    )
    with VirtualBlockDisk(sd_img) as sd:
        assert read_fat16_file_from_disk(sd, 63, "壁纸/wall.bin") == b"WALL"

    # 5. VirtualBlockDisk closes underlying file handle on invalid sector alignment
    bad_img = tmp_path / "bad_disk.img"
    bad_img.write_bytes(b"\x00" * (SECTOR_SIZE + 7))
    with pytest.raises(ValueError, match="multiple of 512"):
        VirtualBlockDisk(bad_img)
    # Deleting/unlinking verifies no Windows handle leak remains open
    bad_img.unlink()


def test_config_windows_env_interpolation_and_binary_expansion(tmp_path: Path) -> None:
    env = {"ProgramFiles(x86)": str(tmp_path / "pf86"), "MY_BIN_DIR": str(tmp_path / "bins")}
    assert expand_path("%ProgramFiles(x86)%/WinRAR/UnRAR.exe", env=env) == tmp_path / "pf86" / "WinRAR" / "UnRAR.exe"
    assert expand_path("%UNKNOWN_VAR%/foo", env=env) == Path("%UNKNOWN_VAR%/foo")

    toml_path = tmp_path / "emulator.toml"
    toml_path.write_text(
        '[storage.nand]\n'
        'unrar_bin = "unrar"\n'
        '[audio]\n'
        'ffmpeg_bin = "${MY_BIN_DIR}/ffmpeg"\n'
        'fluidsynth_bin = "fluidsynth"\n'
        '[camera]\n'
        'ffmpeg_bin = "%MY_BIN_DIR%/cam_ffmpeg"\n',
        encoding="utf-8",
    )
    cfg = load_config(config_path=toml_path, environ=env, search_default_files=False)
    assert cfg.storage.nand.unrar_bin == "unrar"
    assert cfg.audio.ffmpeg_bin == str(tmp_path / "bins" / "ffmpeg")
    assert cfg.audio.fluidsynth_bin == "fluidsynth"
    assert cfg.camera.ffmpeg_bin == str(tmp_path / "bins" / "cam_ffmpeg")


def test_sdl_events_shortcuts_modifiers_and_focus_loss() -> None:
    class _FakeKeypad:
        def __init__(self) -> None:
            self.actions: list[tuple[str, str]] = []

        def press(self, key: str) -> bool:
            self.actions.append(("press", key))
            return True

        def release(self, key: str) -> bool:
            self.actions.append(("release", key))
            return True

    kp = _FakeKeypad()
    pressed: set[str] = set()

    # macOS Cmd+Q quits cleanly without pressing LSK
    quit_cmd_q, _ = process_sdl_event(
        SimpleNamespace(type=pygame.KEYDOWN, key=pygame.K_q, mod=pygame.KMOD_META),
        kp,
        pressed,
        platform="darwin",
    )
    assert quit_cmd_q is True
    assert kp.actions == []

    # Windows Alt+F4 is ignored and does NOT press POWER
    quit_alt_f4, had_key = process_sdl_event(
        SimpleNamespace(type=pygame.KEYDOWN, key=pygame.K_F4, mod=pygame.KMOD_ALT),
        kp,
        pressed,
        platform="win32",
    )
    assert quit_alt_f4 is False and had_key is False
    assert kp.actions == []

    # Normal key press -> focus lost releases stuck keys
    quit_norm, had_key = process_sdl_event(
        SimpleNamespace(type=pygame.KEYDOWN, key=pygame.K_RETURN, mod=0),
        kp,
        pressed,
        platform="win32",
    )
    assert quit_norm is False and had_key is True
    assert pressed == {"OK"}

    focus_lost_type = getattr(pygame, "WINDOWFOCUSLOST", -1)
    ev_type = focus_lost_type if focus_lost_type != -1 else pygame.ACTIVEEVENT
    process_sdl_event(SimpleNamespace(type=ev_type, gain=0), kp, pressed, platform="win32")
    assert pressed == set()
    assert kp.actions == [("press", "OK"), ("release", "OK")]


def test_network_bridge_udp_connreset_resilience_and_shutdown_before_close() -> None:
    class _FakeUc:
        def mem_read(self, _a: int, n: int) -> bytes:
            return b"\x00" * n

        def mem_write(self, _a: int, _d: bytes) -> None:
            pass

    class _FakeIlm:
        def __init__(self) -> None:
            self.events: list[tuple[int, int, int, int, bytes]] = []

        def enqueue(self, src_mod: int, dest_mod: int, sap_id: int, msg_id: int, payload: bytes = b"") -> None:
            self.events.append((src_mod, dest_mod, sap_id, msg_id, payload))

    bridge = HostNetworkBridge(_FakeUc(), _FakeIlm(), enable_net=True, enable_https_proxy=False)  # type: ignore[arg-type]

    class _MockUdpSock:
        def __init__(self) -> None:
            self.calls = 0
            self.events: list[str] = []

        def sendto(self, data: bytes, _dst: tuple[str, int]) -> int:
            return len(data)

        def recvfrom(self, _bufsize: int) -> tuple[bytes, tuple[str, int]]:
            self.calls += 1
            if self.calls == 1:
                raise ConnectionResetError(10054, "WSAECONNRESET")
            if self.calls == 2:
                return b"ALIVE", ("127.0.0.1", 5353)
            raise OSError("closed")

        def shutdown(self, _how: int) -> None:
            self.events.append("shutdown")

        def close(self) -> None:
            self.events.append("close")

    mock_sock = _MockUdpSock()
    sid = bridge.create(0, SOC_SOCK_DGRAM, 0, 120, 1)
    assert sid >= 0
    vsock = bridge._get_sock(sid)
    assert vsock is not None
    if vsock.host_sock is not None:
        vsock.host_sock.close()
    vsock.host_sock = mock_sock  # type: ignore[assignment]
    bridge.setsockopt(sid, SOC_ASYNC, bytes([SOC_READ]))

    assert bridge.sendto(sid, b"ping", socket.inet_aton("127.0.0.1"), 5353) == 4
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        bridge.on_frame_tick()
        if bridge.ready_for_read(sid):
            break
        time.sleep(0.01)

    pkt = bridge.recvfrom(sid, 32)
    assert isinstance(pkt, tuple) and pkt[0] == b"ALIVE"
    assert any(e[3] == MSG_ID_APP_SOC_NOTIFY_IND and e[4][1] == SOC_READ for e in bridge.ilm_injector.events)  # type: ignore[attr-defined]
    assert bridge.close(sid) == SOC_SUCCESS
    assert mock_sock.events == ["shutdown", "close"]

    # Also ensure shutdown() on bridge shuts down proxy/sockets cleanly
    bridge.shutdown()


def test_windows_cfg_detection_and_unicorn_guard() -> None:
    from mtk6235.platform import (
        ensure_unicorn_windows_cfg_compatible,
        is_windows_cfg_enabled,
    )

    # 非 Windows 平台始终跳过 CFG 检查
    assert is_windows_cfg_enabled(platform="linux", query_policy=lambda: 0x1) is False
    assert is_windows_cfg_enabled(platform="darwin", query_policy=lambda: 0x1) is False
    ensure_unicorn_windows_cfg_compatible(platform="linux", query_policy=lambda: 0x1)

    # Windows 下未开启 CFG（Flags=0 或查询失败）应放行
    assert is_windows_cfg_enabled(platform="win32", query_policy=lambda: 0x0) is False
    assert is_windows_cfg_enabled(platform="win32", query_policy=lambda: None) is False
    ensure_unicorn_windows_cfg_compatible(platform="win32", query_policy=lambda: 0x0)

    # Windows 下启用了 CFG（bit0=1）必须明确报错提示
    assert is_windows_cfg_enabled(platform="win32", query_policy=lambda: 0x1) is True
    with pytest.raises(RuntimeError, match="0xC0000409"):
        ensure_unicorn_windows_cfg_compatible(platform="win32", query_policy=lambda: 0x1)

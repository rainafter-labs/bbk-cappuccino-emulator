from __future__ import annotations

import ctypes
import io
import shutil
import struct
import sys
from pathlib import Path

import pytest
from PIL import Image

from mtk6235.hle.camera import (
    HostCameraSource,
    encode_jpeg,
    image_to_rgb565,
    rgb565_to_image,
)
from mtk6235.hle.storage_fdm5 import SECTOR_SIZE, VirtualBlockDisk, VirtualNandDisk
from mtk6235.machine import MT6235Machine
from mtk6235.mmio.dsp_idma import ShareDspDevice
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH, LcdDevice
from run import BootAnimSkipper


def _find_partition_jpegs(disk: VirtualNandDisk | VirtualBlockDisk, part_lba: int, drive_label: str) -> list[tuple[str, bytes]]:
    bpb = disk.read_sectors(part_lba, 1)
    if bpb is None or bpb[54:62] != b"FAT16   ":
        return []
    _bps, spc, rsv, nfats, root_ents, _, _, fat_secs = struct.unpack_from("<HBHBHHBH", bpb, 11)
    fat_raw = disk.read_sectors(part_lba + rsv, fat_secs)
    assert fat_raw is not None
    fat16 = struct.unpack(f"<{len(fat_raw) // 2}H", fat_raw)
    root_lba = part_lba + rsv + nfats * fat_secs
    root_secs = (root_ents * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE
    data_lba = root_lba + root_secs

    def read_chain(cluster: int, size: int | None = None) -> bytes:
        buf = bytearray()
        cur = cluster
        while 2 <= cur < 0xFFF8:
            sec = disk.read_sectors(data_lba + (cur - 2) * spc, spc)
            if sec is None:
                break
            buf.extend(sec)
            cur = fat16[cur]
        return bytes(buf[:size] if size is not None else buf)

    def parse_dir(raw: bytes) -> list[tuple[str, int, int, int]]:
        entries: list[tuple[str, int, int, int]] = []
        lfn: list[tuple[int, bytes]] = []
        for off in range(0, len(raw), 32):
            ent = raw[off : off + 32]
            if len(ent) < 32 or ent[0] == 0:
                break
            if ent[0] == 0xE5:
                lfn.clear()
                continue
            attr = ent[11]
            if attr == 0x0F:
                lfn.append((ent[0] & 0x1F, ent[1:11] + ent[14:26] + ent[28:32]))
                continue
            if attr & 0x08:
                lfn.clear()
                continue
            stem = ent[0:8].decode("ascii", "ignore").rstrip()
            ext = ent[8:11].decode("ascii", "ignore").rstrip()
            sfn = f"{stem}.{ext}" if ext else stem
            cl, sz = struct.unpack_from("<HI", ent, 26)
            if lfn:
                u16 = b"".join(p for _, p in sorted(lfn)).split(b"\x00\x00", 1)[0]
                if len(u16) % 2:
                    u16 += b"\x00"
                name = u16.decode("utf-16le", "ignore")
                lfn.clear()
            else:
                name = sfn
            if name not in (".", ".."):
                entries.append((name, attr, cl, sz))
        return entries

    found: list[tuple[str, bytes]] = []

    def walk(raw: bytes, cur: str) -> None:
        for name, attr, cl, sz in parse_dir(raw):
            path = f"{cur}/{name}"
            if attr & 0x10:
                if cl >= 2:
                    walk(read_chain(cl), path)
            elif name.lower().endswith((".jpg", ".jpeg")) and cl >= 2:
                found.append((path, read_chain(cl, sz)))

    root_raw = disk.read_sectors(root_lba, root_secs)
    assert root_raw is not None
    walk(root_raw, drive_label)
    return found


def _find_captured_jpegs(nand_img: Path, sd_img: Path | None = None) -> list[tuple[str, bytes]]:
    found: list[tuple[str, bytes]] = []
    with VirtualNandDisk(nand_img) as disk:
        mbr = disk.read_sectors(0, 1)
        assert mbr is not None
        part1_lba = struct.unpack_from("<I", mbr, 0x1BE + 8)[0]
        part2_lba = struct.unpack_from("<I", mbr, 0x1CE + 8)[0]
        if part1_lba:
            found.extend(_find_partition_jpegs(disk, part1_lba, "C:"))
        if part2_lba:
            found.extend(_find_partition_jpegs(disk, part2_lba, "D:"))

    if sd_img is not None and sd_img.exists():
        with VirtualBlockDisk(sd_img) as sd:
            mbr = sd.read_sectors(0, 1)
            assert mbr is not None
            sd_lba = struct.unpack_from("<I", mbr, 0x1BE + 8)[0]
            if sd_lba:
                found.extend(_find_partition_jpegs(sd, sd_lba, "E:"))
    return found


def test_host_camera_source_synthetic_and_size() -> None:
    src = HostCameraSource("synthetic")
    src.start()
    try:
        assert not src.is_live_v4l2
        f1 = src.capture_image(320, 240)
        f2 = src.capture_image(320, 240)
        assert f1.size == (320, 240)
        assert f2.size == (320, 240)
        assert f1.tobytes() != f2.tobytes()
    finally:
        src.stop()


def test_rgb565_roundtrip_and_encode_jpeg() -> None:
    img = Image.new("RGB", (64, 48), (12, 200, 90))
    raw = image_to_rgb565(img)
    assert len(raw) == 64 * 48 * 2
    decoded = rgb565_to_image(raw, 64, 48)
    assert decoded.size == (64, 48)
    r, g, b = decoded.getpixel((32, 24))
    assert abs(r - 12) <= 8 and abs(g - 200) <= 4 and abs(b - 90) <= 8

    jpg = encode_jpeg(img, quality=85, max_size=8192)
    assert jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")
    opened = Image.open(io.BytesIO(jpg))
    assert opened.format == "JPEG" and opened.size == (64, 48)

    # Ensure max_size cap lowers quality/dimensions while keeping a valid decodable JPEG
    noisy = Image.effect_noise((320, 240), 60.0).convert("RGB")
    capped = encode_jpeg(noisy, quality=95, max_size=6000)
    assert capped.startswith(b"\xff\xd8")
    assert capped.endswith(b"\xff\xd9")
    assert len(capped) <= 6000
    with Image.open(io.BytesIO(capped)) as im_capped:
        im_capped.load()
        assert im_capped.format == "JPEG"
        assert im_capped.width >= 16 and im_capped.height >= 16

    # Impossibly tiny max_size must fail explicitly instead of silently truncating bytes
    with pytest.raises(ValueError, match="Cannot encode valid baseline JPEG"):
        encode_jpeg(noisy, quality=85, max_size=64)


def test_lcd_layer_rotate3_and_refresh_display() -> None:
    ram = ctypes.create_string_buffer(0x0040_0000)
    lcd = LcdDevice(ram)

    # Construct upright 240x320 image with distinct quadrant colors
    upright = Image.new("RGB", (LCD_WIDTH, LCD_HEIGHT))
    for y in range(LCD_HEIGHT):
        for x in range(LCD_WIDTH):
            if y < 160 and x < 120:
                upright.putpixel((x, y), (240, 16, 16))      # Top-left: Red
            elif y < 160:
                upright.putpixel((x, y), (16, 240, 16))      # Top-right: Green
            elif x < 120:
                upright.putpixel((x, y), (16, 16, 240))      # Bottom-left: Blue
            else:
                upright.putpixel((x, y), (240, 240, 240))    # Bottom-right: White

    # Pre-rotate ROTATE_270 (90 deg CW) so hardware rot=3 (90 deg CCW) restores upright image
    buf_img = upright.transpose(Image.Transpose.ROTATE_270)
    assert buf_img.size == (320, 240)
    rgb565 = image_to_rgb565(buf_img)
    buf_addr = 0x0010_0000
    ctypes.memmove(ctypes.addressof(ram) + buf_addr, rgb565, len(rgb565))

    lcd.write(0x0054, 4, (512 << 16) | 512)        # WROIOFS (0, 0)
    lcd.write(0x0060, 4, (LCD_HEIGHT << 16) | LCD_WIDTH)
    lcd.write(0x0070, 4, (3 << 11) | (1 << 9))       # Layer 0: rot=3, fmt=RGB565 (565=1<<9)
    lcd.write(0x0078, 4, (512 << 16) | 512)        # L0OFFSET (0, 0)
    lcd.write(0x007C, 4, buf_addr)
    lcd.write(0x0080, 4, (240 << 16) | 320)        # L0SIZE: h=240, w=320
    lcd.write(0x0050, 4, 0x8000_8000)              # Layer 0 enabled + LCM_EN (W2M off for first frame)
    lcd.write(0x000C, 4, 0x8000)                   # LCD_START
    assert lcd.frame_count == 1
    assert lcd.w2m_count == 0

    lcd.write(0x0050, 4, 0x8000_C000)              # Enable both LCM_EN + W2M_EN
    lcd.refresh_display()
    assert lcd.frame_count == 2
    assert lcd.w2m_count == 0  # refresh_display forces allow_w2m=False

    out = Image.frombytes("RGB", (LCD_WIDTH, LCD_HEIGHT), bytes(lcd.framebuffer))
    assert out.getpixel((40, 40))[0] > 200 and out.getpixel((40, 40))[1] < 40
    assert out.getpixel((200, 40))[1] > 200 and out.getpixel((200, 40))[0] < 40
    assert out.getpixel((40, 280))[2] > 200 and out.getpixel((40, 280))[0] < 40
    assert min(out.getpixel((200, 280))) > 200


def test_dsp_wav_sherif_handshakes() -> None:
    dsp = ShareDspDevice()
    dsp.write(0x01000414, 2, 0x0001)
    dsp.on_frame_tick()
    assert dsp.read(0x01000414, 2) == 0x0008

    for stop_val in (0x0002, 0x0004, 0x0010):
        dsp.write(0x01000414, 2, stop_val)
        dsp.on_frame_tick()
        assert dsp.read(0x01000414, 2) == 0x0000

    dsp.write(0x01000256, 2, 0x0800)
    dsp.on_frame_tick()
    assert dsp.read(0x01000256, 2) == 0x0000


def test_cli_camera_flags(monkeypatch, firmware_dir: Path) -> None:
    import run as run_mod

    monkeypatch.setenv("MTK6235_CONFIG", "")
    captured: dict[str, object] = {}

    class _DummyAudio:
        def shutdown(self) -> None:
            pass

    class _DummyDisk:
        def flush(self) -> None:
            pass

    class _DummyLcd:
        frame_count = 0
        saved_count = 0

    class _DummyDiag:
        fatal_error = None

    class _FakeMachine:
        def __init__(self, *args, **kwargs) -> None:
            captured["kwargs"] = kwargs
            self.syms = {}
            self.lcd = _DummyLcd()
            self.diag = _DummyDiag()
            self.audio = _DummyAudio()
            self.disk = _DummyDisk()
            self.sd_disk = None
            self.total_steps = 0
            self.irq_injected_count = 0

        def run(self, max_steps: int = 0) -> None:
            del max_steps

        def status_summary(self) -> str:
            return "ok"

    monkeypatch.setattr(run_mod, "MT6235Machine", _FakeMachine)

    monkeypatch.setattr(sys, "argv", ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10"])
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_camera"] is True
    assert captured["kwargs"]["camera_device"] == "synthetic"

    captured.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10", "--camera", "/dev/null"],
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_camera"] is True
    assert captured["kwargs"]["camera_device"] == "/dev/null"

    captured.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10", "--no-camera"],
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_camera"] is False
    assert captured["kwargs"]["camera_device"] is None


def test_camera_preview_and_capture_saves_valid_jpeg(
    tmp_path: Path, firmware_dir: Path, base_nand_image: Path, base_sd_image: Path
) -> None:
    nand_img = tmp_path / "cam_nand.img"
    sd_img = tmp_path / "cam_sd.img"
    shutil.copy2(base_nand_image, nand_img)
    shutil.copy2(base_sd_image, sd_img)

    with MT6235Machine(
        firmware_dir,
        disk_path=nand_img,
        sd_path=sd_img,
        enable_sd=True,
        enable_camera=True,
        camera_device="synthetic",
        enable_virtual_sim=True,
    ) as m:
        skipper = BootAnimSkipper(m)

        def wait_ticks(ticks: int) -> None:
            target = m.tdma_ticks + ticks
            while m.tdma_ticks < target and m.diag.fatal_error is None:
                ok, _ = m.step_slice(250_000)
                skipper.step()
                assert ok, m.diag.fatal_error

        def tap(key: str, post_ticks: int = 160) -> None:
            assert m.keypad.press(key)
            wait_ticks(25)
            assert m.keypad.release(key)
            wait_ticks(post_ticks)

        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            skipper.step()
            assert ok, m.diag.fatal_error
        assert "EntryIdleScreen" in m.milestones_hit
        wait_ticks(200)

        # Open Main Menu -> Camera (LSK -> DOWN -> DOWN -> OK)
        tap("LSK", 160)
        tap("DOWN", 120)
        tap("DOWN", 120)
        tap("OK", 250)

        assert m.camera.preview_active is True
        assert m.camera.preview_frame_count >= 5
        assert m.camera._layer_rotation_for_fb() == 3

        preview_img = Image.frombytes("RGB", (LCD_WIDTH, LCD_HEIGHT), bytes(m.lcd.framebuffer))
        top_colors = {preview_img.getpixel((x, 60)) for x in range(20, 220, 30)}
        assert len(top_colors) >= 3  # Distinct vertical color bars rendered upright

        # Trigger shutter capture
        tap("OK", 450)
        assert m.diag.fatal_error is None
        assert m.camera.capture_count >= 1
        assert m.camera.jpeg_encode_count >= 1

    jpgs = _find_captured_jpegs(nand_img, sd_img)
    assert any(path.startswith(("C:/照片/", "D:/照片/", "E:/照片/")) for path, _ in jpgs), (
        f"Expected captured photo, got {[p for p, _ in jpgs]}"
    )
    cap_path, cap_bytes = next((p, b) for p, b in jpgs if p.startswith(("C:/照片/", "D:/照片/", "E:/照片/")))
    assert cap_bytes.startswith(b"\xff\xd8")
    assert cap_bytes.endswith(b"\xff\xd9")
    with Image.open(io.BytesIO(cap_bytes)) as im:
        im.load()
        assert im.format == "JPEG"
        assert im.size == (240, 320), f"Unexpected JPEG size for {cap_path}: {im.size}"


def test_host_camera_source_stop_proc_teardown() -> None:
    import io as _io
    import threading

    src = HostCameraSource(device="synthetic")

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = _io.BytesIO(b"")
            self.stderr = _io.BytesIO(b"")
            self.terminated = False
            self.killed = False
            self.waited = False

        def poll(self) -> int | None:
            return 0 if self.waited else None

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self.waited = True
            return 0

    proc = _FakeProc()
    done = threading.Event()
    th = threading.Thread(target=lambda: done.wait(1.0), daemon=True)
    err_th = threading.Thread(target=lambda: done.wait(1.0), daemon=True)
    th.start()
    err_th.start()
    src._proc = proc  # type: ignore[assignment]
    src._thread = th
    src._err_thread = err_th
    src._using_v4l2 = True
    done.set()

    src._stop_proc()
    assert proc.terminated is True
    assert proc.waited is True
    assert proc.stdout.closed is True
    assert proc.stderr.closed is True
    assert src._proc is None
    assert src._thread is None
    assert src._err_thread is None
    assert src._using_v4l2 is False


def test_dsp_spe_and_pcm_record_d2c() -> None:
    class _FakeCirq:
        def __init__(self) -> None:
            self.raised: list[int] = []

        def raise_code(self, code: int) -> None:
            self.raised.append(code)

    cirq = _FakeCirq()
    dsp = ShareDspDevice(cirq=cirq)  # type: ignore[arg-type]

    # SPE SHERIF handshakes (AEC @ 0x01000344, ULNR @ 0x01000396, DLNR @ 0x010003AC)
    for spe_off in (0x01000344, 0x01000396, 0x010003AC):
        dsp.write(spe_off, 2, 0x0001)
    dsp.on_frame_tick()
    for spe_off in (0x01000344, 0x01000396, 0x010003AC):
        assert dsp.read(spe_off, 2) == 0x0002
        dsp.write(spe_off, 2, 0x0003)
    dsp.on_frame_tick()
    for spe_off in (0x01000344, 0x01000396, 0x010003AC):
        assert dsp.read(spe_off, 2) == 0x0000

    # WAV/PCM stop including 0x0040
    dsp.write(0x01000414, 2, 0x0040)
    dsp.on_frame_tick()
    assert dsp.read(0x01000414, 2) == 0x0000

    # DP_PCM_CTRL START (0x0200 -> 0x0400) & periodic 0xAA56 D2C every 4 ticks
    dsp.write(0x01000256, 2, 0x0200)
    dsp.on_frame_tick()
    assert dsp.read(0x01000256, 2) == 0x0400
    assert dsp.read(0x0100025A, 2) == 160
    assert cirq.raised == []

    for _ in range(4):
        dsp.on_frame_tick()
    assert dsp.read(0x01000008, 2) == 0xAA56
    assert dsp.read(0x01000258, 2) == 0
    assert dsp.read(0x0100025A, 2) == 160
    assert cirq.raised == [40]

    # Stop PCM recording (0x0800 -> 0x0000)
    dsp.write(0x01000008, 2, 0)
    dsp.write(0x01000256, 2, 0x0800)
    dsp.on_frame_tick()
    assert dsp.read(0x01000256, 2) == 0x0000

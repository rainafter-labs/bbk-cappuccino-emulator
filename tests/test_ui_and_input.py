from __future__ import annotations

import ctypes
import io
import shutil
import struct
import wave
from pathlib import Path

from PIL import Image
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0

from mtk6235.hle.audio import (
    SAMPLE_RATE,
    AudioController,
    _find_soundfont,
    _pcm_to_wav,
    _play_style_loops,
    _repeats_to_loops,
    decode_media_to_wav,
    synthesize_dual_tone,
    synthesize_imelody_to_wav,
    synthesize_tone_sequence,
)
from mtk6235.machine import SECONDARY_ROM_OFFSET, MT6235Machine
from mtk6235.mmio.cirq import CirqDevice
from mtk6235.mmio.keypad import KEY_INDEX, KeypadDevice
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH, LcdDevice
from mtk6235.platform import resolve_binary
from mtk6235.storage.mkdisk import build_sd_fat_image
from run import BootAnimSkipper


def test_lcd_device_compositing_colorkey_and_irq(tmp_path: Path) -> None:
    ram = ctypes.create_string_buffer(2 * 1024 * 1024)
    cirq = CirqDevice()
    cirq.write(0x0040, 4, 1 << 16)  # unmask LCD (code 16 == line 16)
    lcd = LcdDevice(ram_buf=ram, cirq=cirq, dump_dir=tmp_path)

    # Layer 0: 4x4 pure red RGB565 at 0x100000 (drawn over white background 0xFFFFFF)
    # RGB565 red = 0xF800, transparent key = 0x001F (blue)
    fb0_addr = 0x00100000
    pixels = bytearray()
    for y in range(4):
        for x in range(4):
            c = 0x001F if (x == 0 and y == 0) else 0xF800
            pixels.extend(c.to_bytes(2, "little"))
    ctypes.memmove(ctypes.addressof(ram) + fb0_addr, bytes(pixels), len(pixels))

    lcd.write(0x006C, 4, 0x00FFFFFF)  # white BG
    lcd.write(0x0054, 4, 0x02000200)  # ROI offset (512, 512)
    # Layer 0 LCON: RGB565 (1 << 9 = 0x200) + src_key_en (1 << 14 = 0x4000)
    lcd.write(0x0070, 4, 0x4200)
    lcd.write(0x0074, 4, 0x001F)  # key = blue
    lcd.write(0x0078, 4, 0x02020201)  # (lx=513, ly=514) -> screen (1, 2)
    lcd.write(0x007C, 4, fb0_addr)
    lcd.write(0x0080, 4, (4 << 16) | 4)
    lcd.write(0x0050, 4, 0x80000000)  # enable Layer 0
    lcd.write(0x0004, 4, 0x0001)      # LCD_INTEN
    lcd.write(0x000C, 4, 0x8000)      # LCD_START

    assert lcd.frame_count == 1
    assert lcd.saved_count == 1
    assert cirq.raised_counts.get(16) == 1
    assert lcd.read(0x0008, 4) == 1
    assert lcd.read(0x0008, 4) == 0  # read-clear

    img = Image.open(tmp_path / "frame_0001.png")
    assert img.size == (LCD_WIDTH, LCD_HEIGHT)
    # (1, 2) hit color key -> stays white BG; (2, 2) is red from Layer 0
    assert img.getpixel((1, 2)) == (255, 255, 255)
    assert img.getpixel((2, 2)) == (255, 0, 0)


def test_keypad_device_matrix_and_irq8() -> None:
    cirq = CirqDevice()
    kp = KeypadDevice(cirq=cirq)
    assert kp.read(0x0000, 2) == 0x0000
    assert kp.read(0x0004, 2) == 0xFFFF

    assert kp.press("OK")
    ok_bit = KEY_INDEX["OK"]
    assert ok_bit == 11
    assert kp.read(0x0000, 2) == 0x0001
    assert kp.read(0x0004, 2) == (0xFFFF & ~(1 << 11))
    assert cirq.raised_counts.get(8) == 1

    assert kp.press("DOWN")
    down_bit = KEY_INDEX["DOWN"]  # idx 39 -> word 2 (+0x0c), bit 7
    assert down_bit == 39
    assert kp.read(0x000C, 2) == (0xFFFF & ~(1 << 7))

    assert kp.release("OK")
    assert kp.read(0x0004, 2) == 0xFFFF
    assert kp.read(0x0000, 2) == 0x0001  # DOWN still held
    assert kp.release("DOWN")
    assert kp.read(0x0000, 2) == 0x0000


def test_boot_renders_lcd_and_handles_keypad_irq(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "ui_nand.img") as machine:
        # Boot until MMI_task starts AND first LCD frame has been rendered
        while machine.total_steps < 40_000_000 and (
            "MMI_task" not in machine.milestones_hit or machine.lcd.frame_count < 1
        ):
            ok, _ = machine.step_slice(50_000)
            assert ok, f"Boot failed: {machine.diag.fatal_error}"

        assert machine.lcd.frame_count >= 1
        # Verify non-uniform pixel content in captured 240x320 RGB framebuffer
        fb = machine.lcd.framebuffer
        assert len(fb) == LCD_WIDTH * LCD_HEIGHT * 3
        unique_samples = {tuple(fb[i : i + 3]) for i in range(0, len(fb), 99)}
        assert len(unique_samples) > 3

        # Press and release OK key and run slices to verify CIRQ IRQ 8 triggers Kbd_LISR cleanly
        assert machine.keypad.press("OK")
        for _ in range(20):
            ok, _ = machine.step_slice(50_000)
            assert ok, f"Error after keypad press: {machine.diag.fatal_error}"
        assert machine.keypad.release("OK")
        for _ in range(20):
            ok, _ = machine.step_slice(50_000)
            assert ok, f"Error after keypad release: {machine.diag.fatal_error}"

        assert machine.cirq.raised_counts.get(8, 0) >= 2
        assert machine.diag.fatal_error is None


def test_lcd_partial_roi_preserves_outer_pixels() -> None:
    ram = ctypes.create_string_buffer(2 * 1024 * 1024)
    lcd = LcdDevice(ram_buf=ram)

    # Layer 0: 240x320 solid blue RGB565 (0x001F) at 0x100000
    fb_addr = 0x00100000
    n_pixels = LCD_WIDTH * LCD_HEIGHT
    blue_frame = (0x001F).to_bytes(2, "little") * n_pixels
    ctypes.memmove(ctypes.addressof(ram) + fb_addr, blue_frame, len(blue_frame))

    lcd.write(0x0054, 4, (512 << 16) | 512)  # LCD_WROIOFS = (512, 512) -> screen (0, 0)
    lcd.write(0x0060, 4, (LCD_HEIGHT << 16) | LCD_WIDTH)  # LCD_WROISIZE
    lcd.write(0x0070, 4, 0x0200)  # RGB565
    lcd.write(0x0078, 4, (512 << 16) | 512)  # Layer 0 offset = (512, 512)
    lcd.write(0x007C, 4, fb_addr)
    lcd.write(0x0080, 4, (LCD_HEIGHT << 16) | LCD_WIDTH)
    lcd.write(0x0050, 4, 0x80000000)  # enable Layer 0
    lcd.write(0x000C, 4, 0x8000)

    # Update framebuffer to solid red (0xF800), but trigger partial ROI update at screen (10, 20) 4x4
    red_frame = (0xF800).to_bytes(2, "little") * n_pixels
    ctypes.memmove(ctypes.addressof(ram) + fb_addr, red_frame, len(red_frame))
    lcd.write(0x0054, 4, (532 << 16) | 522)  # (512+20, 512+10) -> screen (10, 20)
    lcd.write(0x0060, 4, (4 << 16) | 4)      # 4x4 partial ROI
    lcd.write(0x000C, 4, 0x8000)

    def px(x: int, y: int) -> tuple[int, int, int]:
        off = (y * LCD_WIDTH + x) * 3
        return (lcd.framebuffer[off], lcd.framebuffer[off + 1], lcd.framebuffer[off + 2])

    assert px(0, 0) == (0, 0, 255)
    assert px(9, 20) == (0, 0, 255)
    assert px(14, 23) == (0, 0, 255)
    assert px(10, 19) == (0, 0, 255)
    assert px(10, 24) == (0, 0, 255)
    assert px(10, 20) == (255, 0, 0)
    assert px(13, 23) == (255, 0, 0)


def test_lcd_w2m_writes_to_guest_ram_without_updating_display() -> None:
    ram = ctypes.create_string_buffer(2 * 1024 * 1024)
    cirq = CirqDevice()
    line = cirq.line_for_code(16)
    assert line is not None
    cirq.write(0x0040, 4, 1 << line)
    lcd = LcdDevice(ram_buf=ram, cirq=cirq)

    # Layer 0: 2x2 distinct RGB565 pixels at 0x100000
    src_addr = 0x00100000
    pixels = [0xF800, 0x07E0, 0x001F, 0xFFFF]
    src_bytes = b"".join(p.to_bytes(2, "little") for p in pixels)
    ctypes.memmove(ctypes.addressof(ram) + src_addr, src_bytes, len(src_bytes))

    w2m_addr = 0x00180000
    lcd.write(0x0054, 4, (512 << 16) | 512)  # ROI offset (0, 0)
    lcd.write(0x0060, 4, (2 << 16) | 2)      # ROI 2x2
    lcd.write(0x0070, 4, 0x0200)             # Layer 0 RGB565
    lcd.write(0x0078, 4, (512 << 16) | 512)  # Layer 0 offset (0, 0)
    lcd.write(0x007C, 4, src_addr)
    lcd.write(0x0080, 4, (2 << 16) | 2)
    lcd.write(0x0048, 4, 0x0000)             # W2MCON: packed RGB565
    lcd.write(0x004C, 4, w2m_addr)           # W2MADDR
    lcd.write(0x0050, 4, 0x80004000)         # Layer 0 enabled + W2M=1 (bit 14), ENC=0 (bit 15)
    lcd.write(0x0004, 4, 0x0001)             # LCD_INTEN
    lcd.write(0x000C, 4, 0x8000)             # LCD_START

    assert lcd.w2m_count == 1
    assert lcd.frame_count == 0
    assert bytes(lcd.framebuffer) == bytes(LCD_WIDTH * LCD_HEIGHT * 3)
    assert cirq.raised_counts.get(16) == 1
    assert lcd.read(0x0008, 4) == 1
    assert bytes(ram[w2m_addr : w2m_addr + 8]) == src_bytes

    # Block mode (W2MCON bit 3 = 0x0008) with MWIDTH stride = 4 pixels (8 bytes per row)
    w2m_stride_addr = 0x00190000
    sentinel = b"\xAA\xBB\xCC\xDD" * 4
    ctypes.memmove(ctypes.addressof(ram) + w2m_stride_addr, sentinel, len(sentinel))
    lcd.write(0x0040, 4, 4)                  # LCD_MWIDTH = 4 px
    lcd.write(0x0048, 4, 0x0008)             # W2MCON: RGB565 + block_mode
    lcd.write(0x004C, 4, w2m_stride_addr)
    lcd.write(0x000C, 4, 0x8000)

    assert lcd.w2m_count == 2
    assert lcd.frame_count == 0
    assert bytes(ram[w2m_stride_addr : w2m_stride_addr + 4]) == src_bytes[0:4]
    assert bytes(ram[w2m_stride_addr + 4 : w2m_stride_addr + 8]) == b"\xAA\xBB\xCC\xDD"
    assert bytes(ram[w2m_stride_addr + 8 : w2m_stride_addr + 12]) == src_bytes[4:8]


def test_boot_reaches_desktop_and_opens_main_menu(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "desktop_nand.img") as machine:

        delay_armed = [False]
        screens: list[int] = []
        delay_addr = machine.syms.get("delay_animation_play")
        assert delay_addr is not None
        entry_scr_addr = machine.syms.get("EntryNewScreen")
        assert entry_scr_addr is not None

        def _on_delay(_uc: object, _a: int, _s: int, _ud: object) -> None:
            delay_armed[0] = True

        def _on_screen(uc: object, _a: int, _s: int, _ud: object) -> None:
            screens.append(uc.reg_read(UC_ARM_REG_R0))  # type: ignore[attr-defined]

        machine.uc.hook_add(UC_HOOK_CODE, _on_delay, begin=delay_addr & ~1, end=delay_addr & ~1)
        machine.uc.hook_add(UC_HOOK_CODE, _on_screen, begin=entry_scr_addr & ~1, end=entry_scr_addr & ~1)

        stage = 0
        action_step = 0
        desktop_step: int | None = None

        while machine.total_steps < 250_000_000:
            ok, _ = machine.step_slice(50_000)
            assert ok, f"Emulation failed: {machine.diag.fatal_error}"
            assert "DRV_POWEROFF" not in machine.milestones_hit

            if stage == 0 and delay_armed[0] and machine.lcd.frame_count >= 9:
                assert machine.keypad.press("OK")
                stage = 1
                action_step = machine.total_steps
            elif stage == 1 and machine.total_steps - action_step >= 1_500_000:
                assert machine.keypad.release("OK")
                stage = 2

            if desktop_step is None and (
                "EntryScrnSimErrorScreen" in machine.milestones_hit
                or "EntryIdleScreen" in machine.milestones_hit
            ):
                desktop_step = machine.total_steps

            if stage == 2 and desktop_step is not None and machine.total_steps >= desktop_step + 20_000_000:
                assert machine.keypad.press("LSK")
                stage = 3
                action_step = machine.total_steps
            elif stage == 3 and machine.total_steps - action_step >= 1_500_000:
                assert machine.keypad.release("LSK")
                stage = 4
            elif stage == 4 and 9732 in screens and machine.total_steps >= action_step + 15_000_000:
                break

        assert machine.diag.fatal_error is None
        assert "EntryScrnSimErrorScreen" in machine.milestones_hit or "EntryIdleScreen" in machine.milestones_hit
        assert machine.lcd.w2m_count > 0
        assert 9732 in screens  # Main menu (exit_main_menu screen ID)
        fb = machine.lcd.framebuffer
        unique_samples = {tuple(fb[i : i + 3]) for i in range(0, len(fb), 99)}
        assert len(unique_samples) > 10


def test_lcd_odd_width_and_alpha_formats() -> None:
    ram = ctypes.create_string_buffer(2 * 1024 * 1024)
    lcd = LcdDevice(ram_buf=ram)

    # Layer 0: odd width 83x5 RGB565 (triggers SDL2 4-byte row pitch padding)
    w, h = 83, 5
    l0_addr = 0x00100000
    src565 = bytearray()
    for y in range(h):
        for x in range(w):
            # Unique pattern so any row-pitch skew fails immediately
            c565 = ((x & 0x1F) << 11) | (((y * 12) & 0x3F) << 5) | (((x + y) & 0x1F))
            src565.extend(struct.pack("<H", c565))
    ctypes.memmove(ctypes.addressof(ram) + l0_addr, bytes(src565), len(src565))

    # Layer 1: 4x1 ARGB8888 (fmt=0, bit 19) with a=0 transparent, a=255 opaque green, a=128 blended
    l1_addr = 0x00110000
    argb = bytes([
        255, 0, 0, 0,     # (0,0): B=255, alpha=0 -> invisible
        0, 255, 0, 255,   # (1,0): G=255, alpha=255 -> solid green
        0, 0, 255, 128,   # (2,0): R=255, alpha=128 -> semi-transparent red
        255, 255, 255, 255,
    ])
    ctypes.memmove(ctypes.addressof(ram) + l1_addr, argb, len(argb))

    # Layer 2: 2x1 BGR24 (fmt=3) with colorkey=0x112233 at (0,0) and opaque 0x445566 at (1,0)
    l2_addr = 0x00120000
    bgr24 = bytes([0x33, 0x22, 0x11, 0x66, 0x55, 0x44])
    ctypes.memmove(ctypes.addressof(ram) + l2_addr, bgr24, len(bgr24))

    lcd.write(0x006C, 4, 0x00000000)  # black BG
    lcd.write(0x0054, 4, ((512 + 2) << 16) | (512 + 1))  # ROI screen (1, 2)
    lcd.write(0x0060, 4, (h << 16) | w)  # ROI 83x5

    # Configure Layer 0 at (1, 2)
    lcd.write(0x0070, 4, 0x0200)  # RGB565
    lcd.write(0x0078, 4, ((512 + 2) << 16) | (512 + 1))
    lcd.write(0x007C, 4, l0_addr)
    lcd.write(0x0080, 4, (h << 16) | w)

    # Verify odd-width W2M RGB565 -> ARGB8888 -> RGB888 with Layer 0 alone
    w2m565 = 0x00180000
    lcd.write(0x0048, 4, 0x0000)  # packed RGB565
    lcd.write(0x004C, 4, w2m565)
    lcd.write(0x0050, 4, 0x80004000)  # Layer 0 + W2M only
    lcd.write(0x000C, 4, 0x8000)
    assert bytes(ram[w2m565 : w2m565 + len(src565)]) == bytes(src565)

    w2m32 = 0x00190000
    lcd.write(0x0048, 4, 0x0002)  # ARGB8888
    lcd.write(0x004C, 4, w2m32)
    lcd.write(0x000C, 4, 0x8000)
    last_px = w2m32 + (w * h - 1) * 4
    assert ram[last_px + 3] == b"\xFF"

    w2m24 = 0x001A0000
    lcd.write(0x0048, 4, 0x0004)  # RGB888 (BGR byte order)
    lcd.write(0x004C, 4, w2m24)
    lcd.write(0x000C, 4, 0x8000)
    # Pixel (82, 4): r5=18 -> 0x94, g6=48 -> 0xC2/0xC3, b5=22 -> 0xB4/0xB5
    p82_4 = w2m24 + ((4 * w + 82) * 3)
    b82, g82, r82 = bytes(ram[p82_4 : p82_4 + 3])
    assert (r82 >> 3, g82 >> 2, b82 >> 3) == (18, 48, 22)

    # Now composite Layer 0 + Layer 1 (at (1, 2)) + Layer 2 (at (11, 2)) onto LCM display
    lcd.write(0x0090, 4, 0x00080000)  # Layer 1 ARGB8888
    lcd.write(0x0098, 4, ((512 + 2) << 16) | (512 + 1))
    lcd.write(0x009C, 4, l1_addr)
    lcd.write(0x00A0, 4, (1 << 16) | 4)

    lcd.write(0x00B0, 4, (3 << 9) | (1 << 14))  # Layer 2 BGR24 + colorkey
    lcd.write(0x00B4, 4, 0x00112233)
    lcd.write(0x00B8, 4, ((512 + 2) << 16) | (512 + 11))
    lcd.write(0x00BC, 4, l2_addr)
    lcd.write(0x00C0, 4, (1 << 16) | 2)

    lcd.write(0x0050, 4, 0xE0008000)  # Layers 0, 1, 2 + LCM display
    lcd.write(0x000C, 4, 0x8000)

    def px(x: int, y: int) -> tuple[int, int, int]:
        off = (y * LCD_WIDTH + x) * 3
        return (lcd.framebuffer[off], lcd.framebuffer[off + 1], lcd.framebuffer[off + 2])

    assert px(1, 2) == (0, 0, 0)         # Layer 1 alpha=0 preserved Layer 0 (0,0,0)
    assert px(2, 2) == (0, 255, 0)       # Layer 1 alpha=255 solid green
    assert px(3, 2)[0] > 100             # Layer 1 alpha=128 blended red
    assert px(11, 2) != (0x11, 0x22, 0x33)  # Layer 2 colorkey skipped
    assert px(12, 2) == (0x44, 0x55, 0x66)  # Layer 2 opaque BGR24 drawn
    pr, pg, pb = px(83, 6)               # Layer 0 odd-width bottom-right corner unskewed
    assert (pr >> 3, pg >> 2, pb >> 3) == (18, 48, 22)


def test_audio_tone_synth_and_no_sim_calllog_no_crash(tmp_path: Path, firmware_dir: Path) -> None:
    pcm = synthesize_dual_tone(1200, 0, 80)
    assert len(pcm) > 1000
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert max(abs(s) for s in samples) > 1000

    seq_pcm = synthesize_tone_sequence([(800, 1000, 40, 20), (1200, 0, 40, 0)])
    assert len(seq_pcm) > len(pcm)

    # Without SIM card, opening 通讯记录 shows "需要SIM卡才能操作" popup + plays alert tone
    # and MUST NOT crash with l1audio\tone2.c:1035 expr='I < 100'.
    with MT6235Machine(
        firmware_dir,
        disk_path=tmp_path / "nosim_nand.img",
        enable_sd=False,
        enable_virtual_sim=False,
    ) as m:
        skipper = BootAnimSkipper(m)
        while "EntryScrnSimErrorScreen" not in m.milestones_hit and m.total_steps < 100_000_000:
            ok, _ = m.step_slice(250_000)
            assert ok, m.diag.fatal_error
            skipper.step()

        def tap(key: str, wait_ticks: int = 160) -> None:
            assert m.keypad.press(key)
            t_rel = m.tdma_ticks + 30
            t_end = m.tdma_ticks + wait_ticks
            released = False
            while m.tdma_ticks < t_end:
                ok, _ = m.step_slice(250_000)
                assert ok, m.diag.fatal_error
                skipper.step()
                if not released and m.tdma_ticks >= t_rel:
                    assert m.keypad.release(key)
                    released = True

        tap("LSK", 160)   # Main menu
        tap("UP", 80)
        tap("OK", 200)    # 通讯记录 (triggers SIM error popup + tone)
        tap("RSK", 120)
        tap("DOWN", 80)
        tap("LEFT", 80)
        assert m.diag.fatal_error is None
        assert m.hooks.hit_counts.get("KT_StopAndWait", 0) >= 1 or m.hooks.hit_counts.get("KT_Stop", 0) >= 1


def test_boot_with_virtual_sim_and_sd_card(tmp_path: Path, firmware_dir: Path) -> None:
    sd_src = tmp_path / "sd_src"
    (sd_src / "系统文件" / "Englishto").mkdir(parents=True)
    pn_payload = b"PNQ_TEST_DATA_" * 32
    (sd_src / "系统文件" / "PhoneNumberQuery.dat").write_bytes(pn_payload)
    (sd_src / "系统文件" / "Englishto" / "hello.dzd").write_bytes(b"DZD_DATA")

    sd_img = tmp_path / "sd_test.img"
    build_sd_fat_image(
        sd_img,
        pack_dir=None,
        extra_tree=sd_src,
        total_sectors=40_000,
        sectors_per_cluster=4,
    )

    with MT6235Machine(
        firmware_dir,
        disk_path=tmp_path / "sim_sd_nand.img",
        sd_path=sd_img,
        enable_sd=True,
        enable_virtual_sim=True,
    ) as m:
        skipper = BootAnimSkipper(m)
        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            assert ok, f"Boot failed: {m.diag.fatal_error}"
            assert "EntryScrnSimErrorScreen" not in m.milestones_hit
            skipper.step()

        assert "EntryIdleScreen" in m.milestones_hit
        assert m.sd_disk is not None and m.sd_disk.mounted is True
        assert m.virtual_sim is not None and m.virtual_sim.apdu_count > 10
        assert m.virtual_sim.attach_count >= 1

        # Wait briefly so RAC -> L4C -> MMI processes registration & RSSI ILMs
        t_wait = m.tdma_ticks + 220
        while m.tdma_ticks < t_wait:
            ok, _ = m.step_slice(250_000)
            assert ok, m.diag.fatal_error
            skipper.step()

        assert m.ilm_injector.dispatched_count >= 3
        assert m.uc.mem_read(0xF05085CC + 2, 1)[0] == 2  # g_pwr_context current_service_type == FULL_SERVICE
        assert m.uc.mem_read(0xF1649A62, 1)[0] == 100    # gSignalStrengthLevel == 100
        prov_raw = bytes(m.uc.mem_read(0xF1649A7E, 40))
        prov_chars = []
        for idx in range(0, len(prov_raw), 2):
            code_u = struct.unpack("<H", prov_raw[idx : idx + 2])[0]
            if code_u == 0:
                break
            prov_chars.append(chr(code_u))
        assert "中国移动" in "".join(prov_chars)

        mp4 = m.read_guest_file(r"D:\POWERONOFF.mp4")
        assert mp4 is not None and len(mp4) > 1000 and b"ftyp" in mp4[:64]
        assert m.read_guest_file(r"E:\系统文件\PhoneNumberQuery.dat") == pn_payload

        # Navigate into Main Menu -> 通讯记录 (now opens directly instead of SIM error!)
        def tap(key: str, wait_ticks: int = 160) -> None:
            assert m.keypad.press(key)
            t_rel = m.tdma_ticks + 30
            t_end = m.tdma_ticks + wait_ticks
            released = False
            while m.tdma_ticks < t_end:
                ok, _ = m.step_slice(250_000)
                assert ok, m.diag.fatal_error
                skipper.step()
                if not released and m.tdma_ticks >= t_rel:
                    assert m.keypad.release(key)
                    released = True

        tap("LSK", 160)
        tap("UP", 80)
        tap("OK", 200)
        assert m.diag.fatal_error is None


def test_audio_decoders_midi_imelody_and_loop_styles(firmware_dir: Path) -> None:
    imy = b"BEGIN:IMELODY\r\nVERSION:1.2\r\nBEAT:120\r\nMELODY:*4c3d3e3f3g2\r\nEND:IMELODY\r\n"
    imy_wav = synthesize_imelody_to_wav(imy)
    assert imy_wav is not None
    assert imy_wav[:4] == b"RIFF" and imy_wav[8:12] == b"WAVE"
    pcm = imy_wav[44:]
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert max(abs(s) for s in samples) > 1000
    assert decode_media_to_wav(imy) is not None

    sec_rom = (firmware_dir / "SECONDARY_ROM").read_bytes()
    midi_off = 0xAAD65A - SECONDARY_ROM_OFFSET
    midi_bytes = sec_rom[midi_off : midi_off + 0x123B]
    assert midi_bytes.startswith(b"MThd")
    if resolve_binary("fluidsynth") is not None and _find_soundfont() is not None:
        wav1 = decode_media_to_wav(midi_bytes)
        assert wav1 is not None and len(wav1) > 10_000
        assert wav1[:4] == b"RIFF" and wav1[8:12] == b"WAVE"
        wav2 = decode_media_to_wav(midi_bytes)
        assert wav2 is wav1

    assert _play_style_loops(0) == -1
    assert _play_style_loops(1) == -1
    assert _play_style_loops(2) == 0
    assert _repeats_to_loops(0) == -1
    assert _repeats_to_loops(1) == 0
    assert _repeats_to_loops(3) == 2


def test_game_bgm_sfx_no_crash_and_audio_events(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(
        firmware_dir,
        disk_path=tmp_path / "game_audio_nand.img",
        enable_sd=False,
        enable_virtual_sim=True,
    ) as m:
        skipper = BootAnimSkipper(m)
        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            assert ok, m.diag.fatal_error
            skipper.step()

        def wait_ticks(ticks: int) -> None:
            t_end = m.tdma_ticks + ticks
            while m.tdma_ticks < t_end:
                ok, _ = m.step_slice(250_000)
                assert ok, m.diag.fatal_error
                skipper.step()

        def tap(key: str, post_ticks: int = 120) -> None:
            assert m.keypad.press(key)
            wait_ticks(25)
            assert m.keypad.release(key)
            wait_ticks(post_ticks)

        wait_ticks(60)
        # Main menu -> 娱乐 -> 游戏 tab -> 游戏设置 -> enable 背景音效 & 音效
        tap("LSK", 140)
        tap("DOWN", 60)
        tap("DOWN", 60)
        tap("LEFT", 60)
        tap("OK", 140)
        tap("RIGHT", 100)
        tap("UP", 60)
        tap("OK", 140)
        tap("RIGHT", 60)
        tap("DOWN", 60)
        tap("RIGHT", 60)
        tap("OK", 420)  # Save popup auto-dismisses back to 游戏 list

        # Play 叠方块, exit via RSK x2, then enter 超级圈圈
        tap("DOWN", 60)
        tap("OK", 140)
        tap("OK", 200)
        tap("UP", 80)
        tap("RSK", 140)
        tap("RSK", 140)
        tap("DOWN", 60)
        tap("OK", 140)
        tap("OK", 200)

        assert m.diag.fatal_error is None
        assert m.cirq.raised_counts.get(40, 0) > 0
        assert any(ev.startswith("MMA_Open(") for ev in m.audio.events)
        assert any(ev.startswith("MMA_Play(") for ev in m.audio.events)
        assert any(ev.startswith("MMA_Stop(") for ev in m.audio.events)


def test_english_hall_stale_c_drive_redirect_to_sd(tmp_path: Path, firmware_dir: Path) -> None:
    sd_src = tmp_path / "sd_eng_src"
    (sd_src / "系统文件" / "Englishto").mkdir(parents=True)
    (sd_src / "系统文件" / "Englishto" / "dzd.cfg").write_bytes(b"[CFG]\r\n")
    (sd_src / "系统文件" / "Englishto" / "langln_wk_list.txt").write_bytes(b"")

    sd_img = tmp_path / "sd_eng.img"
    build_sd_fat_image(
        sd_img,
        pack_dir=None,
        extra_tree=sd_src,
        total_sectors=40_000,
        sectors_per_cluster=4,
    )

    with MT6235Machine(
        firmware_dir,
        disk_path=tmp_path / "eng_nand.img",
        sd_path=sd_img,
        enable_sd=True,
        enable_virtual_sim=True,
    ) as m:
        get_drv_addr = m.syms.get("mmi_langln_util_get_drive")
        ctx_ptr_addr = m.syms.get("g_langln_context_p")
        assert get_drv_addr is not None and ctx_ptr_addr is not None
        assert m.hooks.is_handled(get_drv_addr)

        skipper = BootAnimSkipper(m)
        while "EntryIdleScreen" not in m.milestones_hit and m.total_steps < 120_000_000:
            ok, _ = m.step_slice(250_000)
            assert ok, m.diag.fatal_error
            skipper.step()

        def wait_ticks(ticks: int) -> None:
            t_end = m.tdma_ticks + ticks
            while m.tdma_ticks < t_end:
                ok, _ = m.step_slice(250_000)
                assert ok, m.diag.fatal_error
                skipper.step()

        def tap(key: str, post_ticks: int = 120) -> None:
            assert m.keypad.press(key)
            wait_ticks(25)
            assert m.keypad.release(key)
            wait_ticks(post_ticks)

        # Simulate stale NVRAM drive 'C' cached in g_langln_context_p if already allocated
        ctx = struct.unpack("<I", bytes(m.uc.mem_read(ctx_ptr_addr, 4)))[0]
        if ctx != 0:
            m.uc.mem_write(ctx + 0x93BE, b"C")

        wait_ticks(40)
        # Main menu -> Briefcase -> 学习 tab -> 英语学堂
        tap("LSK", 140)
        tap("LEFT", 60)
        tap("OK", 140)
        tap("RIGHT", 80)
        tap("RIGHT", 80)
        tap("DOWN", 60)
        tap("DOWN", 60)
        tap("OK", 220)

        assert m.diag.fatal_error is None
        assert m.hooks.hit_counts.get("mmi_langln_util_get_drive", 0) >= 1
        ctx_after = struct.unpack("<I", bytes(m.uc.mem_read(ctx_ptr_addr, 4)))[0]
        assert ctx_after != 0
        assert bytes(m.uc.mem_read(ctx_after + 0x93BE, 1)) == b"E"


def test_play_media_file_portion_uses_millisecond_range() -> None:
    wav_1500ms = _pcm_to_wav(synthesize_dual_tone(440, 0, 1500))
    sliced = decode_media_to_wav(wav_1500ms, start_ms=400, end_ms=900)
    assert sliced is not None
    assert sliced[:4] == b"RIFF" and sliced[8:12] == b"WAVE"
    with wave.open(io.BytesIO(sliced), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        pcm = wf.readframes(len(sliced))
        frame_bytes = wf.getnchannels() * wf.getsampwidth()
        dur_s = (len(pcm) // frame_bytes) / wf.getframerate()
    assert 0.35 <= dur_s <= 0.65

    calls: list[tuple[int, bytes, int, int, int]] = []
    ctrl = AudioController(read_guest_file=lambda _p: wav_1500ms, enable_audio=True)

    def fake_play(
        channel_idx: int,
        raw_bytes: bytes,
        *,
        volume: float = 0.8,
        start_ms: int = 0,
        end_ms: int = 0,
        loops: int = 0,
        loop: bool | None = None,
        encoded: bool = False,
    ) -> None:
        del volume, loop
        assert not encoded
        calls.append((channel_idx, raw_bytes, start_ms, end_ms, loops))

    ctrl.backend.play_media_bytes_async = fake_play  # type: ignore[method-assign]

    ctrl.play_media_file(r"E:\test.wav", start_offset=400, end_offset=900)
    ctrl.play_media_file(r"E:\test.wav", start_offset=600, end_offset=0)

    assert len(calls) == 2
    assert len(calls[0][1]) == len(wav_1500ms)
    assert calls[0][2:4] == (400, 900)
    assert len(calls[1][1]) == len(wav_1500ms)
    assert calls[1][2:4] == (600, 0)


def test_virtual_sim_disabled_by_default(tmp_path: Path, monkeypatch, firmware_dir: Path) -> None:
    import inspect
    import sys

    monkeypatch.setenv("MTK6235_CONFIG", "")

    sig = inspect.signature(MT6235Machine.__init__)
    assert sig.parameters["enable_virtual_sim"].default is False

    with MT6235Machine(firmware_dir, disk_path=tmp_path / "default_sim_nand.img", enable_sd=False) as m:
        assert m.virtual_sim is None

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
            captured["args"] = args
            captured["kwargs"] = kwargs
            self.syms = {}
            self.lcd = _DummyLcd()
            self.diag = _DummyDiag()
            self.audio = _DummyAudio()
            self.disk = _DummyDisk()
            self.sd_disk = None
            self.total_steps = 0
            self.irq_injected_count = 0

        def run(self, max_steps: int = 0, slice_size: int = 250_000) -> None:
            del max_steps, slice_size

        def status_summary(self) -> str:
            return "ok"

    import run as run_mod

    monkeypatch.setattr(run_mod, "MT6235Machine", _FakeMachine)
    monkeypatch.setattr(sys, "argv", ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10"])
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_virtual_sim"] is False

    captured.clear()
    monkeypatch.setattr(
        sys, "argv", ["run.py", "--firmware", str(firmware_dir), "--headless", "--max-steps", "10", "--virtual-sim"]
    )
    assert run_mod.main() == 0
    assert captured["kwargs"]["enable_virtual_sim"] is True


def test_audio_controller_tracks_emulated_media_progress() -> None:
    ticks = [100]
    ctrl = AudioController(
        read_guest_file=lambda _p: b"ID3...",
        enable_audio=False,
        get_ticks=lambda: ticks[0],
    )

    assert ctrl.get_media_progress_ms() == 0

    ctrl.play_media_file(r"E:\我的音乐\song.mp3", start_offset=1000)
    ticks[0] += 1000
    assert 5500 <= ctrl.get_media_progress_ms() <= 5700

    ctrl.pause_media()
    paused_ms = ctrl.get_media_progress_ms()
    ticks[0] += 500
    assert ctrl.get_media_progress_ms() == paused_ms

    ctrl.resume_media()
    ticks[0] += 500
    resumed_ms = ctrl.get_media_progress_ms()
    assert 7800 <= resumed_ms <= 8100

    ctrl.set_media_progress_ms(30_000)
    assert ctrl.get_media_progress_ms() == 30_000
    ticks[0] += 217
    assert 30_950 <= ctrl.get_media_progress_ms() <= 31_050

    ctrl.stop_media()
    assert ctrl.get_media_progress_ms() == 0

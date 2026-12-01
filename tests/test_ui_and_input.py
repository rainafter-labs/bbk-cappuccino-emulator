from __future__ import annotations

import ctypes
from pathlib import Path

from PIL import Image

from mtk6235.machine import MT6235Machine
from mtk6235.mmio.cirq import CirqDevice
from mtk6235.mmio.keypad import KEY_INDEX, KeypadDevice
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH, LcdDevice

FW_DIR = Path(__file__).resolve().parent.parent / "firmware"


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


def test_boot_renders_lcd_and_handles_keypad_irq(tmp_path: Path) -> None:
    machine = MT6235Machine(FW_DIR, disk_path=tmp_path / "ui_nand.img")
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

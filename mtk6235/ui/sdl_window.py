from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable

import pygame

from ..mmio.lcd import LCD_HEIGHT, LCD_WIDTH

if TYPE_CHECKING:
    from ..machine import MT6235Machine

PC_KEY_MAP: dict[int, str] = {
    pygame.K_UP: "UP",
    pygame.K_DOWN: "DOWN",
    pygame.K_LEFT: "LEFT",
    pygame.K_RIGHT: "RIGHT",
    pygame.K_RETURN: "OK",
    pygame.K_SPACE: "OK",
    pygame.K_KP_ENTER: "OK",
    pygame.K_q: "LSK",
    pygame.K_F1: "LSK",
    pygame.K_e: "RSK",
    pygame.K_F2: "RSK",
    pygame.K_BACKSPACE: "RSK",
    pygame.K_0: "0",
    pygame.K_1: "1",
    pygame.K_2: "2",
    pygame.K_3: "3",
    pygame.K_4: "4",
    pygame.K_5: "5",
    pygame.K_6: "6",
    pygame.K_7: "7",
    pygame.K_8: "8",
    pygame.K_9: "9",
    pygame.K_KP0: "0",
    pygame.K_KP1: "1",
    pygame.K_KP2: "2",
    pygame.K_KP3: "3",
    pygame.K_KP4: "4",
    pygame.K_KP5: "5",
    pygame.K_KP6: "6",
    pygame.K_KP7: "7",
    pygame.K_KP8: "8",
    pygame.K_KP9: "9",
    pygame.K_ASTERISK: "STAR",
    pygame.K_KP_MULTIPLY: "STAR",
    pygame.K_MINUS: "STAR",
    pygame.K_HASH: "HASH",
    pygame.K_EQUALS: "HASH",
    pygame.K_SLASH: "HASH",
    pygame.K_c: "SEND",
    pygame.K_F3: "SEND",
    pygame.K_ESCAPE: "POWER",
    pygame.K_F4: "POWER",
}


def run_sdl_loop(
    machine: MT6235Machine,
    scale: int = 2,
    on_step: Callable[[], None] | None = None,
) -> int:
    """Run Unicorn slices in an interactive 240x320 scaled Pygame/SDL2 window."""
    scale = max(1, scale)
    win_w = LCD_WIDTH * scale
    win_h = LCD_HEIGHT * scale

    pygame.init()
    screen = pygame.display.set_mode((win_w, win_h))
    pygame.display.set_caption("BBK i518B (MT6235B) Emulator")
    clock = pygame.time.Clock()

    running = True
    exit_code = 0
    try:
        while running:
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    running = False
                    break
                if ev.type == pygame.KEYDOWN:
                    mapped = PC_KEY_MAP.get(ev.key)
                    if mapped is not None:
                        machine.keypad.press(mapped)
                elif ev.type == pygame.KEYUP:
                    mapped = PC_KEY_MAP.get(ev.key)
                    if mapped is not None:
                        machine.keypad.release(mapped)

            # Execute slices within ~15ms budget per ~30 FPS GUI tick so input stays responsive
            deadline = time.monotonic() + 0.015
            while running and time.monotonic() < deadline:
                ok, _ = machine.step_slice(50_000)
                if on_step is not None:
                    on_step()
                if not ok:
                    exit_code = 1
                    running = False
                    break

            surf = pygame.image.frombuffer(
                bytes(machine.lcd.framebuffer), (LCD_WIDTH, LCD_HEIGHT), "RGB"
            )
            if scale != 1:
                surf = pygame.transform.scale(surf, (win_w, win_h))
            screen.blit(surf, (0, 0))
            pygame.display.flip()
            clock.tick(30)
    finally:
        machine.disk.flush()
        pygame.quit()

    return exit_code

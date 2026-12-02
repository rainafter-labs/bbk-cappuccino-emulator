from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

import pygame

from ..machine import TDMA_TICK_SECONDS
from ..mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from ..platform import is_macos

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

_OS_MODIFIER_MASK = pygame.KMOD_META | pygame.KMOD_ALT | pygame.KMOD_CTRL


def process_sdl_event(
    ev: Any,
    keypad: Any,
    pressed_keys: set[str],
    *,
    platform: str | None = None,
) -> tuple[bool, bool]:
    """Handle one SDL event; return (should_quit, had_key_event)."""
    ev_type = ev.type
    if ev_type == pygame.QUIT:
        return True, False

    focus_lost_type = getattr(pygame, "WINDOWFOCUSLOST", -1)
    if ev_type == focus_lost_type or (
        ev_type == pygame.ACTIVEEVENT and getattr(ev, "gain", 1) == 0
    ):
        if pressed_keys:
            for key_name in list(pressed_keys):
                keypad.release(key_name)
            pressed_keys.clear()
        return False, False

    if ev_type == pygame.KEYDOWN:
        mod = int(getattr(ev, "mod", 0))
        if is_macos(platform) and ev.key == pygame.K_q and (mod & pygame.KMOD_META):
            return True, False
        if mod & _OS_MODIFIER_MASK:
            return False, False
        mapped = PC_KEY_MAP.get(ev.key)
        if mapped is not None:
            keypad.press(mapped)
            pressed_keys.add(mapped)
            return False, True
        return False, False

    if ev_type == pygame.KEYUP:
        mapped = PC_KEY_MAP.get(ev.key)
        mod = int(getattr(ev, "mod", 0))
        if mapped is not None and (mapped in pressed_keys or not (mod & _OS_MODIFIER_MASK)):
            pressed_keys.discard(mapped)
            keypad.release(mapped)
            return False, True
        return False, False

    return False, False


def run_sdl_loop(
    machine: MT6235Machine,
    scale: int = 2,
    on_step: Callable[[], None] | None = None,
    throttle: bool = True,
    window_title: str | None = None,
) -> int:
    """Run Unicorn slices in an interactive 240x320 scaled Pygame/SDL2 window."""
    scale = max(1, scale)
    win_w = LCD_WIDTH * scale
    win_h = LCD_HEIGHT * scale
    title = window_title or "BBK i518B (MT6235B) Emulator"

    audio_backend = getattr(getattr(machine, "audio", None), "backend", None)
    audio_enabled = bool(getattr(audio_backend, "enabled", False))
    sample_rate = int(getattr(audio_backend, "sample_rate", 44100))

    if audio_enabled:
        try:
            pygame.mixer.pre_init(sample_rate, -16, 2, 1024)
        except Exception:
            pass
    pygame.display.init()
    screen = pygame.display.set_mode((win_w, win_h))
    if hasattr(pygame.key, "stop_text_input"):
        try:
            pygame.key.stop_text_input()
        except Exception:
            pass
    pygame.display.set_caption(title)
    screen.fill((0, 0, 0))
    pygame.display.flip()
    clock = pygame.time.Clock()
    scaled_surf = (
        pygame.Surface((win_w, win_h), 0, 24, (0x0000FF, 0x00FF00, 0xFF0000, 0))
        if scale != 1
        else None
    )

    running = True
    exit_code = 0
    last_frame_count = -1
    wall_anchor: float | None = None
    tick_anchor = 0
    last_stat_wall = time.monotonic()
    last_stat_ticks = machine.tdma_ticks
    last_stat_frames = machine.lcd.frame_count
    slice_size = max(1, int(getattr(getattr(getattr(machine, "config", None), "runtime", None), "slice_size", 250_000)))
    pressed_keys: set[str] = set()

    try:
        while running:
            frame_start = time.monotonic()
            had_key_event = False
            for ev in pygame.event.get():
                should_quit, ev_key = process_sdl_event(ev, machine.keypad, pressed_keys)
                if ev_key:
                    had_key_event = True
                if should_quit:
                    running = False
                    break

            if not running:
                break

            # Reserve up to ~14ms per 60 Hz frame for emulation; pace RTOS to 1.0x real-time.
            deadline = frame_start + 0.014
            if not throttle or not machine._rtos_started:
                while running and time.monotonic() < deadline:
                    ok, _ = machine.step_slice(slice_size)
                    if on_step is not None:
                        on_step()
                    if not ok:
                        exit_code = 1
                        running = False
                        break
            else:
                if wall_anchor is None:
                    wall_anchor = frame_start
                    tick_anchor = machine.tdma_ticks
                target_ticks = tick_anchor + int((frame_start - wall_anchor) / TDMA_TICK_SECONDS)
                if target_ticks - machine.tdma_ticks > 22:  # Cap backlog (~100ms) after heavy work
                    wall_anchor = frame_start
                    tick_anchor = machine.tdma_ticks
                    target_ticks = tick_anchor + 4
                while (
                    running
                    and (machine.tdma_ticks < target_ticks or had_key_event)
                    and time.monotonic() < deadline
                ):
                    had_key_event = False
                    ok, _ = machine.step_slice(slice_size)
                    if on_step is not None:
                        on_step()
                    if not ok:
                        exit_code = 1
                        running = False
                        break

            if machine.lcd.frame_count != last_frame_count:
                last_frame_count = machine.lcd.frame_count
                if scaled_surf is None:
                    screen.blit(machine.lcd.fb_surface, (0, 0))
                else:
                    pygame.transform.scale(machine.lcd.fb_surface, (win_w, win_h), scaled_surf)
                    screen.blit(scaled_surf, (0, 0))
                pygame.display.flip()

            now = time.monotonic()
            dt = now - last_stat_wall
            if dt >= 1.0:
                speed = ((machine.tdma_ticks - last_stat_ticks) * TDMA_TICK_SECONDS) / dt
                fps = (machine.lcd.frame_count - last_stat_frames) / dt
                pygame.display.set_caption(f"{title} | {speed:.2f}x | {fps:.0f} FPS")
                last_stat_wall = now
                last_stat_ticks = machine.tdma_ticks
                last_stat_frames = machine.lcd.frame_count

            clock.tick(60)
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        if hasattr(machine, "close"):
            machine.close()
        else:
            if getattr(machine, "network", None) is not None:
                machine.network.shutdown()
            machine.camera.shutdown()
            machine.audio.shutdown()
            machine.disk.flush()
            if machine.sd_disk is not None:
                machine.sd_disk.close()
        pygame.quit()

    return exit_code

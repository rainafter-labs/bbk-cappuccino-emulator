from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .machine import MT6235Machine


class BootAnimSkipper:
    """Automatically presses and releases OK once boot animation key handlers are armed."""

    def __init__(self, machine: MT6235Machine) -> None:
        self._machine = machine
        self._armed = False
        self._pressed = False
        self._released = False
        self._press_tick = 0
        sym = machine.syms.get_symbol("delay_animation_play")
        if sym is not None and not machine.hooks.is_handled(sym.addr):

            def _on_delay(_uc: object, _addr: int) -> None:
                self._armed = True

            machine.hooks.register(
                "BootAnimSkipper.delay_animation_play",
                sym.addr,
                _on_delay,
                return_to_lr=False,
                thumb=(sym.kind == "T"),
                oneshot=True,
            )
        elif sym is not None:
            self._armed = True

    def step(self) -> None:
        if self._released or not self._armed:
            return
        if not self._pressed:
            # Wait until frame 9 so synchronous bootup NVRAM reads finish and won't call ClearKeyEvents
            if self._machine.lcd.frame_count >= 9:
                self._machine.keypad.press("OK")
                self._pressed = True
                self._press_tick = self._machine.tdma_ticks
        elif self._machine.tdma_ticks - self._press_tick >= 30:
            self._machine.keypad.release("OK")
            self._released = True

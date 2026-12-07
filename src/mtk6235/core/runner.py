from __future__ import annotations

import math
import queue
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .machine import MT6235Machine

TDMA_TICK_SECONDS = 0.0046153846  # ~4.615ms GSM TDMA frame


@dataclass(frozen=True)
class RunnerStats:
    """Periodic execution speed and frame rate snapshot for UI and sidecar telemetry."""

    speed: float
    fps: float
    tdma_ticks: int
    total_steps: int
    frame_count: int
    paused: bool


class MachineRunner:
    """Drives MT6235Machine slices with 1.0x TDMA wall-clock pacing and slice-boundary commands."""

    def __init__(
        self,
        machine: MT6235Machine | Any,
        *,
        throttle: bool = True,
        speed: float = 1.0,
        slice_size: int | None = None,
        frame_budget_s: float = 0.014,
        max_backlog_ticks: int = 22,
        backlog_reset_lead_ticks: int = 4,
        on_step: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.machine = machine
        self.throttle = bool(throttle)
        self._speed = self._validate_speed(speed)
        if slice_size is None:
            cfg_slice = getattr(getattr(getattr(machine, "config", None), "runtime", None), "slice_size", 250_000)
            slice_size = int(cfg_slice)
        self.slice_size = max(1, int(slice_size))
        self.frame_budget_s = max(0.0, float(frame_budget_s))
        self.max_backlog_ticks = max(1, int(max_backlog_ticks))
        self.backlog_reset_lead_ticks = max(0, int(backlog_reset_lead_ticks))
        self.on_step = on_step
        self._clock = clock

        self._commands: queue.Queue[Callable[[], None]] = queue.Queue()
        self._paused = False
        self.exit_code = 0

        self._wall_anchor: float | None = None
        self._tick_anchor = int(getattr(machine, "tdma_ticks", 0))
        self._last_stat_wall = float(clock())
        self._last_stat_ticks = int(getattr(machine, "tdma_ticks", 0))
        self._last_stat_frames = self._read_frame_count()
        self._last_speed = 0.0
        self._last_fps = 0.0

    @staticmethod
    def _validate_speed(speed: float) -> float:
        val = float(speed)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"Runner speed must be a finite positive float, got {speed!r}")
        return val

    def _read_frame_count(self) -> int:
        lcd = getattr(self.machine, "lcd", None)
        return int(getattr(lcd, "frame_count", 0))

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def speed(self) -> float:
        return self._speed

    def enqueue(self, fn: Callable[[], None]) -> None:
        """Queue a callback to run strictly between instruction slices."""
        self._commands.put(fn)

    def drain_commands(self) -> int:
        """Execute all currently queued slice-boundary commands in FIFO order."""
        count = 0
        while True:
            try:
                fn = self._commands.get_nowait()
            except queue.Empty:
                break
            fn()
            count += 1
        return count

    def reset_pacing(self) -> None:
        """Clear the wall-clock pacing anchor so resumption does not trigger a burst catch-up."""
        self._wall_anchor = None
        self._tick_anchor = int(getattr(self.machine, "tdma_ticks", 0))

    def pause(self) -> None:
        self._paused = True
        self.reset_pacing()

    def resume(self) -> None:
        self._paused = False
        self.reset_pacing()

    def set_speed(self, speed: float) -> None:
        self._speed = self._validate_speed(speed)
        self.reset_pacing()

    def set_throttle(self, throttle: bool) -> None:
        self.throttle = bool(throttle)
        self.reset_pacing()

    def _step_once(self) -> bool:
        ok, _ = self.machine.step_slice(self.slice_size)
        if self.on_step is not None:
            self.on_step()
        if not ok:
            self.exit_code = 1
            return False
        return True

    def run_frame(self, *, had_key_event: bool = False) -> bool:
        """Advance emulation for one ~14ms host frame budget; return False if machine halted with error."""
        frame_start = float(self._clock())
        self.drain_commands()
        if self._paused:
            self._wall_anchor = None
            return True

        deadline = frame_start + self.frame_budget_s
        if not self.throttle or not getattr(self.machine, "_rtos_started", False):
            while not self._paused and self._clock() < deadline:
                if not self._step_once():
                    return False
                self.drain_commands()
            return True

        if self._wall_anchor is None:
            self._wall_anchor = frame_start
            self._tick_anchor = int(self.machine.tdma_ticks)

        effective_tick_s = TDMA_TICK_SECONDS / self._speed
        target_ticks = self._tick_anchor + int((frame_start - self._wall_anchor) / effective_tick_s)
        if target_ticks - int(self.machine.tdma_ticks) > self.max_backlog_ticks:
            self._wall_anchor = frame_start
            self._tick_anchor = int(self.machine.tdma_ticks)
            target_ticks = self._tick_anchor + self.backlog_reset_lead_ticks

        pending_key = bool(had_key_event)
        while (
            not self._paused
            and (int(self.machine.tdma_ticks) < target_ticks or pending_key)
            and self._clock() < deadline
        ):
            pending_key = False
            if not self._step_once():
                return False
            self.drain_commands()

        return True

    def sample_stats(self, interval_s: float = 1.0) -> RunnerStats | None:
        """Compute speed (x real-time) and LCD FPS when at least `interval_s` has elapsed."""
        now = float(self._clock())
        dt = now - self._last_stat_wall
        if dt < interval_s or dt <= 0.0:
            return None
        cur_ticks = int(getattr(self.machine, "tdma_ticks", 0))
        cur_frames = self._read_frame_count()
        speed = ((cur_ticks - self._last_stat_ticks) * TDMA_TICK_SECONDS) / dt
        fps = (cur_frames - self._last_stat_frames) / dt
        self._last_stat_wall = now
        self._last_stat_ticks = cur_ticks
        self._last_stat_frames = cur_frames
        self._last_speed = speed
        self._last_fps = fps
        return RunnerStats(
            speed=speed,
            fps=fps,
            tdma_ticks=cur_ticks,
            total_steps=int(getattr(self.machine, "total_steps", 0)),
            frame_count=cur_frames,
            paused=self._paused,
        )

    def snapshot_stats(self) -> RunnerStats:
        """Return current counters together with the most recently sampled speed and FPS."""
        return RunnerStats(
            speed=self._last_speed,
            fps=self._last_fps,
            tdma_ticks=int(getattr(self.machine, "tdma_ticks", 0)),
            total_steps=int(getattr(self.machine, "total_steps", 0)),
            frame_count=self._read_frame_count(),
            paused=self._paused,
        )

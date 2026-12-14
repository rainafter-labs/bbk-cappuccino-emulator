from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from mtk6235.core.runner import TDMA_TICK_SECONDS, MachineRunner


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


class FakeMachine:
    def __init__(
        self,
        *,
        rtos_started: bool = False,
        ticks_per_slice: int = 1,
        frames_per_slice: int = 0,
        clock: FakeClock | None = None,
        step_wall_s: float = 0.001,
        fail_on_slice: int | None = None,
    ) -> None:
        self._rtos_started = rtos_started
        self.tdma_ticks = 0
        self.total_steps = 0
        self.lcd = SimpleNamespace(frame_count=0)
        self.config = SimpleNamespace(runtime=SimpleNamespace(slice_size=123_456))
        self.ticks_per_slice = ticks_per_slice
        self.frames_per_slice = frames_per_slice
        self.clock = clock
        self.step_wall_s = step_wall_s
        self.fail_on_slice = fail_on_slice
        self.slices_run: list[int] = []
        self.in_slice = False
        self.on_slice_callback = None

    def step_slice(self, count: int) -> tuple[bool, int]:
        assert not self.in_slice
        self.in_slice = True
        try:
            self.slices_run.append(count)
            idx = len(self.slices_run)
            if self.on_slice_callback is not None:
                self.on_slice_callback(idx)
            if self.clock is not None and self.step_wall_s > 0:
                self.clock.advance(self.step_wall_s)
            if self.fail_on_slice is not None and idx >= self.fail_on_slice:
                return False, count
            self.total_steps += count
            if self._rtos_started:
                self.tdma_ticks += self.ticks_per_slice
            self.lcd.frame_count += self.frames_per_slice
            return True, count
        finally:
            self.in_slice = False


def test_runner_module_does_not_import_pygame() -> None:
    runner_path = Path(__file__).resolve().parent.parent / "src" / "mtk6235" / "core" / "runner.py"
    tree = ast.parse(runner_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "pygame" not in imported


def test_headless_lcd_and_camera_imaging_do_not_import_pygame() -> None:
    import subprocess
    import sys

    code = (
        "import ctypes, sys; "
        "from PIL import Image; "
        "import mtk6235.mmio.lcd, mtk6235.hle.camera.imaging, mtk6235.server.bridges; "
        "ram = ctypes.create_string_buffer(256 * 1024); "
        "lcd = mtk6235.mmio.lcd.LcdDevice(ram); "
        "raw = mtk6235.hle.camera.imaging.image_to_rgb565(Image.new('RGB', (16, 16), (255, 0, 0))); "
        "img = mtk6235.hle.camera.imaging.rgb565_to_image(raw, 16, 16); "
        "assert img.size == (16, 16); "
        "assert 'pygame' not in sys.modules, list(sys.modules)"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"stdout={res.stdout!r}, stderr={res.stderr!r}"


def test_runner_unthrottled_before_rtos_uses_frame_budget() -> None:
    clock = FakeClock(10.0)
    machine = FakeMachine(rtos_started=False, clock=clock, step_wall_s=0.005)
    step_events: list[int] = []
    runner = MachineRunner(
        machine,
        throttle=True,
        frame_budget_s=0.014,
        on_step=lambda: step_events.append(len(machine.slices_run)),
        clock=clock,
    )

    assert runner.slice_size == 123_456
    assert runner.run_frame() is True
    # 10.000 -> 10.005 -> 10.010 -> 10.015 (exceeds deadline 10.014 after 3 slices)
    assert len(machine.slices_run) == 3
    assert step_events == [1, 2, 3]


def test_runner_rtos_pacing_and_speed_multiplier() -> None:
    clock = FakeClock(0.0)
    machine = FakeMachine(rtos_started=True, ticks_per_slice=1, clock=clock, step_wall_s=0.0005)
    runner = MachineRunner(machine, throttle=True, speed=1.0, frame_budget_s=0.014, clock=clock)

    # First frame establishes wall_anchor=0.0, target_ticks=0 -> 0 slices unless key event
    assert runner.run_frame() is True
    assert len(machine.slices_run) == 0

    # Advance 3 TDMA ticks (~13.85ms): target_ticks = 3 -> runs 3 slices
    clock.now = 3.1 * TDMA_TICK_SECONDS
    assert runner.run_frame() is True
    assert machine.tdma_ticks == 3
    assert len(machine.slices_run) == 3

    # Switch to 2.0x speed: advancing 2 real ticks targets 4 emulated ticks
    runner.set_speed(2.0)
    assert runner.run_frame() is True  # sets new anchor at tdma_ticks=3
    t_anchor = clock.now
    clock.now = t_anchor + 2.1 * TDMA_TICK_SECONDS
    assert runner.run_frame() is True
    assert machine.tdma_ticks == 7

    with pytest.raises(ValueError):
        runner.set_speed(0.0)
    with pytest.raises(ValueError):
        runner.set_speed(-1.0)


def test_runner_caps_backlog_over_22_ticks_and_accelerates_key_event() -> None:
    clock = FakeClock(0.0)
    machine = FakeMachine(rtos_started=True, ticks_per_slice=1, clock=clock, step_wall_s=0.0001)
    runner = MachineRunner(
        machine,
        throttle=True,
        frame_budget_s=0.050,
        max_backlog_ticks=22,
        backlog_reset_lead_ticks=4,
        clock=clock,
    )

    # Establish anchor at t=0
    assert runner.run_frame() is True
    assert machine.tdma_ticks == 0

    # Simulate host stall of 50 ticks (> 22): anchor resets and runs only 4 catch-up ticks
    clock.now = 50.0 * TDMA_TICK_SECONDS
    assert runner.run_frame() is True
    assert machine.tdma_ticks == 4

    # With no new wall time elapsed, had_key_event forces one immediate slice
    assert runner.run_frame(had_key_event=True) is True
    assert machine.tdma_ticks == 5


def test_runner_pause_resume_and_slice_boundary_commands() -> None:
    clock = FakeClock(0.0)
    machine = FakeMachine(rtos_started=True, ticks_per_slice=1, clock=clock, step_wall_s=0.0001)
    runner = MachineRunner(machine, throttle=True, frame_budget_s=0.014, clock=clock)
    events: list[str] = []

    def _on_slice(idx: int) -> None:
        events.append(f"slice:{idx}:in_slice={machine.in_slice}")
        if idx == 1:
            runner.enqueue(lambda: events.append(f"cmd_mid:in_slice={machine.in_slice}"))

    machine.on_slice_callback = _on_slice

    runner.enqueue(lambda: events.append(f"cmd_before:in_slice={machine.in_slice}"))
    assert runner.run_frame() is True  # establishes anchor
    assert events == ["cmd_before:in_slice=False"]

    clock.now = 2.1 * TDMA_TICK_SECONDS
    assert runner.run_frame() is True
    # cmd_mid was queued during slice 1 and must execute between slice 1 and slice 2
    assert events == [
        "cmd_before:in_slice=False",
        "slice:1:in_slice=True",
        "cmd_mid:in_slice=False",
        "slice:2:in_slice=True",
    ]

    runner.pause()
    assert runner.paused is True
    clock.now += 10.0  # long pause should not create backlog on resume
    assert runner.run_frame(had_key_event=True) is True
    assert machine.tdma_ticks == 2

    runner.resume()
    assert runner.paused is False
    assert runner.run_frame() is True
    assert machine.tdma_ticks == 2


def test_runner_failure_exit_code_and_stats_sampling() -> None:
    clock = FakeClock(10.0)
    machine = FakeMachine(
        rtos_started=True,
        ticks_per_slice=10,
        frames_per_slice=2,
        clock=clock,
        step_wall_s=0.001,
        fail_on_slice=4,
    )
    runner = MachineRunner(machine, throttle=False, frame_budget_s=0.050, clock=clock)

    assert runner.sample_stats(1.0) is None
    clock.advance(0.5)
    assert runner.sample_stats(1.0) is None

    # Pretend 1 second elapsed while running slices
    clock.now = 11.0
    machine.tdma_ticks = 200
    machine.lcd.frame_count = 30
    stats = runner.sample_stats(1.0)
    assert stats is not None
    assert stats.fps == pytest.approx(30.0)
    assert stats.speed == pytest.approx(200 * TDMA_TICK_SECONDS)
    assert stats.tdma_ticks == 200
    assert stats.frame_count == 30
    assert stats.paused is False

    # Now fail on slice 4 (this is the first slice run on machine)
    machine.fail_on_slice = 1
    assert runner.run_frame() is False
    assert runner.exit_code == 1
    snap = runner.snapshot_stats()
    assert snap.fps == pytest.approx(30.0)

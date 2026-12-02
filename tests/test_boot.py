from __future__ import annotations

from pathlib import Path

from mtk6235.machine import MT6235Machine


def test_cold_boot_reaches_tct_schedule(tmp_path: Path, firmware_dir: Path) -> None:
    with MT6235Machine(firmware_dir, disk_path=tmp_path / "boot_nand.img") as machine:
        while machine.total_steps < 30_000_000 and "TCT_Schedule" not in machine.milestones_hit:
            ok, _ = machine.step_slice(50_000)
            assert ok, f"Boot failed with fatal error: {machine.diag.fatal_error}"

        assert machine.diag.fatal_error is None
        assert machine.disk.mounted is True
        for expected in (
            "INT_Initialize",
            "INT_InitRegions",
            "INC_Initialize",
            "Application_Initialize",
            "Drv_Init_Phase1",
            "PW_PowerInit",
            "NFB_LoadingSecondaryMAUI",
            "Drv_Init_Phase2",
            "mainp",
            "TCT_Schedule",
        ):
            assert expected in machine.milestones_hit, f"Missing milestone: {expected}"

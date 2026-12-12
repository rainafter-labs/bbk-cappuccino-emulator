from __future__ import annotations

import os
import shutil
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mtk6235.core.boot_skipper import BootAnimSkipper
from mtk6235.core.machine import MT6235Machine
from mtk6235.hle.audio.sinks import ProtocolSink
from mtk6235.mmio.lcd import LCD_HEIGHT, LCD_WIDTH
from mtk6235.mmio.system import AuxAdcDevice, PmuDevice
from mtk6235.server.bridges import SidecarSession
from mtk6235.server.protocol import MsgKind, decode_control, encode_control, read_frame
from mtk6235.server.transport import StdioTransport


def test_auxadc_and_pmu_device_setters() -> None:
    adc = AuxAdcDevice()
    assert adc.battery_pct == 80
    assert adc.charger_connected is False
    assert adc.read(0x0024, 2) == 0x02DA
    assert adc.read(0x0028, 2) == 0x0000

    adc.set_battery_percent(0)
    assert adc.battery_pct == 0
    assert adc.read(0x0024, 2) == AuxAdcDevice.VBAT_ADC_MIN

    adc.set_battery_percent(100)
    assert adc.battery_pct == 100
    assert adc.read(0x0024, 2) == AuxAdcDevice.VBAT_ADC_MAX

    adc.set_battery_percent(80)
    assert adc.read(0x0024, 2) == 0x02DA

    adc.set_battery_percent(-50)
    assert adc.battery_pct == 0
    adc.set_battery_percent(999)
    assert adc.battery_pct == 100

    adc.set_charger_connected(True)
    assert adc.charger_connected is True
    assert adc.read(0x0028, 2) == AuxAdcDevice.VCHARGER_PLUGGED
    adc.set_charger_connected(False)
    assert adc.charger_connected is False
    assert adc.read(0x0028, 2) == AuxAdcDevice.VCHARGER_UNPLUGGED

    pmu = PmuDevice()
    assert pmu.charger_detected is False
    assert pmu.read(PmuDevice.CHR_DET_REG, 2) == 0
    pmu.write(PmuDevice.CHR_DET_REG, 2, 0x0005)
    pmu.set_charger_detected(True)
    assert pmu.charger_detected is True
    assert pmu.read(PmuDevice.CHR_DET_REG, 2) == 0x0805
    pmu.set_charger_detected(False)
    assert pmu.charger_detected is False
    assert pmu.read(PmuDevice.CHR_DET_REG, 2) == 0x0005


def test_device_state_update_and_deduplication() -> None:
    states: list[dict[str, object]] = []
    fake = SimpleNamespace(
        device_state={"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.0, "vibrator": False},
        _on_device_state=lambda s: states.append(s),
    )

    MT6235Machine._update_device_state(fake, 0, 5)
    MT6235Machine._update_device_state(fake, 0, 5)  # deduplicated
    MT6235Machine._update_device_state(fake, 5, 3)
    MT6235Machine._update_device_state(fake, 6, 1)
    MT6235Machine._update_device_state(fake, 6, 0)
    MT6235Machine._update_device_state(fake, 0, 0)

    assert states == [
        {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.0, "vibrator": False},
        {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.6, "vibrator": False},
        {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.6, "vibrator": True},
        {"backlight": 1.0, "backlight_level": 5, "keypad_led": 0.6, "vibrator": False},
        {"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.6, "vibrator": False},
    ]


def test_sidecar_power_env_updates_auxadc_pmu_and_audio_route(tmp_path: Path) -> None:
    fw_dir = tmp_path / "fw"
    fw_dir.mkdir()
    h2s_r, h2s_w = os.pipe()
    s2h_r, s2h_w = os.pipe()
    transport = StdioTransport(os.fdopen(h2s_r, "rb", buffering=0), os.fdopen(s2h_w, "wb", buffering=0))
    host_out = os.fdopen(h2s_w, "wb", buffering=0)
    host_in = os.fdopen(s2h_r, "rb", buffering=0)

    class FakePowerMachine:
        def __init__(self, *, audio_sink=None, **_kwargs) -> None:
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self.auxadc = AuxAdcDevice()
            self.pmu = PmuDevice()
            self._charger_connected = False
            self._headset_connected = False
            self.device_state = {"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = True
            self.lcd = SimpleNamespace(frame_count=0, framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3))
            self.keypad = SimpleNamespace(press=lambda _c: True, release=lambda _c: True, release_all=lambda: None)
            self.audio = SimpleNamespace(backend=audio_sink)
            self.diag = SimpleNamespace(fatal_error=None)

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def set_power_env(self, *, battery_pct=None, charger=None, headset=None) -> None:
            if battery_pct is not None:
                self.auxadc.set_battery_percent(battery_pct)
            if charger is not None:
                self.auxadc.set_charger_connected(charger)
                self.pmu.set_charger_detected(charger)
            if headset is not None and self.audio.backend is not None:
                self.audio.backend.set_route("headset" if headset else "speaker")

        def step_slice(self, count: int) -> tuple[bool, int]:
            self.total_steps += count
            self.tdma_ticks += 1
            time.sleep(0.002)
            return True, count

        def close(self) -> None:
            if self.audio.backend is not None:
                self.audio.backend.shutdown()

    session = SidecarSession(transport, machine_cls=FakePowerMachine)  # type: ignore[arg-type]
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "audio_sink": "protocol"},
            )
        )
        host_out.flush()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.READY:
                break

        host_out.write(
            encode_control(MsgKind.POWER_ENV, 3, {"battery_pct": 25, "charger": True, "headset": True})
        )
        host_out.write(encode_control(MsgKind.POWER_ENV, 4, {"charger": False, "headset": False}))
        host_out.flush()

        routes: list[str] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(routes) < 2:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.AUDIO_ROUTE:
                routes.append(decode_control(fr)["route"])
        assert routes == ["headset", "speaker"]

        # Also verify boolean battery_pct is rejected explicitly rather than treated as int
        host_out.write(encode_control(MsgKind.POWER_ENV, 5, {"battery_pct": True}))
        host_out.flush()
        err_body: dict[str, Any] | None = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.ERROR:
                err_body = decode_control(fr)
                break
        assert err_body is not None and err_body["code"] == "invalid_power_env"
        assert err_body["ref_seq"] == 5

        host_out.write(encode_control(MsgKind.SHUTDOWN, 6, {}))
        host_out.flush()
        th.join(timeout=5.0)
        assert rc_box == [0]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass


def test_sidecar_device_state_initial_and_dynamic_events(tmp_path: Path) -> None:
    fw_dir = tmp_path / "fw"
    fw_dir.mkdir()
    h2s_r, h2s_w = os.pipe()
    s2h_r, s2h_w = os.pipe()
    transport = StdioTransport(os.fdopen(h2s_r, "rb", buffering=0), os.fdopen(s2h_w, "wb", buffering=0))
    host_out = os.fdopen(h2s_w, "wb", buffering=0)
    host_in = os.fdopen(s2h_r, "rb", buffering=0)

    class FakeDeviceStateMachine:
        def __init__(self, *, on_device_state=None, **_kwargs) -> None:
            self.firmware_dir = fw_dir
            self.syms = {"Boot": 0}
            self.sd_disk = None
            self._on_device_state = on_device_state
            self.device_state = {"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.0, "vibrator": False}
            self.tdma_ticks = 0
            self.total_steps = 0
            self._rtos_started = True
            self.lcd = SimpleNamespace(frame_count=0, framebuffer=bytearray(LCD_WIDTH * LCD_HEIGHT * 3))
            self.keypad = SimpleNamespace(press=lambda _c: True, release=lambda _c: True, release_all=lambda: None)
            self.audio = SimpleNamespace(backend=None)
            self.diag = SimpleNamespace(fatal_error=None)
            self._step_idx = 0

        @classmethod
        def from_config(cls, config, **kwargs):
            return cls(**kwargs)

        def step_slice(self, count: int) -> tuple[bool, int]:
            self.total_steps += count
            self.tdma_ticks += 1
            self._step_idx += 1
            if self._step_idx == 2:
                MT6235Machine._update_device_state(self, 0, 3)  # backlight 0.6
            elif self._step_idx == 3:
                MT6235Machine._update_device_state(self, 5, 5)  # keypad_led 1.0
            elif self._step_idx == 4:
                MT6235Machine._update_device_state(self, 6, 1)  # vibrator True
            elif self._step_idx == 5:
                MT6235Machine._update_device_state(self, 6, 0)  # vibrator False
            time.sleep(0.002)
            return True, count

        def close(self) -> None:
            pass

    session = SidecarSession(transport, machine_cls=FakeDeviceStateMachine)  # type: ignore[arg-type]
    rc_box: list[int] = []
    th = threading.Thread(target=lambda: rc_box.append(session.run()), daemon=True)
    th.start()
    try:
        host_out.write(encode_control(MsgKind.HELLO, 1, {"min_version": "1.0", "max_version": "1.0"}))
        host_out.write(
            encode_control(
                MsgKind.BOOT,
                2,
                {"firmware_dir": str(fw_dir), "no_config": True, "no_sd": True, "audio_sink": "none"},
            )
        )
        host_out.flush()

        observed_states: list[dict[str, object]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(observed_states) < 5:
            fr = read_frame(host_in)
            assert fr is not None
            if fr.kind == MsgKind.DEVICE_STATE:
                observed_states.append(decode_control(fr))

        assert observed_states == [
            {"backlight": 0.0, "backlight_level": 0, "keypad_led": 0.0, "vibrator": False},
            {"backlight": 0.6, "backlight_level": 3, "keypad_led": 0.0, "vibrator": False},
            {"backlight": 0.6, "backlight_level": 3, "keypad_led": 1.0, "vibrator": False},
            {"backlight": 0.6, "backlight_level": 3, "keypad_led": 1.0, "vibrator": True},
            {"backlight": 0.6, "backlight_level": 3, "keypad_led": 1.0, "vibrator": False},
        ]

        host_out.write(encode_control(MsgKind.SHUTDOWN, 3, {}))
        host_out.flush()
        th.join(timeout=5.0)
        assert rc_box == [0]
    finally:
        for s in (host_out, host_in):
            try:
                s.close()
            except OSError:
                pass


def test_real_firmware_observes_backlight_and_runtime_power_env(
    tmp_path: Path,
    firmware_dir: Path,
    base_nand_image: Path,
) -> None:
    nand_img = tmp_path / "power_nand.img"
    shutil.copy2(base_nand_image, nand_img)

    device_events: list[dict[str, object]] = []
    route_events: list[str] = []
    sink = ProtocolSink(
        emit_control=lambda kind, body: (
            route_events.append(body["route"]) if kind == MsgKind.AUDIO_ROUTE else None
        )
        or 1,
        emit_audio_load=lambda _id, _wav: 1,
        query_has=False,
        async_decode=False,
    )

    with MT6235Machine(
        firmware_dir,
        disk_path=nand_img,
        enable_sd=False,
        enable_audio=True,
        enable_camera=False,
        audio_sink=sink,
        on_device_state=lambda s: device_events.append(s),
    ) as machine:
        skipper = BootAnimSkipper(machine)
        while machine.total_steps < 60_000_000 and "EntryIdleScreen" not in machine.milestones_hit:
            ok, _ = machine.step_slice(100_000)
            assert ok, f"Boot failed: {machine.diag.fatal_error}"
            skipper.step()
        for _ in range(30):
            ok, _ = machine.step_slice(250_000)
            assert ok, f"Post-boot settle failed: {machine.diag.fatal_error}"

        # Verify E9: backlight and keypad LED were turned on during boot via custom_cfg_gpio_set_level
        assert any(float(ev["backlight"]) > 0.0 for ev in device_events), (
            f"Expected backlight > 0 event, got {device_events}"
        )
        assert float(machine.device_state["backlight"]) > 0.0

        # Verify E5: runtime battery_pct + charger plug-in + BMT/UEM/AUX ILM dispatch + headset route
        base_dispatched = machine.ilm_injector.dispatched_count
        machine.set_power_env(battery_pct=20, charger=True, headset=True)
        assert machine.auxadc.battery_pct == 20
        assert machine.auxadc.read(0x0028, 2) == AuxAdcDevice.VCHARGER_PLUGGED
        assert (machine.pmu.read(PmuDevice.CHR_DET_REG, 2) & PmuDevice.CHR_DET_BIT) != 0
        assert machine.uc.mem_read(0xF14755D4, 1)[0] == 0  # CHARGER_PLUG_IN = 0
        assert route_events == ["headset"]

        for _ in range(240):
            ok, _ = machine.step_slice(250_000)
            assert ok, f"Machine failed after charger plug-in: {machine.diag.fatal_error}"
            if (
                machine.ilm_injector.dispatched_count >= base_dispatched + 3
                and machine.ilm_injector.pending_count() == 0
                and machine.uc.mem_read(0xF14755D5, 1)[0] == 0
                and machine.uc.mem_read(0xF1591BF4, 1)[0] == 1
            ):
                break
        assert machine.ilm_injector.dispatched_count >= base_dispatched + 3
        assert machine.ilm_injector.pending_count() == 0
        assert machine.uc.mem_read(0xF14755D5, 1)[0] == 0
        assert machine.uc.mem_read(0xF1591BF4, 1)[0] == 1  # isEarphonePlugged
        uem_ptr = struct.unpack("<I", machine.uc.mem_read(0xF151AC24, 4))[0]
        assert machine.uc.mem_read(uem_ptr + 24, 1)[0] < 7

        # Unplug charger and headset, raise battery to 95%
        dispatched_mid = machine.ilm_injector.dispatched_count
        machine.set_power_env(battery_pct=95, charger=False, headset=False)
        assert machine.auxadc.battery_pct == 95
        assert machine.auxadc.read(0x0028, 2) == 0
        assert (machine.pmu.read(PmuDevice.CHR_DET_REG, 2) & PmuDevice.CHR_DET_BIT) == 0
        assert machine.uc.mem_read(0xF14755D4, 1)[0] == 1  # CHARGER_PLUG_OUT = 1
        assert route_events == ["headset", "speaker"]

        for _ in range(240):
            ok, _ = machine.step_slice(250_000)
            assert ok, f"Machine failed after charger unplug: {machine.diag.fatal_error}"
            if (
                machine.ilm_injector.dispatched_count >= dispatched_mid + 3
                and machine.ilm_injector.pending_count() == 0
                and machine.uc.mem_read(0xF14755D5, 1)[0] == 0
                and machine.uc.mem_read(0xF1591BF4, 1)[0] == 0
            ):
                break
        assert machine.ilm_injector.dispatched_count >= dispatched_mid + 3
        assert machine.ilm_injector.pending_count() == 0
        assert machine.uc.mem_read(0xF14755D5, 1)[0] == 0
        assert machine.uc.mem_read(0xF1591BF4, 1)[0] == 0
        assert machine.uc.mem_read(uem_ptr + 24, 1)[0] == 7


def test_boot_params_explicit_false_overrides_toml_sim_and_network(tmp_path: Path) -> None:
    cfg_file = tmp_path / "override.toml"
    cfg_file.write_text("[sim]\nenabled = true\n\n[network]\nenabled = true\n", encoding="utf-8")

    dummy_transport = SimpleNamespace(
        send_control=lambda *a, **kw: None,
        send_latest_frame=lambda *a, **kw: None,
        clear_pending_frame=lambda: None,
        set_fast_handler=lambda *a, **kw: None,
    )
    session = SidecarSession(dummy_transport)
    cfg = session._build_config_from_boot(
        {
            "config_path": str(cfg_file),
            "virtual_sim": False,
            "enable_net": False,
        }
    )
    assert cfg.sim.enabled is False
    assert cfg.network.enabled is False

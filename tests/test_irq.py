from __future__ import annotations

import ctypes
import struct
from datetime import datetime

from unicorn import UC_ARCH_ARM, UC_MODE_ARM, UC_PROT_ALL, Uc
from unicorn.arm_const import (
    UC_ARM_REG_CPSR,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_R4,
    UC_ARM_REG_SP,
    UC_ARM_REG_SPSR,
    UC_CPU_ARM_926,
)

from mtk6235.hle.virtual_sim import VirtualSimCard
from mtk6235.mmio.cirq import CirqDevice
from mtk6235.mmio.dsp_idma import ShareDspDevice
from mtk6235.mmio.sim import SimDevice
from mtk6235.mmio.timer import RtcDevice, TdmaBaseDevice


def test_cirq_mask_sel_and_eoi() -> None:
    cirq = CirqDevice()
    # Initially all lines masked -> STA2 returns 0x100 (NO_IRQ)
    assert cirq.read(0x0078, 4) == 0x100
    assert not cirq.has_pending_irq()

    # Code 1 (CTIRQ1) maps to line 0, Code 16 (LCD) maps to line 16
    assert cirq.line_for_code(1) == 0
    assert cirq.line_for_code(16) == 16

    cirq.raise_code(16)
    cirq.raise_code(1)
    assert cirq.read(0x0078, 4) == 0x100  # Still masked

    # Unmask line 16 and line 0 via MASK_CLR0 (+0x40)
    cirq.write(0x0040, 4, (1 << 16) | (1 << 0))
    assert cirq.has_pending_irq()
    assert cirq.read(0x0078, 4) == 0  # Lowest line wins

    # Acknowledge line 0 via IRQ_EOI2 (+0x7c) -> line 16 becomes active
    cirq.write(0x007C, 4, 0)
    assert cirq.read(0x0078, 4) == 16

    # Mask line 16 via MASK_SET0 (+0x48) -> inactive again until unmasked
    cirq.write(0x0048, 4, 1 << 16)
    assert cirq.read(0x0078, 4) == 0x100

    cirq.write(0x0040, 4, 1 << 16)
    cirq.write(0x007C, 4, 16)
    assert cirq.read(0x0078, 4) == 0x100


def test_arm_irq_banked_switch_and_thumb_return() -> None:
    uc = Uc(UC_ARCH_ARM, UC_MODE_ARM)
    uc.ctl_set_cpu_model(UC_CPU_ARM_926)
    buf = ctypes.create_string_buffer(0x10000)
    uc.mem_map_ptr(0, 0x10000, UC_PROT_ALL, ctypes.addressof(buf))

    # Thumb SVC task at 0x2000: MOVS R0, #10; ADDS R0, #5; MOVS R4, #77; B .
    uc.mem_write(0x2000, struct.pack("<HHHH", 0x200A, 0x3005, 0x244D, 0xE7FE))
    # ARM IRQ handler at 0x0018: PUSH {R0, R1}; MOV R0, #0x99; POP {R0, R1}; SUBS PC, LR, #4
    uc.mem_write(0x0018, struct.pack("<IIII", 0xE92D0003, 0xE3A00099, 0xE8BD0003, 0xE25EF004))

    uc.reg_write(UC_ARM_REG_CPSR, 0x13)  # SVC
    uc.reg_write(UC_ARM_REG_SP, 0x8000)
    uc.reg_write(UC_ARM_REG_LR, 0xCAFEBABE)
    uc.reg_write(UC_ARM_REG_CPSR, 0x92)  # IRQ
    uc.reg_write(UC_ARM_REG_SP, 0x9000)
    uc.reg_write(UC_ARM_REG_CPSR, 0x33)  # SVC + Thumb

    # Execute MOVS R0, #10 (2 bytes: 0x2000 -> 0x2002)
    uc.emu_start(0x2001, 0x2002, count=1)
    assert uc.reg_read(UC_ARM_REG_R0) == 10

    # Inject IRQ before 0x2002 (Thumb)
    raw_cpsr = uc.reg_read(UC_ARM_REG_CPSR)
    next_pc = 0x2003
    old_cpsr = (raw_cpsr & ~0x20) | (0x20 if (next_pc & 1) else 0)
    uc.reg_write(UC_ARM_REG_CPSR, (old_cpsr & ~0x3F) | 0x92)
    uc.reg_write(UC_ARM_REG_SPSR, old_cpsr)
    uc.reg_write(UC_ARM_REG_LR, (next_pc & ~1) + 4)

    uc.emu_start(0x0018, 0x2006, count=20)
    assert uc.reg_read(UC_ARM_REG_PC) == 0x2006
    assert uc.reg_read(UC_ARM_REG_R0) == 15
    assert uc.reg_read(UC_ARM_REG_R4) == 77
    assert uc.reg_read(UC_ARM_REG_SP) == 0x8000
    assert uc.reg_read(UC_ARM_REG_LR) == 0xCAFEBABE
    cpsr_after = uc.reg_read(UC_ARM_REG_CPSR)
    assert (cpsr_after & 0x3F) == 0x33  # Restored Thumb=1, I=0, Mode=SVC


def test_cirq_in_service_priority_nesting() -> None:
    cirq = CirqDevice()
    # Lines 0 (code 1), 16 (code 16), 20 (code 19): lower index = higher priority
    assert cirq.line_for_code(19) == 20
    cirq.write(0x0040, 4, (1 << 0) | (1 << 16) | (1 << 20))

    cirq.raise_code(16)
    cirq.raise_code(19)
    assert cirq.has_pending_irq()
    assert cirq.active_line() == 16  # side-effect-free peek

    # Acknowledging line 16 via IRQ_STA2 marks it in-service
    assert cirq.read(0x0078, 4) == 16
    # Line 16 cannot re-enter itself and lower-priority line 20 is blocked
    assert not cirq.has_pending_irq()
    assert cirq.active_line() == 0x100

    # Raising line 16 again still stays blocked while line 16 is in-service
    cirq.raise_code(16)
    assert not cirq.has_pending_irq()

    # Strictly higher-priority line 0 CAN preempt line 16
    cirq.raise_code(1)
    assert cirq.has_pending_irq()
    assert cirq.read(0x0078, 4) == 0
    assert not cirq.has_pending_irq()

    # EOI on line 0 leaves line 16 in-service, so line 16 & 20 remain blocked
    cirq.write(0x007C, 4, 0)
    assert not cirq.has_pending_irq()

    # EOI on line 16 clears line 16 pending & in-service state, unblocking line 20
    cirq.write(0x007C, 4, 16)
    assert cirq.has_pending_irq()
    assert cirq.read(0x0078, 4) == 20
    cirq.write(0x007C, 4, 20)
    assert cirq.read(0x0078, 4) == 0x100
    # After EOI, raising line 16 again triggers normally
    cirq.raise_code(16)
    assert cirq.read(0x0078, 4) == 16
    cirq.write(0x007C, 4, 16)
    assert cirq.read(0x0078, 4) == 0x100

    # EINT_MASK SET/CLR registers (0x0104/0x0108/0x010C)
    assert cirq.read(0x0104, 4) == 0xFFFFFFFF
    cirq.write(0x0108, 4, 0x000000FF)
    assert cirq.read(0x0104, 4) == 0xFFFFFF00
    cirq.write(0x010C, 4, 0x00000005)
    assert cirq.read(0x0104, 4) == 0xFFFFFF05


def test_tdma_f32k_debounce_and_progress() -> None:
    tdma = TdmaBaseDevice()
    # Two consecutive reads must agree within <= 2 pairs (Slow_Clk_32bits_Register_Read)
    matched = False
    first = tdma.read(0x0230, 4)
    for _ in range(2):
        a = tdma.read(0x0230, 4)
        b = tdma.read(0x0230, 4)
        if a == b:
            matched = True
            break
    assert matched

    # Polling advances counter by >= 2 within 10 reads (EINT_RestoreMaskAll)
    cur = tdma.read(0x0230, 4)
    for _ in range(10):
        cur = tdma.read(0x0230, 4)
        if ((cur - first) & 0xFFFFFFFF) >= 2:
            break
    assert ((cur - first) & 0xFFFFFFFF) >= 2


def test_sim_device_natr_and_simoff_irqs() -> None:
    cirq = CirqDevice()
    line = cirq.line_for_code(4)
    assert line is not None
    cirq.write(0x0040, 4, 1 << line)  # unmask SIM IRQ code 4

    sim = SimDevice(cirq=cirq)
    sim.write(SimDevice.SIM_IRQEN, 2, SimDevice.SIM_STS_NATR | SimDevice.SIM_STS_SIMOFF)

    # Enable SIM controller (0 -> 1) -> NATR fires after 2 ticks
    sim.write(SimDevice.SIM_CTRL, 2, 0x0001)
    sim.on_frame_tick()
    assert sim.irq_count == 0
    assert sim.read(SimDevice.SIM_STS, 2) == 0

    sim.on_frame_tick()
    assert sim.irq_count == 1
    assert cirq.raised_counts.get(4) == 1
    assert sim.read(SimDevice.SIM_STS, 2) == SimDevice.SIM_STS_NATR
    assert sim.read(SimDevice.SIM_STS, 2) == 0  # read-clear

    cirq.write(0x007C, 4, line)

    # Disable SIM controller (1 -> 0) -> SIMOFF fires after 1 tick
    sim.write(SimDevice.SIM_CTRL, 2, 0x0000)
    sim.on_frame_tick()
    assert sim.irq_count == 2
    assert cirq.raised_counts.get(4) == 2
    assert sim.read(SimDevice.SIM_STS, 2) == SimDevice.SIM_STS_SIMOFF

    # Masked IRQEN suppresses IRQ 4 while still latching SIM_STS
    sim.write(SimDevice.SIM_IRQEN, 2, 0x0000)
    sim.write(SimDevice.SIM_CTRL, 2, 0x0001)
    sim.on_frame_tick()
    sim.on_frame_tick()
    assert sim.irq_count == 2
    assert cirq.raised_counts.get(4) == 2
    assert sim.read(SimDevice.SIM_STS, 2) == SimDevice.SIM_STS_NATR


def test_rtc_device_valid_powerkey_and_alarm_defaults() -> None:
    fixed = datetime(2026, 12, 1, 22, 30, 45)
    rtc = RtcDevice(initial_time=fixed)
    assert rtc.read(0x0050, 2) == 0xA357
    assert rtc.read(0x0054, 2) == 0x67D2
    assert rtc.read(0x0014, 2) == 45
    assert rtc.read(0x0018, 2) == 30
    assert rtc.read(0x001C, 2) == 22
    assert rtc.read(0x0020, 2) == 1
    assert rtc.read(0x0024, 2) == 3
    assert rtc.read(0x0028, 2) == 12
    assert rtc.read(0x002C, 2) == 26
    assert 1 <= rtc.read(0x003C, 2) <= 31
    assert 1 <= rtc.read(0x0040, 2) <= 7
    assert 1 <= rtc.read(0x0044, 2) <= 12
    assert rtc.read(0x0048, 2) == 26

    # CBUSY (bit 6) in RTC_BBPU always reads 0
    rtc.write(0x0000, 2, 0x0043)
    assert rtc.read(0x0000, 2) == 0x0003

    # Default RTC initialization keeps valid RTC_is_config_valid() ranges
    live_rtc = RtcDevice()
    assert live_rtc.read(0x0050, 2) == 0xA357
    assert live_rtc.read(0x0054, 2) == 0x67D2
    assert 0 <= live_rtc.read(0x0014, 2) <= 59
    assert 0 <= live_rtc.read(0x0018, 2) <= 59
    assert 0 <= live_rtc.read(0x001C, 2) <= 23
    assert 1 <= live_rtc.read(0x0020, 2) <= 31
    assert 1 <= live_rtc.read(0x0024, 2) <= 7
    assert 1 <= live_rtc.read(0x0028, 2) <= 12
    assert 0 <= live_rtc.read(0x002C, 2) <= 30


def test_dsp_share_aac_start_and_stop_handshakes() -> None:
    dsp = ShareDspDevice()
    dsp.write(0x0100041E, 2, 0x0006)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0002

    dsp.write(0x0100041E, 2, 0x000A)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000

    dsp.write(0x0100041E, 2, 0x000E)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000

    # DAF (MP3) handshakes: START -> RUNNING, STOP/END -> IDLE
    dsp.write(0x0100041E, 2, 0x0003)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0001

    dsp.write(0x0100041E, 2, 0x0005)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000

    dsp.write(0x0100041E, 2, 0x0007)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000

    # WMA handshakes: START -> RUNNING, STOP -> IDLE
    dsp.write(0x0100041E, 2, 0x0012)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0020

    dsp.write(0x0100041E, 2, 0x0014)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041E, 2) == 0x0000


def test_virtual_sim_card_gsm_apdus() -> None:
    sim = VirtualSimCard()

    # SELECT DF_GSM (0x7F20) without immediate length -> 0x9F16, then GET RESPONSE
    sw, rx = sim.handle_apdu(bytes.fromhex("A0A40000027F20"), rx_expected=0)
    assert sw == 0x9F16 and rx == b""
    sw, rx = sim.handle_apdu(bytes.fromhex("A0C0000016"), rx_expected=22)
    assert sw == 0x9000 and len(rx) == 22
    assert (rx[13] & 0x80) == 0x80  # CHV1 disabled

    # SELECT EF_IMSI (0x6F07) + READ BINARY
    sw, rx = sim.handle_apdu(bytes.fromhex("A0A40000026F07"), rx_expected=15)
    assert sw == 0x9000 and len(rx) == 15
    sw, rx = sim.handle_apdu(bytes.fromhex("A0B0000009"), rx_expected=9)
    assert sw == 0x9000 and rx == bytes.fromhex("084906001234567890")

    # SELECT EF_SPN (0x6F46) + READ BINARY
    sim.handle_apdu(bytes.fromhex("A0A40000026F46"), rx_expected=15)
    sw, rx = sim.handle_apdu(bytes.fromhex("A0B0000011"), rx_expected=17)
    assert sw == 0x9000 and b"BBK SIM" in rx

    # SELECT EF_ADN (0x6F3A) + UPDATE RECORD 1 + READ RECORD 1
    sim.handle_apdu(bytes.fromhex("A0A40000026F3A"), rx_expected=15)
    entry = b"Alice".ljust(14, b"\xff") + bytes(14)
    sw, _ = sim.handle_apdu(bytes.fromhex("A0DC01041C") + entry, rx_expected=0)
    assert sw == 0x9000
    sw, rx = sim.handle_apdu(bytes.fromhex("A0B201041C"), rx_expected=28)
    assert sw == 0x9000 and rx == entry

    # Unknown EF -> 0x9404
    sw, rx = sim.handle_apdu(bytes.fromhex("A0A40000029999"), rx_expected=0)
    assert sw == 0x9404 and rx == b""


def test_dsp_share_dspsyn_wt_bgsnd_and_pcm_handshakes() -> None:
    cirq = CirqDevice()
    line = cirq.line_for_code(40)
    assert line is not None
    cirq.write(0x0040, 4, 1 << line)  # unmask IRQ code 40 (L1D_DSP22CPU)

    dsp = ShareDspDevice(cirq=cirq)

    # DSPSYN WT_START (0x0001) must transition to WT_RUNNING_EXT (0x0006), not 0x0002
    dsp.write(0x0100041C, 2, 0x0001)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041C, 2) == 0x0006
    assert cirq.raised_counts.get(40, 0) == 0

    # Every 4 TDMA ticks while active raises D2C_WT_INT (0x0013) at 0x01000008 and IRQ 40
    dsp.on_frame_tick()
    dsp.on_frame_tick()
    dsp.on_frame_tick()
    assert dsp.read(0x01000008, 2) == 0x0013
    assert cirq.raised_counts.get(40) == 1
    assert cirq.read(0x0078, 4) == line
    cirq.write(0x007C, 4, line)
    dsp.write(0x01000008, 2, 0x0000)

    # WT_STOP (0x0003) -> IDLE (0x0000) and drains 3 D2C ticks before stopping IRQ 40
    dsp.write(0x0100041C, 2, 0x0003)
    dsp.on_frame_tick()
    assert dsp.read(0x0100041C, 2) == 0x0000

    for expected_cnt in (2, 3, 4):
        for _ in range(4):
            dsp.on_frame_tick()
        assert dsp.read(0x01000008, 2) == 0x0013
        assert cirq.raised_counts.get(40) == expected_cnt
        assert cirq.read(0x0078, 4) == line
        cirq.write(0x007C, 4, line)
        dsp.write(0x01000008, 2, 0x0000)

    # Further ticks stay quiet once drained
    for _ in range(8):
        dsp.on_frame_tick()
    assert cirq.raised_counts.get(40) == 4
    assert dsp.read(0x01000008, 2) == 0x0000

    # BGSND START/STOP and PCM turn-off handshakes
    dsp.write(0x0100027C, 2, 0x0001)
    dsp.on_frame_tick()
    assert dsp.read(0x0100027C, 2) == 0x0002
    dsp.write(0x0100027C, 2, 0x0003)
    dsp.on_frame_tick()
    assert dsp.read(0x0100027C, 2) == 0x0000

    dsp.write(0x01000256, 2, 0x0800)
    dsp.on_frame_tick()
    assert dsp.read(0x01000256, 2) == 0x0000

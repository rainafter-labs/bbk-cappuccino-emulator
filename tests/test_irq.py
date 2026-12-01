from __future__ import annotations

import ctypes
import struct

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

from mtk6235.mmio.cirq import CirqDevice
from mtk6235.mmio.timer import TdmaBaseDevice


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

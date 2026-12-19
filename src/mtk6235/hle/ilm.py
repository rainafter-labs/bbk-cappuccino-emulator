from __future__ import annotations

import struct
import threading
from collections import deque
from dataclasses import dataclass

from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_CPSR, UC_ARM_REG_LR

from ..symbols import SymbolTable
from .hooks import HookManager

HLE_TRAMPOLINE_BASE = 0x62000000
HLE_TRAMPOLINE_SIZE = 4096
# 位于 ILM 跳板代码 (+0x00..+0x70) 与参数区 (+0x80) 之间的 4 字节 Thumb-1 安全空返回桩（movs r0,#0; bx lr）
HLE_THUMB_NOOP_ADDR = HLE_TRAMPOLINE_BASE + 0x0074

_PARAM_BASE = HLE_TRAMPOLINE_BASE + 0x0080
_STATIC_ILM_ADDR = HLE_TRAMPOLINE_BASE + 0x00C0
_FILE_STR_ADDR = HLE_TRAMPOLINE_BASE + 0x00E0
_PAYLOAD_BASE = HLE_TRAMPOLINE_BASE + 0x0100
_MAX_PAYLOAD_LEN = HLE_TRAMPOLINE_SIZE - 0x0100

_ILM_ALLOCATE_MASK_G = 0x50103BB0
_MOD_NIL = 71

# Pre-assembled Thumb-1 trampoline verified via `llvm-mc -triple=thumbv5te-none-eabi`.
# Copies optional local_para payload from 0x62000100, allocates local_para + ilm,
# calls msg_send_ext_queue, restores r0..r7, and halts on bkpt #0 at +0x62.
_TRAMPOLINE_CODE = bytes.fromhex(
    "ffb5184d2868002801d1002610e00021"
    "6a6a0123ac69a047061c031d6a68002a"
    "06d011490024085d185501349442fad3"
    "a86a002801d10d4f03e0a868ec69a047"
    "071ca8683870e8687870286978806869"
    "b880be600020f860381c2c6aa047ffbc"
    "01b000be"
    "80000062"
    "00010062"
    "c0000062"
)
_DONE_BKPT_ADDR = HLE_TRAMPOLINE_BASE + 0x0062


@dataclass
class PendingIlm:
    src_mod: int
    dest_mod: int
    sap_id: int
    msg_id: int
    payload: bytes = b""


class GuestIlmInjector:
    """Safely injects Nucleus ILMs from Python/HLE handlers when IdleTask yields."""

    def __init__(self, uc: Uc, hooks: HookManager, syms: SymbolTable) -> None:
        self.uc = uc
        self.hooks = hooks
        self._lock = threading.Lock()
        self._queue: deque[PendingIlm] = deque()
        self.in_flight = False
        self.dispatched_count = 0

        construct_lp = syms.get("construct_int_local_para")
        alloc_ilm = syms.get("allocate_ilm")
        send_ext = syms.get("msg_send_ext_queue")
        self._construct_lp = (construct_lp | 1) if construct_lp is not None else 0
        self._alloc_ilm = (alloc_ilm | 1) if alloc_ilm is not None else 0
        self._send_ext = (send_ext | 1) if send_ext is not None else 0
        self._available = bool(self._construct_lp and self._alloc_ilm and self._send_ext)

        self._saved_lr = 0
        self._saved_nzcvq = 0
        self._idle_yield_pc = 0

        if self._available:
            self.uc.mem_write(HLE_TRAMPOLINE_BASE, _TRAMPOLINE_CODE)
            self.uc.mem_write(_FILE_STR_ADDR, b"HLE\x00")
            self.hooks.invalidate_cache(HLE_TRAMPOLINE_BASE, len(_TRAMPOLINE_CODE))
            self.hooks.register(
                "GuestIlmInjector.done",
                _DONE_BKPT_ADDR,
                self._on_done,
                return_to_lr=False,
                thumb=True,
                oneshot=False,
            )

    def _on_done(self, uc: Uc, _addr: int) -> None:
        self.in_flight = False
        uc.reg_write(UC_ARM_REG_LR, self._saved_lr)
        cpsr = uc.reg_read(UC_ARM_REG_CPSR)
        uc.reg_write(UC_ARM_REG_CPSR, (cpsr & ~0xF8000000) | (self._saved_nzcvq & 0xF8000000))
        self.hooks.pending_resume_pc = self._idle_yield_pc | 1
        uc.emu_stop()

    def enqueue(
        self,
        src_mod: int,
        dest_mod: int,
        sap_id: int,
        msg_id: int,
        payload: bytes = b"",
    ) -> None:
        if len(payload) > _MAX_PAYLOAD_LEN:
            raise ValueError(f"ILM payload too large: {len(payload)} > {_MAX_PAYLOAD_LEN}")
        with self._lock:
            self._queue.append(
                PendingIlm(
                    src_mod=src_mod & 0xFF,
                    dest_mod=dest_mod & 0xFF,
                    sap_id=sap_id & 0xFFFF,
                    msg_id=msg_id & 0xFFFF,
                    payload=bytes(payload),
                )
            )

    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    def maybe_dispatch(self, uc: Uc, idle_yield_pc: int) -> int | None:
        if not self._available or self.in_flight:
            return None
        with self._lock:
            if not self._queue:
                return None
            msg = self._queue.popleft()

        src_mod = msg.src_mod
        use_alloc = 0
        if src_mod != _MOD_NIL:
            word_idx = src_mod >> 5
            bit_mask = 1 << (src_mod & 31)
            mask_word = struct.unpack("<I", bytes(uc.mem_read(_ILM_ALLOCATE_MASK_G + word_idx * 4, 4)))[0]
            if (mask_word & bit_mask) == 0:
                use_alloc = 1
            else:
                src_mod = _MOD_NIL

        payload_len = len(msg.payload)
        total_lp_len = (4 + payload_len) if payload_len > 0 else 0
        if payload_len > 0:
            uc.mem_write(_PAYLOAD_BASE, msg.payload)

        params = struct.pack(
            "<IIIIIIIIIII",
            total_lp_len,
            payload_len,
            src_mod,
            msg.dest_mod,
            msg.sap_id,
            msg.msg_id,
            self._construct_lp,
            self._alloc_ilm,
            self._send_ext,
            _FILE_STR_ADDR,
            use_alloc,
        )
        uc.mem_write(_PARAM_BASE, params)
        uc.mem_write(_STATIC_ILM_ADDR, b"\x00" * 16)

        self._saved_lr = uc.reg_read(UC_ARM_REG_LR)
        self._saved_nzcvq = uc.reg_read(UC_ARM_REG_CPSR) & 0xF8000000
        self._idle_yield_pc = idle_yield_pc & ~1
        self.in_flight = True
        self.dispatched_count += 1
        return HLE_TRAMPOLINE_BASE | 1

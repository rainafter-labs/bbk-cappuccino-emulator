from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from unicorn import Uc
from unicorn.arm_const import UC_ARM_REG_R0

from ..config.schema import SimConfig
from ..symbols import SymbolTable
from .hooks import HookManager

if TYPE_CHECKING:
    from .ilm import GuestIlmInjector

# Address inside usim_dcb where L1usim_Reset stores card presence (0xf14e5024 + 0x1b2)
_USIM_DCB_PRESENT_ADDR = 0xF14E5024 + 0x1B2

# MTK protocol stack routing constants for GSM/GPRS network registration simulation
_MOD_MM = 5
_MOD_RAC = 14
_GMMREG_SAP = 1
_MSG_ID_GMMREG_ATTACH_CNF = 0x0750
_MSG_ID_GMMREG_CELL_INFO_UPDATE_IND = 0x0757
_MSG_ID_RRM_RAC_POWER_LEVEL_IND = 0x0764


def _encode_plmn(plmn: str) -> bytes:
    digits = [int(c) for c in plmn.strip() if c.isdigit()]
    if len(digits) == 5:
        mcc1, mcc2, mcc3, mnc1, mnc2 = digits
        mnc3 = 0x0F
    elif len(digits) == 6:
        mcc1, mcc2, mcc3, mnc1, mnc2, mnc3 = digits
    else:
        return bytes([6, 4, 0x0F, 0, 0, 0])
    return bytes([mcc2, mcc1, mnc3, mnc1, mnc2, mcc3])


# China Mobile PLMN "46000" encoded in 3GPP plmn_id_struct (mcc2, mcc1, mnc3=0x0F, mnc1, mnc2, mcc3)
_PLMN_CHINA_MOBILE = _encode_plmn("46000")


@dataclass
class _SimEf:
    ef_type: int  # 0 = transparent, 1 = linear-fixed
    data: bytearray
    rec_len: int = 0


class VirtualSimCard:
    """Standard GSM 11.11 / TS 51.011 virtual SIM card (CHV1 disabled, configurable IMSI/SPN)."""

    def __init__(self, config: SimConfig | None = None) -> None:
        cfg = config or SimConfig()
        iccid_bytes = bytearray.fromhex(cfg.iccid)
        imsi_bytes = bytearray.fromhex(cfg.imsi)
        spn_ascii = cfg.spn.encode("ascii", errors="ignore")[:16].ljust(16, b"\xff")
        self.efs: dict[int, _SimEf] = {
            0x2FE2: _SimEf(0, iccid_bytes),  # EF_ICCID
            0x2F05: _SimEf(0, bytearray(b"zh\xff\xff\xff\xff")),  # EF_ELP
            0x6F05: _SimEf(0, bytearray(b"\x01\x00\xff\xff")),  # EF_LP
            0x6F07: _SimEf(0, imsi_bytes),  # EF_IMSI
            0x6FAE: _SimEf(0, bytearray(b"\x03")),  # EF_PHASE (Phase 2+)
            0x6F38: _SimEf(0, bytearray.fromhex("ff3fff3f000000000000")),  # EF_SST
            0x6FAD: _SimEf(0, bytearray.fromhex("00000002")),  # EF_AD (MNC len=2)
            0x6F46: _SimEf(0, bytearray([0x00]) + bytearray(spn_ascii)),  # EF_SPN
            0x6F7E: _SimEf(0, bytearray.fromhex("ffffffff64f00000010000")),  # EF_LOCI
            0x6F7B: _SimEf(0, bytearray(b"\xff" * 12)),  # EF_FPLMN
            0x6F74: _SimEf(0, bytearray(b"\xff" * 16)),  # EF_BCCH
            0x6F30: _SimEf(0, bytearray(b"\xff" * 24)),  # EF_PLMNsel
            0x6FB7: _SimEf(0, bytearray.fromhex("11f011f211f9ffffff")),  # EF_ECC (110, 112, 119)
            0x6F31: _SimEf(0, bytearray(b"\x06")),  # EF_HPLMN
            0x6F45: _SimEf(0, bytearray(b"\xff" * 10)),  # EF_CBMI
            0x6F48: _SimEf(0, bytearray(b"\xff" * 10)),  # EF_CBMID
            0x6F50: _SimEf(0, bytearray(b"\xff" * 10)),  # EF_CBMIR
            0x6F78: _SimEf(0, bytearray(b"\x00\x00")),  # EF_ACC
            0x6F3E: _SimEf(0, bytearray(b"\xff" * 8)),  # EF_GID1
            0x6F3F: _SimEf(0, bytearray(b"\xff" * 8)),  # EF_GID2
            0x6F43: _SimEf(0, bytearray(b"\x00\x00")),  # EF_SMSS
            # Linear-fixed files (1-based records)
            0x6F3A: _SimEf(1, bytearray(b"\xff" * 28 * 10), 28),  # EF_ADN
            0x6F3C: _SimEf(1, bytearray((b"\x00" + b"\xff" * 175) * 5), 176),  # EF_SMS
            0x6F42: _SimEf(1, bytearray(b"\xff" * 40 * 2), 40),  # EF_SMSP
            0x6F40: _SimEf(1, bytearray(b"\xff" * 28 * 2), 28),  # EF_MSISDN
            0x6F44: _SimEf(1, bytearray(b"\xff" * 28 * 5), 28),  # EF_LND
            0x6F49: _SimEf(1, bytearray(b"\xff" * 28 * 2), 28),  # EF_SDN
            0x6F3B: _SimEf(1, bytearray(b"\xff" * 28 * 2), 28),  # EF_FDN
            0x6F4A: _SimEf(1, bytearray(b"\xff" * 13 * 2), 13),  # EF_EXT1
            0x6F4B: _SimEf(1, bytearray(b"\xff" * 13 * 2), 13),  # EF_EXT2
        }
        self.cur_fid = 0x3F00
        self.last_response = b""
        self.reset_count = 0
        self.apdu_count = 0
        self.attach_count = 0

    def make_select_header(self, fid: int) -> bytes | None:
        if fid in (0x3F00, 0x7F20, 0x7F10, 0x7F21):
            hdr = bytearray(22)
            hdr[2:4] = b"\x10\x00"
            hdr[4:6] = struct.pack(">H", fid)
            hdr[6] = 0x01 if fid == 0x3F00 else 0x02
            hdr[12] = 0x09
            # bit 7 = CHV1 disabled, bits 5..4 = 3V & 1.8V supported
            hdr[13] = 0xB3
            hdr[14] = 2
            hdr[15] = 20
            hdr[16] = 2
            hdr[18] = 0x83
            hdr[19] = 0x8A
            hdr[20] = 0x83
            hdr[21] = 0x8A
            return bytes(hdr)
        ef = self.efs.get(fid)
        if ef is None:
            return None
        hdr = bytearray(15)
        hdr[2:4] = struct.pack(">H", len(ef.data))
        hdr[4:6] = struct.pack(">H", fid)
        hdr[6] = 0x04
        hdr[11] = 0x01
        hdr[12] = 0x02
        hdr[13] = 0x00 if ef.ef_type == 0 else 0x01
        hdr[14] = ef.rec_len
        return bytes(hdr)

    def handle_apdu(self, tx: bytes, rx_expected: int = 0) -> tuple[int, bytes]:
        self.apdu_count += 1
        if len(tx) < 5:
            return 0x6700, b""
        _cla, ins, p1, p2, p3 = tx[0], tx[1], tx[2], tx[3], tx[4]

        if ins == 0xA4 and len(tx) >= 7:  # SELECT
            fid = (tx[5] << 8) | tx[6]
            hdr = self.make_select_header(fid)
            if hdr is None:
                return 0x9404, b""
            self.cur_fid = fid
            self.last_response = hdr
            if rx_expected > 0:
                return 0x9000, hdr[:rx_expected]
            return 0x9F00 | len(hdr), b""

        if ins == 0xC0:  # GET RESPONSE
            return 0x9000, self.last_response[:p3]

        if ins == 0xF2:  # STATUS
            hdr = self.make_select_header(0x7F20) or b""
            return 0x9000, hdr[:p3]

        if ins == 0xB0:  # READ BINARY
            ef = self.efs.get(self.cur_fid)
            if ef is None:
                return 0x9404, b""
            off = (p1 << 8) | p2
            return 0x9000, bytes(ef.data[off : off + p3]).ljust(p3, b"\xff")

        if ins == 0xB2:  # READ RECORD
            ef = self.efs.get(self.cur_fid)
            if ef is None or ef.rec_len == 0:
                return 0x9404, b""
            start = max(0, p1 - 1) * ef.rec_len
            if start >= len(ef.data):
                return 0x9402, b""
            return 0x9000, bytes(ef.data[start : start + p3]).ljust(p3, b"\xff")

        if ins == 0xD6:  # UPDATE BINARY
            ef = self.efs.get(self.cur_fid)
            if ef is None:
                return 0x9404, b""
            off = (p1 << 8) | p2
            payload = tx[5 : 5 + p3]
            ef.data[off : off + len(payload)] = payload
            return 0x9000, b""

        if ins == 0xDC:  # UPDATE RECORD
            ef = self.efs.get(self.cur_fid)
            if ef is None or ef.rec_len == 0:
                return 0x9404, b""
            start = max(0, p1 - 1) * ef.rec_len
            if start >= len(ef.data):
                return 0x9402, b""
            payload = tx[5 : 5 + p3]
            if start + len(payload) <= len(ef.data):
                ef.data[start : start + len(payload)] = payload
            return 0x9000, b""

        return 0x6D00, b""


def install_virtual_sim_hooks(
    hooks: HookManager,
    syms: SymbolTable,
    *,
    ilm_injector: GuestIlmInjector | None = None,
    config: SimConfig | None = None,
) -> VirtualSimCard:
    """Hook L1sim_* and RAC attach API so MAUI boots with a ready virtual GSM SIM + full signal."""
    cfg = config or SimConfig()
    sim = VirtualSimCard(cfg)
    cell_info = _encode_plmn(cfg.plmn) + struct.pack("<BBBBH", 0x00, 0x01, 0x00, 0x00, 0x0001)
    rssi_level = max(0, min(63, int(cfg.rssi_level)))

    def _l1sim_reset_all(uc: Uc, _a: int) -> int:
        req_volt, res_volt_ptr, info_ptr, _ = hooks.read_args4(uc)
        volt = req_volt if req_volt in (2, 4) else 4  # 1.8V=2 or 3V=4
        if res_volt_ptr:
            uc.mem_write(res_volt_ptr, struct.pack("<I", volt))
        if info_ptr:
            uc.mem_write(info_ptr, b"\x00" * 16)
        uc.mem_write(_USIM_DCB_PRESENT_ADDR, b"\x01")
        sim.reset_count += 1
        return 0  # SIM_NO_ERROR

    def _l1sim_get_card_info_all(uc: Uc, _a: int) -> None:
        info_ptr, *_ = hooks.read_args4(uc)
        if info_ptr:
            # power=4 (3V), speed=0, clock_stop=0, app_proto=0 (GSM), phy_proto=0 (T0)
            uc.mem_write(info_ptr, struct.pack("<BBBBBBBB", 4, 0, 0, 0, 0, 0, 0, 0))
        return None

    def _l1sim_cmd_all(uc: Uc, _a: int) -> int:
        tx_ptr, tx_sz_ptr, rx_ptr, rx_sz_ptr = hooks.read_args4(uc)
        tx_sz = struct.unpack("<I", uc.mem_read(tx_sz_ptr, 4))[0] if tx_sz_ptr else 0
        rx_exp = struct.unpack("<I", uc.mem_read(rx_sz_ptr, 4))[0] if rx_sz_ptr else 0
        tx = bytes(uc.mem_read(tx_ptr, min(tx_sz, 260))) if tx_ptr and tx_sz else b""
        sw, rx = sim.handle_apdu(tx, rx_expected=rx_exp)
        if rx and rx_ptr:
            uc.mem_write(rx_ptr, rx)
        if rx_sz_ptr:
            uc.mem_write(rx_sz_ptr, struct.pack("<I", len(rx)))
        return sw

    def _rac_send_attach_req(uc: Uc, _a: int) -> None:
        req_attach_type = uc.reg_read(UC_ARM_REG_R0) & 0xFF
        # Report CS+PS combined attach (2) unless explicitly PS-only (1)
        cnf_attach_type = 2 if req_attach_type in (0, 2) else 1
        sim.attach_count += 1
        if ilm_injector is None:
            return None
        # 1. Cell info with configured PLMN + EGPRS supported (+16 = 1)
        cell_payload = cell_info + bytes([1, 0, 0, 0])
        ilm_injector.enqueue(_MOD_MM, _MOD_RAC, _GMMREG_SAP, _MSG_ID_GMMREG_CELL_INFO_UPDATE_IND, cell_payload)
        # 2. Attach confirmation (CS + PS attached, full service)
        attach_payload = bytes([cnf_attach_type, 0]) + cell_info
        ilm_injector.enqueue(_MOD_MM, _MOD_RAC, _GMMREG_SAP, _MSG_ID_GMMREG_ATTACH_CNF, attach_payload)
        # 3. RSSI signal level (rx_level=28 -> 100%, 5 bars)
        rssi_payload = bytes([rssi_level, 0, 1, 0])
        ilm_injector.enqueue(_MOD_MM, _MOD_RAC, _GMMREG_SAP, _MSG_ID_RRM_RAC_POWER_LEVEL_IND, rssi_payload)
        return None

    def _reg(name: str, cb) -> None:
        sym = syms.get_symbol(name)
        if sym is not None:
            hooks.register(name, sym.addr, cb, thumb=(sym.kind == "T"))

    _reg("L1sim_Reset_All", _l1sim_reset_all)
    _reg("L1sim_Get_Card_Info_All", _l1sim_get_card_info_all)
    _reg("L1sim_Cmd_All", _l1sim_cmd_all)
    if ilm_injector is not None:
        _reg("rac_send_attach_req", _rac_send_attach_req)

    pw = syms.get_symbol("L1sim_PowerOff_All")
    if pw is not None:
        hooks.patch_return("L1sim_PowerOff_All", pw.addr, retval=None, thumb=(pw.kind == "T"))

    return sim

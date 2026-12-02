from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cirq import CirqDevice


class DspIdmaDevice:
    """RAM-backed DSP IDMA / DPRAM window (0x820a0000 - 0x820fffff)."""

    def __init__(self, size: int = 0x60000, dsp_share: ShareDspDevice | None = None) -> None:
        self.name = "DSP_IDMA"
        self.mem = bytearray(size)
        self._dsp_share = dsp_share

    def read(self, offset: int, size: int) -> int:
        if offset + size > len(self.mem):
            return 0
        return int.from_bytes(self.mem[offset : offset + size], "little")

    def write(self, offset: int, size: int, value: int) -> None:
        if offset + size > len(self.mem):
            return
        self.mem[offset : offset + size] = (value & ((1 << (size * 8)) - 1)).to_bytes(size, "little")
        # Writing 0x820C0008 (offset 0x20008) triggers DSP dynamic download -> DSP replies 0x8888 at 0xA100000E
        if offset == 0x20008 and self._dsp_share is not None:
            self._dsp_share._write_u16(0x0100000E, 0x8888)


class ShareDspDevice:
    """MT6235B DSP shared DPRAM / handshake region (0xA0000000 - 0xA1FFFFFF)."""

    PAGE_SIZE = 0x10000

    def __init__(self, cirq: CirqDevice | None = None) -> None:
        self.name = "DSP_SHARE"
        self._cirq = cirq
        self._pages: dict[int, bytearray] = {}
        self._zero_polls = 0
        self._wt_active = False
        self._wt_stop_ticks = 0
        self._wt_tick_div = 0
        self._pcm_rec_tick_div = 0
        self._write_u16(0x0000, 0x5555)

    def _page(self, page_idx: int) -> bytearray:
        buf = self._pages.get(page_idx)
        if buf is None:
            buf = bytearray(self.PAGE_SIZE)
            self._pages[page_idx] = buf
        return buf

    def _read_u16(self, offset: int) -> int:
        p = self._pages.get(offset >> 16)
        if p is None:
            return 0
        off = offset & 0xFFFF
        return int.from_bytes(p[off : off + 2], "little")

    def _write_u16(self, offset: int, val: int) -> None:
        p = self._page(offset >> 16)
        off = offset & 0xFFFF
        p[off : off + 2] = (val & 0xFFFF).to_bytes(2, "little")

    def read(self, offset: int, size: int) -> int:
        if offset == 0 and self._read_u16(0) == 0:
            self._zero_polls += 1
            if self._zero_polls >= 2:
                self._write_u16(0, 0x5555)
                self._zero_polls = 0
        p = self._pages.get(offset >> 16)
        if p is None:
            return 0
        off = offset & 0xFFFF
        if off + size <= self.PAGE_SIZE:
            return int.from_bytes(p[off : off + size], "little")
        return 0

    def write(self, offset: int, size: int, value: int) -> None:
        raw = (value & ((1 << (size * 8)) - 1)).to_bytes(size, "little")
        for i, b in enumerate(raw):
            pos = offset + i
            self._page(pos >> 16)[pos & 0xFFFF] = b
        if offset == 0 and (value & 0xFFFF) == 0:
            self._zero_polls = 0
        elif offset in (0x0002, 0x01000002) and (value & 0xFFFF) == 0x6666:
            # Answer L1D_DSP_Init configuration handshake immediately
            self._write_u16(0, 0x5555)
            self._zero_polls = 0
        elif offset == 0x008A and (value & 0xFFFF) != 0:
            # Clear DSP patch-block mailbox (0x1111 -> 0) as soon as patch transfer is triggered
            self._write_u16(0x008A, 0)

    def on_frame_tick(self) -> None:
        """Called per 4.615ms TDMA frame to advance DSP watchdog and audio SHERIF handshakes."""
        if self._read_u16(0x0232) != 0:
            self._write_u16(0x0232, 0)
        asp_ctrl = self._read_u16(0x0100041E)
        if asp_ctrl == 0x0006:  # ASP AAC START -> RUNNING
            self._write_u16(0x0100041E, 0x0002)
        elif asp_ctrl == 0x0003:  # ASP DAF (MP3) START -> RUNNING
            self._write_u16(0x0100041E, 0x0001)
        elif asp_ctrl == 0x0012:  # ASP WMA START -> RUNNING
            self._write_u16(0x0100041E, 0x0020)
        elif asp_ctrl in (0x0005, 0x0007, 0x000A, 0x000E, 0x0014):  # DAF/AAC/WMA STOP or END -> IDLE
            self._write_u16(0x0100041E, 0x0000)

        # DSPSYN wavetable controller (DSP_WT_CTRL @ 0xA100041C); WTVolumeTable requires 0x0006
        wt_ctrl = self._read_u16(0x0100041C)
        if wt_ctrl == 0x0001:  # WT_START -> WT_RUNNING_EXT
            self._write_u16(0x0100041C, 0x0006)
            self._wt_active = True
            self._wt_stop_ticks = 0
        elif wt_ctrl == 0x0003:  # WT_STOP -> WT_IDLE
            self._write_u16(0x0100041C, 0x0000)
            self._wt_stop_ticks = 3

        if self._wt_active or self._wt_stop_ticks > 0:
            self._wt_tick_div += 1
            if self._wt_tick_div >= 4:
                self._wt_tick_div = 0
                if self._cirq is not None and self._read_u16(0x01000008) == 0:
                    self._write_u16(0x01000008, 0x0013)  # D2C_WT_INT
                    self._cirq.raise_code(40)  # L1D_DSP22CPU -> L1SP_D2C_LISR -> DSPSYN_Tick
                if self._wt_stop_ticks > 0:
                    self._wt_stop_ticks -= 1
                    if self._wt_stop_ticks == 0 and self._read_u16(0x0100041C) == 0:
                        self._wt_active = False

        # Background sound controller (DP_BGSND_CTRL @ 0xA100027C)
        bgsnd_ctrl = self._read_u16(0x0100027C)
        if bgsnd_ctrl == 0x0001:
            self._write_u16(0x0100027C, 0x0002)
        elif bgsnd_ctrl == 0x0003:
            self._write_u16(0x0100027C, 0x0000)

        # Speech enhancement handshakes (EC/AEC @ 0xA1000344, ULNR @ 0xA1000396, DLNR @ 0xA10003AC)
        for spe_off in (0x01000344, 0x01000396, 0x010003AC):
            spe_val = self._read_u16(spe_off)
            if spe_val == 0x0001:
                self._write_u16(spe_off, 0x0002)
            elif spe_val == 0x0003:
                self._write_u16(spe_off, 0x0000)

        # PCM controller (DP_PCM_CTRL @ 0xA1000256: START 0x0200 -> RECORDING 0x0400, STOP 0x0800 -> IDLE 0x0000)
        pcm_rec_ctrl = self._read_u16(0x01000256)
        if pcm_rec_ctrl == 0x0200:
            self._write_u16(0x01000256, 0x0400)
            self._pcm_rec_tick_div = 0
            self._write_u16(0x01000258, 0)
            self._write_u16(0x0100025A, 160)
        elif pcm_rec_ctrl == 0x0400:
            self._pcm_rec_tick_div += 1
            if self._pcm_rec_tick_div >= 4 and self._cirq is not None and self._read_u16(0x01000008) == 0:
                self._pcm_rec_tick_div = 0
                self._write_u16(0x01000258, 0)
                self._write_u16(0x0100025A, 160)
                self._write_u16(0x01000008, 0xAA56)  # DP_D2C_PCM_REC_INT
                self._cirq.raise_code(40)  # L1D_DSP22CPU -> L1SP_D2C_LISR -> mediaHisr -> pcmRecordHisr
        elif pcm_rec_ctrl == 0x0800:
            self._write_u16(0x01000256, 0x0000)
            self._pcm_rec_tick_div = 0

        # WAV/PCM playback handshake (0xA1000414: START 1 -> RUNNING 8, STOP/END -> IDLE 0)
        pcm_ctrl = self._read_u16(0x01000414)
        if pcm_ctrl == 0x0001:
            self._write_u16(0x01000414, 0x0008)
        elif pcm_ctrl in (0x0002, 0x0004, 0x0010, 0x0040):
            self._write_u16(0x01000414, 0x0000)

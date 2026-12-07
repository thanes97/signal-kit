"""Register-level driver for the Rafael Micro R820T/R820T2/R828D tuner (I2C behind the RTL2832U).

Ported from librtlsdr's tuner_r82xx.c. The tuner keeps a shadow copy of registers 0x05-0x1F
(they are write-only in practice); `write_reg_mask` edits the shadow and writes the result.
Registers 0x00-0x04 are read-only status and come back bit-reversed on the wire.

Callers must hold the RTL2832U I2C repeater open (`with rtl.i2c(): ...`); the public methods
here do that themselves, re-entrantly.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .rtl2832u import RTL2832U

R820T_I2C_ADDR = 0x34
R828D_I2C_ADDR = 0x74
CHECK_ADDR, CHECK_VAL = 0x00, 0x69
REG_SHADOW_START = 5
MAX_I2C_MSG_LEN = 8
VER_NUM = 49
TUNER_XTAL_HZ = 28_800_000

INIT_ARRAY = bytes([
    0x83, 0x32, 0x75,             # 05-07
    0xC0, 0x40, 0xD6, 0x6C,       # 08-0b
    0xF5, 0x63, 0x75, 0x68,       # 0c-0f
    0x6C, 0x83, 0x80, 0x00,       # 10-13
    0x0F, 0x00, 0xC0, 0x30,       # 14-17
    0x48, 0xCC, 0x60, 0x00,       # 18-1b
    0x54, 0xAE, 0x4A, 0xC0,       # 1c-1f
])


@dataclass(frozen=True)
class FreqRange:
    mhz: int
    open_d: int
    rf_mux_ploy: int
    tf_c: int
    xtal_cap20p: int
    xtal_cap10p: int
    xtal_cap0p: int


FREQ_RANGES = [FreqRange(*r) for r in [
    (0, 0x08, 0x02, 0xDF, 0x02, 0x01, 0x00),
    (50, 0x08, 0x02, 0xBE, 0x02, 0x01, 0x00),
    (55, 0x08, 0x02, 0x8B, 0x02, 0x01, 0x00),
    (60, 0x08, 0x02, 0x7B, 0x02, 0x01, 0x00),
    (65, 0x08, 0x02, 0x69, 0x02, 0x01, 0x00),
    (70, 0x08, 0x02, 0x58, 0x02, 0x01, 0x00),
    (75, 0x00, 0x02, 0x44, 0x02, 0x01, 0x00),
    (80, 0x00, 0x02, 0x44, 0x02, 0x01, 0x00),
    (90, 0x00, 0x02, 0x34, 0x01, 0x01, 0x00),
    (100, 0x00, 0x02, 0x34, 0x01, 0x01, 0x00),
    (110, 0x00, 0x02, 0x24, 0x01, 0x01, 0x00),
    (120, 0x00, 0x02, 0x24, 0x01, 0x01, 0x00),
    (140, 0x00, 0x02, 0x14, 0x01, 0x01, 0x00),
    (180, 0x00, 0x02, 0x13, 0x00, 0x00, 0x00),
    (220, 0x00, 0x02, 0x13, 0x00, 0x00, 0x00),
    (250, 0x00, 0x02, 0x11, 0x00, 0x00, 0x00),
    (280, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00),
    (310, 0x00, 0x41, 0x00, 0x00, 0x00, 0x00),
    (450, 0x00, 0x41, 0x00, 0x00, 0x00, 0x00),
    (588, 0x00, 0x40, 0x00, 0x00, 0x00, 0x00),
    (650, 0x00, 0x40, 0x00, 0x00, 0x00, 0x00),
]]

LNA_GAIN_STEPS = [0, 9, 13, 40, 38, 13, 31, 22, 26, 31, 26, 14, 19, 5, 35, 13]
MIXER_GAIN_STEPS = [0, 5, 10, 10, 19, 9, 10, 25, 17, 10, 8, 16, 13, 6, 3, -8]
# Gains librtlsdr advertises, tenths of a dB.
GAINS_TENTHS_DB = [0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280,
                   297, 328, 338, 364, 372, 386, 402, 421, 434, 439, 445, 480, 496]
IF_LOW_PASS_BW = [1_700_000, 1_600_000, 1_550_000, 1_450_000, 1_200_000,
                  900_000, 700_000, 550_000, 450_000, 350_000]
FILT_HP_BW1, FILT_HP_BW2 = 350_000, 380_000


def bitrev(b: int) -> int:
    return int(f"{b:08b}"[::-1], 2)


class PllLockError(RuntimeError):
    pass


class R820T:
    def __init__(self, rtl: RTL2832U, i2c_addr: int = R820T_I2C_ADDR,
                 xtal_hz: int = TUNER_XTAL_HZ, is_r828d: bool = False):
        self.rtl = rtl
        self.addr = i2c_addr
        self.xtal = xtal_hz
        self.is_r828d = is_r828d
        self.regs = bytearray(INIT_ARRAY)          # shadow of 0x05..0x1f
        self.int_freq = 3_570_000                  # IF the tuner outputs
        self.has_lock = False
        self.fil_cal_code = 0
        self.xtal_cap_sel = "high_0p"              # librtlsdr default (XTAL_HIGH_CAP_0P)

    # ---------------------------------------------------------------- probing
    @staticmethod
    def probe(rtl: RTL2832U) -> tuple[int, bool] | None:
        """Return (i2c_addr, is_r828d) if an R82xx answers, else None."""
        with rtl.i2c():
            for addr, r828d in ((R820T_I2C_ADDR, False), (R828D_I2C_ADDR, True)):
                try:
                    if rtl.i2c_read_reg(addr, CHECK_ADDR) == CHECK_VAL:
                        return addr, r828d
                except Exception:
                    continue
        return None

    # ---------------------------------------------------------------- register primitives
    def write(self, reg: int, data: bytes) -> None:
        """Write consecutive registers, updating the shadow, in <=7-byte I2C chunks."""
        with self.rtl.i2c():
            for i in range(len(data)):
                idx = reg + i - REG_SHADOW_START
                if 0 <= idx < len(self.regs):
                    self.regs[idx] = data[i]
            pos = 0
            while pos < len(data):
                chunk = data[pos:pos + MAX_I2C_MSG_LEN - 1]
                self.rtl.i2c_write(self.addr, bytes([reg + pos]) + bytes(chunk))
                pos += len(chunk)

    def write_reg(self, reg: int, val: int) -> None:
        self.write(reg, bytes([val & 0xFF]))

    def shadow(self, reg: int) -> int:
        return self.regs[reg - REG_SHADOW_START]

    def write_reg_mask(self, reg: int, val: int, mask: int) -> None:
        self.write_reg(reg, (self.shadow(reg) & ~mask) | (val & mask))

    def read(self, length: int) -> bytes:
        """Status block read: always starts at register 0, bits come back reversed."""
        with self.rtl.i2c():
            self.rtl.i2c_write(self.addr, bytes([0x00]))
            raw = self.rtl.i2c_read(self.addr, length)
        return bytes(bitrev(b) for b in raw)

    # ---------------------------------------------------------------- init
    def init(self) -> None:
        with self.rtl.i2c():
            self.write(0x05, INIT_ARRAY)
            self.set_tv_standard()
            self.sysfreq_sel()

    def set_tv_standard(self) -> None:
        """Digital-TV 6 MHz standard (bw <= 6), as librtlsdr uses for SDR, incl. filter calibration."""
        if_khz, filt_cal_lo, filt_gain, img_r, filt_q = 3570, 56000, 0x10, 0x00, 0x10
        hp_cor, ext_enable, loop_through, lt_att = 0x6B, 0x60, 0x01, 0x00
        flt_ext_widest, polyfil_cur = 0x00, 0x60
        self.regs[:] = INIT_ARRAY
        self.write_reg_mask(0x0C, 0x00, 0x0F)                  # init flag & xtal check
        self.write_reg_mask(0x13, VER_NUM, 0x3F)               # version
        self.write_reg_mask(0x1D, 0x00, 0x38)                  # LT gain test
        self.int_freq = if_khz * 1000
        for _ in range(2):                                     # filter calibration
            self.write_reg_mask(0x0B, hp_cor, 0x60)
            self.write_reg_mask(0x0F, 0x04, 0x04)              # cali clk on
            self.write_reg_mask(0x10, 0x00, 0x03)              # xtal cap 0 pF for PLL
            self.set_pll(filt_cal_lo * 1000)
            self.write_reg_mask(0x0B, 0x10, 0x10)              # start trigger
            self.write_reg_mask(0x0B, 0x00, 0x10)              # stop trigger
            self.write_reg_mask(0x0F, 0x00, 0x04)              # cali clk off
            self.fil_cal_code = self.read(5)[4] & 0x0F
            if self.fil_cal_code and self.fil_cal_code != 0x0F:
                break
        if self.fil_cal_code == 0x0F:
            self.fil_cal_code = 0
        self.write_reg_mask(0x0A, filt_q | self.fil_cal_code, 0x1F)
        self.write_reg_mask(0x0B, hp_cor, 0xEF)
        self.write_reg_mask(0x07, img_r, 0x80)
        self.write_reg_mask(0x06, filt_gain, 0x30)
        self.write_reg_mask(0x1E, ext_enable, 0x60)
        self.write_reg_mask(0x05, loop_through, 0x80)
        self.write_reg_mask(0x1F, lt_att, 0x80)
        self.write_reg_mask(0x0F, flt_ext_widest, 0x80)
        self.write_reg_mask(0x19, polyfil_cur, 0x60)

    def sysfreq_sel(self, settle_s: float = 0.25) -> None:
        """DVB-T system settings + LNA top/discharge, as librtlsdr programs for SDR use."""
        mixer_top, lna_top, lna_vth_l, mixer_vth_l = 0x24, 0xE5, 0x53, 0x75
        air_cable1_in, cable2_in, pre_dect, lna_discharge = 0x00, 0x00, 0x40, 14
        cp_cur, div_buf_cur, filter_cur = 0x38, 0x30, 0x40
        self.write_reg_mask(0x06, pre_dect, 0x40)
        self.write_reg_mask(0x1D, lna_top, 0xC7)
        self.write_reg_mask(0x1C, mixer_top, 0xF8)
        self.write_reg(0x0D, lna_vth_l)
        self.write_reg(0x0E, mixer_vth_l)
        self.write_reg_mask(0x05, air_cable1_in, 0x60)
        self.write_reg_mask(0x06, cable2_in, 0x08)
        self.write_reg_mask(0x11, cp_cur, 0x38)
        self.write_reg_mask(0x17, div_buf_cur, 0x30)
        self.write_reg_mask(0x0A, filter_cur, 0x60)
        self.write_reg_mask(0x1D, 0, 0x38)                     # LNA top lowest
        self.write_reg_mask(0x1C, 0, 0x04)                     # normal mode
        self.write_reg_mask(0x06, 0, 0x40)                     # pre-detect off
        self.write_reg_mask(0x1A, 0x30, 0x30)                  # AGC clock 250 Hz
        time.sleep(settle_s)
        self.write_reg_mask(0x1D, 0x18, 0x38)                  # LNA top = 3
        self.write_reg_mask(0x1C, mixer_top, 0x04)             # discharge mode
        self.write_reg_mask(0x1E, lna_discharge, 0x1F)
        self.write_reg_mask(0x1A, 0x20, 0x30)                  # AGC clock 60 Hz

    # ---------------------------------------------------------------- tuning
    def set_mux(self, freq_hz: int) -> FreqRange:
        mhz = freq_hz // 1_000_000
        rng = FREQ_RANGES[0]
        for r in FREQ_RANGES:
            if mhz >= r.mhz:
                rng = r
        self.write_reg_mask(0x17, rng.open_d, 0x08)            # open drain
        self.write_reg_mask(0x1A, rng.rf_mux_ploy, 0xC3)       # RF mux, polymux
        self.write_reg(0x1B, rng.tf_c)                          # tracking filter band
        cap = {"low_20p": rng.xtal_cap20p | 0x08, "low_30p": rng.xtal_cap20p | 0x08,
               "low_10p": rng.xtal_cap10p | 0x08, "high_0p": rng.xtal_cap0p,
               "low_0p": rng.xtal_cap0p | 0x08}[self.xtal_cap_sel]
        self.write_reg_mask(0x10, cap, 0x0B)
        self.write_reg_mask(0x08, 0x00, 0x3F)
        self.write_reg_mask(0x09, 0x00, 0x3F)
        return rng

    @staticmethod
    def pll_plan(freq_hz: int, xtal_hz: int = TUNER_XTAL_HZ, vco_fine_tune: int = 2,
                 is_r828d: bool = False) -> dict:
        """Pure computation of the PLL registers for a LO frequency (no I/O; unit-testable)."""
        vco_min = 1_770_000                                    # kHz
        vco_max = vco_min * 2
        freq_khz = (freq_hz + 500) // 1000
        pll_ref = xtal_hz
        pll_ref_khz = (xtal_hz + 500) // 1000
        mix_div, div_num = 2, 0
        while mix_div <= 64:
            if vco_min <= freq_khz * mix_div < vco_max:
                div_buf = mix_div
                while div_buf > 2:
                    div_buf >>= 1
                    div_num += 1
                break
            mix_div <<= 1
        vco_power_ref = 1 if is_r828d else 2
        if vco_fine_tune > vco_power_ref:
            div_num -= 1
        elif vco_fine_tune < vco_power_ref:
            div_num += 1
        vco_freq = freq_hz * mix_div
        nint = vco_freq // (2 * pll_ref)
        vco_fra = (vco_freq - 2 * pll_ref * nint) // 1000
        if nint > (128 // vco_power_ref) - 1:
            raise ValueError(f"No valid PLL values for {freq_hz} Hz")
        ni = (nint - 13) // 4
        si = nint - 4 * ni - 13
        pw_sdm = 0x08 if vco_fra == 0 else 0x00                # SDM off for integer-N
        sdm, n_sdm = 0, 2
        while vco_fra > 1:
            if vco_fra > (2 * pll_ref_khz // n_sdm):
                sdm += 32768 // (n_sdm // 2)
                vco_fra -= 2 * pll_ref_khz // n_sdm
                if n_sdm >= 0x8000:
                    break
            n_sdm <<= 1
        return {"mix_div": mix_div, "div_num": div_num, "nint": nint, "ni": ni, "si": si,
                "sdm": sdm, "pw_sdm": pw_sdm,
                "reg14": (ni + (si << 6)) & 0xFF}

    def set_pll(self, freq_hz: int) -> None:
        with self.rtl.i2c():
            self.write_reg_mask(0x10, 0x00, 0x10)              # refdiv2 = 0
            self.write_reg_mask(0x1A, 0x00, 0x0C)              # PLL autotune 128 kHz
            self.write_reg_mask(0x12, 0x80, 0xE0)              # VCO current 100
            vco_fine_tune = (self.read(5)[4] & 0x30) >> 4
            p = self.pll_plan(int(freq_hz), self.xtal, vco_fine_tune, self.is_r828d)
            self.write_reg_mask(0x10, p["div_num"] << 5, 0xE0)
            self.write_reg(0x14, p["reg14"])
            self.write_reg_mask(0x12, p["pw_sdm"], 0x08)
            self.write_reg(0x16, p["sdm"] >> 8)
            self.write_reg(0x15, p["sdm"] & 0xFF)
            for i in range(2):
                status = self.read(3)
                if status[2] & 0x40:
                    break
                if i == 0:
                    self.write_reg_mask(0x12, 0x60, 0xE0)      # raise VCO current and retry
            self.has_lock = bool(status[2] & 0x40)
            if not self.has_lock:
                raise PllLockError(f"R820T PLL did not lock at {freq_hz} Hz")
            self.write_reg_mask(0x1A, 0x08, 0x08)              # PLL autotune 8 kHz

    def set_freq(self, rf_hz: int) -> None:
        """Tune the RF input: LO = RF + IF."""
        lo = int(rf_hz) + self.int_freq
        with self.rtl.i2c():
            self.set_mux(lo)
            self.set_pll(lo)

    def set_bandwidth(self, bw_hz: int) -> int:
        """Pick IF filters for the sample rate; returns the new IF frequency."""
        if bw_hz > 7_000_000:
            reg_0a, reg_0b, self.int_freq = 0x10, 0x0B, 4_570_000
        elif bw_hz > 6_000_000:
            reg_0a, reg_0b, self.int_freq = 0x10, 0x2A, 4_570_000
        elif bw_hz > IF_LOW_PASS_BW[0] + FILT_HP_BW1 + FILT_HP_BW2:
            reg_0a, reg_0b, self.int_freq = 0x10, 0x6B, 3_570_000
        else:
            reg_0a, reg_0b, self.int_freq, real_bw = 0x00, 0x80, 2_300_000, 0
            if bw_hz > IF_LOW_PASS_BW[0] + FILT_HP_BW1:
                bw_hz -= FILT_HP_BW2
                self.int_freq += FILT_HP_BW2
                real_bw += FILT_HP_BW2
            else:
                reg_0b |= 0x20
            if bw_hz > IF_LOW_PASS_BW[0]:
                bw_hz -= FILT_HP_BW1
                self.int_freq += FILT_HP_BW1
                real_bw += FILT_HP_BW1
            else:
                reg_0b |= 0x40
            i = 0
            while i < len(IF_LOW_PASS_BW) and bw_hz <= IF_LOW_PASS_BW[i]:
                i += 1
            i -= 1
            i = max(i, 0)
            reg_0b |= 15 - i
            real_bw += IF_LOW_PASS_BW[i]
            self.int_freq -= real_bw // 2
        with self.rtl.i2c():
            self.write_reg_mask(0x0A, reg_0a, 0x10)
            self.write_reg_mask(0x0B, reg_0b, 0xEF)
        return self.int_freq

    # ---------------------------------------------------------------- gain
    def set_gain(self, tenths_db: int | None) -> int | None:
        """Manual gain in tenths of a dB (None = tuner AGC). Returns the gain actually set."""
        with self.rtl.i2c():
            if tenths_db is None:
                self.write_reg_mask(0x05, 0x00, 0x10)          # LNA auto
                self.write_reg_mask(0x07, 0x10, 0x10)          # mixer auto
                self.write_reg_mask(0x0C, 0x0B, 0x9F)          # fixed VGA 26.5 dB
                return None
            self.write_reg_mask(0x05, 0x10, 0x10)              # LNA manual
            self.write_reg_mask(0x07, 0x00, 0x10)              # mixer manual
            self.read(4)
            self.write_reg_mask(0x0C, 0x08, 0x9F)              # fixed VGA 16.3 dB
            total, lna, mix = 0, 0, 0
            for _ in range(15):
                if total >= tenths_db:
                    break
                lna += 1
                total += LNA_GAIN_STEPS[lna]
                if total >= tenths_db:
                    break
                mix += 1
                total += MIXER_GAIN_STEPS[mix]
            self.write_reg_mask(0x05, lna, 0x0F)
            self.write_reg_mask(0x07, mix, 0x0F)
            return total

    def set_gain_stages(self, lna: int, mixer: int, vga: int) -> dict:
        """Set the three gain codes directly (0-15 each): LNA (reg 0x05), mixer (0x07), VGA (0x0C).

        Turns LNA and mixer AGC off. Unlike `set_gain`, nothing is chosen for you, so the
        amplitude scale stays fixed: what measurement apps need. Returns the codes and the
        LNA+mixer gain from the step tables (the VGA adds roughly 3.5 dB per code on top).
        """
        for label, v in (("lna", lna), ("mixer", mixer), ("vga", vga)):
            if not 0 <= int(v) <= 15:
                raise ValueError(f"{label} gain code must be 0-15")
        with self.rtl.i2c():
            self.write_reg_mask(0x05, 0x10, 0x10)              # LNA manual
            self.write_reg_mask(0x07, 0x00, 0x10)              # mixer manual
            self.write_reg_mask(0x05, lna, 0x0F)
            self.write_reg_mask(0x07, mixer, 0x0F)
            self.write_reg_mask(0x0C, vga, 0x9F)
        tenths = sum(LNA_GAIN_STEPS[1:lna + 1]) + sum(MIXER_GAIN_STEPS[1:mixer + 1])
        return {"lna": lna, "mixer": mixer, "vga": vga, "lna_mixer_db": tenths / 10}

    def gain_stages(self) -> dict:
        """Current gain codes and AGC flags, from the shadow registers."""
        return {"lna": self.shadow(0x05) & 0x0F, "lna_manual": bool(self.shadow(0x05) & 0x10),
                "mixer": self.shadow(0x07) & 0x0F, "mixer_auto": bool(self.shadow(0x07) & 0x10),
                "vga": self.shadow(0x0C) & 0x0F}

    # ---------------------------------------------------------------- power
    def standby(self) -> None:
        with self.rtl.i2c():
            for reg, val in [(0x06, 0xB1), (0x05, 0xA0), (0x07, 0x3A), (0x08, 0x40),
                             (0x09, 0xC0), (0x0A, 0x36), (0x0C, 0x35), (0x0F, 0x68),
                             (0x11, 0x03), (0x17, 0xF4), (0x19, 0x0C)]:
                self.write_reg(reg, val)

"""Register-level driver for the Realtek RTL2832U USB demodulator (SDR mode).

Every method here is one or a few register transfers, ported from librtlsdr's
librtlsdr.c. Nothing hides state: call `read_reg`/`write_reg`/`demod_read`/`demod_write`
directly to poke the chip, or use the named helpers below.

Addressing (vendor control request 0, see transport.py):
  block registers   value = 16-bit address, index = block << 8   (| 0x10 to write)
  demod registers   value = (addr << 8) | 0x20, index = page      (| 0x10 to write)
  I2C (IIC block)   value = 7-bit-shifted device address, index = 6 << 8 (| 0x10 to write)
"""
from __future__ import annotations

from contextlib import contextmanager
from enum import IntEnum

from .transport import Transport

XTAL_HZ = 28_800_000
TWO_POW_22 = 1 << 22
TWO_POW_24 = 1 << 24


class Block(IntEnum):
    DEMOD = 0
    USB = 1
    SYS = 2
    TUN = 3
    ROM = 4
    IR = 5
    IIC = 6


class UsbReg(IntEnum):
    SYSCTL = 0x2000
    CTRL = 0x2010
    STAT = 0x2014
    EPA_CFG = 0x2144
    EPA_CTL = 0x2148
    EPA_MAXPKT = 0x2158
    EPA_MAXPKT_2 = 0x215A
    EPA_FIFO_CFG = 0x2160


class SysReg(IntEnum):
    DEMOD_CTL = 0x3000
    GPO = 0x3001
    GPI = 0x3002
    GPOE = 0x3003
    GPD = 0x3004
    SYSINTE = 0x3005
    SYSINTS = 0x3006
    GP_CFG0 = 0x3007
    GP_CFG1 = 0x3008
    SYSINTE_1 = 0x3009
    SYSINTS_1 = 0x300A
    DEMOD_CTL_1 = 0x300B
    IR_SUSPEND = 0x300C


# Default low-pass FIR used in SDR mode: 8 x int8 then 8 x int12 coefficients.
FIR_DEFAULT = [-54, -36, -41, -40, -32, -14, 14, 53, 101, 156, 215, 273, 327, 372, 404, 421]
EEPROM_ADDR = 0xA0


class RTL2832U:
    def __init__(self, transport: Transport, xtal_hz: int = XTAL_HZ):
        self.t = transport
        self.xtal = xtal_hz
        self.ppm = 0.0               # crystal correction in effect (fractional ppm allowed)
        self._i2c_depth = 0

    # ---------------------------------------------------------------- raw block access
    def read_array(self, block: int, addr: int, length: int) -> bytes:
        return self.t.ctrl_in(addr, block << 8, length)

    def write_array(self, block: int, addr: int, data: bytes) -> None:
        self.t.ctrl_out(addr, (block << 8) | 0x10, bytes(data))

    def read_reg(self, block: int, addr: int, length: int = 1) -> int:
        d = self.read_array(block, addr, length)
        return d[0] | (d[1] << 8 if length == 2 else 0)          # little-endian on read

    def write_reg(self, block: int, addr: int, val: int, length: int = 1) -> None:
        self.write_array(block, addr, (val & ((1 << (8 * length)) - 1)).to_bytes(length, "big"))

    # ---------------------------------------------------------------- demodulator pages
    def demod_read(self, page: int, addr: int, length: int = 1) -> int:
        d = self.t.ctrl_in((addr << 8) | 0x20, page, length)
        return d[0] | (d[1] << 8 if length == 2 else 0)

    def demod_write(self, page: int, addr: int, val: int, length: int = 1) -> None:
        data = (val & ((1 << (8 * length)) - 1)).to_bytes(length, "big")
        self.t.ctrl_out((addr << 8) | 0x20, 0x10 | page, data)
        self.demod_read(0x0A, 0x01, 1)                           # dummy read, as librtlsdr does

    # ---------------------------------------------------------------- I2C through the chip
    def i2c_write(self, i2c_addr: int, data: bytes) -> None:
        self.write_array(Block.IIC, i2c_addr, data)

    def i2c_read(self, i2c_addr: int, length: int) -> bytes:
        return self.read_array(Block.IIC, i2c_addr, length)

    def i2c_read_reg(self, i2c_addr: int, reg: int) -> int:
        self.i2c_write(i2c_addr, bytes([reg]))
        return self.i2c_read(i2c_addr, 1)[0]

    def i2c_write_reg(self, i2c_addr: int, reg: int, val: int) -> None:
        self.i2c_write(i2c_addr, bytes([reg, val & 0xFF]))

    def set_i2c_repeater(self, on: bool) -> None:
        self.demod_write(1, 0x01, 0x18 if on else 0x10)

    @contextmanager
    def i2c(self):
        """Open the I2C repeater to the tuner for the duration of the block (re-entrant)."""
        if self._i2c_depth == 0:
            self.set_i2c_repeater(True)
        self._i2c_depth += 1
        try:
            yield
        finally:
            self._i2c_depth -= 1
            if self._i2c_depth == 0:
                self.set_i2c_repeater(False)

    # ---------------------------------------------------------------- init / power
    def init_baseband(self) -> None:
        self.write_reg(Block.USB, UsbReg.SYSCTL, 0x09)               # init USB
        self.write_reg(Block.USB, UsbReg.EPA_MAXPKT, 0x0002, 2)
        self.write_reg(Block.USB, UsbReg.EPA_CTL, 0x1002, 2)
        self.write_reg(Block.SYS, SysReg.DEMOD_CTL_1, 0x22)          # power on demod
        self.write_reg(Block.SYS, SysReg.DEMOD_CTL, 0xE8)
        self.soft_reset()
        self.demod_write(1, 0x15, 0x00)                              # no spectrum inversion
        self.demod_write(1, 0x16, 0x0000, 2)                         # no adjacent-channel rejection
        for i in range(6):                                           # clear DDC shift + IF regs
            self.demod_write(1, 0x16 + i, 0x00)
        self.set_fir(FIR_DEFAULT)
        self.demod_write(0, 0x19, 0x05)                              # SDR mode, DAGC off
        self.demod_write(1, 0x93, 0xF0)                              # FSM state-holding
        self.demod_write(1, 0x94, 0x0F)
        self.demod_write(1, 0x11, 0x00)                              # en_dagc off
        self.demod_write(1, 0x04, 0x00)                              # RF/IF AGC loop off
        self.demod_write(0, 0x61, 0x60)                              # PID filter off
        self.demod_write(0, 0x06, 0x80)                              # default ADC I/Q datapath
        self.demod_write(1, 0xB1, 0x1B)                              # zero-IF, DC + IQ comp
        self.demod_write(0, 0x0D, 0x83)                              # TP_CK0 clock out off

    def deinit_baseband(self) -> None:
        self.write_reg(Block.SYS, SysReg.DEMOD_CTL, 0x20)            # power off demod + ADCs

    def soft_reset(self) -> None:
        self.demod_write(1, 0x01, 0x14)
        self.demod_write(1, 0x01, 0x10)

    def set_fir(self, coeffs: list[int]) -> None:
        if len(coeffs) != 16:
            raise ValueError("FIR needs 16 coefficients")
        fir = bytearray(20)
        for i in range(8):
            if not -128 <= coeffs[i] <= 127:
                raise ValueError("first 8 FIR coefficients are int8")
            fir[i] = coeffs[i] & 0xFF
        for i in range(0, 8, 2):
            v0, v1 = coeffs[8 + i], coeffs[8 + i + 1]
            if not (-2048 <= v0 <= 2047 and -2048 <= v1 <= 2047):
                raise ValueError("last 8 FIR coefficients are int12")
            j = 8 + i * 3 // 2
            fir[j] = (v0 >> 4) & 0xFF
            fir[j + 1] = ((v0 << 4) | ((v1 >> 8) & 0x0F)) & 0xFF
            fir[j + 2] = v1 & 0xFF
        for i, b in enumerate(fir):
            self.demod_write(1, 0x1C + i, b)

    # ---------------------------------------------------------------- frequency plan
    def set_if_freq(self, freq_hz: int) -> None:
        """Digital down-converter (DDC) frequency. In direct sampling this IS the tuned frequency."""
        if_freq = -((int(freq_hz) * TWO_POW_22) // self.xtal_corrected)
        self.demod_write(1, 0x19, (if_freq >> 16) & 0x3F)
        self.demod_write(1, 0x1A, (if_freq >> 8) & 0xFF)
        self.demod_write(1, 0x1B, if_freq & 0xFF)

    @staticmethod
    def resample_ratio(rate_hz: float, xtal: int = XTAL_HZ) -> tuple[int, float]:
        if not (225_001 <= rate_hz <= 300_000 or 900_001 <= rate_hz <= 3_200_000):
            raise ValueError("sample rate must be 225001-300000 or 900001-3200000 Hz")
        ratio = int((xtal * TWO_POW_22) // rate_hz) & 0x0FFFFFFC
        real_ratio = ratio | ((ratio & 0x08000000) << 1)
        return ratio, xtal * TWO_POW_22 / real_ratio

    def set_sample_rate_regs(self, rate_hz: float) -> float:
        """Program the resampler and return the exact rate the chip will produce."""
        ratio, real = self.resample_ratio(rate_hz, self.xtal)
        self.demod_write(1, 0x9F, ratio >> 16, 2)
        self.demod_write(1, 0xA1, ratio & 0xFFFF, 2)
        return real

    PPM_STEP = 1_000_000 / TWO_POW_24          # 0.0596 ppm per LSB of the correction register

    def set_ppm(self, ppm: float) -> float:
        """Crystal correction. The 14-bit sample-rate correction register (page 1, 0x3E/0x3F)
        counts in 1/16.78 ppm steps; librtlsdr only accepts whole ppm, this takes fractions.
        Also updates `xtal_corrected`, which the DDC/NCO frequency math uses (as librtlsdr's
        rtlsdr_get_xtal_freq does). Returns the ppm actually programmed."""
        offs = int(round(-ppm * TWO_POW_24 / 1_000_000))
        offs = max(-(1 << 13), min((1 << 13) - 1, offs))           # 14-bit signed range
        self.demod_write(1, 0x3F, offs & 0xFF)
        self.demod_write(1, 0x3E, (offs >> 8) & 0x3F)
        self.ppm = -offs * self.PPM_STEP
        return self.ppm

    @property
    def xtal_corrected(self) -> int:
        """Crystal frequency with the ppm correction applied (librtlsdr's APPLY_PPM_CORR)."""
        return int(round(self.xtal * (1 + self.ppm / 1e6)))

    def set_spectrum_inversion(self, on: bool) -> None:
        self.demod_write(1, 0x15, 0x01 if on else 0x00)

    def set_zero_if(self, on: bool) -> None:
        self.demod_write(1, 0xB1, 0x1B if on else 0x1A)

    def set_adc_input(self, i_only: bool = True, swap_iq: bool = False) -> None:
        self.demod_write(0, 0x08, 0x4D if i_only else 0xCD)
        self.demod_write(0, 0x06, 0x90 if swap_iq else 0x80)

    def set_digital_agc(self, on: bool) -> None:
        self.demod_write(0, 0x19, 0x25 if on else 0x05)

    def set_test_mode(self, on: bool) -> None:
        """Counter test pattern instead of ADC samples: great for checking the USB path."""
        self.demod_write(0, 0x19, 0x03 if on else 0x05)

    @staticmethod
    def check_counter(data: bytes, expected: int | None = None) -> tuple[int, int, int]:
        """Verify a test-mode stream: every byte should be the previous one + 1 (mod 256).

        Returns (discontinuities, bytes_lost_estimate, next_expected_byte). Pass the returned
        next byte back in for the following buffer so gaps *between* reads are caught too.
        The counter is 8 bits wide, so (like rtl_test -t) a loss that is an exact multiple of
        256 bytes is invisible; the lost-byte figure is a lower bound.
        """
        import numpy as np
        b = np.frombuffer(data, dtype=np.uint8)
        if b.size == 0:
            return 0, 0, expected or 0
        steps = (b[1:].astype(np.int16) - b[:-1].astype(np.int16)) % 256
        bad = steps != 1
        jumps = int(bad.sum())
        lost = int((steps[bad] - 1).sum())
        if expected is not None and b[0] != expected:
            jumps += 1
            lost += int((int(b[0]) - expected) % 256)
        return jumps, lost, (int(b[-1]) + 1) % 256

    # ---------------------------------------------------------------- GPIO / bias tee
    def gpio_output(self, gpio: int) -> None:
        bit = 1 << gpio
        self.write_reg(Block.SYS, SysReg.GPD, self.read_reg(Block.SYS, SysReg.GPD) & ~bit)
        self.write_reg(Block.SYS, SysReg.GPOE, self.read_reg(Block.SYS, SysReg.GPOE) | bit)

    def gpio_bit(self, gpio: int, val: bool) -> None:
        bit = 1 << gpio
        r = self.read_reg(Block.SYS, SysReg.GPO)
        self.write_reg(Block.SYS, SysReg.GPO, (r | bit) if val else (r & ~bit))

    def set_bias_tee(self, on: bool, gpio: int = 0) -> None:
        """RTL-SDR Blog V3/V4 drive the 4.5 V bias tee from GPIO 0."""
        self.gpio_output(gpio)
        self.gpio_bit(gpio, on)

    # ---------------------------------------------------------------- streaming
    def reset_buffer(self) -> None:
        self.write_reg(Block.USB, UsbReg.EPA_CTL, 0x1002, 2)
        self.write_reg(Block.USB, UsbReg.EPA_CTL, 0x0000, 2)

    def read_bulk(self, nbytes: int, timeout_ms: int = 1000) -> bytes:
        if nbytes % 512:
            raise ValueError("bulk reads must be a multiple of 512 bytes")
        return self.t.bulk_read(nbytes, timeout_ms)

    # ---------------------------------------------------------------- EEPROM
    def read_eeprom(self, offset: int = 0, length: int = 256) -> bytes:
        self.i2c_write(EEPROM_ADDR, bytes([offset]))
        return b"".join(self.i2c_read(EEPROM_ADDR, 1) for _ in range(length))

    def usb_strings(self) -> dict:
        """Manufacturer / product / serial as stored in the dongle's EEPROM."""
        return parse_eeprom_strings(self.read_eeprom(0, 256))


def parse_eeprom_strings(ee: bytes) -> dict:
    """librtlsdr EEPROM layout: signature 0x28 0x32, VID, PID, config bytes, then three USB string
    descriptors from offset 9, each [length][0x03][UTF-16LE...]. Empty dict if unreadable."""
    if len(ee) < 16 or ee[0] != 0x28 or ee[1] != 0x32:
        return {}
    out, pos = {}, 9
    for key in ("manufacturer", "product", "serial"):
        if pos + 2 > len(ee):
            break
        n = ee[pos]
        if n < 2 or ee[pos + 1] != 0x03 or pos + n > len(ee):
            break
        out[key] = ee[pos + 2:pos + n].decode("utf-16-le", errors="replace").rstrip("\x00")
        pos += n
    out["vid"] = ee[2] | ee[3] << 8
    out["pid"] = ee[4] | ee[5] << 8
    return out


def build_eeprom(manufacturer: str, product: str, serial: str, vid: int = 0x0BDA,
                 pid: int = 0x2838) -> bytes:
    """Inverse of parse_eeprom_strings (used by the simulator and tests; Signal Kit never writes
    a real EEPROM)."""
    body = bytearray([0x28, 0x32, vid & 0xFF, vid >> 8, pid & 0xFF, pid >> 8, 0xA5, 0x16, 0x02])
    for txt in (manufacturer, product, serial):
        enc = txt.encode("utf-16-le")
        body += bytes([len(enc) + 2, 0x03]) + enc
    return bytes(body) + bytes(256 - len(body))

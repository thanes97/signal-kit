"""Low-level layer: raw register access to the RTL2832U and the R820T2 tuner.

    from signalkit.ll import open_transport, RTL2832U, R820T
    t = open_transport(serial="00000433")
    rtl = RTL2832U(t)
    rtl.demod_read(1, 0x15)                 # spectrum inversion register
    with rtl.i2c():
        rtl.i2c_read_reg(0x34, 0x00)        # tuner chip ID (0x69)

Named registers for `signalkit regs` live in NAMED_REGS.
"""
from .r820t import R820T, R820T_I2C_ADDR, R828D_I2C_ADDR, GAINS_TENTHS_DB, PllLockError
from .rtl2832u import RTL2832U, Block, SysReg, UsbReg, XTAL_HZ
from .espsdr import (RATE_CODES_MSPS, EspSdr, EspSdrError, SimEspSdrPort, open_esp_port,
                     rate_code_for)
from .transport import (SimTransport, TracingTransport, Transport, UsbTransport,
                        list_usb_devices, noise_scene)

# name -> (space, page/block, address, width, description)
NAMED_REGS = {
    "demod_ctl": ("block", Block.SYS, SysReg.DEMOD_CTL, 1, "ADC/demod power (0xE8 on, 0x20 off)"),
    "demod_ctl_1": ("block", Block.SYS, SysReg.DEMOD_CTL_1, 1, "demod power 2"),
    "gpo": ("block", Block.SYS, SysReg.GPO, 1, "GPIO output values (bit 0 = bias tee)"),
    "gpoe": ("block", Block.SYS, SysReg.GPOE, 1, "GPIO output enable"),
    "gpd": ("block", Block.SYS, SysReg.GPD, 1, "GPIO direction"),
    "usb_epa_ctl": ("block", Block.USB, UsbReg.EPA_CTL, 2, "bulk endpoint control / FIFO reset"),
    "i2c_repeater": ("demod", 1, 0x01, 1, "0x18 = tuner I2C open, 0x10 = closed"),
    "spectrum_inv": ("demod", 1, 0x15, 1, "spectrum inversion"),
    "if_freq_hi": ("demod", 1, 0x19, 1, "DDC/IF frequency bits 21-16"),
    "if_freq_mid": ("demod", 1, 0x1A, 1, "DDC/IF frequency bits 15-8"),
    "if_freq_lo": ("demod", 1, 0x1B, 1, "DDC/IF frequency bits 7-0"),
    "ppm_lo": ("demod", 1, 0x3F, 1, "sample-rate correction low"),
    "ppm_hi": ("demod", 1, 0x3E, 1, "sample-rate correction high"),
    "rsamp_hi": ("demod", 1, 0x9F, 2, "resampler ratio high word"),
    "rsamp_lo": ("demod", 1, 0xA1, 2, "resampler ratio low word"),
    "zero_if": ("demod", 1, 0xB1, 1, "0x1B zero-IF, 0x1A low-IF/direct"),
    "sdr_mode": ("demod", 0, 0x19, 1, "0x05 SDR, 0x25 + digital AGC, 0x03 test counter"),
    "adc_iq_swap": ("demod", 0, 0x06, 1, "0x80 normal, 0x90 swap I/Q (direct-sampling Q)"),
    "adc_input": ("demod", 0, 0x08, 1, "0x4D I only, 0xCD I+Q"),
}

__all__ = ["RTL2832U", "R820T", "Block", "SysReg", "UsbReg", "XTAL_HZ", "R820T_I2C_ADDR",
           "R828D_I2C_ADDR", "GAINS_TENTHS_DB", "PllLockError", "SimTransport",
           "TracingTransport", "Transport", "UsbTransport", "list_usb_devices", "noise_scene",
           "NAMED_REGS", "open_transport", "EspSdr", "EspSdrError", "SimEspSdrPort",
           "open_esp_port", "rate_code_for", "RATE_CODES_MSPS"]


def open_transport(serial: str | None = None, index: int = 0, sim: bool = False) -> Transport:
    """Real USB transport, or the simulator when `sim` is true (or SIGNALKIT_SIM=1)."""
    import os
    if sim or os.environ.get("SIGNALKIT_SIM") == "1":
        return SimTransport(serial=serial or "SIM00001")
    return UsbTransport(serial=serial, index=index)

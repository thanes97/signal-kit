"""Low-level register layer + high-level Radio, exercised against SimTransport."""
import numpy as np
import pytest

from signalkit.hal import Radio
from signalkit.ll import R820T, RTL2832U, SimTransport, TracingTransport
from signalkit.ll.r820t import bitrev
from signalkit.ll.rtl2832u import Block, SysReg

XTAL = 28_800_000


def test_resampler_ratio_matches_librtlsdr():
    ratio, real = RTL2832U.resample_ratio(2_048_000)
    assert ratio == 0x3840000 and real == 2_048_000
    ratio, real = RTL2832U.resample_ratio(2_400_000)
    assert abs(real - 2_400_000) < 1
    with pytest.raises(ValueError):
        RTL2832U.resample_ratio(500_000)


@pytest.mark.parametrize("rf", [24e6, 88.5e6, 137.9e6, 162.55e6, 433.92e6, 915e6, 1090e6,
                                1420.4e6, 1575.42e6, 1700e6])
def test_pll_plan_reproduces_lo_frequency(rf):
    lo = int(rf) + 3_570_000
    p = R820T.pll_plan(lo)
    vco = 2 * XTAL * (p["nint"] + p["sdm"] / 65536)
    assert 1_770_000_000 <= lo * p["mix_div"] < 3_540_000_000
    assert abs(vco / p["mix_div"] - lo) < 2_000          # within 2 kHz (SDM resolution)
    assert p["nint"] == p["ni"] * 4 + p["si"] + 13


def test_pll_known_values_103_57_mhz():
    p = R820T.pll_plan(103_570_000)
    assert (p["mix_div"], p["div_num"], p["nint"], p["ni"], p["si"]) == (32, 4, 57, 11, 0)


def test_bitrev():
    assert bitrev(0x69) == 0x96 and bitrev(0x01) == 0x80


def test_demod_write_wire_format():
    t = SimTransport()
    rtl = RTL2832U(t)
    rtl.demod_write(1, 0x15, 0x01)
    value, index, data = t.writes[-1]
    assert (value, index, data) == ((0x15 << 8) | 0x20, 0x11, b"\x01")
    rtl.demod_write(1, 0x9F, 0x0384, 2)
    assert t.writes[-1][2] == b"\x03\x84"                 # big-endian on the wire


def test_radio_init_programs_expected_registers():
    t = SimTransport()
    r = Radio(t)
    assert r.tuner_name == "R820T"
    assert t.blocks[(Block.SYS, SysReg.DEMOD_CTL)] == 0xE8
    assert t.demod[(1, 0x15)] == 0x01                    # spectrum inversion on (R82xx)
    assert t.demod[(1, 0xB1)] == 0x1A                    # low-IF mode
    assert t.demod[(1, 0x01)] == 0x10                    # repeater closed after init
    assert r.status()["pll_locked"] and r.tuner.fil_cal_code == 8
    # IF/DDC registers hold -(IF * 2^22 / xtal)
    ddc = (t.demod[(1, 0x19)] << 16) | (t.demod[(1, 0x1A)] << 8) | t.demod[(1, 0x1B)]
    expected = (-(r.tuner.int_freq * (1 << 22) // XTAL)) & 0x3FFFFF
    assert ddc == expected


def test_tune_writes_pll_registers_to_tuner():
    t = SimTransport()
    r = Radio(t)
    r.tune(433.92e6)
    p = R820T.pll_plan(int(433.92e6) + r.tuner.int_freq)
    assert t.tuner_reg(0x14) == p["reg14"]
    assert (t.tuner_reg(0x16) << 8 | t.tuner_reg(0x15)) == p["sdm"]
    assert r.tuner.shadow(0x14) == p["reg14"]


def test_gain_bias_tee_direct_sampling():
    t = SimTransport()
    r = Radio(t)
    assert r.set_gain(29.7) == 29.7
    assert r.tuner.shadow(0x05) & 0x10 and r.tuner.shadow(0x07) & 0x10 == 0     # manual LNA/mixer
    r.set_bias_tee(True)
    assert t.blocks[(Block.SYS, SysReg.GPO)] & 1 and t.blocks[(Block.SYS, SysReg.GPOE)] & 1
    r.set_direct_sampling(2)
    assert t.demod[(0, 0x06)] == 0x90 and t.demod[(1, 0x15)] == 0x00
    r.tune(1_580_000)
    ddc = (t.demod[(1, 0x19)] << 16) | (t.demod[(1, 0x1A)] << 8) | t.demod[(1, 0x1B)]
    assert ddc == (-(1_580_000 * (1 << 22) // XTAL)) & 0x3FFFFF
    r.set_direct_sampling(0)
    assert t.demod[(1, 0x15)] == 0x01


def test_read_and_sweep_find_a_tone():
    def scene(center, rate, n, t0):
        tone = 101.1e6
        tt = t0 + np.arange(n) / rate
        x = 0.01 * (np.random.default_rng(1).normal(size=n) + 1j * np.random.default_rng(2).normal(size=n))
        if abs(tone - center) < rate / 2:
            x = x + 0.3 * np.exp(2j * np.pi * (tone - center) * tt)
        return x.astype(np.complex64)

    r = Radio(SimTransport(scene=scene))
    r.set_sample_rate(2.048e6)
    iq = r.read(4096)
    assert iq.dtype == np.complex64 and np.max(np.abs(iq)) <= 1.5
    f, p = r.sweep(98e6, 104e6, bin_hz=5_000)
    assert abs(f[np.argmax(p)] - 101.1e6) < 10_000


def test_tracing_records_transfers():
    t = TracingTransport(SimTransport())
    Radio(t)
    assert len(t.log) > 100 and any(e.op == "out" for e in t.log)

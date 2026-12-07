"""v0.3: gain stages, stream integrity, FFT channelizer, grid_meter, motion, continuous override."""
import time

import numpy as np
import pytest

from signalkit.apps.grid_meter import ENV_DECIM, Envelope, PhaseTracker
from signalkit.apps.motion import block_size, motion_energy, plan_center
from signalkit.core import Config, OnDemand, Store, load_apps, run_app
from signalkit.core.app import Continuous, effective_schedule
from signalkit.dsp import fft_channelize
from signalkit.hal import Radio
from signalkit.ll import RTL2832U, SimTransport


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.data["paths"] = {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}
    c.data["arbiter"]["manage_residents"] = False
    return c


# ---------------------------------------------------------------- low level + HAL
def test_gain_stages_write_tuner_registers():
    t = SimTransport()
    r = Radio(t)
    res = r.set_gain_stages(lna=7, mixer=5, vga=9)
    assert t.tuner_reg(0x05) & 0x1F == 0x10 | 7          # manual + code
    assert t.tuner_reg(0x07) & 0x1F == 5                 # manual (bit 4 clear) + code
    assert t.tuner_reg(0x0C) & 0x0F == 9
    assert res["lna_mixer_db"] == pytest.approx((9 + 13 + 40 + 38 + 13 + 31 + 22 + 5 + 10 + 10 + 19 + 9) / 10)
    with pytest.raises(ValueError):
        r.set_gain_stages(16, 0, 0)


def test_measurement_mode_freezes_gain():
    t = SimTransport()
    r = Radio(t)
    r.set_digital_agc(True)
    stages = r.measurement_mode(29.7)
    assert stages["lna_manual"] and not stages["mixer_auto"]
    assert t.demod[(0, 0x19)] == 0x05                    # SDR mode, DAGC off


def test_check_counter_pure():
    seq = bytes(range(256)) * 4
    assert RTL2832U.check_counter(seq)[:2] == (0, 0)
    gap = seq[:300] + seq[310:]
    jumps, lost, _ = RTL2832U.check_counter(gap)
    assert jumps == 1 and lost == 10
    _, _, nxt = RTL2832U.check_counter(seq[:100])
    assert RTL2832U.check_counter(seq[105:200], nxt)[:2] == (1, 5)   # gap between reads


def test_check_stream_clean_and_lossy():
    r = Radio(SimTransport())
    assert r.check_stream(0.2)["ok"]
    assert r.t.demod[(0, 0x19)] == 0x05                  # back to SDR mode afterwards
    lossy = Radio(SimTransport(drop_bytes_every=200_000))
    res = lossy.check_stream(0.5)
    assert not res["ok"] and res["discontinuities"] >= 2


def test_stream_counts_samples():
    r = Radio(SimTransport())
    g = r.stream(4096)
    next(g); next(g)
    assert r.samples_streamed == 8192


def test_fft_channelize_extracts_two_tones():
    fs, n = 2.4e6, 240_000
    t = np.arange(n) / fs
    x = np.exp(2j * np.pi * 300_010 * t) + 0.5 * np.exp(2j * np.pi * -500_020 * t)
    (a, b), out_fs = fft_channelize(x, fs, [300e3, -500e3], 200e3)
    assert out_fs == pytest.approx(200e3)
    assert np.mean(np.abs(a)) == pytest.approx(1.0, rel=0.02)
    assert np.mean(np.abs(b)) == pytest.approx(0.5, rel=0.02)
    f = np.angle(np.mean(a[1:] * np.conj(a[:-1]))) * out_fs / (2 * np.pi)
    assert f == pytest.approx(10, abs=1)


# ---------------------------------------------------------------- grid meter
def hash_scene(grid_hz, mod=0.3):
    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        amp = np.sqrt(1 + mod * np.cos(2 * np.pi * 2 * grid_hz * t + 0.7))
        rng = np.random.default_rng(int(t0 * 1e6) % 2**32)
        return (0.1 * amp * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)
    return scene


def test_phase_tracker_resolves_millihertz():
    env_rate, grid = 2000.0, 59.973
    tr = PhaseTracker(60.0, min_snr_db=6)
    rng = np.random.default_rng(0)
    est = []
    for k in range(8):
        n0 = k * 2000
        t = (n0 + np.arange(2000)) / env_rate
        env = 1 + 0.2 * np.cos(2 * np.pi * 2 * grid * t) + 0.05 * np.cos(2 * np.pi * 4 * grid * t + 1) \
            + rng.normal(0, 0.05, 2000)
        r = tr.update(env, env_rate, n0, 1.0)
        if r and r["grid_hz"]:
            est.append(r["grid_hz"])
    assert abs(np.median(est) - grid) < 0.001


def test_grid_meter_app_on_simulated_hash(cfg):
    grid = 59.972
    cfg.data["apps"]["grid_meter"] = {"hf_hz": 1.5e6, "minutes": 0.17, "report_s": 1e9,
                                      "check_stream_s": 0.1, "min_snr_db": 6}
    store = Store(cfg.db_path)
    run_app(load_apps()["grid_meter"], cfg, store,
            radio_factory=lambda s, p: Radio(SimTransport(serial=s, scene=hash_scene(grid))))
    assert store.events("grid_meter", "stream_check")[0]["data"]["ok"]
    reading = store.events("grid_meter", "reading")[0]["data"]
    assert abs(reading["grid_hz"] - grid) < 0.003 and reading["deviation_mhz"] < -20


def test_grid_meter_hunt_picks_noisy_frequency(cfg):
    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        mod = 0.4 if abs(center - 2.2e6) < 1 else 0.0          # only one band carries hash
        amp = np.sqrt(1 + mod * np.cos(2 * np.pi * 120 * t))
        rng = np.random.default_rng(int(t0 * 1e6) % 2**32)
        return (0.1 * amp * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["grid_meter"] = {"minutes": 0.02, "check_stream_s": 0.1, "hunt_s": 1.0,
                                      "candidates_hz": [1.0e6, 2.2e6, 4.7e6]}
    store = Store(cfg.db_path)
    run_app(load_apps()["grid_meter"], cfg, store,
            radio_factory=lambda s, p: Radio(SimTransport(serial=s, scene=scene)))
    assert store.events("grid_meter", "source")[0]["data"]["hf_hz"] == 2.2e6


# ---------------------------------------------------------------- motion
def test_motion_helpers():
    assert plan_center([95.1e6, 95.5e6, 96.3e6, 104.1e6], 2.4e6) == pytest.approx(95.7e6 + 37_500)
    n = block_size(2.4e6, 1000, 0.25)
    assert n % 2400 == 0 and n % 256 == 0
    rng = np.random.default_rng(1)
    t = np.arange(4096) / 1000
    quiet = rng.normal(0, 0.05, 4096)
    moving = quiet + 2 * np.sin(2 * np.pi * 2.5 * t)
    assert motion_energy(moving, 1000) > 50 * motion_energy(quiet, 1000)


def motion_scene(station, t_active=(6, 11), t_step=15.0):
    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        g = np.zeros(n)
        on = (t >= t_active[0]) & (t < t_active[1])
        g[on] = 3 * np.sin(2 * np.pi * 1.7 * t[on]) + 2 * np.sin(2 * np.pi * 3.1 * t[on] + 1)
        g[t >= t_step] += 4.0
        phase = 2 * np.pi * (station - center) * t + 3 * np.sin(2 * np.pi * 1000 * t)
        x = 0.2 * 10 ** (g / 20) * np.exp(1j * phase)
        rng = np.random.default_rng(int(t0 * 1e6) % 2**32)
        return (x + 0.003 * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)
    return scene


def test_motion_app_sees_activity_and_a_step(cfg):
    st = 96.3e6
    cfg.data["apps"]["motion"] = {"stations_hz": [st], "baseline_s": 4.5, "window_s": 2.048,
                                  "hop_s": 0.512, "minutes": 19 / 60}
    cfg.data["radios"]["B"]["serial"] = "SIMB"
    cfg.data["apps"]["motion"]["rate_hz"] = 1.024e6
    store = Store(cfg.db_path)
    run_app(load_apps()["motion"], cfg, store,
            radio_factory=lambda s, p: Radio(SimTransport(serial=s, scene=motion_scene(st))))
    starts = store.events("motion", "activity_start")
    ends = store.events("motion", "activity_end")
    steps = store.events("motion", "step")
    assert starts and 5 <= starts[-1]["data"]["stream_s"] <= 9
    assert ends and ends[-1]["data"]["duration_s"] >= 3
    assert any(14 <= s["data"]["stream_s"] <= 18 and s["data"]["delta_db"] > 2 for s in steps)
    assert store.events("motion", "baseline")[0]["data"]["stations_key"] == [963]


# ---------------------------------------------------------------- framework
def test_continuous_override():
    motion = load_apps()["motion"]
    assert isinstance(effective_schedule(motion, {}), OnDemand)
    assert isinstance(effective_schedule(motion, {"continuous": True}), Continuous)

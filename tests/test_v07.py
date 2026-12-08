"""v0.7: radio-agnostic devices. Capabilities, matching apps to devices, the Pluto (iio) backend,
snapshot apps on a streaming radio, and two-channel direction finding."""
import json

import numpy as np
import pytest

from ghz_scenes import scene
from signalkit.apps.aoa_compass import bearing_from_phase, pair_phase
from signalkit.core import Config, Needs, Store, load_apps, run_app
from signalkit.core.arbiter import Arbiter, fits
from signalkit.hal import IioRadio, SnapshotView, caps_for, open_snapshot, open_stream
from signalkit.hal.iio import SimIioBackend


# ---------------------------------------------------------------- capabilities
def test_caps_per_driver():
    rtl = caps_for({"driver": "rtl"})
    assert rtl.covers(10e6) and rtl.covers(1090e6) and not rtl.covers(2437e6) and rtl.hf_direct
    assert not caps_for({"driver": "rtl", "hf_direct": False}).covers(10e6)
    esp = caps_for({"driver": "espsdr"})
    assert not esp.streams and esp.covers(2400e6, 2500e6) and esp.covers(5745e6)
    assert not caps_for({"driver": "espsdr", "family": "S3SDR"}).covers(5745e6)
    pluto = caps_for({"driver": "iio"})
    assert pluto.covers(433e6) and not pluto.covers(100e6) and not pluto.covers(5745e6)
    assert pluto.channels == 1 and pluto.ppm_accuracy == 25.0 and pluto.bits == 12
    plus = caps_for({"driver": "iio", "model": "pluto+"})
    assert plus.covers(100e6) and plus.covers(5745e6) and plus.channels == 2 and plus.coherent
    assert plus.ppm_accuracy == 0.5
    tuned = caps_for({"driver": "iio", "model": "pluto+", "stream_rate_hz": 12e6, "channels": 1})
    assert tuned.stream_rate_hz == 12e6 and tuned.channels == 1 and not tuned.coherent
    with pytest.raises(ValueError, match="unknown device driver"):
        caps_for({"driver": "hackrf"})


def test_config_devices_merge_legacy_and_new():
    c = Config.from_dict({"radios": {"A": {"serial": "38923712", "resident": "rtl433"}},
                          "espsdr": {"port": "/dev/ttyACM0"},
                          "devices": {"pluto": {"driver": "iio", "uri": "ip:192.168.2.1", "model": "pluto+"}}})
    d = c.devices
    assert list(d) == ["A", "espsdr", "pluto"]
    assert d["A"]["driver"] == "rtl" and d["espsdr"]["driver"] == "espsdr" and d["pluto"]["driver"] == "iio"
    assert all(v["name"] == k for k, v in d.items())
    assert "espsdr" not in Config.from_dict({"espsdr": {"port": ""}}).devices


# ---------------------------------------------------------------- matching
@pytest.fixture
def devs():
    return {"A": {"driver": "rtl", "name": "A"},
            "espsdr": {"driver": "espsdr", "name": "espsdr"},
            "pluto": {"driver": "iio", "name": "pluto"},
            "plus": {"driver": "iio", "model": "pluto+", "name": "plus"}}


def test_fits_follows_capabilities(devs):
    apps = load_apps()
    k = lambda a: apps[a].needs.kind                                          # noqa: E731
    def ok(app, dev, cfg=None, pinned=False):
        return fits(devs[dev], apps[app].needs, k(app), cfg, pinned) is None
    # HF needs direct sampling: RTL only
    assert ok("wwv_clock", "A") and not ok("wwv_clock", "pluto") and not ok("wwv_clock", "plus")
    # snapshot apps: ESP-SDR natively, Plutos via SnapshotView, never the RTL (out of range)
    for app in ("appliance_radar", "tx_fingerprint", "wifi_weather"):
        assert ok(app, "espsdr") and ok(app, "pluto") and ok(app, "plus") and not ok(app, "A")
    # an app that tunes itself without declaring where stays on RTL unless pinned or serves=all
    assert ok("detect", "A") and not ok("detect", "pluto")
    assert ok("detect", "pluto", pinned=True)
    assert fits({**devs["pluto"], "serves": "all"}, apps["detect"].needs, "stream") is None
    # direction finding needs two coherent channels
    assert ok("aoa_compass", "plus") and not ok("aoa_compass", "pluto") and not ok("aoa_compass", "A")
    # external decoders open RTL dongles by serial
    assert ok("acars", "A") and not ok("acars", "plus")
    # gapless rate: a Pluto on USB can't stream 10 MS/s; with a faster link it can
    n = Needs(radio="any", freq_hz=915e6, rate_hz=10e6)
    assert "gaplessly" in fits(devs["pluto"], n, "stream")
    assert fits({**devs["pluto"], "stream_rate_hz": 12e6}, n, "stream") is None


def test_arbiter_picks_first_fitting_free_device(devs):
    arb = Arbiter(devs, ["A"], manage_residents=False)
    radar = load_apps()["appliance_radar"].needs
    with arb.lease("any", "radar1", needs=radar, kind="snapshot") as l1:
        assert l1.name == "espsdr" and l1.driver == "espsdr"
        with arb.lease("any", "radar2", needs=radar, kind="snapshot") as l2:
            assert l2.name == "pluto" and l2.caps.driver == "iio"       # ESP busy: next that fits
    with pytest.raises(LookupError, match="can't run this app"):
        with arb.lease("A", "x", needs=radar, kind="snapshot"):
            pass
    with pytest.raises(LookupError, match="no configured device fits"):
        with arb.lease("any", "x", needs=Needs(radio="any", freq_hz=8e9), kind="stream"):
            pass
    json.dumps(arb.status())                                               # MCP-serialisable


# ---------------------------------------------------------------- the iio backend
def tone_scene(freq_hz, amp=0.5):
    def fn(center, fs, n, t0):
        t = t0 + np.arange(n) / fs
        return amp * np.exp(2j * np.pi * (freq_hz - center) * t)
    return fn


def test_iio_radio_streaming_contract_and_ppm():
    spec = {"driver": "iio", "uri": "sim", "model": "pluto"}
    r = IioRadio.open(spec, sim_scene=tone_scene(433.95e6), xo_ppm=25.0)
    r.set_sample_rate(1e6)
    r.set_gain(40)
    r.tune(433.92e6)
    f, p = r.power_spectrum(4096, 4)
    off_uncal = f[np.argmax(p)] - 433.95e6                 # +25 ppm crystal: LO 10.8 kHz high
    assert off_uncal == pytest.approx(-25e-6 * 433.92e6, abs=500)
    r.set_ppm(25.0)
    f, p = r.power_spectrum(4096, 4)
    assert f[np.argmax(p)] == pytest.approx(433.95e6, abs=500)
    assert r.capture(0.01).dtype == np.complex64 and len(r.capture(0.01)) == 10_000
    chunk = next(r.stream(2048))
    assert len(chunk) == 2048 and r.samples_streamed == 2048
    with pytest.raises(ValueError, match="outside"):
        r.tune(10e6)
    with pytest.raises(RuntimeError, match="no bias tee"):
        r.set_bias_tee(True)
    with pytest.raises(RuntimeError, match="no HF"):
        r.set_direct_sampling(2)
    assert r.read_channels(100).shape == (1, 100)
    f, p = r.sweep(433.0e6, 435.0e6, bin_hz=5000)
    assert f[np.argmax(p)] == pytest.approx(433.95e6, abs=10e3)


def test_snapshot_view_contract():
    v = open_snapshot({"driver": "iio", "uri": "sim", "model": "pluto+", "name": "plus"})
    assert isinstance(v, SnapshotView) and v.dual_band and v.family.startswith("IIO")
    v.set_gain(v.mid_gain())
    assert v.set_rate(40) == 40e6 and v.set_rate(100) == 61.44e6
    assert v.tune(2437e6) == 2437e6
    b = v.capture()
    assert len(b.iq) == 16380 and b.fs == 61.44e6 and b.center_hz == 2437e6
    assert len(list(v.bursts(3, n=1000))) == 3
    assert not open_snapshot({"driver": "iio", "uri": "sim"}).dual_band       # stock Pluto: no 5 GHz
    with pytest.raises(ValueError, match="can't stream"):
        open_stream({"driver": "espsdr", "port": "x"})


# ---------------------------------------------------------------- apps on new hardware
def pluto_only_config(tmp_path, model="pluto", extra=None):
    c = Config.from_dict({"radios": {}, "espsdr": {"port": ""},
                          "devices": {"pluto": {"driver": "iio", "uri": "sim", "model": model, **(extra or {})}},
                          "paths": {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}})
    c.data["arbiter"]["manage_residents"] = False
    return c


def test_appliance_radar_runs_unchanged_on_a_pluto(tmp_path):
    cfg = pluto_only_config(tmp_path)
    st = Store(cfg.db_path)
    sc = scene(magnetron=True)
    opened = []

    def factory(spec, ppm, kind):
        opened.append((spec["name"], kind))
        # real snapshots are ms apart (retune, host processing), like the ESP-SDR test's gaps
        return SnapshotView(IioRadio.open(spec, sim_scene=sc, read_gap_s=0.0037), caps_for(spec), spec["name"])
    run_app(load_apps()["appliance_radar"], cfg, st, device_factory=factory,
            args={"window_s": 0, "max_windows": 3, "freqs_mhz": [2437, 2450], "freqs_5_mhz": [],
                  "snapshots_per_freq": 8, "scalograms": False})
    assert opened == [("pluto", "snapshot")]
    on = [e["data"] for e in st.events("appliance_radar", "on")]
    assert any(d["appliance"] == "microwave_oven" for d in on)


def test_streaming_app_on_default_sim_pluto(tmp_path):
    from signalkit.core import App

    class Probe(App):
        name = "probe915"
        needs = Needs(radio="any", freq_hz=915e6, rate_hz=1e6, gain_db=30)

        def run(self, ctx):
            r = ctx.radio
            ctx.emit("seen", device=ctx.device, driver=ctx.caps.driver, freq=r.freq, rate=r.rate,
                     gain=r.gain_db, n=len(r.capture(0.01)))
    cfg = pluto_only_config(tmp_path)
    st = Store(cfg.db_path)
    run_app(Probe, cfg, st)                                 # default factories: uri "sim"
    d = st.events("probe915", "seen")[0]["data"]
    assert (d["device"], d["driver"], d["freq"], d["rate"], d["gain"], d["n"]) == \
        ("pluto", "iio", 915e6, 1e6, 30.0, 10_000)


def test_tx_fingerprint_keeps_enrollments_per_device(tmp_path):
    from signalkit.apps.tx_fingerprint import TxFingerprint
    class Ctx:
        device = "pluto"
    assert TxFingerprint._book_file(Ctx) == "enrolled-pluto.json"
    Ctx.device = "espsdr"
    assert TxFingerprint._book_file(Ctx) == "enrolled.json"


# ---------------------------------------------------------------- direction finding
def test_bearing_math():
    lam = 299_792_458.0 / 2437e6
    for deg in (-60, -20, 0, 35, 80):
        dphi = 2 * np.pi * (lam / 2) * np.sin(np.radians(deg)) / lam
        assert bearing_from_phase(dphi, 2437e6, lam / 2) == pytest.approx(deg, abs=1e-6)
    assert bearing_from_phase(3 * np.pi, 2437e6, lam / 2) is None
    x = np.vstack([np.ones(4096), np.exp(1j * 0.5) * np.ones(4096)])
    dphi, coh, used = pair_phase(x)
    assert dphi == pytest.approx(0.5) and coh == pytest.approx(1.0) and used > 0


def test_aoa_compass_calibrates_then_finds_bearing(tmp_path):
    cfg = pluto_only_config(tmp_path, model="pluto+")
    st = Store(cfg.db_path)
    app = load_apps()["aoa_compass"]
    sc = tone_scene(2437.3e6)

    def at(angle):
        return lambda spec, ppm, kind: IioRadio.open(spec, sim_scene=sc, aoa_deg=angle,
                                                     chan_offset_rad=0.9, noise=0.05, seed=3)
    run_app(app, cfg, st, device_factory=at(0.0), args={"calibrate": True, "seconds_per_fix": 0.05})
    cal = st.events("aoa_compass", "calibration")[0]["data"]
    assert cal["offset_rad"] == pytest.approx(0.9, abs=0.05) and cal["device"] == "pluto"
    run_app(app, cfg, st, device_factory=at(30.0), end_time=None,
            args={"seconds_per_fix": 0.05, "max_fixes": 3})
    b = st.events("aoa_compass", "bearing")
    assert b and abs(b[0]["data"]["deg"] - 30.0) < 3.0
    assert b[0]["data"]["back_deg"] == pytest.approx(180 - b[0]["data"]["deg"])
    assert b[0]["data"]["coherence"] > 0.9


def test_aoa_compass_never_lands_on_single_channel_hardware(tmp_path):
    cfg = pluto_only_config(tmp_path, model="pluto")
    with pytest.raises(LookupError, match="channels"):
        run_app(load_apps()["aoa_compass"], cfg, Store(cfg.db_path))


def test_appliance_radar_on_a_pluto_stays_quiet_without_an_oven(tmp_path):
    cfg = pluto_only_config(tmp_path)
    st = Store(cfg.db_path)
    sc = scene(wifi={2437: 0.3})
    run_app(load_apps()["appliance_radar"], cfg, st,
            device_factory=lambda spec, ppm, kind: SnapshotView(
                IioRadio.open(spec, sim_scene=sc, read_gap_s=0.0037), caps_for(spec), spec["name"]),
            args={"window_s": 0, "max_windows": 3, "freqs_mhz": [2437], "freqs_5_mhz": [],
                  "snapshots_per_freq": 8, "scalograms": False})
    assert not [e for e in st.events("appliance_radar", "on") if e["data"]["appliance"] == "microwave_oven"]


def test_cli_devices_and_info_on_any_driver(tmp_path, capsys):
    from signalkit.cli import main
    conf = tmp_path / "s.toml"
    conf.write_text('[radios.A]\nserial = "38923712"\nresident = "rtl433"\n\n[espsdr]\nport = ""\n\n'
                    '[devices.pluto]\ndriver = "iio"\nuri = "sim"\nmodel = "pluto+"\n')
    assert main(["--config", str(conf), "devices"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out["configured"]) == {"A", "pluto"}
    assert out["configured"]["pluto"]["caps"]["channels"] == 2
    assert out["configured"]["A"]["caps"]["hf_direct"] is True
    assert main(["--config", str(conf), "info", "--device", "pluto"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["driver"] == "iio" and info["model"] == "pluto+" and info["channels"] == 2
    assert main(["--config", str(conf), "doctor"]) == 0
    doc = capsys.readouterr().out
    assert "device pluto: iio sim  70-6000 MHz  stream <= 4 MS/s  ch 2 coherent" in doc

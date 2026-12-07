"""Framework + apps against the simulator and synthetic data."""
import json
import math
import threading
import time

import numpy as np
import pytest

from signalkit.apps.feeds import aircraft_rows, sensor_row
from signalkit.apps.house_scan import scan
from signalkit.apps.meteors import find_pings
from signalkit.apps.rds_playlist import find_stations
from signalkit.apps.tower import spoken_callsigns, transmissions
from signalkit.core import App, Arbiter, Config, Every, Needs, OnDemand, Store, load_apps, register, run_app
from signalkit.dsp import same
from signalkit.hal import Radio
from signalkit.ll import SimTransport


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.data["paths"] = {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}
    c.data["station"].update(lat=40.0, lon=-100.0)
    c.data["arbiter"]["manage_residents"] = False
    return c


def sim_factory(scene):
    return lambda serial, ppm: Radio(SimTransport(serial=serial, scene=scene))


def test_registry_has_all_green_and_yellow_apps():
    names = set(load_apps())
    assert {"detect", "house_scan", "am_sing", "meteors", "tower", "mlat", "same_alerts", "acars",
            "rds_playlist", "basics", "phone_audit", "adsb_weather", "balloons", "gps",
            "meteor_m", "feeds"} <= names


def test_custom_app_plugin_runs_with_a_radio(cfg):
    @register
    class Probe(App):
        name = "probe_test"
        needs = Needs(radio="any", freq_hz=433.92e6, rate_hz=1.024e6, gain_db=30)
        schedule = OnDemand()

        def run(self, ctx):
            iq = ctx.radio.capture(0.05)
            ctx.emit("power", db=float(10 * np.log10(np.mean(np.abs(iq) ** 2))),
                     freq=ctx.radio.freq, role=ctx.radio_role)

    store = Store(cfg.db_path)
    run_app(Probe, cfg, store, radio_factory=lambda s, p: Radio(SimTransport(serial=s)))
    ev = store.events("probe_test")[0]["data"]
    assert ev["freq"] == 433.92e6 and ev["role"] == "B"          # B is first in borrow order


def test_arbiter_serializes_and_falls_back():
    arb = Arbiter({"A": {"serial": "a"}, "B": {"serial": "b"}}, ["B", "A"], manage_residents=False)
    with arb.lease("any", "x") as l1, arb.lease("any", "y") as l2:
        assert {l1.role, l2.role} == {"A", "B"}
        with pytest.raises(TimeoutError):
            with arb.lease("any", "z", timeout_s=0.5):
                pass


def test_arbiter_pauses_resident():
    calls = []
    arb = Arbiter({"B": {"serial": "b", "resident": "rtl433"}}, ["B"],
                  systemctl=lambda a, u: calls.append((a, u)))
    with arb.lease("B", "app"):
        assert calls == [("stop", "rtl433")]
    assert calls[-1] == ("start", "rtl433")


def test_every_schedule_windows():
    import datetime as dt
    now = dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc)
    w = Every(minutes=30, duration_s=60).windows(now, {})
    (s1, e1), (s2, _) = next(w), next(w)
    assert (e1 - s1).total_seconds() == 60 and (s2 - s1).total_seconds() == 1800


def test_feeds_parsers():
    rows = aircraft_rows({"now": 1.0, "aircraft": [{"hex": "a", "alt_baro": "ground", "seen": 1},
                                                    {"hex": "b", "seen": 60}]})
    assert len(rows) == 1 and rows[0][3] is None
    assert sensor_row('{"time":"t","model":"m","id":5}')[2] == "5" and sensor_row("junk") is None


def test_house_scan_finds_wall():
    rng = np.random.default_rng(0)
    rows = []
    for _ in range(4000):
        brg, d = rng.uniform(0, 360), rng.uniform(5, 250)
        lat = 40 + d / 111 * math.cos(math.radians(brg))
        lon = -100 + d / (111 * math.cos(math.radians(40))) * math.sin(math.radians(brg))
        rssi = -20 * math.log10(d) - (12 if 80 <= brg <= 120 else 0) + rng.normal(0, 2)
        rows.append((lat, lon, rssi))
    res = scan(rows, 40.0, -100.0)
    worst = min(res, key=lambda r: r["relative_db"])
    assert 80 <= worst["bearing_deg"] <= 120


def test_meteor_pings_detected():
    rng = np.random.default_rng(1)
    p = rng.normal(-60, 1, 2000)
    p[500:520] += 20                      # 1 s ping at 20 Hz frames
    p[1500:1503] += 15
    pings = find_pings(p, 0.05)
    starts = [x["start_s"] for x in pings]
    assert any(abs(s - 25) < 1 for s in starts) and any(abs(s - 75) < 1 for s in starts)


def test_tower_helpers():
    assert spoken_callsigns("United four two one, contact departure", {"united": "UAL"}) == ["UAL421"]
    assert spoken_callsigns("november one two three alpha", {}) == ["N123"]
    fs = 16000
    env = np.full(fs * 4, 0.01) + np.random.default_rng(2).normal(0, 0.001, fs * 4)
    env[fs:2 * fs] = 0.5
    segs = transmissions(env, fs)
    assert len(segs) == 1 and abs(segs[0][0] - fs) < 400


def test_find_fm_stations():
    f = np.arange(87.5e6, 108e6, 25e3)
    p = np.full(len(f), -80.0)
    for st in (89.3e6, 101.1e6):
        p[np.argmin(np.abs(f - st))] = -40
    assert find_stations(f, p) == [89.3e6, 101.1e6]


def test_same_alerts_app_end_to_end(cfg):
    """Simulated NOAA channel carrying a tornado warning: the app must emit the alert."""
    hdr = "ZCZC-WXR-TOR-041051+0030-3401912-KPQR/NWS-"
    chan = 162.55e6
    afs = 25_000
    audio = np.concatenate([np.zeros(afs), same.encode(hdr, afs)] * 3)
    dev = 2 * np.pi * 3000 / afs * audio                       # FM: 3 kHz deviation
    phase_audio = np.cumsum(dev)

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        idx = (t * afs).astype(int) % len(phase_audio)
        x = 0.4 * np.exp(1j * (2 * np.pi * (chan - center) * t + phase_audio[idx]))
        return (x + 0.01 * (np.random.default_rng(int(t0 * 1e3)).normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["same_alerts"] = {"channel_hz": chan, "chunk_s": 3}
    store = Store(cfg.db_path)
    run_app(load_apps()["same_alerts"], cfg, store, end_time=time.time() + 8,
            radio_factory=sim_factory(scene))
    alerts = store.events("same_alerts", "alert")
    assert alerts and alerts[0]["data"]["event_name"] == "Tornado Warning"


def test_detect_app_flags_a_new_carrier(cfg):
    state = {"on": False}

    def scene(center, rate, n, t0):
        rng = np.random.default_rng(int(t0 * 1e6) % 2**32)
        x = 0.01 * (rng.normal(size=n) + 1j * rng.normal(size=n))
        tone = 433.5e6
        if state["on"] and abs(tone - center) < rate / 2:
            t = t0 + np.arange(n) / rate
            x = x + 0.3 * np.exp(2j * np.pi * (tone - center) * t) * (np.sin(2 * np.pi * 7 * t) > 0)
        return x.astype(np.complex64)

    cfg.data["apps"]["detect"] = {"bands": [[432e6, 436e6]], "capture_s": 0.2}
    store = Store(cfg.db_path)
    for _ in range(4):                                         # build a quiet baseline
        run_app(load_apps()["detect"], cfg, store, radio_factory=sim_factory(scene))
    state["on"] = True
    run_app(load_apps()["detect"], cfg, store, radio_factory=sim_factory(scene))
    novel = store.events("detect", "novel_signal")
    assert novel and abs(novel[0]["data"]["freq_hz"] - 433.5e6) < 100e3
    assert novel[0]["data"]["scalogram"].endswith(".png")


def test_basics_alerts_helicopter_once(cfg):
    store = Store(cfg.db_path)
    now = time.time()
    store.executemany("INSERT INTO aircraft VALUES (?,?,?,?,?,?,?,?,?)",
                      [(now, "heli1", "", 900, 80, 40.01, -100.0, "A7", -10)])
    for _ in range(2):
        run_app(load_apps()["basics"], cfg, store)
    assert len(store.events("basics", "helicopter")) == 1
    assert store.events("basics", "low_plane")


def test_gps_app_on_simulated_sky(cfg):
    from signalkit.dsp.gps import sampled_code
    fs = 2.048e6

    def scene(center, rate, n, t0):
        rng = np.random.default_rng(int(t0 * 1e6) % 2**32)
        t = t0 + np.arange(n) / rate
        code = sampled_code(3, rate, n + 1000)[1000 - int(t0 * rate) % 2048:][:n]
        sig = 0.03 * code * np.exp(2j * np.pi * 1500 * t)
        return (sig + 0.25 * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["gps"] = {"seconds": 0.3, "active_antenna": True}
    cfg.data["station"]["lat"] = None                         # skip skyfield comparison offline
    store = Store(cfg.db_path)
    run_app(load_apps()["gps"], cfg, store, radio_factory=sim_factory(scene))
    survey = store.events("gps", "survey")[0]["data"]
    assert 3 in survey["heard_prns"]


def test_store_readonly_rejects_writes(cfg):
    Store(cfg.db_path).add_event("x", "y", {})
    ro = Store(cfg.db_path, readonly=True)
    with pytest.raises(Exception):
        ro.execute("DELETE FROM events")

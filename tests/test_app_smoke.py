"""Smoke runs of the remaining radio and database apps on the simulator."""
import time

import numpy as np
import pytest

from signalkit.core import Config, Store, load_apps, run_app
from signalkit.hal import Radio
from signalkit.ll import SimTransport


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.data["paths"] = {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}
    c.data["station"].update(lat=40.0, lon=-100.0)
    c.data["arbiter"]["manage_residents"] = False
    return c


def factory(scene=None):
    return lambda serial, ppm: Radio(SimTransport(serial=serial, **({"scene": scene} if scene else {})))


def am_tone_scene(carrier, tone_hz=700):
    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        env = 1 + 0.8 * np.sin(2 * np.pi * tone_hz * t)
        x = 0.2 * env * np.exp(2j * np.pi * (carrier - center) * t)
        return (x + 0.005 * np.random.default_rng(0).normal(size=n)).astype(np.complex64)
    return scene


def test_am_sing_hears_the_tune(cfg):
    cfg.data["apps"]["am_sing"] = {"seconds": 1}
    store = Store(cfg.db_path)
    run_app(load_apps()["am_sing"], cfg, store, radio_factory=factory(am_tone_scene(1_580_000)))
    ev = store.events("am_sing", "recording")[0]["data"]
    assert ev["heard"] and abs(ev["peak_tone_hz"] - 700) < 20


def test_tower_records_a_transmission(cfg):
    chan = 119.1e6

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        key = ((t % 5) > 1) & ((t % 5) < 3)                     # 2 s transmission every 5 s
        x = 0.2 * key * (1 + 0.5 * np.sin(2 * np.pi * 500 * t)) * np.exp(2j * np.pi * (chan - center) * t)
        return (x + 0.003 * (np.random.default_rng(1).normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["tower"] = {"channels_hz": [chan], "chunk_s": 5}
    store = Store(cfg.db_path)
    run_app(load_apps()["tower"], cfg, store, end_time=time.time() + 3, radio_factory=factory(scene))
    tx = store.events("tower", "transmission")
    # Chunk boundaries can also yield a short tail segment; the full transmission must be there.
    assert any(1.5 <= e["data"]["duration_s"] <= 2.5 for e in tx)


def test_meteors_logs_a_ping(cfg):
    carrier = 89.5e6

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        burst = (t > 1.0) & (t < 1.6)
        x = 0.3 * burst * np.exp(2j * np.pi * (carrier - center) * t)
        rng = np.random.default_rng(int(t0 * 1e3))
        return (x + 0.01 * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["meteors"] = {"carrier_hz": carrier, "chunk_s": 6}
    store = Store(cfg.db_path)
    run_app(load_apps()["meteors"], cfg, store, end_time=time.time() + 3, radio_factory=factory(scene))
    pings = store.events("meteors", "ping")
    assert pings and 0.3 <= pings[0]["data"]["duration_s"] <= 1.0


def test_phone_audit_counts_bursts(cfg):
    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        bursty = (np.floor(t * 1000) % 50) < 3 if abs(center - 708e6) < 1.2e6 else np.zeros(n, bool)
        x = 0.3 * bursty * np.exp(2j * np.pi * 2e5 * t)
        rng = np.random.default_rng(int(t0 * 1e3) % 2**32)
        return (x + 0.01 * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)

    cfg.data["apps"]["phone_audit"] = {"bands_mhz": {"B12/B17": [707.0, 709.0]}, "minutes": 0.02,
                                       "dwell_s": 0.2}
    store = Store(cfg.db_path)
    run_app(load_apps()["phone_audit"], cfg, store, args={"mark": "test"}, end_time=time.time() + 2,
            radio_factory=factory(scene))
    assert store.events("phone_audit", "marker")


def test_db_apps_run(cfg):
    store = Store(cfg.db_path)
    now = time.time()
    rng = np.random.default_rng(3)
    rows = [(now - rng.uniform(0, 80000), f"h{i % 30}", "", 30000, 400, 40 + rng.normal(0, 1),
             -100 + rng.normal(0, 1), "A3", -20 - rng.uniform(0, 15)) for i in range(3000)]
    store.executemany("INSERT INTO aircraft VALUES (?,?,?,?,?,?,?,?,?)", rows)
    cfg.data["apps"]["adsb_weather"] = {"fetch_weather": False}
    run_app(load_apps()["adsb_weather"], cfg, store)
    run_app(load_apps()["house_scan"], cfg, store)
    assert store.events("adsb_weather", "daily")[0]["data"]["hours_today"] > 10
    scan = store.events("house_scan", "scan")[0]["data"]
    assert scan["image"].endswith(".png") and len(scan["directions"]) > 20

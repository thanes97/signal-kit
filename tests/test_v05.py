"""v0.5: ESP-SDR raw I/Q (ll protocol, BurstRadio), burst DSP, wifi_weather, appliance_radar,
tx_fingerprint and the RF nervous system."""
import json
import time

import numpy as np
import pytest

from ghz_scenes import Device, scene
from signalkit.apps.appliance_radar import Hysteresis, score_window
from signalkit.apps.rf_nervous_system import DEFAULT_RULES, Obs, evaluate
from signalkit.apps.wifi_weather import best_channel, duration_bins
from signalkit.core import Config, Store, load_apps, run_app
from signalkit.dsp.bursts import (FingerprintBook, classify_burst, burst_features, noise_floor,
                                  segment, snapshot_summary, transient_vector)
from signalkit.hal import BurstRadio
from signalkit.ll.espsdr import (EspSdr, EspSdrError, SimEspSdrPort, decode_cap16, decode_cap20,
                                 encode_cap16, encode_cap20, rate_code_for)


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.data["paths"] = {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}
    c.data["arbiter"]["manage_residents"] = False
    c.data["espsdr"] = {"port": f"sim-{tmp_path.name}"}
    return c


def burst_factory(sc, **kw):
    return lambda config: BurstRadio(EspSdr(SimEspSdrPort(sc, **kw)))


# ---------------------------------------------------------------- low level
def test_cap_formats_roundtrip_and_q_negation():
    x = np.array([0.5 + 0.25j, -0.75 - 0.5j, 0.1j], dtype=np.complex64)
    raw16 = encode_cap16(x)
    assert raw16[1] == (-32) & 0xFF                     # Q is transmitted negated
    assert np.allclose(decode_cap16(raw16, 3), x, atol=1 / 128)
    assert len(encode_cap20(x)) == 8                    # ceil(3 * 20 / 8)
    assert np.allclose(decode_cap20(encode_cap20(x), 3), x, atol=1 / 512)
    assert rate_code_for(19) == 2 and rate_code_for(80) == 0


def test_protocol_sync_info_errors_and_crc():
    port = SimEspSdrPort(lambda c, fs, n, t: np.zeros(n, np.complex64))
    dev = EspSdr(port)
    dev.sync()                                            # skips the boot chatter
    assert dev.info() == {"family": "C5SDR", "protocol": 6, "mode": "burst", "max_samples": 16380}
    assert dev.limits()["rates"][0] == 0
    with pytest.raises(ValueError):
        dev.set_freq(50)
    port.corrupt_next = True
    with pytest.raises(EspSdrError, match="CRC"):
        dev.capture(1000, 2)
    iq, us = dev.capture(1000, 2)                         # resynchronised, next capture fine
    assert len(iq) == 1000 and us == pytest.approx(50.0)
    assert "CAP16 1000 2" in port.log


def test_burst_radio_tunes_whole_mhz_and_rates():
    b = BurstRadio.open(sim_scene=scene())
    assert b.dual_band
    assert b.tune(2441.4e6) == 2441e6
    assert b.set_rate(21) == 20e6
    bu = b.capture()
    assert len(bu.iq) == 16380 and bu.duration_s == pytest.approx(16380 / 20e6)


# ---------------------------------------------------------------- burst DSP
def test_snapshot_classifies_wifi_gfsk_and_magnetron():
    fs = 40e6
    sums = [snapshot_summary(scene(wifi={2437: 0.6}, seed=s)(2437e6, fs, 16380, 0.0), fs, floor=3e-4)
            for s in range(60)]            # known floor: a fully busy snapshot has no noise to measure
    assert 0.3 < np.mean([w["duty"] for w in sums]) < 0.9            # ~duty 0.6 minus inter-frame gaps
    kinds = [b["kind"] for w in sums for b in w["bursts"] if not b["truncated"]]
    assert kinds and kinds.count("wifi_ofdm") / len(kinds) > 0.7
    w = sums[0]
    d = Device(10e3, 1.0, 50e3, 0.02, rate_per_snapshot=1.0)
    g = snapshot_summary(scene(devices=[d], seed=2)(2426e6, 20e6, 16380, 0.0), 20e6)
    assert [b["kind"] for b in g["bursts"]] == ["gfsk"]
    m = snapshot_summary(scene(magnetron=True)(2450e6, fs, 16380, 0.001), fs, floor=3e-4)
    assert m["magnetron_like"] and not w["magnetron_like"]
    assert sum(w["env_scales"]) == pytest.approx(1.0, abs=1e-3)


def _vectors(dev, n_snaps, seed0, fs=20e6):
    out = []
    for k in range(n_snaps):
        x = scene(devices=[dev], seed=seed0 + k)(2426e6, fs, 16380, 0.0)
        segs, _ = segment(x, fs, thresh_db=10)
        out += [v for a, b in segs if (v := transient_vector(x, fs, a, b)) is not None]
    return out


def test_fingerprints_separate_devices_and_reject_strangers():
    devs = [Device(12e3, 1.0, 80e3, 0.02), Device(-25e3, 2.5, 30e3, 0.06), Device(40e3, 0.6, 150e3, 0.0)]
    book = FingerprintBook()
    tests = {}
    for i, d in enumerate(devs):
        vs = _vectors(d, 40, 1000 * i)
        book.enroll(f"dev{i}", vs[:20])
        tests[f"dev{i}"] = vs[20:]
    hits = [book.match(v)[0] == lab for lab, vs in tests.items() for v in vs]
    assert np.mean(hits) > 0.9
    stranger = _vectors(Device(-5e3, 1.6, 60e3, 0.035), 20, 99000)
    assert np.mean([book.match(v)[0] is None for v in stranger]) > 0.8
    v = transient_vector(*_one_packet(Device(30e3, 1.0, 0, 0.0)))
    assert v[0] == pytest.approx(3.0, abs=0.15)          # 30 kHz CFO, data-independent estimate


def _one_packet(d, fs=20e6):
    x = scene(devices=[Device(d.cfo, d.rise, d.settle, d.imb, rate_per_snapshot=1.0)], seed=5)(2426e6, fs, 16380, 0.0)
    (a, b), = segment(x, fs, thresh_db=10)[0]
    return x, fs, a, b


# ---------------------------------------------------------------- wifi_weather
def test_wifi_weather_ranks_channels(cfg):
    sc = scene(wifi={2437: 0.7, 2412: 0.05, 2462: 0.15}, seed=3)
    st = Store(cfg.db_path)
    run_app(load_apps()["wifi_weather"], cfg, st, burst_factory=burst_factory(sc),
            args={"channels_24": [1, 6, 11], "channels_5": [36], "snapshots": 12})
    r = st.events("wifi_weather", "report")[0]["data"]
    ch = {int(k): v for k, v in r["channels_24"].items()}
    assert ch[6]["airtime_pct"] > ch[11]["airtime_pct"] > ch[1]["airtime_pct"]
    assert r["recommend_24"] == 1 and r["busiest"]["channel"] == 6
    assert ch[6]["mix_pct"].get("wifi_ofdm", 0) > 50 and ch[6]["ci95_pct"] is not None
    assert r["channels_5"] is not None                    # C5 board: 5 GHz scanned too


def test_weather_helpers():
    assert duration_bins([10, 100, 300, 600, 820], 819.0) == {
        "<32us": 1, "32-128us": 1, "128-512us": 1, ">=512us": 1, "fills_window": 1}
    reps = {1: {"airtime_pct": 5}, 6: {"airtime_pct": 70}, 11: {"airtime_pct": 15}}
    assert best_channel(reps, [1, 6, 11]) == 1


# ---------------------------------------------------------------- appliance_radar
def test_hysteresis():
    h = Hysteresis(0.15, 0.03, confirm=2, release=2)
    seq = [0.2, 0.3, 0.3, 0.01, 0.2, 0.0, 0.0]
    out = [h.update(s, i) for i, s in enumerate(seq)]
    assert out == [None, "on", None, None, None, None, "off"]


def test_appliance_radar_sees_microwave(cfg):
    st = Store(cfg.db_path)
    run_app(load_apps()["appliance_radar"], cfg, st,
            burst_factory=burst_factory(scene(magnetron=True), snapshot_gap_s=0.0037),
            args={"window_s": 0, "max_windows": 3, "freqs_mhz": [2437, 2450], "freqs_5_mhz": [],
                  "snapshots_per_freq": 8, "scalograms": False})
    on = [e["data"] for e in st.events("appliance_radar", "on")]
    assert any(d["appliance"] == "microwave_oven" for d in on)
    quiet = Store(cfg.db_path.parent / "q.db")
    run_app(load_apps()["appliance_radar"], cfg, quiet,
            burst_factory=burst_factory(scene(wifi={2437: 0.3})),
            args={"window_s": 0, "max_windows": 3, "freqs_mhz": [2437], "freqs_5_mhz": [],
                  "snapshots_per_freq": 8, "scalograms": False})
    assert not [e for e in quiet.events("appliance_radar", "on") if e["data"]["appliance"] == "microwave_oven"]


# ---------------------------------------------------------------- tx_fingerprint
def test_tx_fingerprint_enroll_then_watch(cfg):
    phone = Device(12e3, 1.0, 80e3, 0.02, amp=0.6, rate_per_snapshot=0.9)
    watch = Device(-25e3, 2.5, 30e3, 0.06, amp=0.15, rate_per_snapshot=0.5)
    st = Store(cfg.db_path)
    app = load_apps()["tx_fingerprint"]
    run_app(app, cfg, st, burst_factory=burst_factory(scene(devices=[phone, watch], seed=11)),
            args={"enroll": "Tom's phone", "seconds": 1e9, "max_captures": 60, "freqs_mhz": [2426]})
    ev = st.events("tx_fingerprint", "enrolled")[0]["data"]
    assert ev["label"] == "Tom's phone" and ev["packets"] >= 5
    saved = json.loads((cfg.data_dir / "tx_fingerprint" / "enrolled.json").read_text())
    assert list(saved) == ["Tom's phone"]
    run_app(app, cfg, st, burst_factory=burst_factory(scene(devices=[phone, watch], seed=12)),
            args={"window_s": 1e9, "max_captures": 30, "max_windows": 1, "freqs_mhz": [2426]})
    assert st.events("tx_fingerprint", "arrived")[0]["data"]["label"] == "Tom's phone"
    w = st.events("tx_fingerprint", "window")[0]["data"]
    assert w["known"] == ["Tom's phone"] and w["unknown_packets"] > 0
    assert w["unknown_transmitters_est"] >= 1
    assert "watch" not in json.dumps(saved)               # strangers are never stored


def test_tx_fingerprint_needs_enrollment(cfg):
    st = Store(cfg.db_path)
    run_app(load_apps()["tx_fingerprint"], cfg, st, burst_factory=burst_factory(scene()),
            args={"max_windows": 1, "max_captures": 3})
    assert st.events("tx_fingerprint", "no_devices")


# ---------------------------------------------------------------- rf_nervous_system
def test_rules_fire_arrival_with_label_and_respect_none():
    t0 = 1_800_000_000.0
    obs = [Obs(t0, "tx_fingerprint", "arrived", {"label": "Tom's phone"}),
           Obs(t0 + 40, "rtl_433", "Interlogix-Security", {"model": "Interlogix-Security", "closed": 0}),
           Obs(t0 + 60, "wifi_csi", "presence", {"state": "moving"})]
    eps = evaluate(DEFAULT_RULES, obs, t0 + 100, {})
    arrival = [e for e in eps if e["rule"] == "arrival"][0]
    assert arrival["narrative"].startswith("Tom's phone arrived")
    assert {x["app"] for x in arrival["evidence"]} == {"tx_fingerprint", "rtl_433"}
    assert not [e for e in eps if e["rule"] == "someone_home_unrecognised"]    # phone was there
    stranger = [Obs(t0, "rtl_433", "Interlogix-Security", {"closed": 0}),
                Obs(t0 + 30, "wifi_csi", "presence", {"state": "moving"})]
    eps2 = evaluate(DEFAULT_RULES, stranger, t0 + 60, {})
    assert [e["rule"] for e in eps2] == ["someone_home_unrecognised"]
    fired = {}
    assert evaluate(DEFAULT_RULES, obs, t0 + 100, fired) and not evaluate(DEFAULT_RULES, obs, t0 + 120, fired)


def test_nervous_system_app_reads_events_and_sensors(cfg):
    st = Store(cfg.db_path)
    now = time.time()
    st.add_event("appliance_radar", "on", {"appliance": "microwave_oven", "score": 0.4}, ts=now - 50)
    st.add_event("wifi_csi", "activity", {"activity": "still", "breathing_bpm": 14.5}, ts=now - 40)
    st.add_event("tx_fingerprint", "arrived", {"label": "Sam's watch"}, ts=now - 30)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 20))
    raw = json.dumps({"time": stamp, "model": "Govee-Contact", "id": 7, "event": "open"})
    st.executemany("INSERT INTO sensors VALUES (?,?,?,?)", [(stamp, "Govee-Contact", "7", raw)])
    run_app(load_apps()["rf_nervous_system"], cfg, st, args={"once": True})
    eps = {e["data"]["rule"]: e["data"] for e in st.events("rf_nervous_system", "episode")}
    assert eps["cooking"]["narrative"] == "The microwave is running"
    assert "14.5" in eps["resting"]["narrative"]
    assert eps["arrival"]["narrative"].startswith("Sam's watch arrived")
    run_app(load_apps()["rf_nervous_system"], cfg, st, args={"once": True})
    assert len(st.events("rf_nervous_system", "episode")) == 3          # no duplicates

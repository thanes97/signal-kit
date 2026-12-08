"""v0.4: fractional ppm, antenna-aware arbiter, HF DSP, the HF apps and Wi-Fi CSI sensing."""
import datetime as dt
import math

import numpy as np
import pytest

from hf_scenes import carriers_scene, wwv_scene
from signalkit.apps import _hf
from signalkit.apps.am_dx import channel_carriers
from signalkit.apps.flare_watch import cluster, detect_fadeouts, goes_match
from signalkit.apps.ft8_map import parse_decoder_output, parse_ft8_message
from signalkit.apps.propagation import beacon_slots
from signalkit.apps.sferics import detect_impulses, frame_band_powers, periodic_fraction
from signalkit.apps.wefax import FM_FS, fm_brightness, straighten, tone_score
from signalkit.apps.wifi_csi import CsiAnalyzer, classify, parse_csi_line
from signalkit.apps.wwv_clock import classify as wwv_classify, decode_frame, encode_frame, find_frames
from signalkit.core import Arbiter, Config, Store, load_apps, run_app
from signalkit.core.runner import calibrated_ppm
from signalkit.dsp.hf import (SsbStream, StreamDecimator, maidenhead_to_latlon, solar_elevation,
                              ssb_demod, tone_peak, write_png_gray)
from signalkit.hal import Radio
from signalkit.ll import RTL2832U, SimTransport


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.data["paths"] = {"db": str(tmp_path / "t.db"), "data": str(tmp_path / "data")}
    c.data["station"].update(lat=45.52, lon=-122.68)
    c.data["arbiter"]["manage_residents"] = False
    return c


def factory(scene, err=0.0):
    return lambda serial, ppm: Radio(SimTransport(serial=serial, scene=scene, xtal_ppm_error=err), ppm=ppm)


# ---------------------------------------------------------------- low level / HAL
def test_fractional_ppm_register_and_xtal():
    t = SimTransport()
    r = Radio(t)
    real = r.set_ppm(-2.37)
    assert abs(real + 2.37) <= RTL2832U.PPM_STEP / 2
    offs = -int(round(-2.37 * (1 << 24) / 1e6))           # register holds -ppm scaled
    raw = (t.demod[(1, 0x3E)] << 8) | t.demod[(1, 0x3F)]
    assert raw == (int(round(2.37 * (1 << 24) / 1e6)) & 0x3FFF)
    assert r.rtl.xtal_corrected == round(28_800_000 * (1 - 2.37e-6), 0) or abs(r.rtl.xtal_corrected - 28_800_000 * (1 + real / 1e6)) < 1
    assert r.tuner.xtal == round(28_800_000 * (1 + real / 1e6))
    assert t.ppm_corr == pytest.approx(real)


def test_ppm_moves_the_nco_in_direct_sampling():
    t = SimTransport()
    r = Radio(t)
    r.set_direct_sampling(2)
    r.tune(10e6)
    a = (t.demod[(1, 0x19)], t.demod[(1, 0x1A)], t.demod[(1, 0x1B)])
    r.set_ppm(10)
    b = (t.demod[(1, 0x19)], t.demod[(1, 0x1A)], t.demod[(1, 0x1B)])
    assert a != b                                        # corrected crystal changes the DDC word


def test_clip_fraction_reports_adc_overload():
    loud = lambda c, fs, n, t0: (1.5 * np.exp(2j * np.pi * 1e4 * (t0 + np.arange(n) / fs))).astype(np.complex64)
    r = Radio(SimTransport(scene=loud))
    r.read(50_000)
    assert r.clip_fraction > 0.2
    r2 = Radio(SimTransport())
    r2.read(50_000)
    assert r2.clip_fraction == 0.0


def test_arbiter_prefers_matching_antenna():
    radios = {"A": {"serial": "1", "antenna": "vhf"}, "B": {"serial": "2", "antenna": "hf"}}
    arb = Arbiter(radios, ["A", "B"], manage_residents=False)
    assert arb.candidates("any", "hf") == ["B", "A"]
    assert arb.candidates("any", "vhf") == ["A", "B"]
    assert arb.candidates("any", None) == ["A", "B"]
    with arb.lease("any", "x", band="hf") as l:
        assert l.role == "B" and l.antenna == "hf"
    both = Arbiter({"A": {"antenna": "vhf"}, "B": {"antenna": "both"}}, ["A", "B"], False)
    assert both.candidates("any", "hf")[0] == "B"


# ---------------------------------------------------------------- DSP
def test_stream_decimator_matches_one_shot_and_keeps_time():
    fs = 250_000
    t = np.arange(fs) / fs
    x = np.exp(2j * np.pi * 10_042.5 * t).astype(np.complex64)
    whole = StreamDecimator(fs, 10_000, 50).push(x)
    d = StreamDecimator(fs, 10_000, 50)
    parts = np.concatenate([d.push(x[i:i + 7777]) for i in range(0, len(x), 7777)])
    assert len(whole) == len(parts) == fs // 50
    assert np.max(np.abs(whole - parts)) < 1e-4
    assert tone_peak(whole[500:], 5000, -100, 100, pad=8)["freq_hz"] == pytest.approx(42.5, abs=0.05)


def test_ssb_rejects_opposite_sideband_and_streams():
    fs = 240_000
    t = np.arange(fs) / fs
    usb = np.exp(2j * np.pi * (-20_000 + 1500) * t).astype(np.complex64)
    lsb = np.exp(2j * np.pi * (-20_000 - 1500) * t).astype(np.complex64)
    a = ssb_demod(usb, fs, -20_000)
    assert tone_peak(a[3000:], 12_000, 200, 4000)["freq_hz"] == pytest.approx(1500, abs=1)
    assert np.sqrt(np.mean(ssb_demod(lsb, fs, -20_000)[3000:] ** 2)) < 1e-3
    s = SsbStream(fs, -20_000)
    b = np.concatenate([s.push(usb[i:i + 30000]) for i in range(0, fs, 30000)])
    assert np.max(np.abs(a - b)) < 1e-3


def test_grid_sun_png(tmp_path):
    lat, lon = maidenhead_to_latlon("CN85")
    assert (lat, lon) == (45.5, -123.0)
    lat, lon = maidenhead_to_latlon("FN30as")
    assert abs(lat - 40.77) < 0.05 and abs(lon + 73.96) < 0.05
    noon = dt.datetime(2026, 6, 21, 20, 10, tzinfo=dt.timezone.utc).timestamp()   # ~solar noon, Portland
    assert solar_elevation(45.52, -122.68, noon) == pytest.approx(90 - 45.52 + 23.44, abs=1.0)
    write_png_gray(tmp_path / "x.png", np.arange(256, dtype=np.uint8).reshape(16, 16))
    assert (tmp_path / "x.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------- wwv_clock
def test_wwv_frame_roundtrip_and_widths():
    m = dt.datetime(2026, 12, 31, 23, 59, tzinfo=dt.timezone.utc)
    sym = encode_frame(m, dut1_s=-0.2)
    f = decode_frame(sym)
    assert f["utc"] == m and f["dut1_s"] == -0.2
    assert [wwv_classify(w) for w in (0, 170, 470, 770)] == [None, 0, 1, "M"]
    stream = [0, "M"] + sym + sym[:10]
    assert find_frames(stream)[0][0] == 2
    bad = list(sym); bad[19] = 0; bad[29] = 1
    assert decode_frame(bad) is None                    # two broken markers


def test_wwv_clock_calibrates_and_decodes(cfg):
    minute = 1796688000                                 # 2026-12-08T00:00:00Z
    scene = wwv_scene(minute - 5.0, f0=10e6)
    st = Store(cfg.db_path)
    run_app(load_apps()["wwv_clock"], cfg, st, radio_factory=factory(scene, err=3.7),
            args={"freqs_hz": [10e6, 15e6], "seconds": 66, "probe_s": 1.0})
    cal = st.events("wwv_clock", "calibration")[0]["data"]
    assert cal["ppm"] == pytest.approx(3.7, abs=0.1)
    tc = st.events("wwv_clock", "timecode")[0]["data"]
    assert tc["decoded"] and tc["utc"].startswith("2026-12-08T00:00")
    heard = st.events("wwv_clock", "heard")[0]["data"]
    assert heard["best_hz"] == 10e6
    # the runner applies the stored calibration to the same dongle next time
    assert calibrated_ppm(st, cal["serial"], cfg) == pytest.approx(3.7, abs=0.1)
    seen = {}

    def spy(serial, ppm):
        seen["ppm"] = ppm
        return Radio(SimTransport(serial=serial, scene=scene, xtal_ppm_error=3.7), ppm=ppm)
    run_app(load_apps()["wwv_clock"], cfg, st, radio_factory=spy,
            args={"freqs_hz": [10e6], "seconds": 8, "probe_s": 1.0, "apply": False})
    assert seen["ppm"] == pytest.approx(3.7, abs=0.1)
    second = st.events("wwv_clock", "calibration")[0]["data"]
    assert abs(second["carrier_offset_hz"]) < 1.5       # already corrected: carrier on target


# ---------------------------------------------------------------- flare_watch
def test_fadeout_detection_and_clustering():
    t = np.arange(0, 4 * 3600, 30.0)
    base = -40 + 0.5 * np.sin(t / 900)
    lv5 = base.copy(); lv10 = base.copy()
    onset = 2 * 3600
    for lv, depth in ((lv5, 20), (lv10, 9)):
        m = t >= onset
        lv[m] -= depth * np.exp(-(t[m] - onset) / 1500) * np.minimum(1, (t[m] - onset + 30) / 90)
    e5, e10 = detect_fadeouts(t, lv5), detect_fadeouts(t, lv10)
    assert len(e5) == 1 and abs(e5[0]["start"] - onset) <= 90 and e5[0]["max_drop_db"] > 15
    assert len(e10) == 1
    flat = detect_fadeouts(t, base)
    assert flat == []
    cl = cluster({5e6: e5, 10e6: e10})
    assert len(cl) == 1 and set(cl[0]["freqs"]) == {"5MHz", "10MHz"}
    ts = np.arange(onset - 3600, onset + 3600, 60.0)
    fx = np.full_like(ts, 2e-7); fx[(ts > onset - 300) & (ts < onset + 300)] = 3.2e-5
    g = goes_match(ts, fx, onset)
    assert g["class"] == "M3.2"
    assert _hf.flare_class(1.5e-4) == "X1.5" and _hf.flare_class(4e-6) == "C4.0"


def test_flare_watch_runs_and_logs(cfg, monkeypatch):
    monkeypatch.setattr(_hf, "fetch_goes", lambda url=None, timeout=20: [])
    import signalkit.apps.flare_watch as fw
    monkeypatch.setattr(fw, "fetch_goes", lambda *a, **k: [
        {"time_tag": "2026-12-08T00:00:00Z", "energy": "0.1-0.8nm", "flux": 2e-6}])
    scene = carriers_scene({5e6: 0.05, 7.85e6: 0.02, 10e6: 0.1, 15e6: 0.03})
    st = Store(cfg.db_path)
    run_app(load_apps()["flare_watch"], cfg, st, radio_factory=factory(scene),
            args={"capture_s": 0.5, "cycle_s": 0, "max_cycles": 3, "check_s": 0, "goes_poll_s": 0})
    files = list((cfg.data_dir / "flare_watch").glob("levels-*.csv"))
    assert files and len(files[0].read_text().splitlines()) == 1 + 4 * 3


# ---------------------------------------------------------------- propagation
def test_ibp_schedule_and_slot_scoring():
    assert _hf.ibp_beacon(0, 0) == 0                       # 4U1UN on 14.100 at :00
    assert _hf.ibp_beacon(1, 10) == 0                      # then 18.110 at :10
    assert _hf.ibp_beacon(0, 170) == 17                    # YV5B on 14.100 at 02:50
    assert _hf.ibp_beacon(1, 0) == 17                      # YV5B on 18.110 at 00:00
    fs, t0 = 1000.0, 1796688000.0 - 3.0
    t = t0 + np.arange(int(60 * fs)) / fs
    rng = np.random.default_rng(3)
    z = 0.05 * (rng.normal(size=len(t)) + 1j * rng.normal(size=len(t)))
    slot = np.floor((t % 180) / 10).astype(int)
    on = (slot == 3) & ((t % 10) > 0.3) & ((t % 10) < 9.7)    # beacon index 3 (KH6RS) on 14.100
    z = z + on * 1.0 * np.exp(2j * np.pi * 12.0 * t)
    res = beacon_slots(z, fs, t0, band_index=0)
    heard = [s for s in res if s["heard"]]
    assert [s["beacon"] for s in heard] == ["KH6RS"]
    assert heard[0]["offset_hz"] == pytest.approx(12.0, abs=0.5)


def test_propagation_survey_runs(cfg):
    scene = carriers_scene({10e6: 0.1, 5e6: 0.05})
    st = Store(cfg.db_path)
    run_app(load_apps()["propagation"], cfg, st, radio_factory=factory(scene),
            args={"survey_s": 0.3, "ibp_bands_hz": []})
    s = st.events("propagation", "survey")[0]["data"]
    assert s["muf_proxy_mhz"] == 10.0 and "WWV 5" in s["heard"]


# ---------------------------------------------------------------- ft8_map
def test_ft8_and_wspr_parsing():
    assert parse_ft8_message("CQ K7ABC CN85") == {"call": "K7ABC", "grid": "CN85", "cq": True}
    assert parse_ft8_message("W1AW K7ABC -12") is None
    assert parse_ft8_message("JA1XYZ VK2DEF QF56")["call"] == "VK2DEF"
    assert parse_ft8_message("K7ABC W1AW RR73") is None
    out = "\n".join(["000000 -12  0.3 1234 ~  CQ JA1XYZ PM95",
                     "000000   3 -0.1  642 ~  K7ABC W1AW FN31",
                     "000000 -20  1.1 2000 ~  K7ABC W1AW R-07",
                     "<DecodeFinished>   0   2        0"])
    spots = parse_decoder_output(out, "ft8")
    assert [s["call"] for s in spots] == ["JA1XYZ", "W1AW"] and spots[0]["snr_db"] == -12
    w = parse_decoder_output("0012 -23  0.4  14.097093  0  ZL2ABC RF70 37", "wspr")
    assert w[0]["call"] == "ZL2ABC" and w[0]["dbm"] == 37


def test_ft8_map_records_slot_without_decoder(cfg, monkeypatch):
    import signalkit.apps.ft8_map as fm
    monkeypatch.setattr(fm, "have", lambda p: False)
    monkeypatch.setattr(fm, "next_slot", lambda now, s: now)
    scene = carriers_scene({14.074e6 + 1200: 0.05})
    st = Store(cfg.db_path)
    run_app(load_apps()["ft8_map"], cfg, st, radio_factory=factory(scene),
            args={"bands": ["20m"], "slots_per_band": 1, "keep_wav": True})
    wavs = list((cfg.data_dir / "ft8_map" / "wav" / "20m").glob("*.wav"))
    assert len(wavs) == 1 and st.events("ft8_map", "warning")


# ---------------------------------------------------------------- am_dx
def test_am_channel_carriers_separates_cochannel_stations():
    fs, n = 400.0, 4000
    t = np.arange(n) / fs
    rng = np.random.default_rng(4)
    z = 0.01 * (rng.normal(size=n) + 1j * rng.normal(size=n))
    z = z + 1.0 * np.exp(2j * np.pi * 0.0 * t) + 0.1 * np.exp(2j * np.pi * 3.7 * t) + 0.05 * np.exp(2j * np.pi * -11.2 * t)
    cars = channel_carriers(z, fs)
    offs = sorted(c["offset_hz"] for c in cars)
    assert len(cars) == 3 and offs[0] == pytest.approx(-11.2, abs=0.1) and offs[2] == pytest.approx(3.7, abs=0.1)


def test_am_dx_census_on_sim(cfg):
    scene = carriers_scene({1_190_000.0: 0.2, 1_190_004.0: 0.02, 620_000.0: 0.1, 1_500_000.0: 0.05})
    st = Store(cfg.db_path)
    run_app(load_apps()["am_dx"], cfg, st, radio_factory=factory(scene), args={"seconds": 3})
    c = st.events("am_dx", "census")[0]["data"]
    assert c["with_carrier"] == 3
    crowded = {x["khz"]: x for x in c["most_crowded"]}
    assert 1190.0 in crowded and crowded[1190.0]["n"] == 2


# ---------------------------------------------------------------- sferics
def test_sferics_impulses_and_periodicity():
    rng = np.random.default_rng(5)
    fs = 1_200_000
    x = (0.02 * (rng.normal(size=fs) + 1j * rng.normal(size=fs))).astype(np.complex64)
    x += 0.3 * np.exp(2j * np.pi * 100e3 * np.arange(fs) / fs)        # a steady carrier: ignored
    hits = rng.choice(np.arange(2000, fs - 2000), 25, replace=False)
    for h in hits:
        x[h:h + 60] += 1.5 * (rng.normal(size=60) + 1j * rng.normal(size=60))
    starts = detect_impulses(frame_band_powers(x))
    assert 22 <= len(starts) <= 27
    periodic = np.arange(40) / 120.0
    assert periodic_fraction(periodic) > 0.9
    assert periodic_fraction(np.sort(rng.uniform(0, 30, 40))) < 0.3


# ---------------------------------------------------------------- wefax
def _fax_audio(lines=60, slant_ppm=0.0, fs=12_000):
    lpm, width_s = 120, 0.5
    n = int(lines * width_s * fs)
    t = np.arange(n) / fs * (1 + slant_ppm * 1e-6)
    pos = (t % width_s) / width_s
    line = np.floor(t / width_s)
    img = 0.5 + 0.4 * np.sin(2 * np.pi * (pos * 3 + line / 20))         # smooth test chart
    img = np.where(pos < 0.05, 0.0, np.where(line < 30, 1.0, img))      # phasing: black pulse at x=0
    f = 1500 + 800 * img
    phase = 2 * np.pi * np.cumsum(f) / fs
    return np.cos(phase).astype(np.float32)


def test_wefax_discriminator_tones_and_slant():
    fs = 12_000
    t = np.arange(fs * 3) / fs
    start = np.cos(2 * np.pi * np.cumsum(1900 + 400 * np.sign(np.sin(2 * np.pi * 300 * t))) / fs)
    b, bfs = fm_brightness(start.astype(np.float32))
    assert tone_score(b, bfs, 300.0).max() > 0.35 and tone_score(b, bfs, 450.0).max() < 0.2
    audio = _fax_audio(lines=60, slant_ppm=800)
    b, _ = fm_brightness(audio)
    lines, info = straighten(b[40:], 120, 1810)
    assert abs(info["slant_px_per_line"] - 0.0) > 0.5                     # slant was measured
    cols = np.argmin(lines[2:28, :200], axis=1)                          # phasing pulse now at left
    assert np.median(cols) < 100


# ---------------------------------------------------------------- wifi_csi
def _csi_lines(seconds, fs=20.0, breathing_hz=0.25, walking=False, person=True, seed=6, profile=None):
    rng = np.random.default_rng(seed)
    k = 64
    prof = profile if profile is not None else 10 + 5 * rng.random(k)
    resp = rng.normal(size=k)
    lines = []
    for i in range(int(seconds * fs)):
        t = i / fs
        a = prof.copy()
        if person:
            a = a * (1 + 0.02 * resp * np.sin(2 * np.pi * breathing_hz * t))
        if walking:
            a = a * (1 + 0.2 * resp * np.sin(2 * np.pi * 1.8 * t + rng.normal(0, 0.3)) * rng.random(k))
        a = a * (1 + 0.003 * rng.normal(size=k))
        a[[0, 1, 32, 63]] = 0                                       # null/guard subcarriers
        ph = rng.uniform(-np.pi, np.pi, k)
        re_, im_ = np.round(a * np.cos(ph)).astype(int), np.round(a * np.sin(ph)).astype(int)
        vals = ",".join(f"{im},{re}" for im, re in zip(im_, re_))
        lines.append(f'CSI_DATA,{i},aa:bb:cc:dd:ee:ff,-48,11,1,7,1,1,1,1,0,0,0,-92,0,6,0,{i * 50000},0,96,0,128,0,"[{vals}]"')
    return lines


def test_csi_parse():
    rec = parse_csi_line('CSI_DATA,5,AA:BB:CC:DD:EE:FF,-61,11,"[3,4,-1,0]"')
    assert rec["mac"] == "aa:bb:cc:dd:ee:ff" and rec["rssi"] == -61
    assert rec["csi"][0] == 4 + 3j and rec["csi"][1] == 0 - 1j
    assert parse_csi_line("I (123) wifi: connected") is None


def test_csi_breathing_vs_walking():
    an = CsiAnalyzer(20.0, 60.0)
    for i, ln in enumerate(_csi_lines(64, breathing_hz=0.25)):
        an.push(i / 20.0, parse_csi_line(ln)["csi"])
    still = an.analyze()
    assert still["breathing_bpm"] == pytest.approx(15.0, abs=1.5) and still["breath_quality"] > 8
    an2 = CsiAnalyzer(20.0, 60.0)
    for i, ln in enumerate(_csi_lines(64, walking=True)):
        an2.push(i / 20.0, parse_csi_line(ln)["csi"])
    moving = an2.analyze()
    assert moving["bands"]["walking"] > moving["bands"]["breathing"]
    an3 = CsiAnalyzer(20.0, 60.0)
    for i, ln in enumerate(_csi_lines(64, person=False)):
        an3.push(i / 20.0, parse_csi_line(ln)["csi"])
    empty = an3.analyze()
    floor = empty["motion"]
    assert classify(empty, floor)["activity"] == "empty_or_still"
    assert classify(still, floor)["breathing_bpm"] is not None
    assert classify(moving, floor)["activity"] == "moving"


def test_wifi_csi_app_replay(cfg, tmp_path):
    rng = np.random.default_rng(9)
    room = 10 + 5 * rng.random(64)
    lines = (_csi_lines(90, person=False, profile=room, seed=1) + _csi_lines(90, profile=room, seed=2)
             + _csi_lines(60, walking=True, profile=room, seed=3)
             + _csi_lines(90, person=False, profile=room * (1 + 0.4 * rng.random(64)), seed=4))
    p = tmp_path / "csi.log"
    p.write_text("\n".join(lines))
    st = Store(cfg.db_path)
    run_app(load_apps()["wifi_csi"], cfg, st, args={"source": f"file:{p}"})
    acts = [e["data"] for e in reversed(st.events("wifi_csi", "activity", limit=500))]
    assert any(a["breathing_bpm"] and abs(a["breathing_bpm"] - 15) < 2 for a in acts)
    assert any(a["activity"] == "moving" for a in acts)
    assert st.events("wifi_csi", "environment_change")
    assert st.events("wifi_csi", "baseline")


# ---------------------------------------------------------------- registry
def test_registry_has_v04_apps():
    names = set(load_apps())
    assert {"wwv_clock", "flare_watch", "propagation", "ft8_map", "am_dx", "sferics", "wefax",
            "wifi_csi"} <= names
    import signalkit.apps as builtin
    assert len(builtin.__all__) == 26 and set(builtin.__all__) <= names


def test_wefax_app_end_to_end(cfg):
    fs_a = 12_000
    audio_len_s = 34
    lines = int(audio_len_s / 0.5)
    lpm_t = np.arange(int(audio_len_s * fs_a)) / fs_a
    pos = (lpm_t % 0.5) / 0.5
    line = np.floor(lpm_t / 0.5)
    img = np.where(pos < 0.05, 0.0, np.where(line < 20, 1.0, 0.5 + 0.4 * np.sin(2 * np.pi * pos * 4)))
    phase = 2 * np.pi * np.cumsum(1500 + 800 * img) / fs_a
    dial = 8682e3 - 1900

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        ph = np.interp(t, lpm_t, phase, right=phase[-1])
        return (0.3 * np.exp(1j * (2 * np.pi * (dial - center) * t + ph))).astype(np.complex64)
    st = Store(cfg.db_path)
    run_app(load_apps()["wefax"], cfg, st, radio_factory=factory(scene), args={"record_s": 30})
    ev = st.events("wefax", "image")[0]["data"]
    assert ev["lines"] >= 50 and ev["width"] == 1810
    from pathlib import Path
    assert Path(ev["path"]).read_bytes()[:4] == b"\x89PNG"

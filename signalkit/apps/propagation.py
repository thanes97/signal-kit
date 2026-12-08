"""propagation: which parts of the world can you hear right now, and how high do signals reach?

Two probes, both with known transmitters at known places and times:

1. Time-station survey. WWV (2.5-25 MHz) and CHU (3.33/7.85/14.67 MHz) never stop, so the set
   heard and their strengths trace the ionosphere through the day. The highest WWV frequency
   heard is a rough proxy for the maximum usable frequency (MUF) on the path to Colorado.

2. NCDXF/IARU beacons. Eighteen beacons on six continents take turns on 14.100, 18.110, 21.150,
   24.930 and 28.200 MHz: each sends 10 s (callsign, then dashes at 100, 10, 1 and 0.1 W), a
   full cycle every 3 minutes. Because the schedule is fixed to UTC, the slot tells you which
   beacon you are hearing, so listening for one cycle per band maps the open paths: bearing,
   distance and SNR to New York, Hawaii, Japan, Finland, Argentina...

Beacon slots come from the host clock, so keep NTP running (or check it with wwv_clock).
In direct sampling, 14.4-28.8 MHz arrives as an alias of 28.8 MHz minus f: signals near
28.8 - f can leak in. A low-pass/high-pass HF filter or a tuned loop helps.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp.hf import StreamDecimator
from ._common import distance_bearing
from ._hf import (IBP_BANDS_HZ, IBP_BEACONS, TIME_STATIONS, ibp_beacon, ibp_location,
                  measure_carrier)

RATE = 250_000
OFFSET_HZ = 10_000.0
BEACON_FS = 1_000.0


def beacon_slots(z: np.ndarray, fs: float, t0: float, band_index: int, search_hz: float = 60.0,
                 min_snr_db: float = 8.0) -> list[dict]:
    """Score each complete 10 s slot in a 1 kS/s channel centred on the beacon frequency.

    t0 is the UTC (unix) time of z[0]. A CW carrier near 0 Hz shows as a narrow line in a
    Welch spectrum (1 s segments, 1 Hz bins, averaged over the slot); averaging keeps the noise
    maxima within a few dB of the median, so `min_snr_db` = 8 rarely fires on noise alone.
    The first and last half second of each slot are skipped (keying and timing slop).
    """
    out = []
    first = np.ceil(t0 / 10) * 10
    s = first
    seg = int(fs)
    win = np.hanning(seg)
    f = np.fft.fftshift(np.fft.fftfreq(seg, 1 / fs))
    sel = np.abs(f) <= search_hz
    while (s + 10 - t0) * fs <= len(z):
        a, b = int((s + 0.5 - t0) * fs), int((s + 9.5 - t0) * fs)
        x = z[a:b]
        m = len(x) // seg
        P = np.mean(np.abs(np.fft.fftshift(np.fft.fft(x[: m * seg].reshape(m, seg) * win, axis=1),
                                           axes=1)) ** 2, axis=0)
        pdb = 10 * np.log10(P[sel] + 1e-30)
        k = int(np.argmax(pdb))
        off = float(f[sel][k])
        if 0 < k < len(pdb) - 1:
            den = pdb[k - 1] - 2 * pdb[k] + pdb[k + 1]
            if den < 0:
                off += 0.5 * (pdb[k - 1] - pdb[k + 1]) / den * (fs / seg)
        pk = {"snr_db": float(pdb[k] - np.median(pdb)), "freq_hz": off}
        i = ibp_beacon(band_index, s + 1)
        call, place, grid = IBP_BEACONS[i]
        out.append({"slot_utc": s, "beacon": call, "place": place, "snr_db": round(pk["snr_db"], 1),
                    "offset_hz": round(pk["freq_hz"], 1), "heard": pk["snr_db"] >= min_snr_db,
                    "index": i})
        s += 10
    return out


@register
class Propagation(App):
    name = "propagation"
    title = "HF propagation: time stations and world beacons"
    summary = "Hourly: which WWV/CHU frequencies are audible (MUF proxy) and which of the 18 IBP beacons are heard, with bearing and distance."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, direct_sampling=2, band="hf")
    schedule = Every(minutes=60, duration_s=900)
    defaults = {"survey_s": 2.0, "min_snr_db": 10.0, "ibp_bands_hz": [14.100e6, 21.150e6],
                "ibp_cycle_s": 180, "beacon_min_snr_db": 8.0}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        survey = self._survey(ctx, r)
        heard_beacons = {}
        for f in ctx.option("ibp_bands_hz"):
            if not ctx.running():
                break
            slots = self._listen_band(ctx, r, float(f))
            for sl in slots:
                if sl["heard"]:
                    prev = heard_beacons.get(sl["beacon"])
                    if not prev or sl["snr_db"] > prev["snr_db"]:
                        heard_beacons[sl["beacon"]] = {**sl, "band_mhz": f / 1e6}
        ctx.emit("summary", muf_proxy_mhz=survey["muf_proxy_mhz"], time_stations_heard=survey["heard"],
                 beacons_heard=sorted(heard_beacons), n_beacons=len(heard_beacons))

    def _survey(self, ctx, r) -> dict:
        rows, heard = [], []
        for st in TIME_STATIONS:
            if not ctx.running():
                break
            m = measure_carrier(r, st["freq_hz"], ctx.option("survey_s"), OFFSET_HZ)
            ok = m["snr_db"] >= ctx.option("min_snr_db")
            rows.append({"call": st["call"], "mhz": st["freq_hz"] / 1e6, "snr_db": round(m["snr_db"], 1),
                         "power_db": round(m["power_db"], 1), "heard": ok})
            if ok:
                heard.append(f"{st['call']} {st['freq_hz'] / 1e6:g}")
        wwv = [x["mhz"] for x in rows if x["call"] == "WWV" and x["heard"]]
        out = {"muf_proxy_mhz": max(wwv) if wwv else None, "heard": heard, "stations": rows}
        ctx.emit("survey", **out)
        return out

    def _listen_band(self, ctx, r, f: float) -> list[dict]:
        band_index = min(range(5), key=lambda i: abs(IBP_BANDS_HZ[i] - f))
        r.tune(f - OFFSET_HZ)
        dec = StreamDecimator(r.rate, OFFSET_HZ, int(r.rate / BEACON_FS), cutoff_hz=150, transition_hz=200)
        delay = (len(dec.h) - 1) / 2 / r.rate
        need = int(ctx.option("ibp_cycle_s") * r.rate) + int(10 * r.rate)
        zs, got, t0 = [], 0, None
        for iq in r.stream(1 << 16):
            if t0 is None:
                t0 = time.time() - len(iq) / r.rate
            zs.append(dec.push(iq))
            got += len(iq)
            if got >= need or not ctx.running():
                break
        z = np.concatenate(zs)
        skip = int(BEACON_FS)                                   # filter settling
        slots = beacon_slots(z[skip:], BEACON_FS, t0 + 1.0 - delay, band_index,
                             min_snr_db=ctx.option("beacon_min_snr_db"))
        st = ctx.station
        for sl in slots:
            lat, lon = ibp_location(sl["index"])
            if st.get("lat") is not None:
                km, brg = distance_bearing(st["lat"], st["lon"], lat, lon)
                sl.update(km=round(km), bearing_deg=round(brg))
        ctx.emit("beacons", band_mhz=f / 1e6, slots=len(slots),
                 heard=[{k: s[k] for k in ("beacon", "place", "snr_db", "km", "bearing_deg") if k in s}
                        for s in slots if s["heard"]],
                 not_heard=sorted({s["beacon"] for s in slots if not s["heard"]}))
        return slots

"""wifi_weather: how crowded is the air? Airtime, packet mix and the best channel, from raw I/Q.

Uses an ESP32 running ESP-SDR. For each Wi-Fi channel it takes `snapshots` random bursts (0.8 ms
each at 20 MS/s) and measures, per burst, the share of time something was transmitting
(duty cycle), then cuts out the packets and classifies them (Wi-Fi OFDM vs Bluetooth / 802.15.4
style constant-envelope packets vs other).

Why snapshots are enough here: airtime is an average, and random snapshots estimate it without
bias. The report carries a 95 % interval from the spread between snapshots; 40 snapshots per
channel usually pins airtime to within a few percentage points. Packet *lengths* are censored by
the 0.8 ms window (long aggregated frames show up as "fills the whole snapshot"), so durations
are reported as octave bins with an explicit ">= window" bin.

The Haar-wavelet scale energies of the envelope summarise the same thing as a texture: energy in
fine scales = many short packets (Bluetooth, beacons, ACKs); coarse scales = long data bursts
(video streams, big downloads).

Gain is frozen during a run (hardware AGC would rescale every capture), and the noise floor is
taken from the quietest snapshots across all channels, so duty cycles are comparable.
"""
from __future__ import annotations

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp.bursts import noise_floor, snapshot_summary
from ..hal.burst import WIFI24_MHZ, WIFI5_MHZ

DUR_BINS_US = [32, 128, 512]


def duration_bins(durs_us: list[float], window_us: float) -> dict:
    out = {"<32us": 0, "32-128us": 0, "128-512us": 0, ">=512us": 0, "fills_window": 0}
    for d in durs_us:
        if d >= 0.97 * window_us:
            out["fills_window"] += 1
        elif d < 32:
            out["<32us"] += 1
        elif d < 128:
            out["32-128us"] += 1
        elif d < 512:
            out["128-512us"] += 1
        else:
            out[">=512us"] += 1
    return out


def channel_report(summaries: list[dict], window_us: float) -> dict:
    duty = np.array([s["duty"] for s in summaries])
    kinds: dict[str, int] = {}
    durs = []
    for s in summaries:
        for b in s["bursts"]:
            kinds[b["kind"]] = kinds.get(b["kind"], 0) + 1
            durs.append(b["dur_us"])
    n = max(1, sum(kinds.values()))
    scales = np.mean([s["env_scales"] for s in summaries], axis=0)
    k = len(scales) - 1
    return {"airtime_pct": round(100 * float(duty.mean()), 1),
            "ci95_pct": round(100 * 1.96 * float(duty.std(ddof=1)) / np.sqrt(len(duty)), 1) if len(duty) > 1 else None,
            "packets": int(sum(kinds.values())),
            "mix_pct": {kd: round(100 * c / n) for kd, c in sorted(kinds.items(), key=lambda x: -x[1])},
            "durations": duration_bins(durs, window_us),
            "texture": {"fine": round(float(scales[: k // 3].sum()), 3),
                        "mid": round(float(scales[k // 3: 2 * k // 3].sum()), 3),
                        "coarse": round(float(scales[2 * k // 3:].sum()), 3)},
            "magnetron_snapshots": int(sum(s["magnetron_like"] for s in summaries))}


def best_channel(reports: dict[int, dict], candidates) -> int | None:
    """Least airtime among candidate channels, counting overlap from neighbours within 4 channels."""
    best, best_load = None, np.inf
    for ch in candidates:
        if ch not in reports:
            continue
        load = sum(reports[c]["airtime_pct"] * (1 - abs(c - ch) / 5)
                   for c in reports if abs(c - ch) < 5)
        if load < best_load:
            best, best_load = ch, load
    return best


@register
class WifiWeather(App):
    name = "wifi_weather"
    title = "Wi-Fi weather report (raw I/Q airtime)"
    summary = "Airtime, packet mix and burst texture per Wi-Fi channel from ESP32 raw bursts; recommends the quietest channel."
    tier = "project"
    needs = Needs(radio=None, burst=True, freq_range_hz=(2400e6, 2500e6))
    schedule = Every(minutes=30, duration_s=300)
    defaults = {"channels_24": [1, 3, 6, 9, 11], "channels_5": [36, 44, 149, 157], "rate_msps": 20,
                "snapshots": 40, "thresh_db": 6.0, "gain_index": "mid"}

    def run(self, ctx):
        b = ctx.burst
        g = ctx.option("gain_index")
        b.set_gain(b.mid_gain() if g == "mid" else g)
        b.set_rate(ctx.option("rate_msps"))
        plan = [("2.4", ch, WIFI24_MHZ[ch]) for ch in ctx.option("channels_24")]
        if b.dual_band:
            plan += [("5", ch, WIFI5_MHZ[ch]) for ch in ctx.option("channels_5") if ch in WIFI5_MHZ]
        raw: dict[tuple, list] = {}
        for band, ch, mhz in plan:
            if not ctx.running():
                break
            b.tune(mhz * 1e6)
            raw[(band, ch)] = [bu.iq for bu in b.bursts(int(ctx.option("snapshots")))]
        if not raw:
            return
        # Common noise floor: median noise estimate of the quietest 10 % of snapshots, all channels.
        floors = sorted(noise_floor(x, b.fs) for xs in raw.values() for x in xs)
        floor = float(np.median(floors[: max(1, len(floors) // 10)]))
        window_us = len(next(iter(raw.values()))[0]) / b.fs * 1e6
        reports = {"2.4": {}, "5": {}}
        for (band, ch), xs in raw.items():
            sums = [snapshot_summary(x, b.fs, floor, ctx.option("thresh_db")) for x in xs]
            reports[band][ch] = channel_report(sums, window_us)
        rec24 = best_channel(reports["2.4"], [1, 6, 11])
        rec5 = min(reports["5"], key=lambda c: reports["5"][c]["airtime_pct"]) if reports["5"] else None
        busiest = max(((band, ch, r["airtime_pct"]) for band in reports for ch, r in reports[band].items()),
                      key=lambda x: x[2])
        ctx.emit("report", window_us=round(window_us), snapshots=int(ctx.option("snapshots")),
                 channels_24=reports["2.4"], channels_5=reports["5"] or None,
                 recommend_24=rec24, recommend_5=rec5,
                 busiest={"band": busiest[0], "channel": busiest[1], "airtime_pct": busiest[2]},
                 board=b.family)

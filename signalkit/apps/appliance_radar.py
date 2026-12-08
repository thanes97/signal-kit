"""appliance_radar: which 2.4 GHz things are switched on right now (and when they turn off).

Some household emitters are not packet radios at all, or behave very differently from Wi-Fi:

  microwave oven   the magnetron is a free-running, constant-envelope carrier that wanders over
                   megahertz around 2.45 GHz, gated on and off by the mains (on for roughly half
                   of each 16.7 ms cycle). In a snapshot: busy the whole time, flat envelope,
                   instantaneous frequency swinging by hundreds of kHz.
  frequency hopper Bluetooth audio, game controllers, wireless keyboards, many drones: narrow
                   constant-envelope packets landing at many different frequencies.
  continuous wide  analogue video senders, some baby monitors and cameras: wideband energy that
                   never stops, but without Wi-Fi's OFDM envelope.

Every `window_s` the app takes snapshots across 2.4 GHz (and 5 GHz on a C5), scores each class,
and runs a small state machine with hysteresis, emitting `on` / `off` events with durations.
For a new detection it can save a Morlet scalogram PNG of the snapshot and pass it to
`classify_cmd` (the same hook `detect` uses), so a vision model can put a name to it.

Snapshot statistics are well suited to appliances: they stay on for seconds to minutes, so even
one snapshot every 50 ms sees a running microwave within a second or two.
"""
from __future__ import annotations

import subprocess
import time

import numpy as np

from ..core import App, Continuous, Needs, register
from ..dsp.bursts import noise_floor, snapshot_summary

CLASSES = ("microwave_oven", "frequency_hopper", "continuous_wideband")


def score_window(summaries: list[dict], fs: float) -> dict:
    """Fraction of snapshots showing each appliance signature, plus hopper diversity."""
    n = max(1, len(summaries))
    mag = sum(s["magnetron_like"] for s in summaries) / n
    hop_bins = set()
    hop_snaps = 0
    cont = 0
    for s in summaries:
        narrow = [b for b in s["bursts"] if b["kind"] in ("gfsk", "oqpsk_or_gfsk2m") and not b["truncated"]]
        if narrow:
            hop_snaps += 1
            for b in narrow:
                hop_bins.add(int(round((s.get("center_hz", 0) + b["centre_hz"]) / 1e6)))
        if s["duty"] > 0.95 and not s["magnetron_like"] and any(
                b["kind"] in ("other", "constant_envelope_wide") and b["bw_hz"] > 2e6 for b in s["bursts"]):
            cont += 1
    return {"microwave_oven": round(mag, 3),
            "frequency_hopper": round(hop_snaps / n, 3) if len(hop_bins) >= 6 else 0.0,
            "hop_channels": len(hop_bins),
            "continuous_wideband": round(cont / n, 3)}


class Hysteresis:
    """on when score >= on_at for `confirm` windows; off after `release` windows below off_at."""

    def __init__(self, on_at: float, off_at: float, confirm: int = 2, release: int = 3):
        self.on_at, self.off_at, self.confirm, self.release = on_at, off_at, confirm, release
        self.on = False
        self.hits = self.misses = 0
        self.since = None

    def update(self, score: float, t: float) -> str | None:
        if not self.on:
            self.hits = self.hits + 1 if score >= self.on_at else 0
            if self.hits >= self.confirm:
                self.on, self.since, self.misses = True, t, 0
                return "on"
        else:
            self.misses = self.misses + 1 if score < self.off_at else 0
            if self.misses >= self.release:
                self.on, self.hits = False, 0
                return "off"
        return None


@register
class ApplianceRadar(App):
    name = "appliance_radar"
    title = "Appliance radar (2.4 GHz raw bursts)"
    summary = "Detects microwave ovens, frequency hoppers and continuous wideband senders from ESP32 raw I/Q; on/off events with durations."
    tier = "project"
    needs = Needs(radio=None, burst=True, freq_range_hz=(2400e6, 2500e6))
    schedule = Continuous()
    defaults = {"freqs_mhz": [2412, 2437, 2450, 2462, 2475], "freqs_5_mhz": [5745, 5785, 5825],
                "rate_msps": 40, "snapshots_per_freq": 6, "window_s": 10, "thresholds": {
                    "microwave_oven": [0.15, 0.03], "frequency_hopper": [0.3, 0.1],
                    "continuous_wideband": [0.5, 0.2]},
                "classify_cmd": "", "scalograms": True, "max_windows": None, "gain_index": "mid",
                "emit_windows": False}

    def run(self, ctx):
        b = ctx.burst
        g = ctx.option("gain_index")
        b.set_gain(b.mid_gain() if g == "mid" else g)
        b.set_rate(ctx.option("rate_msps"))
        freqs = list(ctx.option("freqs_mhz"))
        if b.dual_band:
            freqs += list(ctx.option("freqs_5_mhz"))
        th = ctx.option("thresholds")
        states = {c: Hysteresis(*th[c]) for c in CLASSES}
        windows = 0
        floor = None
        while ctx.running():
            t0 = time.time()
            sums, example = [], {}
            while time.time() - t0 < ctx.option("window_s") or not sums:
                for mhz in freqs:
                    b.tune(mhz * 1e6)
                    for bu in b.bursts(int(ctx.option("snapshots_per_freq"))):
                        nf = noise_floor(bu.iq, bu.fs)
                        floor = nf if floor is None else min(floor, nf)
                        s = snapshot_summary(bu.iq, bu.fs, floor)
                        s["center_hz"] = bu.center_hz
                        sums.append(s)
                        if s["magnetron_like"]:
                            example.setdefault("microwave_oven", bu)
                        if s["duty"] > 0.95 and not s["magnetron_like"]:
                            example.setdefault("continuous_wideband", bu)
                        if any(x["kind"] == "gfsk" for x in s["bursts"]):
                            example.setdefault("frequency_hopper", bu)
                if not ctx.running():
                    break
            scores = score_window(sums, b.fs)
            now = time.time()
            for c in CLASSES:
                st = states[c]
                change = st.update(scores[c], now)
                if change == "on":
                    data = {"appliance": c, "score": scores[c], "hop_channels": scores["hop_channels"]}
                    if c in example:
                        data["scalogram"] = self._scalogram(ctx, c, example[c])
                        data["label"] = self._classify(ctx, data.get("scalogram"))
                    ctx.emit("on", **data)
                elif change == "off":
                    ctx.emit("off", appliance=c, duration_s=round(now - (st.since or now)))
            if ctx.option("emit_windows"):
                ctx.emit("window", snapshots=len(sums), **scores)
            windows += 1
            if ctx.option("max_windows") and windows >= ctx.option("max_windows"):
                break

    def _scalogram(self, ctx, cls, bu):
        if not ctx.option("scalograms"):
            return None
        try:
            from ..dsp.wavelets import save_scalogram
            env = np.abs(bu.iq[:4096]).astype(np.float64)
            path = ctx.path("scalograms", f"{time.strftime('%Y%m%d_%H%M%S')}_{cls}.png")
            return save_scalogram(path, env - env.mean(), bu.fs, title=f"{cls} @ {bu.center_hz / 1e6:.0f} MHz")
        except Exception as ex:                       # matplotlib missing, etc.
            ctx.log.debug("scalogram failed: %s", ex)
            return None

    def _classify(self, ctx, png):
        cmd = ctx.option("classify_cmd")
        if not (cmd and png):
            return None
        try:
            return subprocess.run([*cmd.split(), png], capture_output=True, text=True, timeout=60).stdout.strip() or None
        except Exception as ex:
            ctx.log.warning("classify_cmd failed: %s", ex)
            return None

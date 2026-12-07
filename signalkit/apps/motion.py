"""motion (#15): a device-free motion sensor from FM radio multipath.

FM broadcast signals have a constant envelope, so any change in received strength comes from
the path: people walking through the room change the multipath and make the level flicker at
roughly 0.5-15 Hz; a door or a moved chair shifts it to a new steady level. This app tracks
several stations at once (one FFT channelizes them all), measures each one's strength 1,000
times a second with every gain stage frozen, and splits the signal by timescale with a wavelet
decomposition:
  * detail energy in the 1-16 Hz scales vs a learned quiet baseline  -> `activity_start/_end`
  * a persistent level shift between the start and end of a window  -> `step` (doors)
Leave the room for the first `baseline_s` seconds of the first run; the learned baseline is
saved and reused (rerun with --arg calibrate=true to relearn). Timing uses stream time
(samples / rate), the dongle's own clock. For round-the-clock sensing, give it its own dongle
and set `continuous = true` in its config section.
"""
from __future__ import annotations

import math

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp import fft_channelize
from ..dsp.wavelets import wavedec
from .rds_playlist import find_stations

FRAME_SAMPLES = 200                     # channel samples per strength frame


def plan_center(stations: list[float], rate: float) -> float:
    """Centre that fits the most stations inside the usable band, nudged so none sits on DC."""
    usable = 0.4 * rate
    best = max(stations, key=lambda c: sum(abs(s - c) <= usable for s in stations))
    inside = [s for s in stations if abs(s - best) <= usable]
    return (min(inside) + max(inside)) / 2 + 37_500


def block_size(rate: float, frame_rate: float, block_s: float) -> int:
    """Samples per USB block: whole strength frames and a multiple of 256 samples (512 bytes)."""
    frame_in = int(round(rate / frame_rate))
    step = frame_in * 256 // math.gcd(frame_in, 256)
    return max(step, int(round(block_s * rate / step)) * step)


def motion_energy(window_db: np.ndarray, frame_rate: float, lo_hz: float = 1.0,
                  hi_hz: float = 16.0) -> float:
    """Mean-square wavelet detail energy in the lo-hi Hz scales of a strength series (dB^2)."""
    n = len(window_db)
    level = int(np.log2(frame_rate / lo_hz)) - 1             # coarsest detail ~ lo_hz
    level = max(1, min(level, int(np.log2(n)) - 3))
    coeffs = wavedec(window_db - window_db.mean(), "db4", level)
    energy = 0.0
    for j in range(1, level + 1):                             # detail j spans fs/2^(j+1)..fs/2^j
        band_lo = frame_rate / 2 ** (j + 1)
        if band_lo < hi_hz and frame_rate / 2 ** j > lo_hz:
            energy += float(np.sum(coeffs[level - j + 1] ** 2))
    return energy / n


@register
class Motion(App):
    name = "motion"
    title = "Device-free motion sensor"
    summary = "Activity and door-like steps from FM multipath changes, wavelet-decomposed."
    tier = "research"
    needs = Needs(radio="any", rate_hz=2.4e6)
    schedule = OnDemand()
    defaults = {"stations_hz": [], "gain_db": 20.7, "frame_rate": 1000, "block_s": 0.25,
                "window_s": 4.096, "hop_s": 1.024, "baseline_s": 60, "activity_ratio": 4.0,
                "step_db": 2.0, "minutes": 30, "combine": "max",
                "calibrate": False}           # true: relearn the quiet baseline this run

    def run(self, ctx):
        r = ctx.radio
        stages = r.measurement_mode(ctx.option("gain_db"))
        stations = [float(s) for s in ctx.option("stations_hz")]
        if not stations:
            f, p = r.sweep(88e6, 108e6, bin_hz=25_000)
            stations = find_stations(f, p)
        if not stations:
            raise RuntimeError("no FM stations found; set apps.motion.stations_hz")
        center = plan_center(stations, r.rate)
        stations = [s for s in stations if abs(s - center) <= 0.45 * r.rate][:8]
        r.tune(center)
        fr = float(ctx.option("frame_rate"))
        n_block = block_size(r.rate, fr, ctx.option("block_s"))
        out_fs = fr * FRAME_SAMPLES
        win = int(round(ctx.option("window_s") * fr))
        win -= win % 512                                       # wavedec needs 2^level | len
        hop = int(round(ctx.option("hop_s") * fr))
        ctx.emit("setup", center_mhz=round(center / 1e6, 4), gain_stages=stages,
                 stations_mhz=[round(s / 1e6, 1) for s in stations])

        series = [np.zeros(0, dtype=np.float32) for _ in stations]
        key = [round(s / 1e5) for s in stations]
        baseline = np.full(len(stations), np.nan)
        if not ctx.option("calibrate"):                        # reuse a baseline from an earlier run
            for e in ctx.store.events("motion", "baseline", limit=20):
                if e["data"].get("stations_key") == key:
                    baseline = np.array(e["data"]["energy"])
                    break
        learn: list[list[float]] = [[] for _ in stations]
        learn_s = float(ctx.option("baseline_s"))
        active_since, peak, since_hop = None, 0.0, 0
        step_cooldown = 0
        minute = {"windows": 0, "active": 0, "t": 0.0}
        stop_after_s = 60 * float(ctx.option("minutes"))

        for iq in r.stream(n_block):
            now = r.samples_streamed / r.rate                  # stream time: the device's clock
            if not ctx.running() or now >= stop_after_s:
                break
            chans, _ = fft_channelize(iq, r.rate, [s - center for s in stations], out_fs)
            for i, y in enumerate(chans):
                k = (len(y) // FRAME_SAMPLES) * FRAME_SAMPLES
                p = np.mean(np.abs(y[:k].reshape(-1, FRAME_SAMPLES)) ** 2, axis=1)
                series[i] = np.concatenate([series[i], 10 * np.log10(p + 1e-20)])[-4 * win:]
            since_hop += n_block / r.rate * fr
            if len(series[0]) < win or since_hop < hop:
                continue
            since_hop = 0
            energies = np.array([motion_energy(s[-win:], fr) for s in series])
            if np.isnan(baseline).any():
                if now < learn_s:                              # quiet room: learn the floor
                    for i, e in enumerate(energies):
                        learn[i].append(e)
                    continue
                baseline = np.array([np.median(l) if l else e for l, e in zip(learn, energies)])
                ctx.emit("baseline", energy=[round(float(b), 6) for b in baseline], stations_key=key)
            ratios = energies / np.maximum(baseline, 1e-9)
            score = float(np.max(ratios) if ctx.option("combine") == "max" else np.median(ratios))
            active = score >= ctx.option("activity_ratio")
            minute["windows"] += 1
            minute["active"] += int(active)
            if active and active_since is None:
                active_since, peak = now, score
                ctx.emit("activity_start", score=round(score, 1), stream_s=round(now, 1),
                         station_mhz=round(stations[int(np.argmax(ratios))] / 1e6, 1))
            elif active:
                peak = max(peak, score)
            elif active_since is not None:
                ctx.emit("activity_end", duration_s=round(now - active_since, 1),
                         peak_score=round(peak, 1), stream_s=round(now, 1))
                active_since = None
            if not active:                                     # slow drift tracking when quiet
                baseline = 0.98 * baseline + 0.02 * energies
            step_cooldown = max(0, step_cooldown - hop)
            if step_cooldown == 0:
                for i, s in enumerate(series):
                    w = s[-win:]
                    delta = float(w[-win // 4:].mean() - w[: win // 2].mean())
                    if abs(delta) >= ctx.option("step_db"):
                        ctx.emit("step", delta_db=round(delta, 1), stream_s=round(now, 1),
                                 station_mhz=round(stations[i] / 1e6, 1))
                        step_cooldown = win
                        break
            if now - minute["t"] >= 60:
                ctx.emit("minute", active_fraction=round(minute["active"] / max(minute["windows"], 1), 2))
                minute = {"windows": 0, "active": 0, "t": now}
        if active_since is not None:
            ctx.emit("activity_end", duration_s=round(now - active_since, 1),
                     peak_score=round(peak, 1), stream_s=round(now, 1))

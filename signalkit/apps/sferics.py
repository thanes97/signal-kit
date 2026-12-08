"""sferics: lightning and power-line arcing from impulsive RF noise.

A lightning stroke radiates a broadband impulse (a "sferic") audible as a crash across all of
HF; on medium and short wave they arrive from storms hundreds of kilometres away, long before
thunder. Arcing hardware on power lines also makes impulses, but they repeat on the mains cycle
(every 8.33 ms at 120 Hz, the same rectified rhythm grid_meter tracks).

Method: short half-overlapping FFT frames (about 0.4 ms) split the 1.2 MHz window into sub-bands. In each
sub-band the median bin power ignores steady narrow carriers; an impulse lifts every sub-band at
once. A frame counts as an impulse when at least `min_bands` of the sub-bands jump `k_sigma`
above their running level. Then:
  rate per minute      -> storm activity (`storm` event after `storm_minutes` busy minutes)
  interval statistics  -> share of intervals on a multiple of 1/(2 x mains) = periodic arcing
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Needs, OnDemand, register

RATE = 1_200_000
CENTER_HZ = 2.5e6
FRAME = 512


HOP = FRAME // 2


def frame_band_powers(x: np.ndarray, n_bands: int = 8, frame: int = FRAME, hop: int = HOP) -> np.ndarray:
    """(frames, bands) median bin power per sub-band, dB. Frames overlap by half, so every short
    impulse lands whole in at least one frame."""
    if len(x) < frame:
        return np.zeros((0, n_bands))
    idx = np.arange(0, len(x) - frame + 1, hop)
    F = np.fft.fft(np.lib.stride_tricks.sliding_window_view(x, frame)[idx] * np.hanning(frame), axis=1)
    p = np.abs(F) ** 2
    p = np.fft.fftshift(p, axes=1)[:, frame // 16: frame - frame // 16]    # drop the band edges
    bands = np.array_split(p, n_bands, axis=1)
    return 10 * np.log10(np.stack([np.median(b, axis=1) for b in bands], axis=1) + 1e-20)


def detect_impulses(bp: np.ndarray, k_sigma: float = 6.0, min_bands: int = 6) -> np.ndarray:
    """Frame indices where most sub-bands jump at once (start of each run)."""
    med = np.median(bp, axis=0)
    mad = 1.4826 * np.median(np.abs(bp - med), axis=0) + 1e-6
    z = (bp - med) / mad
    hit = np.count_nonzero(z > k_sigma, axis=1) >= min_bands
    idx = np.flatnonzero(hit)
    if idx.size == 0:
        return idx
    starts = idx[np.concatenate([[True], np.diff(idx) > 1])]
    return starts


def periodic_fraction(times_s: np.ndarray, mains_hz: float = 60.0, tol_s: float = 0.0006) -> float:
    """Share of successive-impulse intervals within tol of a multiple of 1/(2*mains)."""
    if len(times_s) < 5:
        return 0.0
    d = np.diff(np.sort(times_s))
    period = 1 / (2 * mains_hz)
    d = d[d < 20 * period]
    if len(d) < 4:
        return 0.0
    k = np.round(d / period)
    return float(np.mean((k >= 1) & (np.abs(d - k * period) <= tol_s)))


@register
class Sferics(App):
    name = "sferics"
    title = "Lightning and arcing detector (HF impulses)"
    summary = "Counts broadband RF impulses per minute; flags storms, and separates mains-periodic arcing from random lightning."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, freq_hz=CENTER_HZ, direct_sampling=2, band="hf")
    schedule = OnDemand()
    defaults = {"minutes": 10, "report_s": 60, "k_sigma": 6.0, "min_bands": 6, "mains_hz": 60.0,
                "storm_per_min": 20, "storm_minutes": 3}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        r.tune(CENTER_HZ)
        stop_at = time.time() + 60 * float(ctx.option("minutes"))
        t_report = time.time()
        times, busy_minutes, sample0 = [], 0, None
        for iq in r.stream(1 << 18):
            if sample0 is None:
                sample0 = r.samples_streamed - len(iq)
            bp = frame_band_powers(iq)
            starts = detect_impulses(bp, ctx.option("k_sigma"), ctx.option("min_bands"))
            base = (r.samples_streamed - len(iq) - sample0) / r.rate
            times.extend((base + starts * HOP / r.rate).tolist())
            if time.time() - t_report >= ctx.option("report_s"):
                busy_minutes = self._report(ctx, np.array(times), time.time() - t_report, busy_minutes)
                times, t_report = [], time.time()
            if time.time() >= stop_at or not ctx.running():
                break
        if times:
            self._report(ctx, np.array(times), max(1.0, time.time() - t_report), busy_minutes)

    def _report(self, ctx, times, seconds, busy_minutes) -> int:
        per_min = len(times) * 60.0 / seconds
        pf = periodic_fraction(times, ctx.option("mains_hz"))
        kind = "quiet" if per_min < 1 else ("power-line arcing" if pf > 0.5 else "lightning or random impulses")
        ctx.emit("rate", impulses=len(times), per_min=round(per_min, 1), periodic_fraction=round(pf, 2),
                 guess=kind)
        if per_min >= ctx.option("storm_per_min") and pf <= 0.5:
            busy_minutes += 1
            if busy_minutes == ctx.option("storm_minutes"):
                ctx.emit("storm", per_min=round(per_min, 1), minutes=busy_minutes)
        else:
            busy_minutes = 0
        return busy_minutes

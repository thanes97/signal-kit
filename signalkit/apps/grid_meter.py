"""grid_meter (#6): read the power grid's frequency from RF noise, from across the room.

LED drivers, phone chargers and other switch-mode supplies rectify mains power, so the broadband
RF hash they emit pulses at twice the grid frequency (120 Hz on a 60 Hz grid). Grid frequency
sags when demand outruns supply and rises when supply leads: a live stress gauge.

How it works:
  1. `check_stream` (RTL2832U counter test mode) confirms the USB path is gapless: phase
     tracking needs unbroken sampling.
  2. Direct sampling (Q branch) on HF, where switching noise is strongest; `hunt` picks the
     frequency whose envelope carries the clearest 2x-mains line.
  3. Power envelope at 2 kHz, then a phase tracker on harmonics 2f, 4f, 6f over 1 s blocks,
     using the exact sample count as the time base. Phase drift per block gives the
     frequency offset with milli-hertz resolution.
The dongle's crystal error scales readings by its ppm: 1 ppm is 0.06 mHz on 60 Hz, which is
negligible next to normal grid swings of +/-20 mHz.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Needs, OnDemand, register

CANDIDATES_HZ = [600e3, 1.0e6, 1.5e6, 2.2e6, 3.3e6, 4.7e6, 6.8e6, 9.5e6]
ENV_DECIM = 125                                  # 250 kS/s -> 2 kHz envelope


class Envelope:
    """Streaming power envelope: mean |x|^2 over ENV_DECIM samples, with carry between chunks."""

    def __init__(self, decim: int = ENV_DECIM):
        self.decim = decim
        self.carry = np.zeros(0, dtype=np.float32)

    def push(self, iq: np.ndarray) -> np.ndarray:
        p = np.concatenate([self.carry, (iq.real ** 2 + iq.imag ** 2).astype(np.float32)])
        n = (len(p) // self.decim) * self.decim
        self.carry = p[n:]
        return p[:n].reshape(-1, self.decim).mean(axis=1)


def harmonic_phasors(env: np.ndarray, env_rate: float, idx0: int, freqs) -> np.ndarray:
    """Complex amplitude of each frequency in an envelope block, phase-referenced to sample 0."""
    t = (idx0 + np.arange(len(env))) / env_rate
    x = env - env.mean()
    return np.array([np.sum(x * np.exp(-2j * np.pi * f * t)) for f in freqs]) / len(env)


def line_snr_db(env: np.ndarray, env_rate: float, f: float) -> float:
    """Power at f against the median of nearby off-line frequencies."""
    probe = np.concatenate([np.linspace(f - 9, f - 2, 15), np.linspace(f + 2, f + 9, 15)])
    t = np.arange(len(env)) / env_rate
    x = env - env.mean()
    on = abs(np.sum(x * np.exp(-2j * np.pi * f * t))) ** 2
    off = np.median([abs(np.sum(x * np.exp(-2j * np.pi * g * t))) ** 2 for g in probe])
    return float(10 * np.log10(on / (off + 1e-30) + 1e-30))


class PhaseTracker:
    """Grid frequency from block-to-block phase advance of the hash harmonics."""

    def __init__(self, mains_hz: float, harmonics=(2, 4, 6), min_snr_db: float = 10.0):
        self.mains = mains_hz
        self.h = np.array(harmonics, dtype=float)
        self.min_snr = min_snr_db
        self.prev = None

    def update(self, env, env_rate, idx0, block_s) -> dict | None:
        freqs = self.h * self.mains
        c = harmonic_phasors(env, env_rate, idx0, freqs)
        snr = np.array([line_snr_db(env, env_rate, f) for f in freqs])
        prev, self.prev = self.prev, c
        if prev is None:
            return None
        dphi = np.angle(c * np.conj(prev))                  # phase advance over one block
        est = self.mains + dphi / (2 * np.pi * block_s) / self.h
        good = snr >= self.min_snr
        if not good.any():
            return {"grid_hz": None, "snr_db": float(snr.max())}
        w = (np.abs(c) ** 2) * good
        return {"grid_hz": float(np.sum(w * est) / np.sum(w)), "snr_db": float(snr[good].max())}


@register
class GridMeter(App):
    name = "grid_meter"
    title = "Grid-stress meter from RF hash"
    summary = "Grid frequency (mHz resolution) from the 120 Hz pulse in switch-mode RF noise."
    tier = "research"
    needs = Needs(radio="any", rate_hz=250_000, direct_sampling=2)
    schedule = OnDemand()
    defaults = {"mains_hz": 60.0, "hf_hz": None, "candidates_hz": CANDIDATES_HZ, "block_s": 1.0,
                "report_s": 60, "minutes": 10, "stress_mhz": 35.0, "min_snr_db": 10.0,
                "check_stream_s": 2.0, "hunt_s": 3.0}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)                     # amplitude must not be normalised away
        health = r.check_stream(ctx.option("check_stream_s"))
        ctx.emit("stream_check", **health)
        if not health["ok"]:
            ctx.log.warning("USB stream dropped data; readings may glitch at gaps")
        hf = ctx.option("hf_hz") or self._cached(ctx) or self._hunt(ctx)
        r.tune(hf)
        mains = float(ctx.option("mains_hz"))
        env_rate = r.rate / ENV_DECIM
        block = int(round(env_rate * ctx.option("block_s")))
        block_s = block / env_rate
        tracker = PhaseTracker(mains, min_snr_db=ctx.option("min_snr_db"))
        envelope = Envelope()
        buf, idx0 = np.zeros(0, dtype=np.float32), 0
        readings, snrs = [], []
        stop_at = time.time() + 60 * float(ctx.option("minutes"))
        last_report = time.time()
        for iq in r.stream(1 << 16):
            if not ctx.running() or time.time() >= stop_at:
                break
            buf = np.concatenate([buf, envelope.push(iq)])
            while len(buf) >= block:
                est = tracker.update(buf[:block], env_rate, idx0, block_s)
                buf, idx0 = buf[block:], idx0 + block
                if est and est["grid_hz"] is not None:
                    readings.append(est["grid_hz"])
                    snrs.append(est["snr_db"])
            if time.time() - last_report >= ctx.option("report_s") and readings:
                self._report(ctx, readings, snrs, mains, hf)
                readings, snrs, last_report = [], [], time.time()
        if readings:
            self._report(ctx, readings, snrs, mains, hf)

    def _report(self, ctx, readings, snrs, mains, hf):
        g = np.array(readings)
        dev = (np.median(g) - mains) * 1000
        data = {"grid_hz": round(float(np.median(g)), 4), "deviation_mhz": round(float(dev), 1),
                "min_hz": round(float(g.min()), 4), "max_hz": round(float(g.max()), 4),
                "jitter_mhz": round(float(np.std(g) * 1000), 1), "seconds": len(g),
                "snr_db": round(float(np.median(snrs)), 1), "source_hz": hf}
        ctx.emit("reading", **data)
        if abs(dev) >= ctx.option("stress_mhz"):
            ctx.emit("stress", direction="under" if dev < 0 else "over", **data)

    def _cached(self, ctx):
        ev = ctx.store.events("grid_meter", "source", limit=1)
        return ev[0]["data"]["hf_hz"] if ev else None

    def _hunt(self, ctx) -> float:
        """Try each candidate HF frequency; keep the one with the cleanest 2x-mains line."""
        r = ctx.radio
        line = 2 * float(ctx.option("mains_hz"))
        scores = {}
        for f in ctx.option("candidates_hz"):
            r.tune(f)
            env = Envelope().push(r.capture(ctx.option("hunt_s")))
            scores[f] = line_snr_db(env, r.rate / ENV_DECIM, line)
        best = max(scores, key=scores.get)
        ctx.emit("source", hf_hz=best, line_snr_db={f"{k / 1e6:.2f}MHz": round(v, 1)
                                                     for k, v in scores.items()})
        return best

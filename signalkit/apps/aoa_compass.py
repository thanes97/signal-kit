"""aoa_compass: which direction is that transmitter? (two phase-locked channels)

A two-element interferometer. Two antennas `spacing_m` apart, fed to a receiver whose channels
share one local oscillator (Pluto+, or a Pluto rev C/D with the second channel brought out).
A wave arriving at angle θ from broadside reaches the far antenna later by d·sinθ/c, which shows
up as a phase difference

    Δφ = 2π · d · sin θ / λ        →        θ = arcsin(Δφ · λ / (2π d))

Unambiguous over ±90° when d ≤ λ/2 (6.2 cm at 2.4 GHz). Two antennas can't tell front from
back, so every bearing is reported as θ (front) and 180° − θ (back); turn the pair 90° and take
a second reading to resolve it.

The receiver adds a fixed phase between its channels (cables, the IC). Calibrate once with a
transmitter straight ahead (broadside, θ = 0):
    signalkit run aoa_compass --arg calibrate=true --seconds 10
and every later run subtracts it. Then:
    signalkit run aoa_compass --arg freq_hz=2437e6 --seconds 60

Only time slices where the signal clears the noise floor count, and each bearing carries a
coherence (|Σ x₂·x₁*| / √(Σ|x₁|²·Σ|x₂|²)): near 1 is a clean single source; low means multipath,
several sources, or noise. Indoors, reflections are the main error source: expect ±10-20° and
treat it as "which wall", not a surveyor's compass.
"""
from __future__ import annotations

import numpy as np

from ..core import App, Needs, OnDemand, register

C = 299_792_458.0


def bearing_from_phase(dphi: float, freq_hz: float, spacing_m: float) -> float | None:
    """Angle from broadside in degrees, or None if the phase is impossible for this spacing."""
    lam = C / freq_hz
    s = dphi * lam / (2 * np.pi * spacing_m)
    if abs(s) > 1.05:
        return None
    return float(np.degrees(np.arcsin(np.clip(s, -1.0, 1.0))))


def pair_phase(x: np.ndarray, block: int = 1024, snr_db: float = 6.0) -> tuple[float | None, float, int]:
    """(Δφ of channel 2 relative to 1, coherence, blocks used), using only blocks above the
    noise floor (median block power + snr_db)."""
    a, b = x[0], x[1]
    n = (len(a) // block) * block
    if n == 0:
        return None, 0.0, 0
    A, B = a[:n].reshape(-1, block), b[:n].reshape(-1, block)
    p = np.mean(np.abs(A) ** 2, axis=1)
    floor = np.percentile(p, 20)
    keep = p > floor * 10 ** (snr_db / 10) if floor > 0 else p > 0
    if not keep.any():                    # one steady source fills every block: take them all
        keep = p >= np.median(p)
    cross = np.sum(B[keep] * np.conj(A[keep]))
    coh = float(np.abs(cross) / np.sqrt(np.sum(np.abs(A[keep]) ** 2) * np.sum(np.abs(B[keep]) ** 2) + 1e-30))
    return float(np.angle(cross)), coh, int(keep.sum())


def wrap(phi: float) -> float:
    return float((phi + np.pi) % (2 * np.pi) - np.pi)


@register
class AoaCompass(App):
    name = "aoa_compass"
    title = "Direction finder (two coherent channels)"
    summary = "Bearing to a transmitter from the phase difference between two phase-locked antennas."
    tier = "research"
    needs = Needs(radio="any", freq_hz=2437e6, rate_hz=2e6, gain_db=40, channels=2, coherent=True)
    schedule = OnDemand()
    defaults = {"freq_hz": 2437e6, "rate_hz": 2e6, "spacing_m": None, "block": 1024,
                "seconds_per_fix": 1.0, "snr_db": 6.0, "min_coherence": 0.6, "calibrate": False,
                "offset_rad": None, "max_fixes": None}

    def run(self, ctx):
        r = ctx.radio
        f = float(ctx.option("freq_hz"))
        r.tune(f)
        spacing = float(ctx.option("spacing_m") or (C / f / 2))
        offset = ctx.option("offset_rad")
        if offset is None and not ctx.option("calibrate"):
            cal = ctx.store.events(self.name, "calibration", limit=20)
            mine = [e for e in cal if e["data"].get("device") == ctx.device]
            offset = mine[0]["data"]["offset_rad"] if mine else None
            if offset is None:
                ctx.log.warning("not calibrated: bearings include the receiver's own channel phase "
                                "(run once with --arg calibrate=true, transmitter straight ahead)")
                offset = 0.0
        n = int(float(ctx.option("seconds_per_fix")) * r.rate)
        cal_phases = []
        fixes = 0
        max_fixes = ctx.option("max_fixes")
        while ctx.running() and (max_fixes is None or fixes < int(max_fixes)):
            x = r.read_channels(n)
            dphi, coh, used = pair_phase(x, int(ctx.option("block")), float(ctx.option("snr_db")))
            if dphi is None or used == 0:
                if not ctx.sleep(0.1):
                    break
                continue
            if ctx.option("calibrate"):
                cal_phases.append(np.exp(1j * dphi))
                if len(cal_phases) >= 3:
                    off = float(np.angle(np.mean(cal_phases)))
                    ctx.emit("calibration", device=ctx.device, offset_rad=off, freq_hz=f,
                             spacing_m=spacing, fixes=len(cal_phases))
                    return
                continue
            if coh < float(ctx.option("min_coherence")):
                ctx.emit("unclear", freq_hz=f, coherence=round(coh, 3), blocks=used)
                continue
            theta = bearing_from_phase(wrap(dphi - float(offset)), f, spacing)
            if theta is None:
                ctx.emit("unclear", freq_hz=f, coherence=round(coh, 3), reason="phase beyond spacing")
                continue
            ctx.emit("bearing", freq_hz=f, deg=round(theta, 1), back_deg=round(180 - theta, 1),
                     coherence=round(coh, 3), blocks=used, device=ctx.device)
            fixes += 1

"""meteors (#12): count meteors by forward scatter off a distant FM station.

Pick an FM station 500-2000 km away that you normally cannot hear (its carrier frequency goes in
`carrier_hz`; a channel that is quiet locally works best). When a meteor's ionized trail passes,
it reflects the carrier for a fraction of a second to a few seconds. This app measures carrier
power in 50 ms frames, cleans the series with wavelet shrinkage, and logs each ping.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Daily, Needs, register
from ..dsp import channelize, robust_noise, segments_above
from ..dsp.wavelets import denoise

OFFSET_HZ = 50_000                     # tune beside the carrier to dodge the DC spike


def find_pings(power_db: np.ndarray, frame_s: float, k_sigma: float = 5.0,
               min_s: float = 0.1, max_s: float = 30.0, min_db: float = 3.0) -> list[dict]:
    """Detect pings in a carrier-power series (dB per frame).

    Noise statistics come from the raw series (denoising would shrink them toward zero); the
    wavelet-denoised series is what gets thresholded, at least `min_db` above the floor.
    """
    if len(power_db) < 16:
        return []
    med, sigma = robust_noise(power_db)
    clean = denoise(power_db, "haar")
    runs = segments_above(clean > med + max(k_sigma * sigma, min_db),
                          min_len=max(1, int(min_s / frame_s)), max_gap=1)
    out = []
    for a, b in runs:
        dur = (b - a) * frame_s
        if dur <= max_s:
            out.append({"start_s": round(a * frame_s, 2), "duration_s": round(dur, 2),
                        "peak_db_above_noise": round(float(np.max(clean[a:b]) - med), 1)})
    return out


@register
class Meteors(App):
    name = "meteors"
    title = "Meteor counter"
    summary = "Logs meteor pings (forward scatter of a distant FM carrier), hourly rates included."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=250_000, gain_db=49.6)
    schedule = Daily(times=["22:00"], duration_s=8 * 3600)
    defaults = {"carrier_hz": None, "frame_s": 0.05, "chunk_s": 20, "k_sigma": 5.0,
                "channel_hz": 2_000}

    def run(self, ctx):
        carrier = ctx.option("carrier_hz")
        if not carrier:
            raise RuntimeError("set apps.meteors.carrier_hz to a distant FM station's frequency")
        r = ctx.radio
        r.tune(carrier - OFFSET_HZ)
        frame = int(ctx.option("frame_s") * ctx.option("channel_hz"))
        hour_start, hour_count = time.time(), 0
        while ctx.running():
            dur = min(ctx.option("chunk_s"), ctx.remaining(ctx.option("chunk_s")))
            if dur < 1.0:
                break
            t0 = time.time()
            iq = r.capture(dur)
            ch, fs = channelize(iq, r.rate, OFFSET_HZ, ctx.option("channel_hz"))
            n = (len(ch) // frame) * frame
            if n < 16 * frame:
                continue
            power = 10 * np.log10(np.mean(np.abs(ch[:n].reshape(-1, frame)) ** 2, axis=1) + 1e-20)
            for ping in find_pings(power, frame / fs, ctx.option("k_sigma")):
                hour_count += 1
                ctx.emit("ping", ts_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                      time.gmtime(t0 + ping["start_s"])),
                         carrier_hz=carrier, **ping)
            if time.time() - hour_start >= 3600:
                ctx.emit("hourly", pings=hour_count,
                         hour_utc=time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(hour_start)))
                hour_start, hour_count = time.time(), 0
        if hour_count:
            ctx.emit("hourly", pings=hour_count, partial=True,
                     hour_utc=time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(hour_start)))

"""phone_audit (#5): watch your own phone's cellular uplink bursts.

Put the phone next to the antenna (everything else far away), start this app, and use the phone
normally, or leave it idle overnight. The app hops across LTE low-band *uplink* ranges, measures
1 ms power frames, and logs bursts that rise well above the floor. Add markers (`--arg
mark="opened maps"`) to line bursts up with what you were doing; the agent can then answer
"how often does my phone transmit while I'm asleep?".

Receive-only, energy-detection only: no decoding, and it only makes sense for your own phone.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp import frame_power_db, robust_noise, segments_above

# US LTE low-band uplink ranges (MHz). Edit `bands_mhz` for your carrier/region.
UPLINK_BANDS = {"B12/B17": (699.0, 716.0), "B13": (777.0, 787.0), "B14": (788.0, 798.0),
                "B5": (824.0, 849.0), "B71": (663.0, 698.0)}


@register
class PhoneAudit(App):
    name = "phone_audit"
    title = "Phone RF audit"
    summary = "Logs your phone's LTE uplink bursts (energy only) with optional activity markers."
    tier = "project"
    needs = Needs(radio="any", rate_hz=2.4e6, gain_db=20.7)
    schedule = OnDemand()
    defaults = {"bands_mhz": UPLINK_BANDS, "dwell_s": 0.5, "minutes": 30, "k_sigma": 6.0}

    def run(self, ctx):
        if ctx.args.get("mark"):
            ctx.emit("marker", note=ctx.args["mark"])
        r = ctx.radio
        end = time.time() + 60 * float(ctx.option("minutes"))
        hops = []
        for name, (lo, hi) in ctx.option("bands_mhz").items():
            f = lo * 1e6 + 1.0e6
            while f - 1.0e6 < hi * 1e6:
                hops.append((name, f))
                f += 2.0e6
        stats: dict[str, dict] = {}
        minute_start = time.time()
        while ctx.running() and time.time() < end:
            for band, center in hops:
                r.tune(center)
                iq = r.read(int(ctx.option("dwell_s") * r.rate), discard=int(0.01 * r.rate))
                p = frame_power_db(iq, int(r.rate * 1e-3))           # 1 ms frames
                med, sigma = robust_noise(p)
                s = stats.setdefault(band, {"bursts": 0, "airtime_ms": 0, "listened_ms": 0, "peak_db": 0.0})
                s["listened_ms"] += len(p)
                for a, b in segments_above(p > med + ctx.option("k_sigma") * max(sigma, 0.5), max_gap=2):
                    s["bursts"] += 1
                    s["airtime_ms"] += int(b - a)
                    s["peak_db"] = max(s["peak_db"], round(float(p[a:b].max() - med), 1))
            if time.time() - minute_start >= 60:
                # Duty cycle = share of listening time the phone was transmitting in that band.
                for s in stats.values():
                    s["duty_cycle"] = round(s["airtime_ms"] / max(s["listened_ms"], 1), 4)
                ctx.emit("minute", bands=stats, active=any(s["bursts"] for s in stats.values()))
                stats, minute_start = {}, time.time()

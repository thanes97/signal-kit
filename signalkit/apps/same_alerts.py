"""same_alerts (#18): offline emergency alerts from NOAA Weather Radio.

Finds the strongest of the seven NWR channels once (cached), then listens in windows, FM-demods,
and decodes SAME headers natively (signalkit.dsp.same). Alerts arrive as `alert` events with the
event name, counties (FIPS codes) and duration, so the agent can ping you even if the internet
is down. Alerts are short bursts: for zero misses, give this app a dedicated third dongle
(radio = "C" in the config) and a Continuous schedule.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp import channelize, fm_demod
from ..dsp.same import decode

NWR_CHANNELS = [162.400e6, 162.425e6, 162.450e6, 162.475e6, 162.500e6, 162.525e6, 162.550e6]
AUDIO_RATE = 25_000
OFFSET = 100_000


@register
class SameAlerts(App):
    name = "same_alerts"
    title = "Offline emergency alerts"
    summary = "Decodes NOAA Weather Radio SAME alert headers natively; emits alert events."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=1.0e6, gain_db=40.2)
    schedule = Every(minutes=5, duration_s=90)
    defaults = {"channel_hz": None, "chunk_s": 10, "fips_filter": []}

    def run(self, ctx):
        r = ctx.radio
        chan = ctx.option("channel_hz") or self._cached_channel(ctx) or self._pick_channel(ctx)
        r.tune(chan - OFFSET)
        seen = {e["data"].get("raw") for e in ctx.store.events("same_alerts", "alert", time.time() - 3600)}
        while ctx.running():
            dur = min(ctx.option("chunk_s"), ctx.remaining(ctx.option("chunk_s")))
            if dur < 1.0:
                break
            iq = r.capture(dur)
            ch, fs = channelize(iq, r.rate, OFFSET, AUDIO_RATE)
            audio = fm_demod(ch)
            for msg in decode(audio, fs):
                if msg.raw in seen:
                    continue
                seen.add(msg.raw)
                fips = ctx.option("fips_filter")
                if msg.event == "EOM":
                    ctx.emit("end_of_message", channel_hz=chan)
                elif not fips or set(fips) & ({l[1:] for l in msg.locations} | set(msg.locations)):
                    ctx.emit("alert", channel_hz=chan, **msg.as_dict())

    def _cached_channel(self, ctx):
        ev = ctx.store.events("same_alerts", "channel", limit=1)
        return ev[0]["data"]["channel_hz"] if ev else None

    def _pick_channel(self, ctx):
        r = ctx.radio
        r.tune(162.475e6)                                            # all 7 channels in one capture
        iq = r.capture(1.0)
        scores = {}
        for c in NWR_CHANNELS:
            ch, _ = channelize(iq, r.rate, c - 162.475e6, AUDIO_RATE)
            scores[c] = float(10 * np.log10(np.mean(np.abs(ch) ** 2) + 1e-20))
        best = max(scores, key=scores.get)
        ctx.emit("channel", channel_hz=best, power_db={f"{k / 1e6:.3f}": round(v, 1) for k, v in scores.items()})
        return best

"""rds_playlist (#20): a city-wide playlist from FM stations' RDS text.

Sweeps 88-108 MHz through the high-level Radio to find stations, then for each one captures IQ,
FM-demodulates to the multiplex (MPX) signal at 171 kHz, and pipes it into `redsea`, which decodes
RDS. Station names (PS) and RadioText ("Artist - Title" on most stations) become events.
"""
from __future__ import annotations

import json
import subprocess
import time

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp import channelize, fm_demod
from ._common import require_programs

MPX_RATE = 171_000


def find_stations(freqs, power_db, min_excess_db=15.0, spacing_hz=200_000) -> list[float]:
    """Strongest peaks on the 100 kHz FM raster, at least `spacing_hz` apart."""
    floor = np.median(power_db)
    raster = np.arange(87.9e6, 108.0e6 + 1, 100_000)
    levels = np.array([power_db[np.argmin(np.abs(freqs - f))] for f in raster])
    order = np.argsort(-levels)
    chosen = []
    for i in order:
        if levels[i] - floor < min_excess_db:
            break
        if all(abs(raster[i] - c) >= spacing_hz for c in chosen):
            chosen.append(float(raster[i]))
    return sorted(chosen)


@register
class RdsPlaylist(App):
    name = "rds_playlist"
    title = "City-wide playlist"
    summary = "Finds FM stations, decodes RDS with redsea, logs station names and now-playing text."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=1.026e6, gain_db=20.7)
    schedule = Every(minutes=60, duration_s=900)
    requires = ["redsea"]
    defaults = {"stations_hz": [], "listen_s": 25, "max_stations": 20}

    def run(self, ctx):
        require_programs("redsea")
        r = ctx.radio
        stations = [float(s) for s in ctx.option("stations_hz")]
        if not stations:
            f, p = r.sweep(88e6, 108e6, bin_hz=25_000)
            stations = find_stations(f, p)[: ctx.option("max_stations")]
            ctx.emit("stations", stations_mhz=[round(s / 1e6, 1) for s in stations])
        last = {e["data"].get("freq_mhz"): e["data"].get("radiotext")
                for e in reversed(ctx.store.events("rds_playlist", "now_playing", time.time() - 6 * 3600))}
        for st in stations:
            if not ctx.running():
                break
            info = self._listen(ctx, st)
            if not info:
                continue
            key = round(st / 1e6, 1)
            if info.get("radiotext") and info["radiotext"] != last.get(key):
                ctx.emit("now_playing", freq_mhz=key, **info)
            elif not info.get("radiotext"):
                ctx.emit("station", freq_mhz=key, **info)

    def _listen(self, ctx, freq) -> dict:
        r = ctx.radio
        r.tune(freq + 250_000)
        iq = r.capture(ctx.option("listen_s"))
        ch, fs = channelize(iq, r.rate, -250_000, MPX_RATE)            # 1.026e6 / 6 = 171 kHz
        mpx = fm_demod(ch)
        pcm = np.clip(mpx / np.pi * 32767 * 0.9, -32768, 32767).astype("<i2").tobytes()
        out = subprocess.run(["redsea", "-r", str(int(fs))], input=pcm, capture_output=True,
                             timeout=120)
        info: dict = {}
        for line in out.stdout.decode(errors="replace").splitlines():
            try:
                g = json.loads(line)
            except json.JSONDecodeError:
                continue
            for k_src, k_dst in (("ps", "station_name"), ("radiotext", "radiotext"),
                                 ("prog_type", "program_type"), ("pi", "pi")):
                if g.get(k_src):
                    info[k_dst] = g[k_src].strip() if isinstance(g[k_src], str) else g[k_src]
        return info

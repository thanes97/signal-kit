"""meteor_m (#14): photos of Earth from Russia's Meteor-M weather satellites.

Predicts passes with skyfield (Celestrak weather TLEs), records IQ around 137.9 MHz during each
pass above `min_elevation_deg`, then hands the recording to SatDump for LRPT decoding into images.
Needs a V-dipole (two 53 cm arms at 120 degrees, horizontal) or a QFH antenna; the kit's dipole
can do it in V-dipole configuration.
"""
from __future__ import annotations

import datetime as dt
import glob
import subprocess
import time

from ..core import App, Needs, Windows, register
from ._common import format_cmd, have

WEATHER_TLE_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle"


def predict_passes(now: dt.datetime, cfg: dict):
    """Windows schedule: yields (rise, set) for configured satellites over the next 2 days."""
    from skyfield.api import load, wgs84

    station = cfg.get("_station", {})
    if station.get("lat") is None:
        return
    ts = load.timescale()
    sats = {s.name: s for s in load.tle_file(WEATHER_TLE_URL, filename="/tmp/signalkit-weather.tle",
                                             reload=True)}
    here = wgs84.latlon(station["lat"], station["lon"], station.get("alt_m", 0))
    windows = []
    for name in cfg.get("satellites", ["METEOR-M2 3", "METEOR-M2 4"]):
        sat = sats.get(name)
        if not sat:
            continue
        t0, t1 = ts.from_datetime(now), ts.from_datetime(now + dt.timedelta(days=2))
        times, events = sat.find_events(here, t0, t1, altitude_degrees=10.0)
        rise = None
        culminated_high = False
        for t, e in zip(times, events):
            if e == 0:
                rise = t.utc_datetime()
                culminated_high = False
            elif e == 1:
                alt = (sat - here).at(t).altaz()[0].degrees
                culminated_high = alt >= cfg.get("min_elevation_deg", 25)
            elif e == 2 and rise and culminated_high:
                windows.append((rise, t.utc_datetime()))
    yield from sorted(windows)


@register
class MeteorM(App):
    name = "meteor_m"
    title = "Photos of Earth from orbit"
    summary = "Records Meteor-M LRPT passes and decodes images with SatDump."
    tier = "project"
    needs = Needs(radio="any", freq_hz=137.9e6, rate_hz=1.024e6, gain_db=40.2)
    schedule = Windows(predict_passes)
    requires = ["skyfield", "satdump"]
    defaults = {"satellites": ["METEOR-M2 3", "METEOR-M2 4"], "min_elevation_deg": 25,
                "pipeline": "meteor_m2-x_lrpt",
                "satdump_cmd": ["satdump", "{pipeline}", "baseband", "{iq}", "{outdir}",
                                "--samplerate", "{rate}", "--baseband_format", "cu8"]}

    def run(self, ctx):
        r = ctx.radio
        seconds = ctx.remaining(float(ctx.args.get("seconds", 900)))
        stamp = time.strftime("%Y%m%d_%H%M%S")
        iq = ctx.path(stamp, "pass.cu8")
        n = r.capture_to_file(iq, seconds, fmt="cu8")
        result = {"recording": str(iq), "seconds": round(n / r.rate)}
        if have("satdump"):
            outdir = iq.parent / "decoded"
            cmd = format_cmd(ctx.option("satdump_cmd"), pipeline=ctx.option("pipeline"), iq=iq,
                             outdir=outdir, rate=int(r.rate))
            subprocess.run(cmd, capture_output=True, timeout=3600)
            result["images"] = sorted(glob.glob(f"{outdir}/**/*.png", recursive=True))
        else:
            result["note"] = "install SatDump to decode images"
        ctx.emit("pass", **result)

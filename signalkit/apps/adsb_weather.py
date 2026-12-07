"""adsb_weather (#7): ADS-B reception range as a weather instrument.

Temperature inversions bend VHF/UHF back toward the ground (tropospheric ducting), stretching
reception range. Each day this app computes hourly range percentiles from the aircraft table,
optionally fetches the low-level lapse rate from Open-Meteo (2 m vs 850 hPa temperature, free,
no key), and reports how strongly range tracks inversions over the accumulated history.
"""
from __future__ import annotations

import calendar
import json
import time
import urllib.request

import numpy as np

from ..core import App, Daily, Needs, register
from ._common import distance_bearing

OPEN_METEO = ("https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
              "&hourly=temperature_2m,temperature_850hPa&past_days=2&forecast_days=1&timezone=UTC")


def hourly_range(rows, lat, lon) -> dict[int, float]:
    """rows of (ts, lat, lon) -> {hour_epoch: 95th percentile distance km}."""
    by_hour: dict[int, list] = {}
    for ts, alat, alon in rows:
        by_hour.setdefault(int(ts // 3600) * 3600, []).append(distance_bearing(lat, lon, alat, alon)[0])
    return {h: float(np.percentile(d, 95)) for h, d in by_hour.items() if len(d) >= 10}


def fetch_inversion(lat, lon) -> dict[int, float]:
    """{hour_epoch: T850 - T2m (deg C)}; positive values mean warmer air aloft (inversion)."""
    with urllib.request.urlopen(OPEN_METEO.format(lat=lat, lon=lon), timeout=20) as r:
        h = json.load(r)["hourly"]
    out = {}
    for t, t2, t850 in zip(h["time"], h["temperature_2m"], h["temperature_850hPa"]):
        if t2 is None or t850 is None:
            continue
        out[calendar.timegm(time.strptime(t, "%Y-%m-%dT%H:%M"))] = t850 - t2
    return out


@register
class AdsbWeather(App):
    name = "adsb_weather"
    title = "ADS-B range as a weather instrument"
    summary = "Hourly reception range vs. temperature inversion strength; learns to call ducting."
    tier = "project"
    needs = Needs(radio=None)
    schedule = Daily(times=["06:10"])
    defaults = {"fetch_weather": True}

    def run(self, ctx):
        if not ctx.has_location():
            raise RuntimeError("set [station] lat/lon in the config first")
        lat, lon = ctx.station["lat"], ctx.station["lon"]
        since = time.time() - 86400
        rows = ctx.store.execute("SELECT ts, lat, lon FROM aircraft WHERE ts >= ? AND lat IS NOT NULL",
                                 (since,))
        ranges = hourly_range(rows, lat, lon)
        inv = {}
        if ctx.option("fetch_weather"):
            try:
                inv = fetch_inversion(lat, lon)
            except Exception as ex:
                ctx.log.warning("Open-Meteo fetch failed: %s", ex)
        for hour, rng in sorted(ranges.items()):
            ctx.emit("hour", hour_utc=time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(hour)),
                     range_p95_km=round(rng, 1), inversion_c=inv.get(hour))
        hist = [e["data"] for e in ctx.store.events("adsb_weather", "hour", 0, limit=24 * 365)]
        pairs = [(h["range_p95_km"], h["inversion_c"]) for h in hist if h.get("inversion_c") is not None]
        summary = {"hours_today": len(ranges), "history_hours": len(pairs)}
        if ranges:
            summary["max_range_km"] = round(max(ranges.values()), 1)
        all_ranges = np.array([h["range_p95_km"] for h in hist])
        if ranges and len(all_ranges) >= 48:
            # Today's best hour more than 2 sigma above the long-run norm: likely ducting.
            summary["ducting_hint"] = bool(max(ranges.values()) > all_ranges.mean() + 2 * all_ranges.std())
        if len(pairs) >= 48:
            r, inv_c = np.array(pairs).T
            summary["corr_range_vs_inversion"] = round(float(np.corrcoef(r, inv_c)[0, 1]), 3)
            summary["km_per_deg_inversion"] = round(float(np.polyfit(inv_c, r, 1)[0]), 2)
        ctx.emit("daily", **summary)

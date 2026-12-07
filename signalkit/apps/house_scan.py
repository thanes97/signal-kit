"""house_scan (#3): RF shadow map of the antenna's surroundings, lit by aircraft.

Aircraft report exact positions, so distance-corrected signal strength by direction shows walls,
trees and hills as weak directions. Needs a few days of `feeds` data and the station location.
"""
from __future__ import annotations

import math
import time

from ..core import App, Daily, Needs, register
from ._common import distance_bearing


def scan(rows, lat, lon, bin_deg: int = 10) -> list[dict]:
    """rows of (lat, lon, rssi) -> per-direction max range and median path-loss-corrected signal."""
    bins: dict[int, list] = {}
    for alat, alon, rssi in rows:
        d, brg = distance_bearing(lat, lon, alat, alon)
        b = bins.setdefault(int(brg // bin_deg), [0.0, []])
        b[0] = max(b[0], d)
        b[1].append(rssi + 20 * math.log10(max(d, 1)))           # undo free-space loss
    out = []
    medians = {k: sorted(v[1])[len(v[1]) // 2] for k, v in bins.items()}
    floor = min(medians.values()) if medians else 0
    for k in sorted(bins):
        out.append({"bearing_deg": (k + 0.5) * bin_deg, "max_range_km": round(bins[k][0], 1),
                    "relative_db": round(medians[k] - floor, 1), "samples": len(bins[k][1])})
    return out


def plot(result: list[dict], path, bin_deg: int) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    theta = [math.radians(r["bearing_deg"]) for r in result]
    fig, (a1, a2) = plt.subplots(1, 2, subplot_kw={"projection": "polar"}, figsize=(10, 5))
    for ax in (a1, a2):
        ax.set_theta_zero_location("N")
        ax.set_theta_direction(-1)
    a1.bar(theta, [r["max_range_km"] for r in result], width=math.radians(bin_deg))
    a1.set_title("Max range (km)")
    a2.bar(theta, [r["relative_db"] + 1 for r in result], width=math.radians(bin_deg))
    a2.set_title("Relative signal, distance-corrected (dB)\nshort bars = something solid that way")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return str(path)


@register
class HouseScan(App):
    name = "house_scan"
    title = "RF CT scan of the house, lit by airplanes"
    summary = "Polar map of range and distance-corrected signal by direction; dips are obstructions."
    tier = "weekend"
    needs = Needs(radio=None)
    schedule = Daily(times=["04:00"])
    defaults = {"days": 7, "bin_deg": 10, "min_samples": 20}

    def run(self, ctx):
        if not ctx.has_location():
            raise RuntimeError("set [station] lat/lon in the config first")
        since = time.time() - 86400 * ctx.option("days")
        rows = ctx.store.execute("SELECT lat, lon, rssi FROM aircraft WHERE ts >= ? AND "
                                 "lat IS NOT NULL AND rssi IS NOT NULL", (since,))
        bin_deg = ctx.option("bin_deg")
        result = [r for r in scan(rows, ctx.station["lat"], ctx.station["lon"], bin_deg)
                  if r["samples"] >= ctx.option("min_samples")]
        if not result:
            ctx.emit("scan", status="not enough data yet", positions=len(rows))
            return
        png = plot(result, ctx.path(time.strftime("house_scan_%Y%m%d.png")), bin_deg)
        weakest = sorted(result, key=lambda r: r["relative_db"])[:3]
        ctx.emit("scan", positions=len(rows), image=png, directions=result,
                 most_blocked=[r["bearing_deg"] for r in weakest])

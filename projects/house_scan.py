#!/usr/bin/env python3
"""house_scan.py: RF shadow map of the antenna's surroundings, using aircraft as the light source.

Aircraft report their exact positions, so received signal strength by direction (corrected for
distance) shows walls, trees and hills as dips. Let ingest/signal_ingest.py run for a few days first.

Usage:  RX_LAT=<antenna latitude> RX_LON=<antenna longitude> python3 house_scan.py
Writes house_scan.png.
"""
import math
import os
import sqlite3

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

DB_PATH = os.path.expanduser(os.environ.get("SIGNAL_DB", "~/signals.db"))
RX_LAT = float(os.environ["RX_LAT"])
RX_LON = float(os.environ["RX_LON"])
BIN_DEG = 10


def bearing_km(lat, lon):
    p1, p2, dl = math.radians(RX_LAT), math.radians(lat), math.radians(lon - RX_LON)
    brg = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                  math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360
    c = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    return brg, 6371 * math.acos(max(-1.0, min(1.0, c)))


def main():
    db = sqlite3.connect(DB_PATH)
    rows = db.execute("SELECT lat, lon, rssi FROM aircraft "
                      "WHERE lat IS NOT NULL AND rssi IS NOT NULL").fetchall()
    bins = {}
    for lat, lon, rssi in rows:
        brg, d = bearing_km(lat, lon)
        b = bins.setdefault(int(brg // BIN_DEG), [0.0, []])
        b[0] = max(b[0], d)
        b[1].append(rssi + 20 * math.log10(max(d, 1)))  # undo free-space loss

    keys = sorted(bins)
    theta = [math.radians((k + 0.5) * BIN_DEG) for k in keys]
    reach = [bins[k][0] for k in keys]
    median = [sorted(bins[k][1])[len(bins[k][1]) // 2] for k in keys]  # per direction
    clear = [m - min(median) + 1 for m in median]  # dB above the most-blocked direction

    fig, (a1, a2) = plt.subplots(1, 2, subplot_kw={"projection": "polar"}, figsize=(10, 5))
    for ax in (a1, a2):
        ax.set_theta_zero_location("N")
        ax.set_theta_direction(-1)
    a1.bar(theta, reach, width=math.radians(BIN_DEG))
    a1.set_title("Max range (km)")
    a2.bar(theta, clear, width=math.radians(BIN_DEG))
    a2.set_title("Relative signal, distance-corrected (dB)\nshort bars = something solid that way")
    fig.tight_layout()
    fig.savefig("house_scan.png", dpi=150)
    print(f"{len(rows)} positions across {len(keys)} directions -> house_scan.png")


if __name__ == "__main__":
    main()

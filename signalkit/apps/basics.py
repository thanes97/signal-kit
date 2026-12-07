"""basics (#21): helicopter alerts, lowest plane overhead, and a daily digest."""
from __future__ import annotations

import time

from ..core import App, Every, Needs, register
from ._common import distance_bearing


def latest_aircraft(store, window_s: float) -> list[dict]:
    return store.query(
        """SELECT a.hex, a.flight, a.alt_ft, a.speed_kt, a.lat, a.lon, a.category, a.rssi, a.ts
           FROM aircraft a JOIN (SELECT hex, MAX(ts) ts FROM aircraft WHERE ts >= ? GROUP BY hex) m
           ON a.hex = m.hex AND a.ts = m.ts""", (time.time() - window_s,), limit=1000)


@register
class Basics(App):
    name = "basics"
    title = "Day-one basics"
    summary = "Helicopter alerts, lowest plane overhead, and a daily digest of planes and sensors."
    tier = "weekend"
    needs = Needs(radio=None)
    schedule = Every(minutes=0.5)
    defaults = {"heli_radius_km": 8, "heli_max_alt_ft": 2000, "low_alt_ft": 3000,
                "digest_hour_local": 7}

    # Each window gets a fresh instance, so dedupe state lives in the event store.
    def run(self, ctx):
        planes = latest_aircraft(ctx.store, 60)
        here = ctx.has_location()
        for p in planes:
            if here and p["lat"] is not None:
                p["distance_km"], p["bearing_deg"] = (round(v, 1) for v in distance_bearing(
                    ctx.station["lat"], ctx.station["lon"], p["lat"], p["lon"]))
            else:
                p["distance_km"] = p["bearing_deg"] = None
        cfg = ctx.config
        recent = {e["data"].get("hex") for e in ctx.store.events("basics", "helicopter", time.time() - 3600)}
        for p in planes:
            near = p["distance_km"] is None or p["distance_km"] <= cfg["heli_radius_km"]
            low = p["alt_ft"] is not None and p["alt_ft"] <= cfg["heli_max_alt_ft"]
            if p["category"] == "A7" and near and low and p["hex"] not in recent:
                ctx.emit("helicopter", **p)
        airborne = [p for p in planes if p["alt_ft"] is not None]
        if airborne:
            lowest = min(airborne, key=lambda p: p["alt_ft"])
            seen = {e["data"].get("hex") for e in ctx.store.events("basics", "low_plane", time.time() - 900)}
            if lowest["alt_ft"] <= cfg["low_alt_ft"] and lowest["hex"] not in seen:
                ctx.emit("low_plane", **lowest)
        self._maybe_digest(ctx)

    def _maybe_digest(self, ctx):
        lt = time.localtime()
        if lt.tm_hour != ctx.config["digest_hour_local"]:
            return
        if ctx.store.events("basics", "digest", time.time() - 3600 * 20):
            return
        since = time.time() - 86400
        s = ctx.store
        n_planes = s.execute("SELECT COUNT(DISTINCT hex) FROM aircraft WHERE ts >= ?", (since,))[0][0]
        busiest = s.execute("""SELECT CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) h,
                               COUNT(DISTINCT hex) n FROM aircraft WHERE ts >= ? GROUP BY h
                               ORDER BY n DESC LIMIT 1""", (since,))
        since_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(since))
        census = s.query("""SELECT model, COUNT(DISTINCT id) devices FROM sensors WHERE ts >= ?
                            GROUP BY model ORDER BY devices DESC""", (since_iso,))
        new = s.query("""SELECT model, id FROM sensors GROUP BY model, id
                         HAVING MIN(ts) >= ?""", (since_iso,))
        temps = s.execute("""SELECT MIN(json_extract(raw,'$.temperature_C')),
                             MAX(json_extract(raw,'$.temperature_C')) FROM sensors
                             WHERE ts >= ? AND model LIKE 'Acurite%'""", (since_iso,))[0]
        ctx.emit("digest", aircraft_24h=n_planes,
                 busiest_hour_local=busiest[0][0] if busiest else None,
                 sensor_census=census, new_devices=new,
                 acurite_min_c=temps[0], acurite_max_c=temps[1],
                 helicopters_24h=len(ctx.store.events("basics", "helicopter", since)))

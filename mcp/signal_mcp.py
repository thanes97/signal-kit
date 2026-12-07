#!/usr/bin/env python3
"""signal_mcp.py: MCP server that gives an agent read-only access to the Signal Kit database.

Tools: planes_overhead, lowest_plane, helicopters, sensor_latest, sensor_census,
new_devices, sql_query. Reads the SQLite file written by ingest/signal_ingest.py.

Config (environment variables):
  SIGNAL_DB   path to the database (default ~/signals.db)
  RX_LAT      receiver latitude, decimal degrees (optional; enables distance/bearing)
  RX_LON      receiver longitude, decimal degrees
"""
import json
import math
import os
import sqlite3
import time

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

DB_PATH = os.path.expanduser(os.environ.get("SIGNAL_DB", "~/signals.db"))
RX_LAT = float(os.environ["RX_LAT"]) if os.environ.get("RX_LAT") else None
RX_LON = float(os.environ["RX_LON"]) if os.environ.get("RX_LON") else None
MAX_ROWS = 200

server = _Server(
    "signal-kit",
    instructions=(
        "Live radio feeds from two RTL-SDR receivers: aircraft overhead (ADS-B) and "
        "nearby 315/433/915 MHz sensors (rtl_433). Altitudes are feet, speeds knots, "
        "distances km. Everything is receive-only."
    ),
)


def _db():
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def _geo(lat, lon):
    """Distance (km) and bearing (deg) from the receiver, if its location is set."""
    if RX_LAT is None or RX_LON is None or lat is None or lon is None:
        return None, None
    p1, p2, dl = math.radians(RX_LAT), math.radians(lat), math.radians(lon - RX_LON)
    c = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    dist = 6371 * math.acos(max(-1.0, min(1.0, c)))
    brg = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                  math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360
    return round(dist, 1), round(brg)


def _latest_aircraft(window_s):
    """One row per aircraft: its most recent report within the window."""
    with _db() as db:
        rows = db.execute(
            """SELECT a.hex, a.flight, a.alt_ft, a.speed_kt, a.lat, a.lon, a.category, a.rssi, a.ts
               FROM aircraft a
               JOIN (SELECT hex, MAX(ts) AS ts FROM aircraft WHERE ts >= ? GROUP BY hex) m
                 ON a.hex = m.hex AND a.ts = m.ts""",
            (time.time() - window_s,),
        ).fetchall()
    out = []
    for hx, flight, alt, spd, lat, lon, cat, rssi, ts in rows:
        dist, brg = _geo(lat, lon)
        out.append({"hex": hx, "flight": flight or None, "alt_ft": alt, "speed_kt": spd,
                    "lat": lat, "lon": lon, "category": cat, "rssi_db": rssi,
                    "distance_km": dist, "bearing_deg": brg, "age_s": round(time.time() - ts)})
    return out


@server.tool()
def planes_overhead(minutes: int = 2) -> list[dict]:
    """Aircraft heard in the last `minutes`, nearest first when the receiver location is set."""
    planes = _latest_aircraft(minutes * 60)
    planes.sort(key=lambda p: (p["distance_km"] is None, p["distance_km"] or 0, p["alt_ft"] or 1e9))
    return planes[:MAX_ROWS]


@server.tool()
def lowest_plane(minutes: int = 2) -> dict | None:
    """The lowest airborne aircraft heard in the last `minutes`."""
    airborne = [p for p in _latest_aircraft(minutes * 60) if p["alt_ft"] is not None]
    return min(airborne, key=lambda p: p["alt_ft"]) if airborne else None


@server.tool()
def helicopters(minutes: int = 10) -> list[dict]:
    """Rotorcraft (ADS-B emitter category A7) heard in the last `minutes`."""
    return [p for p in _latest_aircraft(minutes * 60) if p["category"] == "A7"]


@server.tool()
def sensor_latest(model_contains: str = "", limit: int = 20) -> list[dict]:
    """Most recent rtl_433 events, optionally filtered by a substring of the device model."""
    with _db() as db:
        rows = db.execute(
            "SELECT raw FROM sensors WHERE model LIKE ? ORDER BY rowid DESC LIMIT ?",
            (f"%{model_contains}%", min(limit, MAX_ROWS)),
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


@server.tool()
def sensor_census(hours: int = 24) -> list[dict]:
    """Distinct devices heard in the last `hours`, grouped by model, with message counts."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - hours * 3600))
    with _db() as db:
        rows = db.execute(
            """SELECT model, COUNT(DISTINCT id) AS devices, COUNT(*) AS messages
               FROM sensors WHERE ts >= ? GROUP BY model ORDER BY devices DESC""",
            (since,),
        ).fetchall()
    return [{"model": m, "devices": d, "messages": n} for m, d, n in rows]


@server.tool()
def new_devices(hours: int = 24) -> list[dict]:
    """Sensor devices (model + id) first heard within the last `hours`."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - hours * 3600))
    with _db() as db:
        rows = db.execute(
            """SELECT model, id, MIN(ts) AS first_seen FROM sensors
               GROUP BY model, id HAVING first_seen >= ? ORDER BY first_seen DESC""",
            (since,),
        ).fetchall()
    return [{"model": m, "id": i, "first_seen": t} for m, i, t in rows[:MAX_ROWS]]


@server.tool()
def sql_query(sql: str) -> list[dict]:
    """Run a read-only SQL query. Tables: aircraft(ts, hex, flight, alt_ft, speed_kt, lat, lon,
    category, rssi) and sensors(ts, model, id, raw). Use json_extract(raw, '$.temperature_C') for readings."""
    with _db() as db:
        cur = db.execute(sql)
        cols = [c[0] for c in cur.description or []]
        return [dict(zip(cols, r)) for r in cur.fetchmany(MAX_ROWS)]


if __name__ == "__main__":
    server.run()

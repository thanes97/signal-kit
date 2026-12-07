"""MCP server: gives an agent the radios' feeds and the apps' results.

Read tools:  planes_overhead, lowest_plane, helicopters, sensor_latest, sensor_census,
             new_devices, list_apps, app_events, sql_query (read-only)
Action tool: run_app (no-radio apps always; radio apps only if [mcp] allow_radio_runs = true)

Launch: `signalkit-mcp` (stdio). Station location for distance/bearing comes from the config.
"""
from __future__ import annotations

import sqlite3
import time

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from .apps._common import distance_bearing
from .apps.basics import latest_aircraft
from .core import Config, Store, load_apps
from .core import run_app as _core_run_app

MAX_ROWS = 200
CFG = Config.load()

server = _Server(
    "signal-kit",
    instructions=(
        "Live data from two RTL-SDR receivers plus results of Signal Kit apps (meteor pings, "
        "weather alerts, tower transcripts, novel signals with scalogram images, GPS surveys...). "
        "Altitudes are feet, speeds knots, distances km. Everything is receive-only. Use "
        "list_apps to see what exists and app_events to read results."
    ),
)


def _store() -> Store:
    return Store(CFG.db_path, readonly=True)


def _with_geo(planes: list[dict]) -> list[dict]:
    st = CFG.station
    for p in planes:
        if st.get("lat") is not None and p.get("lat") is not None:
            d, b = distance_bearing(st["lat"], st["lon"], p["lat"], p["lon"])
            p["distance_km"], p["bearing_deg"] = round(d, 1), round(b)
        else:
            p["distance_km"] = p["bearing_deg"] = None
        p["age_s"] = round(time.time() - p.pop("ts"))
    return planes


@server.tool()
def planes_overhead(minutes: int = 2) -> list[dict]:
    """Aircraft heard in the last `minutes`, nearest first when the station location is set."""
    planes = _with_geo(latest_aircraft(_store(), minutes * 60))
    planes.sort(key=lambda p: (p["distance_km"] is None, p["distance_km"] or 0, p["alt_ft"] or 1e9))
    return planes[:MAX_ROWS]


@server.tool()
def lowest_plane(minutes: int = 2) -> dict | None:
    """The lowest airborne aircraft heard in the last `minutes`."""
    airborne = [p for p in _with_geo(latest_aircraft(_store(), minutes * 60)) if p["alt_ft"] is not None]
    return min(airborne, key=lambda p: p["alt_ft"]) if airborne else None


@server.tool()
def helicopters(minutes: int = 10) -> list[dict]:
    """Rotorcraft (ADS-B emitter category A7) heard in the last `minutes`."""
    return [p for p in _with_geo(latest_aircraft(_store(), minutes * 60)) if p["category"] == "A7"]


@server.tool()
def sensor_latest(model_contains: str = "", limit: int = 20) -> list[dict]:
    """Most recent rtl_433 sensor events, optionally filtered by a substring of the model."""
    import json
    rows = _store().execute("SELECT raw FROM sensors WHERE model LIKE ? ORDER BY rowid DESC LIMIT ?",
                            (f"%{model_contains}%", min(limit, MAX_ROWS)))
    return [json.loads(r[0]) for r in rows]


@server.tool()
def sensor_census(hours: int = 24) -> list[dict]:
    """Distinct sensor devices heard in the last `hours`, grouped by model."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - hours * 3600))
    return _store().query("""SELECT model, COUNT(DISTINCT id) AS devices, COUNT(*) AS messages
                             FROM sensors WHERE ts >= ? GROUP BY model ORDER BY devices DESC""", (since,))


@server.tool()
def new_devices(hours: int = 24) -> list[dict]:
    """Sensor devices (model + id) heard for the first time within the last `hours`."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - hours * 3600))
    return _store().query("""SELECT model, id, MIN(ts) AS first_seen FROM sensors
                             GROUP BY model, id HAVING first_seen >= ? ORDER BY first_seen DESC""",
                          (since,), limit=MAX_ROWS)


@server.tool()
def list_apps() -> list[dict]:
    """Every Signal Kit app: name, title, what it does, effort tier, radio needs, schedule."""
    return [cls().describe() for cls in load_apps().values()]


@server.tool()
def app_events(app: str = "", kind: str = "", hours: float = 24, limit: int = 50) -> list[dict]:
    """Results apps have recorded, newest first. Example: app_events('meteors', 'ping', 12).
    Events may reference files (WAV recordings, PNG scalograms/maps) by local path."""
    return _store().events(app or None, kind or None, time.time() - hours * 3600, min(limit, MAX_ROWS))


@server.tool()
def sql_query(sql: str) -> list[dict]:
    """Read-only SQL over aircraft(ts, hex, flight, alt_ft, speed_kt, lat, lon, category, rssi),
    sensors(ts, model, id, raw) and events(id, ts, app, kind, data). Use json_extract on raw/data."""
    try:
        return _store().query(sql, limit=MAX_ROWS)
    except sqlite3.OperationalError as ex:
        return [{"error": str(ex)}]


@server.tool()
def run_app(name: str, args: dict | None = None, seconds: float = 120) -> list[dict]:
    """Run an app now and return the events it produced. Radio apps briefly pause the resident
    decoders and need [mcp] allow_radio_runs = true in the config."""
    apps = load_apps()
    if name not in apps:
        return [{"error": f"unknown app {name}"}]
    if apps[name].needs.radio and not CFG.data.get("mcp", {}).get("allow_radio_runs", False):
        return [{"error": "radio apps are disabled for the agent; set [mcp] allow_radio_runs = true"}]
    store = Store(CFG.db_path)
    before = time.time()
    try:
        _run(apps[name], store, args or {}, seconds)
    except Exception as ex:
        return [{"error": f"{type(ex).__name__}: {ex}"}]
    return store.events(app=name, since=before, limit=MAX_ROWS)


def _run(app_cls, store, args, seconds):
    _core_run_app(app_cls, CFG, store, args=args, end_time=time.time() + max(5.0, min(seconds, 3600)))


def main():
    server.run()


if __name__ == "__main__":
    main()

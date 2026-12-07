#!/usr/bin/env python3
"""signal_ingest.py: merge the readsb (aircraft) and rtl_433 (sensor) feeds into one SQLite file.

Config (environment variables):
  SIGNAL_DB      output database (default ~/signals.db)
  AIRCRAFT_URL   readsb/tar1090 aircraft.json (default http://localhost/tar1090/data/aircraft.json)
  SENSOR_LOG     rtl_433 JSON-lines log (default /var/log/rtl433.jsonl)
"""
import json
import os
import sqlite3
import time
import urllib.request

DB_PATH = os.path.expanduser(os.environ.get("SIGNAL_DB", "~/signals.db"))
AIRCRAFT_URL = os.environ.get("AIRCRAFT_URL", "http://localhost/tar1090/data/aircraft.json")
SENSOR_LOG = os.environ.get("SENSOR_LOG", "/var/log/rtl433.jsonl")
POLL_S = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS aircraft(ts REAL, hex TEXT, flight TEXT, alt_ft INT,
  speed_kt REAL, lat REAL, lon REAL, category TEXT, rssi REAL);
CREATE INDEX IF NOT EXISTS aircraft_ts ON aircraft(ts);
CREATE TABLE IF NOT EXISTS sensors(ts TEXT, model TEXT, id TEXT, raw TEXT);
CREATE INDEX IF NOT EXISTS sensors_ts ON sensors(ts);
"""


def aircraft_rows(snap):
    """Turn one aircraft.json snapshot into table rows (aircraft heard in the last 10 s)."""
    rows = []
    for a in snap.get("aircraft", []):
        if a.get("seen", 99) >= 10:
            continue
        alt = a.get("alt_baro")
        rows.append((snap["now"], a.get("hex"), (a.get("flight") or "").strip(),
                     alt if isinstance(alt, int) else None,  # "ground" -> NULL
                     a.get("gs"), a.get("lat"), a.get("lon"), a.get("category"), a.get("rssi")))
    return rows


def sensor_row(line):
    """Turn one rtl_433 JSON line into a table row, or None if it isn't valid JSON."""
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        return None
    return (e.get("time"), e.get("model"), str(e.get("id")), line.strip())


def main():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    with open(SENSOR_LOG) as log:
        log.seek(0, os.SEEK_END)  # only new events
        while True:
            try:
                with urllib.request.urlopen(AIRCRAFT_URL, timeout=5) as r:
                    db.executemany("INSERT INTO aircraft VALUES (?,?,?,?,?,?,?,?,?)",
                                   aircraft_rows(json.load(r)))
            except Exception as ex:  # keep the sensor feed alive if readsb hiccups
                print("aircraft poll failed:", ex, flush=True)
            rows = [r for r in map(sensor_row, log.readlines()) if r]
            db.executemany("INSERT INTO sensors VALUES (?,?,?,?)", rows)
            db.commit()
            time.sleep(POLL_S)


if __name__ == "__main__":
    main()

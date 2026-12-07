"""SQLite store shared by every app and the MCP server.

Tables
  aircraft(ts, hex, flight, alt_ft, speed_kt, lat, lon, category, rssi)   ADS-B positions
  sensors(ts, model, id, raw)                                             rtl_433 events
  events(id, ts, app, kind, data)                                         everything apps emit
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

# Rollback journal (not WAL) so non-root readers such as the MCP server can open the file read-only.
SCHEMA = """
CREATE TABLE IF NOT EXISTS aircraft(ts REAL, hex TEXT, flight TEXT, alt_ft INT,
  speed_kt REAL, lat REAL, lon REAL, category TEXT, rssi REAL);
CREATE INDEX IF NOT EXISTS aircraft_ts ON aircraft(ts);
CREATE INDEX IF NOT EXISTS aircraft_hex ON aircraft(hex, ts);
CREATE TABLE IF NOT EXISTS sensors(ts TEXT, model TEXT, id TEXT, raw TEXT);
CREATE INDEX IF NOT EXISTS sensors_ts ON sensors(ts);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, app TEXT, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_app ON events(app, kind, ts);
"""


class Store:
    def __init__(self, path: str | Path, readonly: bool = False):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()
        if readonly:
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            self.db.executescript(SCHEMA)

    def execute(self, sql: str, params=()) -> list[tuple]:
        with self._lock:
            cur = self.db.execute(sql, params)
            rows = cur.fetchall()
            self.db.commit()
            return rows

    def executemany(self, sql: str, rows) -> None:
        with self._lock:
            self.db.executemany(sql, rows)
            self.db.commit()

    def query(self, sql: str, params=(), limit: int = 500) -> list[dict]:
        with self._lock:
            cur = self.db.execute(sql, params)
            cols = [c[0] for c in cur.description or []]
            return [dict(zip(cols, r)) for r in cur.fetchmany(limit)]

    # ---------------------------------------------------------------- events
    def add_event(self, app: str, kind: str, data: dict, ts: float | None = None) -> int:
        with self._lock:
            cur = self.db.execute("INSERT INTO events(ts, app, kind, data) VALUES (?,?,?,?)",
                                  (ts or time.time(), app, kind, json.dumps(data, default=str)))
            self.db.commit()
            return cur.lastrowid

    def events(self, app: str | None = None, kind: str | None = None, since: float = 0,
               limit: int = 200) -> list[dict]:
        sql, params = "SELECT id, ts, app, kind, data FROM events WHERE ts >= ?", [since]
        if app:
            sql += " AND app = ?"; params.append(app)
        if kind:
            sql += " AND kind = ?"; params.append(kind)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        return [{"id": i, "ts": t, "app": a, "kind": k, "data": json.loads(d)}
                for i, t, a, k, d in self.execute(sql, params)]

    def close(self) -> None:
        self.db.close()

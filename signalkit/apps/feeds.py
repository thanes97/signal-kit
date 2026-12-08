"""feeds: copy the resident decoders' output (readsb aircraft, rtl_433 sensors) into the store."""
from __future__ import annotations

import json
import threading
import urllib.request

from ..core import App, Continuous, Needs, register
from ._common import tail_lines


def aircraft_rows(snap: dict, max_seen_s: float = 10) -> list[tuple]:
    rows = []
    for a in snap.get("aircraft", []):
        if a.get("seen", 99) >= max_seen_s:
            continue
        alt = a.get("alt_baro")
        rows.append((snap["now"], a.get("hex"), (a.get("flight") or "").strip(),
                     alt if isinstance(alt, int) else None,     # "ground" -> NULL
                     a.get("gs"), a.get("lat"), a.get("lon"), a.get("category"), a.get("rssi")))
    return rows


def sensor_row(line: str) -> tuple | None:
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(e, dict):
        return None
    return (e.get("time"), e.get("model"), str(e.get("id")), line.strip())


@register
class Feeds(App):
    name = "feeds"
    title = "Core feeds"
    summary = "Aircraft from readsb and sensor events from rtl_433 into signals.db, every 5 s."
    tier = "weekend"
    needs = Needs(radio=None)
    schedule = Continuous()
    defaults = {"aircraft_url": "http://localhost/tar1090/data/aircraft.json",
                "sensor_log": "/var/log/rtl433.jsonl", "poll_s": 5}

    def run(self, ctx):
        t = threading.Thread(target=self._sensors, args=(ctx,), daemon=True)
        t.start()
        if not ctx.config["aircraft_url"]:                # no readsb on this station
            t.join()
            return
        while ctx.running():
            try:
                with urllib.request.urlopen(ctx.config["aircraft_url"], timeout=5) as r:
                    rows = aircraft_rows(json.load(r))
                ctx.store.executemany("INSERT INTO aircraft VALUES (?,?,?,?,?,?,?,?,?)", rows)
            except Exception as ex:
                ctx.log.debug("aircraft poll failed: %s", ex)
            if not ctx.sleep(ctx.config["poll_s"]):
                break
        t.join(timeout=5)

    def _sensors(self, ctx):
        for line in tail_lines(ctx.config["sensor_log"], ctx):
            row = sensor_row(line)
            if row:
                ctx.store.execute("INSERT INTO sensors VALUES (?,?,?,?)", row)

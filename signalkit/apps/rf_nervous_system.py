"""rf_nervous_system: one story from every sensor in the house.

Each Signal Kit app sees one slice of the radio world: rtl_433 hears door contacts and weather
stations, wifi_csi feels people move, tx_fingerprint recognises your phone arriving,
appliance_radar notices the microwave, sferics hears lightning. This app reads all of their
events (plus raw rtl_433 sensor rows) and fuses them into *episodes*: short, time-stamped stories
an agent can quote ("18:42: Tom's phone arrived, the garage door sensor fired 20 s later, and
motion started in the living room: Tom is home").

Rules are data, so they can live in the config. A rule fires when, inside `window_s`, every
matcher in `all` is satisfied, at least one in `any` is (if `any` is given), and no matcher in
`none` occurred. A matcher picks observations by `app` and `kind` (an rtl_433 row has app
"rtl_433" and kind = its model), optionally `where` (field equals value, or is in a list) and
`has` (field exists). Narratives are format strings over the matched observations' fields,
using `{label}`, `{appliance}`, `{breathing_bpm}` and so on; missing fields become "?".

Episodes are emitted as events, so the agent reads them with the `app_events` MCP tool.
"""
from __future__ import annotations

import json
import string
import time
from dataclasses import dataclass, field

from ..core import App, Continuous, Needs, register

DOOR_KEYS = ["closed", "contact_open", "opened", "door", "state", "event"]

DEFAULT_RULES = [
    {"name": "arrival", "window_s": 300, "cooldown_s": 900,
     "all": [{"app": "tx_fingerprint", "kind": "arrived"}],
     "any": [{"app": "rtl_433", "has": DOOR_KEYS},
             {"app": "wifi_csi", "kind": "environment_change"},
             {"app": "wifi_csi", "kind": "presence", "where": {"state": "moving"}},
             {"app": "motion", "kind": "activity_start"}],
     "narrative": "{label} arrived home (door or movement within minutes of their device appearing)"},
    {"name": "departure", "window_s": 1200, "cooldown_s": 1800,
     "all": [{"app": "tx_fingerprint", "kind": "left"}],
     "any": [{"app": "rtl_433", "has": DOOR_KEYS},
             {"app": "wifi_csi", "kind": "presence", "where": {"state": "empty_or_still"}}],
     "narrative": "{label} seems to have left"},
    {"name": "someone_home_unrecognised", "window_s": 300, "cooldown_s": 1800,
     "all": [{"app": "rtl_433", "has": DOOR_KEYS},
             {"app": "wifi_csi", "kind": "presence", "where": {"state": "moving"}}],
     "none": [{"app": "tx_fingerprint", "kind": "arrived"}, {"app": "tx_fingerprint", "kind": "seen"}],
     "narrative": "A door opened and someone is moving, but no enrolled device is around"},
    {"name": "cooking", "window_s": 120, "cooldown_s": 600,
     "all": [{"app": "appliance_radar", "kind": "on", "where": {"appliance": "microwave_oven"}}],
     "narrative": "The microwave is running"},
    {"name": "cooking_done", "window_s": 60, "cooldown_s": 300,
     "all": [{"app": "appliance_radar", "kind": "off", "where": {"appliance": "microwave_oven"}}],
     "narrative": "The microwave stopped after {duration_s} s"},
    {"name": "resting", "window_s": 600, "cooldown_s": 3600,
     "all": [{"app": "wifi_csi", "kind": "activity", "where": {"activity": "still"}, "has": ["breathing_bpm"]}],
     "narrative": "Someone is resting near the sensor (breathing about {breathing_bpm} per minute)"},
    {"name": "storm", "window_s": 600, "cooldown_s": 3600,
     "all": [{"app": "sferics", "kind": "storm"}],
     "narrative": "Lightning activity nearby ({per_min} crashes per minute)"},
    {"name": "solar_flare", "window_s": 1800, "cooldown_s": 3600,
     "all": [{"app": "flare_watch", "kind": "fadeout", "where": {"confirmed": True}}],
     "narrative": "A solar flare just faded out shortwave signals"},
    {"name": "airwaves_jammed", "window_s": 3600, "cooldown_s": 21600,
     "all": [{"app": "wifi_weather", "kind": "report"}],
     "narrative": "Wi-Fi weather: channel {busiest} is the busiest; best 2.4 GHz channel is {recommend_24}"},
]


@dataclass
class Obs:
    t: float
    app: str
    kind: str
    data: dict = field(default_factory=dict)
    id: str = ""


def _match(m: dict, o: Obs) -> bool:
    if m.get("app") and m["app"] != o.app:
        return False
    if m.get("kind") and m["kind"] != o.kind:
        return False
    for k, v in (m.get("where") or {}).items():
        val = o.data.get(k)
        if isinstance(v, list):
            if val not in v:
                return False
        elif val != v:
            return False
    has = m.get("has")
    if has:
        keys = has if isinstance(has, list) else [has]
        if not any(o.data.get(k) not in (None, "") for k in keys):
            return False
    return True


class _Fmt(string.Formatter):
    def get_value(self, key, args, kwargs):
        v = kwargs.get(key)
        return "?" if v is None else v


def evaluate(rules: list[dict], obs: list[Obs], now: float, last_fired: dict[str, float]) -> list[dict]:
    """Episodes from the observations, newest evidence first. Pure function (tests use it)."""
    episodes = []
    obs = sorted(obs, key=lambda o: o.t)
    for r in rules:
        name = r["name"]
        if now - last_fired.get(name, -1e18) < r.get("cooldown_s", 0):
            continue
        w = r.get("window_s", 300)
        # Anchor on each observation of the first `all` matcher, newest first.
        anchors = [o for o in obs if r.get("all") and _match(r["all"][0], o)]
        for a in reversed(anchors):
            if a.t <= last_fired.get(name, -1e18):
                break
            lo, hi = a.t - w, a.t + w
            span = [o for o in obs if lo <= o.t <= hi]
            ev = [a]
            ok = True
            for m in r["all"][1:]:
                hit = [o for o in span if _match(m, o)]
                if not hit:
                    ok = False
                    break
                ev.append(min(hit, key=lambda o: abs(o.t - a.t)))
            if ok and r.get("any"):
                hit = [o for o in span if any(_match(m, o) for m in r["any"])]
                if not hit:
                    ok = False
                else:
                    ev.append(min(hit, key=lambda o: abs(o.t - a.t)))
            if ok and r.get("none"):
                if any(_match(m, o) for m in r["none"] for o in span):
                    ok = False
            if not ok:
                continue
            fields: dict = {}
            for o in reversed(ev):
                fields.update({k: v for k, v in o.data.items() if not isinstance(v, (dict, list))})
            bz = a.data.get("busiest")
            if isinstance(bz, dict):
                fields["busiest"] = f"{bz.get('band')} GHz ch {bz.get('channel')} ({bz.get('airtime_pct')} %)"
            text = _Fmt().format(r["narrative"], **fields)
            episodes.append({"rule": name, "t": a.t, "narrative": text,
                             "evidence": [{"app": o.app, "kind": o.kind, "t": round(o.t, 1), "id": o.id}
                                          for o in sorted(ev, key=lambda o: o.t)],
                             "span_s": round(max(o.t for o in ev) - min(o.t for o in ev), 1)})
            last_fired[name] = a.t
            break
    return episodes


def sensor_obs(rows: list[dict]) -> list[Obs]:
    out = []
    for r in rows:
        try:
            raw = json.loads(r["raw"])
        except (TypeError, ValueError):
            continue
        t = r.get("rowts") or raw.get("_t")
        out.append(Obs(float(t), "rtl_433", raw.get("model") or r.get("model") or "?", raw,
                       f"sensor:{r.get('rowid')}"))
    return out


@register
class RfNervousSystem(App):
    name = "rf_nervous_system"
    title = "RF nervous system (cross-sensor episodes)"
    summary = "Fuses events from every app and rtl_433 sensors into time-stamped household episodes (arrivals, cooking, rest, storms) for the agent."
    tier = "research"
    needs = Needs(radio=None)
    schedule = Continuous()
    defaults = {"poll_s": 30, "lookback_s": 3600, "rules": None, "extra_rules": [], "once": False}

    def run(self, ctx):
        rules = ctx.option("rules") or DEFAULT_RULES
        rules = list(rules) + list(ctx.option("extra_rules") or [])
        last_fired: dict[str, float] = {}
        for e in ctx.store.events(self.name, "episode", limit=500):
            r = e["data"].get("rule")
            last_fired[r] = max(last_fired.get(r, 0), e["data"].get("t", e["ts"]))
        while True:
            now = time.time()
            obs = self.observations(ctx, now - float(ctx.option("lookback_s")))
            for ep in evaluate(rules, obs, now, last_fired):
                ctx.emit("episode", **ep)
            if ctx.option("once") or not ctx.sleep(ctx.option("poll_s")):
                break

    def observations(self, ctx, since: float) -> list[Obs]:
        obs = [Obs(e["ts"], e["app"], e["kind"], e["data"] if isinstance(e["data"], dict) else {}, f"event:{e['id']}")
               for e in ctx.store.events(since=since, limit=5000) if e["app"] != self.name]
        rows = ctx.store.query("SELECT rowid, ts, model, raw FROM sensors ORDER BY rowid DESC", limit=2000)
        for r in rows:
            r["rowts"] = _sensor_time(r["ts"])
        obs += [o for o in sensor_obs(rows) if o.t >= since]
        return obs


def _sensor_time(ts) -> float:
    """rtl_433 'time' strings ("2026-12-07 18:42:03") as local time, or epoch numbers."""
    if ts is None:
        return 0.0
    try:
        return float(ts)
    except (TypeError, ValueError):
        pass
    try:
        return time.mktime(time.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0.0

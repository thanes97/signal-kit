"""flare_watch: catch solar flares by the shortwave fadeouts they cause, checked against GOES.

A flare's X-rays ionize the ionosphere's D layer on the sunlit side of Earth within minutes.
The D layer absorbs HF, lower frequencies worst, so distant carriers sag or vanish together:
a sudden ionospheric disturbance / shortwave fadeout (SWF). Onset takes a minute or a few,
recovery takes tens of minutes.

Each cycle the app measures the carrier power of a few always-on stations (WWV 5/10/15 MHz and
CHU 7.85 MHz by default; add strong broadcasters you hear) and logs it to a daily CSV. A
fadeout is a drop of `drop_db` or more below the recent quiet baseline, reached quickly, held for
at least `min_duration_s`. Fadeouts starting within 5 minutes of each other on different
frequencies are one event. Each event is checked against NOAA SWPC's live GOES X-ray flux
(0.1-0.8 nm channel): a flare class C or above near the onset confirms it. GOES flares of class
M or above that produced no fadeout are logged too (night side, or a quiet path).

Direct sampling has no RF gain stage, so carrier power in dBFS is directly comparable across
the day. Runs in daylight only (sun above `min_sun_deg` at the station).
"""
from __future__ import annotations

import csv
import datetime as dt
import time

import numpy as np

from ..core import App, Needs, Windows, register
from ..dsp.hf import daylight_spans
from ._hf import fetch_goes, flare_class, goes_long_channel, measure_carrier


def detect_fadeouts(t: np.ndarray, level_db: np.ndarray, baseline_s: float = 1800,
                    drop_db: float = 6.0, min_duration_s: float = 120, onset_s: float = 600,
                    recover_db: float = 3.0, min_baseline_pts: int = 5) -> list[dict]:
    """Fadeouts in one carrier's level series. The baseline is the median of quiet (non-faded)
    samples in the previous `baseline_s`, so a long fade cannot drag its own baseline down."""
    t = np.asarray(t, float)
    lv = np.asarray(level_db, float)
    if len(lv) >= 3:                                   # 3-point median: kill single-sample glitches
        pad = np.concatenate([lv[:1], lv, lv[-1:]])
        lv = np.median(np.stack([pad[:-2], pad[1:-1], pad[2:]]), axis=0)
    quiet_t, quiet_v = [], []
    events, cur = [], None
    last_quiet_t = None
    for ti, vi in zip(t, lv):
        m = [v for qt, v in zip(quiet_t, quiet_v) if ti - baseline_s <= qt < ti]
        base = float(np.median(m)) if len(m) >= min_baseline_pts else None
        drop = (base - vi) if base is not None else 0.0
        if cur is None:
            if base is not None and drop >= drop_db and last_quiet_t is not None \
                    and ti - last_quiet_t <= onset_s:
                cur = {"start": ti, "baseline_db": base, "max_drop_db": drop, "end": None,
                       "onset_s": ti - last_quiet_t, "min_level_db": vi}
            elif drop < recover_db:
                quiet_t.append(ti); quiet_v.append(vi); last_quiet_t = ti
        else:
            if drop > cur["max_drop_db"]:
                cur["max_drop_db"], cur["min_level_db"] = drop, vi
            if drop < recover_db:
                cur["end"] = ti
                if cur["end"] - cur["start"] >= min_duration_s:
                    events.append(cur)
                cur = None
                quiet_t.append(ti); quiet_v.append(vi); last_quiet_t = ti
    if cur is not None and t[-1] - cur["start"] >= min_duration_s:
        cur["ongoing"] = True
        events.append(cur)
    for e in events:
        e["max_drop_db"] = round(float(e["max_drop_db"]), 1)
        e["baseline_db"] = round(float(e["baseline_db"]), 1)
        e.setdefault("ongoing", False)
    return events


def cluster(per_freq: dict[float, list[dict]], window_s: float = 300) -> list[dict]:
    """Merge fadeouts whose onsets fall within `window_s` across frequencies."""
    flat = sorted(((e["start"], f, e) for f, evs in per_freq.items() for e in evs), key=lambda x: x[0])
    out: list[dict] = []
    for start, f, e in flat:
        if out and start - out[-1]["start"] <= window_s:
            out[-1]["freqs"][f"{f / 1e6:g}MHz"] = e["max_drop_db"]
            out[-1]["ongoing"] = out[-1]["ongoing"] or e["ongoing"]
            if e["end"]:
                out[-1]["end"] = max(out[-1]["end"] or 0, e["end"])
        else:
            out.append({"start": start, "end": e["end"], "ongoing": e["ongoing"],
                        "freqs": {f"{f / 1e6:g}MHz": e["max_drop_db"]}})
    return out


def goes_match(ts: np.ndarray, flux: np.ndarray, t0: float, before_s: float = 1200,
               after_s: float = 600) -> dict | None:
    m = (ts >= t0 - before_s) & (ts <= t0 + after_s)
    if not m.any():
        return None
    i = int(np.argmax(np.where(m, flux, -1)))
    return {"peak_flux_wm2": float(flux[i]), "class": flare_class(float(flux[i])),
            "peak_time": dt.datetime.fromtimestamp(ts[i], dt.timezone.utc).isoformat()}


def _daylight(now: dt.datetime, cfg: dict):
    st = cfg.get("_station", {})
    lat, lon = st.get("lat"), st.get("lon")
    if lat is None:                       # no location: assume North American daytime
        day = now.date()
        for k in range(3):
            s = dt.datetime.combine(day + dt.timedelta(days=k), dt.time(16, 0), dt.timezone.utc)
            yield max(s, now), s + dt.timedelta(hours=9)
        return
    for a, b in daylight_spans(lat, lon, now.timestamp(), hours=72,
                               min_elev_deg=cfg.get("min_sun_deg", 5.0)):
        yield (dt.datetime.fromtimestamp(a, dt.timezone.utc), dt.datetime.fromtimestamp(b, dt.timezone.utc))


@register
class FlareWatch(App):
    name = "flare_watch"
    title = "Solar flare detector (shortwave fadeouts)"
    summary = "Logs HF carrier strength through the day; flags sudden fadeouts and confirms them with GOES X-ray flux."
    tier = "research"
    needs = Needs(radio="any", rate_hz=250_000, direct_sampling=2, band="hf")
    schedule = Windows(fn=_daylight)
    defaults = {"targets_hz": [5e6, 7.85e6, 10e6, 15e6], "capture_s": 2.0, "cycle_s": 30,
                "check_s": 300, "drop_db": 6.0, "min_duration_s": 120, "min_sun_deg": 5.0,
                "goes_url": None, "goes_poll_s": 300, "alert_class": "M", "max_cycles": None}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        targets = [float(f) for f in ctx.option("targets_hz")]
        series = self._load_today(ctx, targets)
        reported = {round(e["data"]["start"]) for e in ctx.store.events(self.name, "fadeout", limit=200)}
        goes_seen = {e["data"]["peak_time"] for e in ctx.store.events(self.name, "goes_flare", limit=200)}
        last_check = last_goes = 0.0
        cycles = 0
        while ctx.running():
            t_cycle = time.time()
            for f in targets:
                m = measure_carrier(r, f, ctx.option("capture_s"))
                series[f][0].append(m["t"]); series[f][1].append(m["power_db"])
                self._log(ctx, m)
                if m["clip_fraction"] > 1e-3:
                    ctx.log.warning("ADC clipping %.4f at %.2f MHz: strong local signal", m["clip_fraction"], f / 1e6)
            now = time.time()
            if now - last_check >= ctx.option("check_s"):
                last_check = now
                self._check(ctx, series, reported)
            if now - last_goes >= ctx.option("goes_poll_s"):
                last_goes = now
                self._poll_goes(ctx, series, goes_seen)
            cycles += 1
            if ctx.option("max_cycles") and cycles >= ctx.option("max_cycles"):
                break
            if not ctx.sleep(max(0.0, ctx.option("cycle_s") - (time.time() - t_cycle))):
                break
        self._check(ctx, series, reported)

    # ------------------------------------------------------------ detection
    def _check(self, ctx, series, reported):
        per_freq = {}
        for f, (ts, lv) in series.items():
            if len(ts) >= 10:
                per_freq[f] = detect_fadeouts(np.array(ts), np.array(lv),
                                              drop_db=ctx.option("drop_db"),
                                              min_duration_s=ctx.option("min_duration_s"))
        events = cluster(per_freq)
        rows = None
        for ev in events:
            key = round(ev["start"])
            if key in reported:
                continue
            reported.add(key)
            if rows is None:
                rows = self._goes_rows(ctx)
            match = goes_match(*goes_long_channel(rows), ev["start"]) if rows else None
            confirmed = bool(match and match["peak_flux_wm2"] >= 1e-6)
            ctx.emit("fadeout", start=ev["start"],
                     start_utc=dt.datetime.fromtimestamp(ev["start"], dt.timezone.utc).isoformat(),
                     end=ev["end"], ongoing=ev["ongoing"], drops_db=ev["freqs"],
                     n_freqs=len(ev["freqs"]), goes=match, confirmed=confirmed)

    def _poll_goes(self, ctx, series, seen):
        rows = self._goes_rows(ctx)
        if not rows:
            return
        ts, fx = goes_long_channel(rows)
        threshold = {"C": 1e-6, "M": 1e-5, "X": 1e-4}.get(ctx.option("alert_class"), 1e-5)
        if not len(fx) or fx.max() < threshold:
            return
        i = int(np.argmax(fx))
        peak_time = dt.datetime.fromtimestamp(ts[i], dt.timezone.utc).isoformat()
        if peak_time in seen or ts[-1] - ts[i] < 300:               # wait until it has peaked
            return
        seen.add(peak_time)
        recent = [e["data"] for e in ctx.store.events(self.name, "fadeout", since=ts[i] - 3600, limit=20)]
        ctx.emit("goes_flare", peak_time=peak_time, peak_flux_wm2=float(fx[i]),
                 **{"class": flare_class(float(fx[i]))},
                 fadeout_seen=any(abs(e["start"] - ts[i]) < 1800 for e in recent))

    def _goes_rows(self, ctx):
        try:
            return fetch_goes(ctx.option("goes_url")) if ctx.option("goes_url") else fetch_goes()
        except Exception as ex:
            ctx.log.info("GOES fetch failed: %s", ex)
            return None

    # ------------------------------------------------------------ storage
    def _csv(self, ctx, day=None):
        day = day or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
        return ctx.path(f"levels-{day}.csv")

    def _log(self, ctx, m):
        p = self._csv(ctx)
        new = not p.exists()
        with open(p, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["t", "freq_hz", "power_db", "snr_db", "offset_error_hz", "clip_fraction"])
            w.writerow([round(m["t"], 1), m["freq_hz"], round(m["power_db"], 2), round(m["snr_db"], 2),
                        round(m["offset_error_hz"], 2), round(m["clip_fraction"], 6)])

    def _load_today(self, ctx, targets):
        series = {f: ([], []) for f in targets}
        p = self._csv(ctx)
        if p.exists():
            with open(p) as f:
                for row in csv.DictReader(f):
                    fr = float(row["freq_hz"])
                    if fr in series:
                        series[fr][0].append(float(row["t"])); series[fr][1].append(float(row["power_db"]))
        return series

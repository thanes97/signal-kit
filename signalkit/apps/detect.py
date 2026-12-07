"""detect (#2): auto-detect and identify signals.

Every run sweeps the configured bands (rtl_power style, through the high-level Radio), keeps a
per-bin baseline in the store, and flags bins that rise well above it. Each new signal gets:
  * a short IQ capture and its wavelet scale-energy fingerprint (DWT of the envelope: 2 ms
    bursts load fine scales, slow fades load coarse ones),
  * a nearest-cluster label against previous fingerprints ("seen before" vs "never seen"),
  * a Morlet scalogram PNG a vision model can look at, plus an optional `classify_cmd` hook
    (any program that takes the PNG path and prints a label, e.g. a script calling your agent).
"""
from __future__ import annotations

import json
import subprocess
import time

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp import channelize, robust_noise
from ..dsp.wavelets import save_scalogram, scale_energies

BANDS_DEFAULT = [[88e6, 108e6], [118e6, 137e6], [144e6, 148e6], [150e6, 174e6],
                 [400e6, 470e6], [902e6, 928e6]]


@register
class Detect(App):
    name = "detect"
    title = "Auto-detect and identify any signal"
    summary = "Sweeps bands, flags signals above baseline, fingerprints them with wavelets, renders scalograms."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=2.4e6, gain_db=33.8)
    schedule = Every(minutes=30, duration_s=300)
    defaults = {"bands": BANDS_DEFAULT, "bin_hz": 25_000, "threshold_db": 10, "capture_s": 0.5,
                "max_new_per_run": 8, "match_distance": 0.15, "classify_cmd": ""}

    def setup(self, ctx):
        ctx.store.execute("""CREATE TABLE IF NOT EXISTS detect_baseline(
                             band TEXT, freq REAL, mean_db REAL, var_db REAL, n INT,
                             PRIMARY KEY(band, freq))""")
        ctx.store.execute("""CREATE TABLE IF NOT EXISTS detect_signatures(
                             id INTEGER PRIMARY KEY, freq REAL, features TEXT, label TEXT, ts REAL)""")

    def run(self, ctx):
        r = ctx.radio
        found = []
        for lo, hi in ctx.option("bands"):
            if not ctx.running():
                break
            f, p = r.sweep(lo, hi, bin_hz=ctx.option("bin_hz"))
            f, p = _rebin(f, p, ctx.option("bin_hz"))
            found += self._compare_with_baseline(ctx, f"{lo:.0f}-{hi:.0f}", f, p)
        found.sort(key=lambda s: -s["excess_db"])
        for sig in found[: ctx.option("max_new_per_run")]:
            if ctx.running():
                self._characterize(ctx, sig)
        ctx.emit("sweep_done", bands=len(ctx.option("bands")), candidates=len(found))

    def _compare_with_baseline(self, ctx, band, f, p) -> list[dict]:
        rows = {round(fr): (m, v, n) for fr, m, v, n in ctx.store.execute(
            "SELECT freq, mean_db, var_db, n FROM detect_baseline WHERE band = ?", (band,))}
        _, sigma_floor = robust_noise(p)
        hits, updates = [], []
        for fr, db in zip(f, p):
            key = round(fr)
            m, v, n = rows.get(key, (db, sigma_floor ** 2, 0))
            sd = max(np.sqrt(v), 1.0)
            excess = db - m
            if n >= 3 and excess > max(ctx.option("threshold_db"), 4 * sd):
                hits.append({"freq_hz": float(fr), "power_db": round(float(db), 1),
                             "excess_db": round(float(excess), 1), "band": band})
            a = 1 / min(n + 1, 20)                                    # EWMA after warm-up
            m2 = m + a * (db - m)
            updates.append((band, key, m2, (1 - a) * (v + a * (db - m) ** 2), n + 1))
        ctx.store.executemany("INSERT OR REPLACE INTO detect_baseline VALUES (?,?,?,?,?)", updates)
        return _merge_adjacent(hits, ctx.option("bin_hz") * 3)

    def _characterize(self, ctx, sig):
        r = ctx.radio
        r.tune(sig["freq_hz"] + 250_000)                              # keep the signal off DC
        iq = r.capture(ctx.option("capture_s"))
        ch, fs = channelize(iq, r.rate, -250_000, 50_000)
        env = np.abs(ch)
        feats = scale_energies(env, "db4", level=6)
        label, dist = self._match(ctx, feats)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        png = save_scalogram(ctx.path("scalograms", f"{stamp}_{sig['freq_hz'] / 1e6:.3f}MHz.png"),
                             env - env.mean(), fs, title=f"{sig['freq_hz'] / 1e6:.4f} MHz envelope")
        cmd = ctx.option("classify_cmd")
        if cmd:
            try:
                out = subprocess.run(cmd.split() + [png], capture_output=True, text=True, timeout=120)
                label = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else label
            except Exception as ex:
                ctx.log.warning("classify_cmd failed: %s", ex)
        novel = dist > ctx.option("match_distance")
        ctx.store.execute("INSERT INTO detect_signatures(freq, features, label, ts) VALUES (?,?,?,?)",
                          (sig["freq_hz"], json.dumps(feats.round(4).tolist()), label, time.time()))
        ctx.emit("novel_signal" if novel else "known_signal", **sig, label=label,
                 fingerprint=feats.round(3).tolist(),
                 distance=round(dist, 3) if np.isfinite(dist) else None, scalogram=png,
                 dominant_timescale_ms=round(1000 * (2 ** (int(np.argmax(feats[:-1])) + 1)) / fs, 2))

    def _match(self, ctx, feats) -> tuple[str, float]:
        best, best_d = None, float("inf")
        for label, fj in ctx.store.execute("SELECT label, features FROM detect_signatures"):
            d = float(np.linalg.norm(np.array(json.loads(fj)) - feats))
            if d < best_d:
                best, best_d = label, d
        if best is None or best_d > ctx.option("match_distance"):
            n = ctx.store.execute("SELECT COUNT(DISTINCT label) FROM detect_signatures")[0][0]
            return f"cluster-{n + 1}", best_d
        return best, best_d


def _rebin(f, p, bin_hz):
    keys = np.round(f / bin_hz).astype(np.int64)
    uniq, inv = np.unique(keys, return_inverse=True)
    lin = np.bincount(inv, weights=10 ** (p / 10)) / np.bincount(inv)
    return uniq * bin_hz, 10 * np.log10(lin)


def _merge_adjacent(hits, gap_hz):
    """Merge neighbouring hot bins into one signal at its strongest bin, with an occupied width."""
    hits = sorted(hits, key=lambda h: h["freq_hz"])
    merged = []
    for h in hits:
        if merged and h["freq_hz"] - merged[-1]["_hi"] <= gap_hz:
            m = merged[-1]
            m["_hi"] = h["freq_hz"]
            if h["excess_db"] > m["excess_db"]:
                m.update({k: h[k] for k in ("freq_hz", "power_db", "excess_db")})
        else:
            merged.append({**h, "_lo": h["freq_hz"], "_hi": h["freq_hz"]})
    for m in merged:
        m["occupied_hz"] = m.pop("_hi") - m.pop("_lo")
    return merged

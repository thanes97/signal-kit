"""ft8_map: hear amateur stations around the world and map them (FT8 or WSPR).

FT8 runs in 15 s slots aligned to UTC on fixed dial frequencies; every CQ carries a callsign
and a 4-character grid square, so each decode is a dot on a map with an SNR attached. WSPR is
the slower, weaker-signal cousin (2 minute slots, power in dBm in every message): a propagation
sounder by design.

Signal path, all in Signal Kit: direct sampling -> tune 18.5 kHz below the dial -> USB SSB
demodulation to 12 kS/s audio (`dsp.hf.ssb_demod`) -> a WAV per slot. The decoding itself is
WSJT-X's: `jt9 -8` for FT8 and `wsprd` for WSPR (both ship with WSJT-X; `apt install wsjtx`).
Without them the app still records the slot WAVs so you can decode them elsewhere.

Keep the host clock right (NTP): FT8 tolerates about +/-1 s.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp.basic import write_wav
from ..dsp.hf import is_grid, maidenhead_to_latlon, ssb_demod
from ._common import distance_bearing, format_cmd, have

RATE = 240_000
AUDIO_FS = 12_000
DIAL_OFFSET = 18_500.0

FT8_DIAL_HZ = {"80m": 3.573e6, "40m": 7.074e6, "30m": 10.136e6, "20m": 14.074e6,
               "17m": 18.100e6, "15m": 21.074e6, "12m": 24.915e6, "10m": 28.074e6}
WSPR_DIAL_HZ = {"80m": 3.5686e6, "40m": 7.0386e6, "30m": 10.1387e6, "20m": 14.0956e6,
                "17m": 18.1046e6, "15m": 21.0946e6, "12m": 24.9246e6, "10m": 28.1246e6}
MODES = {"ft8": {"slot_s": 15, "record_s": 14.6, "dial": FT8_DIAL_HZ,
                 "cmd": "jt9 -8 -d 3 {wav}", "program": "jt9"},
         "wspr": {"slot_s": 120, "record_s": 114.0, "dial": WSPR_DIAL_HZ,
                  "cmd": "wsprd -f {dial_mhz} {wav}", "program": "wsprd"}}

CALL_RE = re.compile(r"^(?:[A-Z0-9]{1,3}/)?[A-Z0-9]{0,2}[0-9][A-Z0-9]{0,3}[A-Z](?:/[A-Z0-9]{1,4})?$")
JT9_RE = re.compile(r"^\s*(\d{4,6})\s+(-?\d+)\s+(-?\d+\.\d+)\s+(\d+)\s+~\s+(.+?)\s*$")
WSPRD_RE = re.compile(r"^\s*(\d{4})\s+(-?\d+)\s+(-?\d+\.\d+)\s+(\d+\.\d+)\s+(-?\d+)\s+(\S+)\s+(\S+)\s+(\d+)")


def is_call(tok: str) -> bool:
    t = tok.strip("<>")
    return bool(CALL_RE.match(t)) and any(c.isdigit() for c in t) and any(c.isalpha() for c in t)


def parse_ft8_message(msg: str) -> dict | None:
    """Sender and grid from a standard FT8 message ("CQ K1ABC FN42", "W9XYZ K1ABC FN42")."""
    toks = msg.split()
    if len(toks) >= 2 and is_grid(toks[-1]) and is_call(toks[-2]):
        return {"call": toks[-2].strip("<>"), "grid": toks[-1], "cq": toks[0] == "CQ"}
    if toks and toks[0] == "CQ" and len(toks) >= 2 and is_call(toks[-1]):
        return {"call": toks[-1].strip("<>"), "grid": None, "cq": True}
    return None


def parse_decoder_output(text: str, mode: str) -> list[dict]:
    spots = []
    for line in text.splitlines():
        if mode == "ft8":
            m = JT9_RE.match(line)
            if not m:
                continue
            info = parse_ft8_message(m.group(5))
            if info:
                spots.append({**info, "snr_db": int(m.group(2)), "dt_s": float(m.group(3)),
                              "audio_hz": int(m.group(4)), "message": m.group(5)})
        else:
            m = WSPRD_RE.match(line)
            if m and is_call(m.group(6)) and is_grid(m.group(7)):
                spots.append({"call": m.group(6), "grid": m.group(7), "snr_db": int(m.group(2)),
                              "dt_s": float(m.group(3)), "freq_mhz": float(m.group(4)),
                              "drift": int(m.group(5)), "dbm": int(m.group(8)), "cq": False})
    return spots


def next_slot(now: float, slot_s: float) -> float:
    return (np.floor(now / slot_s) + 1) * slot_s


@register
class Ft8Map(App):
    name = "ft8_map"
    title = "World map of FT8/WSPR stations heard"
    summary = "Records FT8 (or WSPR) slots on HF, decodes them with WSJT-X's jt9/wsprd, and logs every station with grid, distance and bearing."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, direct_sampling=2, band="hf")
    schedule = Every(minutes=60, duration_s=600)
    defaults = {"mode": "ft8", "bands": ["20m", "40m", "30m"], "slots_per_band": 4,
                "decoder_cmd": None, "keep_wav": False, "max_slots": None}
    requires = ["jt9 (wsjtx)"]

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        mode = ctx.option("mode")
        spec = MODES[mode]
        program_ok = have(spec["program"])
        if not program_ok:
            ctx.emit("warning", message=f"{spec['program']} not found: recording WAVs only "
                                        "(apt install wsjtx)")
        plan = [b for b in ctx.option("bands") for _ in range(int(ctx.option("slots_per_band")))]
        best_km = self._best_km(ctx)
        slots = 0
        for band in plan:
            if not ctx.running():
                break
            dial = spec["dial"][band]
            r.tune(dial - DIAL_OFFSET)
            start = next_slot(time.time(), spec["slot_s"])
            if not ctx.sleep(max(0.0, start - time.time() - 0.05)):
                break
            audio = self._record(r, spec["record_s"])
            stamp = dt.datetime.fromtimestamp(start, dt.timezone.utc)
            wav = ctx.path("wav", band, stamp.strftime("%y%m%d_%H%M%S") + ".wav")   # jt9 reads the time from the name
            write_wav(wav, audio, AUDIO_FS)
            spots = self._decode(ctx, wav, mode, dial) if program_ok else []
            self._annotate(ctx, spots, band, stamp)
            if spots:
                far = max(spots, key=lambda s: s.get("km", 0))
                ctx.emit("slot", band=band, mode=mode, utc=stamp.isoformat(), n=len(spots),
                         spots=[{k: s.get(k) for k in ("call", "grid", "snr_db", "km", "bearing_deg")}
                                for s in spots])
                if far.get("km", 0) > best_km.get(band, 0):
                    best_km[band] = far["km"]
                    ctx.emit("record", band=band, call=far["call"], grid=far["grid"], km=far["km"],
                             snr_db=far["snr_db"])
            if program_ok and not ctx.option("keep_wav"):
                wav.unlink(missing_ok=True)
            slots += 1
            if ctx.option("max_slots") and slots >= ctx.option("max_slots"):
                break

    def _record(self, r, seconds: float) -> np.ndarray:
        n = int(seconds * r.rate)
        chunks, got = [], 0
        for iq in r.stream(1 << 16):
            chunks.append(iq)
            got += len(iq)
            if got >= n:
                break
        iq = np.concatenate(chunks)[:n]
        audio = ssb_demod(iq, r.rate, DIAL_OFFSET, AUDIO_FS, "usb")
        # Level by RMS, not peak: one lightning crash must not push the signals into the LSBs.
        rms = float(np.sqrt(np.mean(audio ** 2))) or 1.0
        return np.clip(audio / (rms * 8), -1, 1)

    def _decode(self, ctx, wav: Path, mode: str, dial: float) -> list[dict]:
        template = ctx.option("decoder_cmd") or MODES[mode]["cmd"]
        cmd = format_cmd(template, wav=str(wav), dial_mhz=f"{dial / 1e6:.6f}")
        with tempfile.TemporaryDirectory() as tmp:            # jt9/wsprd drop scratch files in cwd
            try:
                out = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=60).stdout
            except (subprocess.TimeoutExpired, FileNotFoundError) as ex:
                ctx.log.warning("decoder failed: %s", ex)
                return []
        return parse_decoder_output(out, mode)

    def _annotate(self, ctx, spots, band, stamp):
        st = ctx.station
        p = ctx.path(f"spots-{stamp:%Y%m%d}.csv")
        new = not p.exists()
        with open(p, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["utc", "band", "call", "grid", "snr_db", "km", "bearing_deg"])
            for s in spots:
                if s.get("grid") and st.get("lat") is not None:
                    lat, lon = maidenhead_to_latlon(s["grid"])
                    km, brg = distance_bearing(st["lat"], st["lon"], lat, lon)
                    s.update(lat=round(lat, 2), lon=round(lon, 2), km=round(km), bearing_deg=round(brg))
                w.writerow([stamp.isoformat(), band, s["call"], s.get("grid"), s["snr_db"],
                            s.get("km"), s.get("bearing_deg")])

    def _best_km(self, ctx) -> dict:
        best = {}
        for e in ctx.store.events(self.name, "record", limit=200):
            d = e["data"]
            best[d["band"]] = max(best.get(d["band"], 0), d.get("km") or 0)
        return best

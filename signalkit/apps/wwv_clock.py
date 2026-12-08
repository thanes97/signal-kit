"""wwv_clock: calibrate the dongle's crystal against an atomic clock, and read the time from HF.

WWV (Fort Collins) and WWVH (Kauai) transmit carriers on 2.5/5/10/15/20/25 MHz that are
referenced to NIST's atomic standards, plus a BCD time code on a 100 Hz subcarrier.

1. Crystal calibration. The carrier should sit exactly `offset_hz` above the tuned center. Any
   offset left over is the dongle's crystal error: e = ppm_now - offset/f * 1e6. One minute
   on 10 MHz resolves it to about 0.1 ppm (ionospheric Doppler, typically under 1 Hz, sets the
   floor). The result is saved as a `calibration` event, and the runner applies it to that
   dongle in every later app (fractional ppm, through the RTL2832U correction register and the
   R820T PLL crystal value: see `Radio.set_ppm`).

2. Time code. Each second the 100 Hz subcarrier is on for 170 ms (binary 0), 470 ms (1) or
   770 ms (position marker), starting 30 ms after the second; second 0 carries no pulse (the
   "hole"), markers sit at seconds 9, 19, 29, 39, 49 and 59. Bit layout per NIST SP 250-67:
   year units 4-7, minutes 10-13 and 15-17, hours 20-23 and 25-26, day of year 30-33, 35-38
   and 40-41, UT1 sign 50, year tens 51-54, UT1 tenths 56-58, DST 2 and 55, leap warning 3.
   Second boundaries come from folding the 5 ms 1000 Hz ticks.

The decoded minute is compared with the host clock. USB buffering adds tens of milliseconds of
unknown latency, so read `host_offset_ms` as a sanity check (is NTP broken?), not as a
precision time transfer.
"""
from __future__ import annotations

import calendar
import datetime as dt
import time

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp.hf import StreamDecimator, tone_peak
from ._common import distance_bearing
from ._hf import TIME_STATIONS, WWVH, measure_carrier

RATE = 250_000
OFFSET_HZ = 10_000.0
MID_FS = 5_000.0                 # carrier channel
ENV_FS = 1_000.0                 # tick and subcarrier envelopes (1 sample = 1 ms)

# (field, [(second, weight), ...]) per NIST SP 250-67.
FIELDS = {
    "year_units": [(4, 1), (5, 2), (6, 4), (7, 8)],
    "minute": [(10, 1), (11, 2), (12, 4), (13, 8), (15, 10), (16, 20), (17, 40)],
    "hour": [(20, 1), (21, 2), (22, 4), (23, 8), (25, 10), (26, 20)],
    "day": [(30, 1), (31, 2), (32, 4), (33, 8), (35, 10), (36, 20), (37, 40), (38, 80),
            (40, 100), (41, 200)],
    "year_tens": [(51, 10), (52, 20), (53, 40), (54, 80)],
    "dut1_tenths": [(56, 1), (57, 2), (58, 4)],
}
MARKERS = (9, 19, 29, 39, 49, 59)


def classify(width_ms: float | None) -> object:
    """Pulse width -> 0, 1, 'M' (marker) or None (no pulse / unreadable)."""
    if width_ms is None or width_ms < 80:
        return None
    if width_ms < 320:
        return 0
    if width_ms < 620:
        return 1
    if width_ms < 900:
        return "M"
    return None


def decode_frame(sym: list) -> dict | None:
    """Decode 60 symbols starting at second 0. Tolerates one unreadable marker."""
    if len(sym) < 60:
        return None
    bad_markers = sum(sym[m] != "M" for m in MARKERS)
    if bad_markers > 1 or sym[0] == "M":
        return None
    vals = {}
    for name, bits in FIELDS.items():
        v = 0
        for sec, w in bits:
            b = sym[sec]
            if b not in (0, 1):
                return None
            v += w * b
        vals[name] = v
    year = 2000 + vals["year_tens"] + vals["year_units"]
    if not (vals["minute"] < 60 and vals["hour"] < 24 and 1 <= vals["day"] <= 366):
        return None
    try:
        start = dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(
            days=vals["day"] - 1, hours=vals["hour"], minutes=vals["minute"])
    except ValueError:
        return None
    dut1 = vals["dut1_tenths"] / 10 * (1 if sym[50] == 1 else -1)
    return {"utc": start, "dut1_s": dut1, "dst_bits": (sym[2], sym[55]), "leap_warning": sym[3] == 1}


def encode_frame(minute_start: dt.datetime, dut1_s: float = 0.0) -> list:
    """The 60 symbols WWV sends for the minute starting at `minute_start` (UTC). Used by the
    tests and the simulator; handy for checking a decoder against a known-good signal."""
    t = minute_start.astimezone(dt.timezone.utc)
    vals = {"year_units": t.year % 10, "year_tens": (t.year % 100) // 10 * 10,
            "minute": t.minute, "hour": t.hour, "day": t.timetuple().tm_yday,
            "dut1_tenths": int(round(abs(dut1_s) * 10))}
    sym: list = [0] * 60
    sym[0] = None
    for m in MARKERS:
        sym[m] = "M"
    for name, bits in FIELDS.items():
        v = vals[name]
        for sec, w in bits:                     # BCD: weights 1,2,4,8 times 10^k per digit
            decade = 10 ** int(np.floor(np.log10(w)))
            digit = (v // decade) % 10
            sym[sec] = 1 if digit & (w // decade) else 0
    sym[50] = 1 if dut1_s >= 0 else 0
    return sym


def find_frames(sym: list) -> list[tuple[int, dict]]:
    """(start index, decoded) for every second-0 hole that begins a valid frame."""
    out = []
    for i in range(0, max(0, len(sym) - 59)):
        if sym[i] is None:
            f = decode_frame(sym[i:i + 60])
            if f:
                out.append((i, f))
    return out


def second_phase(tick_env: np.ndarray, fs: float = ENV_FS) -> int:
    """Index (0..fs-1) of the tick peak within the second: fold the 1000 Hz tick envelope."""
    period = int(round(fs))
    n = (len(tick_env) // period) * period
    folded = tick_env[:n].reshape(-1, period).mean(axis=0)
    smooth = np.convolve(np.concatenate([folded[-3:], folded, folded[:3]]), np.ones(5) / 5, "same")[3:-3]
    return int(np.argmax(smooth))


def pulse_widths(sub_env: np.ndarray, phase: int, fs: float = ENV_FS) -> list[float | None]:
    """Width (ms) of the 100 Hz pulse in each whole second starting at `phase`."""
    period = int(round(fs))
    hi_global = float(np.percentile(sub_env, 95))
    lo_global = float(np.percentile(sub_env, 5))
    contrast = hi_global - lo_global
    widths = []
    start = phase
    while start + period <= len(sub_env):
        w = sub_env[start + 20:start + 960]
        lo, hi = float(np.percentile(w, 5)), float(np.percentile(w, 98))
        if hi - lo < 0.35 * contrast:
            widths.append(None)
        else:
            thr = 0.5 * (hi + lo)
            widths.append(float(np.count_nonzero(w > thr)) * 1000.0 / fs)
        start += period
    return widths


class WwvReceiver:
    """Streaming front end: complex IQ at RATE -> carrier channel, tick and subcarrier envelopes."""

    def __init__(self, rate: float = RATE, offset_hz: float = OFFSET_HZ, tick_hz: float = 1000.0):
        self.chan = StreamDecimator(rate, offset_hz, int(rate / MID_FS), cutoff_hz=1500,
                                    transition_hz=1000)
        self.tick = StreamDecimator(MID_FS, tick_hz, int(MID_FS / ENV_FS), cutoff_hz=150,
                                    transition_hz=300)
        self.sub = StreamDecimator(MID_FS, 100.0, int(MID_FS / ENV_FS), cutoff_hz=30,
                                   transition_hz=60)
        self.z, self.ticks, self.subs = [], [], []

    @property
    def tick_delay_s(self) -> float:
        """Group delay of the channel + tick filters (linear-phase FIRs: (taps-1)/2 samples)."""
        return (len(self.chan.h) - 1) / 2 / self.chan.fs + (len(self.tick.h) - 1) / 2 / self.tick.fs

    def push(self, iq: np.ndarray) -> None:
        z = self.chan.push(iq)
        if not len(z):
            return
        self.z.append(z)
        env = np.abs(z).astype(np.float32)
        env = (env - env.mean()).astype(np.complex64)
        self.ticks.append(np.abs(self.tick.push(env)))
        self.subs.append(np.abs(self.sub.push(env)))

    def arrays(self):
        cat = lambda xs: np.concatenate(xs) if xs else np.zeros(0)
        return cat(self.z), cat(self.ticks), cat(self.subs)


@register
class WwvClock(App):
    name = "wwv_clock"
    title = "Atomic-clock calibration and HF time code"
    summary = "Measures the dongle's crystal error on WWV's carrier (saved and auto-applied) and decodes WWV's 100 Hz time code."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, direct_sampling=2, band="hf")
    schedule = OnDemand()
    defaults = {"freqs_hz": [10e6, 15e6, 5e6, 20e6, 2.5e6], "seconds": 130, "min_snr_db": 15.0,
                "probe_s": 3.0, "station": "WWV", "apply": True}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        probes = []
        for f in ctx.option("freqs_hz"):
            if not ctx.running():
                return
            m = measure_carrier(r, f, ctx.option("probe_s"), OFFSET_HZ)
            probes.append(m)
        best = max(probes, key=lambda m: m["snr_db"])
        ctx.emit("heard", best_hz=best["freq_hz"],
                 snr_db={f"{m['freq_hz'] / 1e6:g}MHz": round(m["snr_db"], 1) for m in probes},
                 clip_fraction=round(max(m["clip_fraction"] for m in probes), 5))
        if best["snr_db"] < ctx.option("min_snr_db"):
            ctx.log.info("WWV not heard well enough (best %.1f dB)", best["snr_db"])
            return
        f = best["freq_hz"]
        r.tune(f - OFFSET_HZ)
        tick_hz = 1200.0 if ctx.option("station") == "WWVH" else 1000.0
        rx = WwvReceiver(r.rate, OFFSET_HZ, tick_hz)
        seconds = min(float(ctx.option("seconds")), ctx.remaining(1e9))
        need = int(seconds * r.rate)
        t_first = None
        got = 0
        for iq in r.stream(1 << 16):
            if t_first is None:
                t_first = time.time() - len(iq) / r.rate
            rx.push(iq)
            got += len(iq)
            if got >= need or not ctx.running():
                break
        z, ticks, subs = rx.arrays()
        if len(z) < MID_FS * 5:
            return
        self._calibrate(ctx, r, f, z)
        self._timecode(ctx, ticks, subs, t_first - rx.tick_delay_s - 0.0025, f)

    # ------------------------------------------------------------ crystal
    def _calibrate(self, ctx, r, f, z):
        skip = int(MID_FS)                                   # filter settling
        pk = tone_peak(z[skip:], MID_FS, -max(60.0, 30e-6 * f), max(60.0, 30e-6 * f), pad=4)
        offset = pk["freq_hz"]                               # carrier minus where it should be
        tuned = f - OFFSET_HZ
        new_ppm = r.ppm - offset / tuned * 1e6
        seconds = (len(z) - skip) / MID_FS
        data = {"serial": ctx.radio_serial or r.serial, "ppm": round(new_ppm, 3),
                "previous_ppm": round(r.ppm, 3), "carrier_offset_hz": round(offset, 3),
                "freq_hz": f, "snr_db": round(pk["snr_db"], 1), "seconds": round(seconds, 1),
                "uncertainty_ppm": round(max(1.0 / seconds, 0.5) / f * 1e6 + 0.05, 3)}
        ctx.emit("calibration", **data)
        if ctx.option("apply"):
            r.set_ppm(new_ppm)

    # ------------------------------------------------------------ time code
    def _timecode(self, ctx, ticks, subs, t_first, f):
        skip = int(ENV_FS)
        ticks, subs = ticks[skip:], subs[skip:]
        phase = second_phase(ticks)
        widths = pulse_widths(subs, phase)
        sym = [classify(w) for w in widths]
        frames = find_frames(sym)
        readable = sum(s is not None for s in sym)
        if not frames:
            ctx.emit("timecode", decoded=False, seconds=len(sym), readable=readable,
                     symbols="".join("." if s is None else str(s) for s in sym))
            return
        i, fr = frames[0]
        # Host time at the frame's second 0: stream start + samples elapsed (t_first already
        # backs out the filter delays and the 2.5 ms from tick start to tick peak).
        t_sample = t_first + (skip + phase + i * ENV_FS) / ENV_FS
        utc = calendar.timegm(fr["utc"].timetuple())
        delay_ms = None
        st = ctx.station
        if st.get("lat") is not None:
            src = WWVH if ctx.option("station") == "WWVH" else TIME_STATIONS[0]
            d_km, _ = distance_bearing(st["lat"], st["lon"], src["lat"], src["lon"])
            delay_ms = d_km / 299_792.458 * 1000 * 1.05          # skywave path a bit longer
        offset_ms = (t_sample - utc) * 1000 - (delay_ms or 0.0)
        ctx.emit("timecode", decoded=True, utc=fr["utc"].isoformat(), frames=len(frames),
                 dut1_s=fr["dut1_s"], leap_warning=fr["leap_warning"], freq_hz=f,
                 host_offset_ms=round(offset_ms, 1),
                 propagation_delay_ms=round(delay_ms, 1) if delay_ms else None,
                 note="host offset includes USB buffering latency (tens of ms)")

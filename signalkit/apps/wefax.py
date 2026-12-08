"""wefax: weather charts by HF radio facsimile.

Radiofax sends a picture one line at a time as an audio tone between 1500 Hz (black) and
2300 Hz (white) on upper sideband, 1.9 kHz above the "carrier" frequency you tune. Most
weather fax runs at 120 lines per minute with IOC 576 (about 1810 pixels per line). A
transmission opens with a 300 Hz black/white start tone, then ~30 s of phasing lines (a short
pulse marking the line start), the chart, and a 450 Hz stop tone.

Pipeline: direct sampling -> USB audio at 12 kS/s -> FM discriminator around 1900 Hz at 4 kS/s
-> brightness -> lines of exactly sample_rate x 0.5 s. A crystal error of e ppm slants the image
by e x 1e-6 x 2000 samples per line, so the app (a) uses the wwv_clock calibration through the
runner and (b) measures any remaining slant from the phasing pulse and straightens the chart.

Stations (assigned frequencies; tune 1.9 kHz lower for USB): Pt. Reyes NMC 4346/8682/12786/
17151.2/22527 kHz, Kodiak NOJ 2054/4298/8459/12412.5 kHz, Honolulu KVM70 9982.5/11090/16135 kHz.
In June 2026 NWS proposed ending these US HF radiofax broadcasts around the end of 2026; check
weather.gov/marine before relying on them. Other countries' stations (for example Japan's JMH)
use the same format: add them under [apps.wefax] stations.
"""
from __future__ import annotations

import datetime as dt

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp.hf import SsbStream, StreamDecimator, write_png_gray

RATE = 240_000
AUDIO_FS = 12_000
FM_FS = 4_000
DIAL_OFFSET = 18_500.0
STATIONS = {"NMC": [4346e3, 8682e3, 12786e3, 17151.2e3, 22527e3],
            "NOJ": [2054e3, 4298e3, 8459e3, 12412.5e3],
            "KVM70": [9982.5e3, 11090e3, 16135e3]}


class FaxDiscriminator:
    """Streaming FM discriminator: audio tone 1500 Hz (black) .. 2300 Hz (white) -> 0..1 at FM_FS."""

    def __init__(self, audio_fs: float = AUDIO_FS):
        self.dec = StreamDecimator(audio_fs, 1900.0, int(audio_fs / FM_FS), cutoff_hz=600,
                                   transition_hz=400)
        self.prev = None

    def push(self, audio: np.ndarray) -> np.ndarray:
        z = self.dec.push(audio.astype(np.complex64))
        if not len(z):
            return np.zeros(0, np.float32)
        zz = np.concatenate([[self.prev if self.prev is not None else z[0]], z])
        self.prev = z[-1]
        inst = np.angle(zz[1:] * np.conj(zz[:-1])) * FM_FS / (2 * np.pi) + 1900.0
        return np.clip((inst - 1500.0) / 800.0, 0, 1).astype(np.float32)


def fm_brightness(audio: np.ndarray, audio_fs: float = AUDIO_FS) -> tuple[np.ndarray, float]:
    """One-shot version of FaxDiscriminator."""
    return FaxDiscriminator(audio_fs).push(audio), FM_FS


def tone_score(b: np.ndarray, fs: float, f: float, win_s: float = 1.0) -> np.ndarray:
    """Per-window strength of a square-wave black/white alternation at f Hz (start 300, stop 450)."""
    n = int(win_s * fs)
    m = len(b) // n
    if m == 0:
        return np.zeros(0)
    w = b[: m * n].reshape(m, n) - 0.5
    t = np.arange(n) / fs
    c = np.abs(w @ np.exp(-2j * np.pi * f * t)) / n
    return c / (np.std(w, axis=1) + 1e-6)


def to_lines(b: np.ndarray, samples_per_line: float, width: int = 1810, start: float = 0.0) -> np.ndarray:
    """Cut the brightness stream into lines of (fractional) length, resampled to `width`."""
    n_lines = int((len(b) - start) // samples_per_line) - 1
    if n_lines <= 0:
        return np.zeros((0, width), np.float32)
    rows = np.empty((n_lines, width), np.float32)
    grid = np.arange(width) / width * samples_per_line
    idx = np.arange(len(b))
    for i in range(n_lines):
        rows[i] = np.interp(start + i * samples_per_line + grid, idx, b)
    return rows


def phasing_column(lines: np.ndarray) -> np.ndarray:
    """Column of the phasing pulse on each line: the column furthest from the line's median."""
    dev = np.abs(lines - np.median(lines, axis=1, keepdims=True))
    k = 15
    sm = np.stack([np.convolve(np.concatenate([d[-k:], d, d[:k]]), np.ones(k) / k, "same")[k:-k] for d in dev])
    return np.argmax(sm, axis=1)


def phasing_lines(lines: np.ndarray, max_lines: int = 60) -> np.ndarray:
    """Indices of phasing lines among the first `max_lines`: nearly uniform lines with one short
    pulse (the chart itself is busy, so it never qualifies)."""
    cand = lines[:max_lines]
    med = np.median(cand, axis=1, keepdims=True)
    uniform = np.mean(np.abs(cand - med) < 0.2, axis=1)
    return np.flatnonzero((uniform > 0.85) & (uniform < 0.995))


def straighten(b: np.ndarray, lpm: float, width: int, max_phasing: int = 60) -> tuple[np.ndarray, dict]:
    """Measure slant from the phasing pulse, correct the line length, align the pulse to x=0."""
    spl = FM_FS * 60.0 / lpm
    first = to_lines(b, spl, width)
    info = {"samples_per_line": spl, "slant_px_per_line": 0.0, "phasing_lines": 0}
    idx = phasing_lines(first, max_phasing)
    if len(idx) >= 8:
        cols = phasing_column(first[idx]).astype(float)
        cols = np.unwrap(cols * 2 * np.pi / width) * width / (2 * np.pi)
        slope = float(np.median(np.diff(cols) / np.diff(idx)))     # robust first guess
        for _ in range(2):                                          # then a least-squares refit
            icpt = float(np.median(cols - slope * idx))
            ok = np.abs(cols - (icpt + slope * idx)) < 6
            if ok.sum() >= 5:
                slope = float(np.polyfit(idx[ok], cols[ok], 1)[0])
        if abs(slope) < width * 0.05:
            spl = spl * (1 + slope / width)
            info.update(samples_per_line=spl, slant_px_per_line=round(slope, 3), phasing_lines=len(idx))
    lines = to_lines(b, spl, width)
    idx = phasing_lines(lines, max_phasing)
    if len(idx) >= 3:
        col = int(np.median(phasing_column(lines[idx])))
        lines = np.roll(lines, -col, axis=1)
        info["phase_col"] = col
    return lines, info


@register
class Wefax(App):
    name = "wefax"
    title = "HF weather fax charts"
    summary = "Waits for a radiofax start tone, records the chart, straightens it with the measured slant, and saves a PNG."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, direct_sampling=2, band="hf")
    schedule = OnDemand()
    defaults = {"station": "NMC", "freq_hz": 8682e3, "lpm": 120, "ioc": 576, "wait_s": 900,
                "max_s": 1500, "record_s": None, "start_threshold": 0.35}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        assigned = float(ctx.option("freq_hz"))
        dial = assigned - 1900.0
        r.tune(dial - DIAL_OFFSET)
        width = int(round(np.pi * ctx.option("ioc")))
        fixed = ctx.option("record_s")
        b_all, started = [], bool(fixed)
        # Deadlines count samples, not wall time: the stream is the clock.
        deadline = float(fixed or ctx.option("wait_s"))
        ssb, disc = SsbStream(r.rate, DIAL_OFFSET, AUDIO_FS, "usb"), FaxDiscriminator()
        fs = FM_FS
        dec_chunk = int(r.rate * 2)
        buf = []
        for iq in r.stream(1 << 17):
            buf.append(iq)
            if sum(len(x) for x in buf) < dec_chunk:
                continue
            x = np.concatenate(buf); buf = []
            b = disc.push(ssb.push(x))
            now = r.samples_streamed / r.rate
            if not started:
                if tone_score(b, fs, 300.0).max(initial=0) > ctx.option("start_threshold"):
                    started = True
                    deadline = now + ctx.option("max_s")
                    ctx.emit("start_tone", freq_hz=assigned)
                elif now > deadline or not ctx.running():
                    ctx.emit("no_signal", freq_hz=assigned, waited_s=ctx.option("wait_s"))
                    return
                continue
            b_all.append(b)
            if len(b_all) > 5 and tone_score(b, fs, 450.0).max(initial=0) > ctx.option("start_threshold"):
                break
            if now > deadline or not ctx.running():
                break
        if not b_all:
            return
        bright = np.concatenate(b_all)
        lines, info = straighten(bright, ctx.option("lpm"), width)
        if len(lines) < 10:
            ctx.emit("too_short", lines=len(lines))
            return
        img = (lines * 255).astype(np.uint8)
        stamp = dt.datetime.now(dt.timezone.utc)
        path = ctx.path(f"{ctx.option('station')}_{stamp:%Y%m%d_%H%M}.png")
        write_png_gray(path, img)
        ctx.emit("image", path=str(path), lines=len(lines), width=width, freq_hz=assigned,
                 station=ctx.option("station"), **{k: (round(v, 3) if isinstance(v, float) else v)
                                                   for k, v in info.items()})

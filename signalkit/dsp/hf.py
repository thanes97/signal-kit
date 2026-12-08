"""HF and timing helpers: streaming decimation, SSB, precise tone finding, grids, sun, PNG.

Everything here is numpy only, like the rest of `signalkit.dsp`.
"""
from __future__ import annotations

import math
import struct
import zlib

import numpy as np

from .basic import firwin_lowpass


# ---------------------------------------------------------------- streaming channel filter
class StreamDecimator:
    """Shift a channel to 0 Hz, low-pass and decimate, continuously across chunks.

    Overlap-save FIR: the last taps-1 inputs carry over, the mixer phase follows the absolute
    sample count, and only the kept outputs are computed. Output rate is exactly fs / factor,
    so sample counts stay a clean time base (the property wwv_clock and grid_meter rely on).
    """

    def __init__(self, fs: float, shift_hz: float, factor: int, cutoff_hz: float | None = None,
                 taps: int | None = None, transition_hz: float | None = None):
        self.fs, self.factor = float(fs), int(factor)
        self.out_fs = self.fs / self.factor
        cutoff = cutoff_hz if cutoff_hz is not None else 0.4 * self.out_fs
        trans = transition_hz or max(1.0, min(0.5 * self.out_fs - cutoff, cutoff) if cutoff < 0.5 * self.out_fs
                                     else 0.2 * self.out_fs)
        ntaps = taps or int(min(4095, max(31, 3.3 * self.fs / trans)))      # Hamming: ~3.3 fs/df
        ntaps |= 1
        self.h = firwin_lowpass(ntaps, cutoff, self.fs)[::-1].astype(np.complex64)
        self.w = -2 * np.pi * shift_hz / self.fs
        self.tail = np.zeros(ntaps - 1, dtype=np.complex64)
        self.next = 0              # index into (tail + chunk) of the next output's window start
        self.n_in = 0

    def push(self, x: np.ndarray) -> np.ndarray:
        t = self.n_in + np.arange(len(x), dtype=np.float64)
        self.n_in += len(x)
        y = (x * np.exp(1j * self.w * t)).astype(np.complex64)
        ext = np.concatenate([self.tail, y])
        L = len(self.h)
        last_start = len(ext) - L
        if last_start < self.next:
            self.tail = ext[-(L - 1):]
            self.next -= len(y)
            return np.zeros(0, dtype=np.complex64)
        starts = np.arange(self.next, last_start + 1, self.factor)
        win = np.lib.stride_tricks.sliding_window_view(ext, L)[starts]
        out = (win @ self.h).astype(np.complex64)
        self.next = int(starts[-1] + self.factor - (len(ext) - (L - 1)))
        self.tail = ext[-(L - 1):]
        return out


# ---------------------------------------------------------------- demodulation
class SsbStream:
    """Streaming single-sideband demodulator (state carries across chunks).

    `dial_offset_hz` is where the suppressed carrier (the dial frequency) sits relative to the
    tuned center. Audio comes out real at audio_fs, which must divide fs. A USB tone at dial+f
    (or an LSB tone at dial-f) becomes a cosine at f Hz.
    """

    def __init__(self, fs: float, dial_offset_hz: float, audio_fs: float = 12_000,
                 sideband: str = "usb", bandwidth_hz: float = 3000.0):
        factor = int(round(fs / audio_fs))
        if abs(fs / factor - audio_fs) > 1e-6:
            raise ValueError(f"audio_fs {audio_fs} must divide fs {fs}")
        sign = 1.0 if sideband.lower() == "usb" else -1.0
        self.mid = sign * bandwidth_hz / 2
        self.dec = StreamDecimator(fs, dial_offset_hz + self.mid, factor,
                                   cutoff_hz=bandwidth_hz / 2, transition_hz=300.0)
        self.n_out = 0

    def push(self, iq: np.ndarray) -> np.ndarray:
        z = self.dec.push(iq)
        t = (self.n_out + np.arange(len(z), dtype=np.float64)) / self.dec.out_fs
        self.n_out += len(z)
        return np.real(z * np.exp(2j * np.pi * self.mid * t)).astype(np.float32)


def ssb_demod(iq: np.ndarray, fs: float, dial_offset_hz: float, audio_fs: float = 12_000,
              sideband: str = "usb", bandwidth_hz: float = 3000.0) -> np.ndarray:
    """One-shot SSB demodulation of a whole capture (see SsbStream)."""
    return SsbStream(fs, dial_offset_hz, audio_fs, sideband, bandwidth_hz).push(iq)


# ---------------------------------------------------------------- precise tones
def tone_peak(x: np.ndarray, fs: float, f_lo: float, f_hi: float, pad: int = 4) -> dict:
    """Strongest spectral line between f_lo and f_hi (Hz, signed for complex input).

    Hann window, zero-padded FFT, parabolic interpolation on the dB peak: frequency resolution
    far below 1/T for a clean carrier. Returns freq_hz, power_db (dBFS), snr_db (peak against
    the median of the search range).
    """
    n = len(x)
    nfft = 1 << int(math.ceil(math.log2(max(16, n * pad))))
    w = np.hanning(n).astype(np.float32)
    X = np.fft.fft(x * w, nfft)
    p = (np.abs(X) ** 2) / (np.sum(w) ** 2)
    f = np.fft.fftfreq(nfft, 1 / fs)
    if not np.iscomplexobj(x):
        f = np.abs(f)
    sel = np.flatnonzero((f >= f_lo) & (f <= f_hi))
    if sel.size < 3:
        raise ValueError("search range too narrow for this capture")
    sel = sel[np.argsort(f[sel])]
    pdb = 10 * np.log10(p[sel] + 1e-30)
    k = int(np.argmax(pdb))
    freq = float(f[sel[k]])
    pdb = pdb.astype(np.float64)
    if 0 < k < len(sel) - 1:
        a, b, c = pdb[k - 1], pdb[k], pdb[k + 1]
        den = a - 2 * b + c
        if den < 0:
            freq += 0.5 * (a - c) / den * (fs / nfft)
    noise = float(np.median(pdb))
    return {"freq_hz": freq, "power_db": float(pdb[k]), "snr_db": float(pdb[k] - noise),
            "noise_db": noise}


def welch_peak(x: np.ndarray, fs: float, f_lo: float, f_hi: float, n_seg: int = 8,
               max_seg: int | None = None) -> dict:
    """Strongest line in [f_lo, f_hi] from an averaged (Welch) spectrum.

    Averaging n_seg Hann segments keeps noise maxima within a few dB of the median, so the SNR
    means "is there a carrier" rather than "how lucky was the biggest noise bin" (a single long
    FFT puts noise peaks 10+ dB over the median). Frequency is parabola-interpolated.
    """
    seg = max(16, len(x) // n_seg)
    if max_seg:
        seg = min(seg, max_seg)
    m = len(x) // seg
    w = np.hanning(seg).astype(np.float32)
    P = np.mean(np.abs(np.fft.fft(x[: m * seg].reshape(m, seg) * w, axis=1)) ** 2, axis=0) / np.sum(w) ** 2
    f = np.fft.fftfreq(seg, 1 / fs)
    if not np.iscomplexobj(x):
        f = np.abs(f)
    sel = np.flatnonzero((f >= f_lo) & (f <= f_hi))
    if sel.size < 3:
        raise ValueError("search range too narrow for this capture")
    sel = sel[np.argsort(f[sel])]
    pdb = 10 * np.log10(P[sel].astype(np.float64) + 1e-30)
    k = int(np.argmax(pdb))
    freq = float(f[sel[k]])
    if 0 < k < len(sel) - 1:
        den = pdb[k - 1] - 2 * pdb[k] + pdb[k + 1]
        if den < 0:
            freq += 0.5 * (pdb[k - 1] - pdb[k + 1]) / den * (fs / seg)
    noise = float(np.median(pdb))
    return {"freq_hz": freq, "power_db": float(pdb[k]), "snr_db": float(pdb[k] - noise),
            "noise_db": noise, "bin_hz": fs / seg}


def carrier_level(iq: np.ndarray, fs: float, offset_hz: float, search_hz: float = 300.0,
                  seg_s: float = 0.5) -> dict:
    """Carrier near `offset_hz` in a complex capture: offset, level (dBFS) and SNR.

    The search width covers the dongle's crystal error (1 ppm is 10 Hz at 10 MHz). Welch
    segments of `seg_s` (2 Hz bins at 0.5 s): narrow enough that a carrier stands far above its
    own AM sidebands, wide enough to hold a fading, Doppler-shifted line, and averaged so that
    noise alone stays within ~5 dB of the median.
    """
    n_seg = max(2, int(len(iq) / (seg_s * fs)))
    r = welch_peak(iq, fs, offset_hz - search_hz, offset_hz + search_hz, n_seg=n_seg)
    r["offset_error_hz"] = r["freq_hz"] - offset_hz
    return r


# ---------------------------------------------------------------- geography and sun
def maidenhead_to_latlon(grid: str) -> tuple[float, float]:
    """Center of a Maidenhead locator (2, 4, 6 or 8 characters)."""
    g = grid.strip().replace("Ø", "0").replace("ø", "0")
    if len(g) < 2 or len(g) % 2:
        raise ValueError(f"bad grid {grid!r}")
    g = g[:2].upper() + g[2:4] + g[4:6].lower() + g[6:8]
    lon, lat = -180.0, -90.0
    lon += (ord(g[0]) - 65) * 20
    lat += (ord(g[1]) - 65) * 10
    dlon, dlat = 20.0, 10.0
    if len(g) >= 4:
        lon += int(g[2]) * 2
        lat += int(g[3]) * 1
        dlon, dlat = 2.0, 1.0
    if len(g) >= 6:
        lon += (ord(g[4]) - 97) * (2 / 24)
        lat += (ord(g[5]) - 97) * (1 / 24)
        dlon, dlat = 2 / 24, 1 / 24
    if len(g) >= 8:
        lon += int(g[6]) * (2 / 240)
        lat += int(g[7]) * (1 / 240)
        dlon, dlat = 2 / 240, 1 / 240
    return lat + dlat / 2, lon + dlon / 2


def is_grid(token: str) -> bool:
    t = token.strip()
    return (len(t) in (4, 6) and t[0].upper() in "ABCDEFGHIJKLMNOPQR" and
            t[1].upper() in "ABCDEFGHIJKLMNOPQR" and t[2:4].isdigit() and
            (len(t) == 4 or (t[4].lower() in "abcdefghijklmnopqrstuvwx" and
                             t[5].lower() in "abcdefghijklmnopqrstuvwx"))
            and t.upper() != "RR73")


def solar_elevation(lat: float, lon: float, t_unix: float) -> float:
    """Sun elevation in degrees (NOAA low-precision formulas, ~0.5 deg)."""
    jd = t_unix / 86400.0 + 2440587.5
    n = jd - 2451545.0
    L = math.radians((280.460 + 0.9856474 * n) % 360)
    g = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = L + math.radians(1.915) * math.sin(g) + math.radians(0.020) * math.sin(2 * g)
    eps = math.radians(23.439 - 0.0000004 * n)
    dec = math.asin(math.sin(eps) * math.sin(lam))
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    gmst = (18.697374558 + 24.06570982441908 * n) % 24
    ha = math.radians(gmst * 15 + lon) - ra
    la = math.radians(lat)
    s = math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha)
    return math.degrees(math.asin(max(-1.0, min(1.0, s))))


def daylight_spans(lat: float, lon: float, start_unix: float, hours: float = 48,
                   min_elev_deg: float = 0.0, step_s: float = 300) -> list[tuple[float, float]]:
    """(start, end) unix times when the sun is above min_elev_deg, searched at step_s."""
    spans, cur = [], None
    t, stop = start_unix, start_unix + hours * 3600
    while t <= stop:
        up = solar_elevation(lat, lon, t) > min_elev_deg
        if up and cur is None:
            cur = t
        elif not up and cur is not None:
            spans.append((cur, t)); cur = None
        t += step_s
    if cur is not None:
        spans.append((cur, stop))
    return spans


# ---------------------------------------------------------------- images
def write_png_gray(path, img: np.ndarray) -> None:
    """8-bit grayscale PNG with no dependencies (zlib + struct)."""
    a = np.asarray(img)
    if a.dtype != np.uint8:
        lo, hi = float(np.nanmin(a)), float(np.nanmax(a))
        a = np.clip((a - lo) / ((hi - lo) or 1) * 255, 0, 255).astype(np.uint8)
    h, w = a.shape
    raw = b"".join(b"\x00" + a[r].tobytes() for r in range(h))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)

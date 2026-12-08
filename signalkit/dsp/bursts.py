"""Burst analysis for short wideband captures (ESP-SDR snapshots, or any complex baseband).

A 2.4 GHz snapshot is mostly packets: Wi-Fi OFDM (wide, Rayleigh-like envelope), Bluetooth and
802.15.4 (narrow, constant envelope), and non-packet emitters such as a microwave oven's
magnetron (a constant-envelope carrier that wanders over megahertz). The functions here cut
packets out, measure them, and summarise a snapshot, all in numpy.
"""
from __future__ import annotations

import numpy as np

from . import wavelets


def power_envelope(iq: np.ndarray, win: int) -> np.ndarray:
    """Moving-average |x|^2 over `win` samples (same length as the input)."""
    p = (iq.real.astype(np.float64) ** 2 + iq.imag.astype(np.float64) ** 2)
    if win <= 1:
        return p
    c = np.cumsum(np.concatenate([[0.0], p]))
    out = (c[win:] - c[:-win]) / win
    pad = len(p) - len(out)
    return np.concatenate([np.full(pad // 2, out[0]), out, np.full(pad - pad // 2, out[-1])])


def noise_floor(iq: np.ndarray, fs: float, win_us: float = 0.5) -> float:
    """Noise power estimate: 1.5 x the 2nd percentile of the short-window power envelope."""
    return float(np.percentile(power_envelope(iq, max(1, int(win_us * 1e-6 * fs))), 2)) * 1.5


def segment(iq: np.ndarray, fs: float, floor: float | None = None, thresh_db: float = 6.0,
            win_us: float = 0.5, min_us: float = 3.0, merge_us: float = 2.0) -> tuple[list[tuple[int, int]], float]:
    """Packet boundaries [(start, end), ...] and the noise floor (power) used.

    The floor defaults to 1.5x the 2nd percentile of the envelope, which works while a snapshot is
    not wall-to-wall busy; callers with a known floor (from a quiet snapshot) should pass it.
    """
    win = max(1, int(win_us * 1e-6 * fs))
    env = power_envelope(iq, win)
    fl = float(np.percentile(env, 2)) * 1.5 if floor is None else float(floor)   # = noise_floor()
    mask = env > fl * 10 ** (thresh_db / 10)
    idx = np.flatnonzero(mask)
    if idx.size == 0:
        return [], fl
    gaps = np.flatnonzero(np.diff(idx) > max(1, int(merge_us * 1e-6 * fs)))
    starts = np.concatenate([[idx[0]], idx[gaps + 1]])
    ends = np.concatenate([idx[gaps], [idx[-1]]]) + 1
    min_len = int(min_us * 1e-6 * fs)
    return [(int(a), int(b)) for a, b in zip(starts, ends) if b - a >= min_len], fl


def inst_freq(x: np.ndarray, fs: float) -> np.ndarray:
    if len(x) < 2:
        return np.zeros(0)
    return np.angle(x[1:] * np.conj(x[:-1])) * fs / (2 * np.pi)


def occupied_bw(x: np.ndarray, fs: float, frac: float = 0.99) -> tuple[float, float]:
    """(occupied bandwidth holding `frac` of the power, power-weighted centre), both in Hz."""
    n = 1 << int(np.ceil(np.log2(max(64, len(x)))))
    X = np.fft.fftshift(np.abs(np.fft.fft(x * np.hanning(len(x)), n)) ** 2)
    f = np.fft.fftshift(np.fft.fftfreq(n, 1 / fs))
    tot = X.sum() + 1e-30
    c = np.cumsum(X) / tot
    lo = f[np.searchsorted(c, (1 - frac) / 2)]
    hi = f[min(len(f) - 1, np.searchsorted(c, 1 - (1 - frac) / 2))]
    return float(hi - lo), float(np.sum(f * X) / tot)


def burst_features(x: np.ndarray, fs: float) -> dict:
    """Shape of one packet. const_env = std/mean of |x| (OFDM ~0.5, GFSK/O-QPSK < 0.15)."""
    a = np.abs(x)
    bw, centre = occupied_bw(x, fs)
    fi = inst_freq(x, fs)
    return {"dur_us": len(x) / fs * 1e6, "power_db": float(10 * np.log10(np.mean(a ** 2) + 1e-20)),
            "const_env": float(np.std(a) / (np.mean(a) + 1e-12)), "bw_hz": bw, "centre_hz": centre,
            "if_std_hz": float(np.std(fi)) if len(fi) else 0.0}


def classify_burst(feat: dict) -> str:
    if feat["bw_hz"] >= 10e6 and feat["const_env"] > 0.25:
        return "wifi_ofdm"
    if feat["const_env"] < 0.2 and feat["bw_hz"] <= 3.2e6:
        return "gfsk" if feat["bw_hz"] < 1.6e6 else "oqpsk_or_gfsk2m"
    if feat["const_env"] < 0.2:
        return "constant_envelope_wide"
    return "other"


def snapshot_summary(iq: np.ndarray, fs: float, floor: float | None = None,
                     thresh_db: float = 6.0) -> dict:
    """Everything one snapshot tells you: duty cycle, packets by type, and whether it looks
    like a magnetron (busy the whole time, constant envelope, frequency wandering by MHz)."""
    segs, fl = segment(iq, fs, floor, thresh_db)
    busy = sum(b - a for a, b in segs)
    bursts = []
    for a, b in segs:
        f = burst_features(iq[a:b], fs)
        f["kind"] = classify_burst(f)
        f["start"], f["end"] = a, b
        f["truncated"] = a == 0 or b >= len(iq)
        bursts.append(f)
    duty = busy / len(iq)
    magnetron = False
    if duty > 0.7 and bursts:
        big = max(bursts, key=lambda f: f["end"] - f["start"])
        magnetron = big["const_env"] < 0.25 and big["if_std_hz"] > 300e3 and big["bw_hz"] > 1e6 \
            and big["kind"] != "wifi_ofdm"
    return {"duty": duty, "floor": fl, "bursts": bursts, "magnetron_like": magnetron,
            "env_scales": envelope_scales(iq, fs)}


def envelope_scales(iq: np.ndarray, fs: float, level: int = 8) -> list[float]:
    """Haar DWT energy fractions of the dB envelope, finest first: where in time-scale the
    activity lives. Short BLE packets load fine scales, long A-MPDUs coarse ones."""
    env = 10 * np.log10(power_envelope(iq, max(1, int(0.25e-6 * fs))) + 1e-20)
    n = 1 << int(np.floor(np.log2(len(env))))
    lvl = min(level, int(np.log2(n)) - 1)
    return [round(float(v), 4) for v in wavelets.scale_energies(env[:n], "haar", lvl)]


# ---------------------------------------------------------------- transmitter fingerprints
def msk_cfo(x: np.ndarray, fs: float, symbol_rate: float = 1e6) -> float | None:
    """Carrier offset of an MSK-like signal (Bluetooth GFSK, h = 0.5), independent of the data.

    Squaring an MSK signal leaves two spectral lines at 2*cfo +/- symbol_rate/2; their midpoint
    over 4 is the offset. Plain averaging of instantaneous frequency is biased by the bits.
    """
    n = 1 << int(np.ceil(np.log2(len(x) * 4)))
    y = x.astype(np.complex128) ** 2
    Y = np.abs(np.fft.fft(y * np.hanning(len(y)), n))
    f = np.fft.fftfreq(n, 1 / fs)
    coarse = 2 * float(np.median(inst_freq(x, fs)))
    lines = []
    for side in (-1, 1):
        target = coarse + side * symbol_rate / 2
        sel = np.flatnonzero(np.abs(f - target) < 0.15 * symbol_rate)
        if sel.size < 3:
            return None
        k = sel[np.argmax(Y[sel])]
        if Y[k] < 4 * np.median(Y[sel]):
            return None
        a, b, c = np.log(Y[k - 1] + 1e-30), np.log(Y[k] + 1e-30), np.log(Y[(k + 1) % n] + 1e-30)
        den = a - 2 * b + c
        lines.append(f[k] + (0.5 * (a - c) / den * fs / n if den < 0 else 0.0))
    return 0.25 * (lines[0] + lines[1])


def transient_vector(iq: np.ndarray, fs: float, start: int, end: int, lead_us: float = 2.0,
                     body_us: float = 6.0, grid_hz: float = 1e6,
                     symbol_rate: float = 1e6) -> np.ndarray | None:
    """Fingerprint of one constant-envelope packet from its turn-on transient.

    Features (each roughly unit scale):
      cfo        carrier offset from the nearest `grid_hz` channel point, in 10s of kHz. The
                 board's own LO error is common to every device it hears, so it cancels in
                 comparisons.
      iq_imb     |E[x^2]| / E[|x|^2] over the packet body: transmitter I/Q imbalance and DC.
      rise       10-90 % rise time of the envelope, microseconds.
      ramp_scales  db4 DWT energy fractions of the normalised turn-on envelope (amplifier ramp).
      settle_scales db4 DWT energy fractions of instantaneous frequency during turn-on (PLL settling).
    Returns None when the packet start was not captured or the packet is too short.
    """
    pre, body = int(lead_us * 1e-6 * fs), int(body_us * 1e-6 * fs)
    if start - pre < 0 or end - start < 2 * body:
        return None
    seg = iq[start - pre:start + body]
    a = np.abs(seg)
    steady = float(np.median(np.abs(iq[start + body:end]))) + 1e-12
    env = a / steady
    try:
        r10 = int(np.argmax(env > 0.1)); r90 = int(np.argmax(env > 0.9))
    except ValueError:
        return None
    rise_us = max(0, r90 - r10) / fs * 1e6
    x = iq[start + body // 2:end]
    fi = inst_freq(x, fs)
    centre = msk_cfo(x, fs, symbol_rate)
    if centre is None:                              # fall back to the FSK tone-cluster midpoint
        mid = float(np.median(fi))
        hi, lo = fi[fi > mid], fi[fi <= mid]
        centre = 0.5 * (float(np.median(hi)) + float(np.median(lo))) if len(hi) and len(lo) else mid
    cfo = (centre - grid_hz * np.round(centre / grid_hz)) / 1e4
    imb = float(np.abs(np.mean(x ** 2)) / (np.mean(np.abs(x) ** 2) + 1e-12))
    m = 1 << int(np.floor(np.log2(len(env))))
    lvl = max(1, min(4, int(np.log2(m)) - 3))
    ramp = wavelets.scale_energies(env[:m] - env[:m].mean(), "db4", lvl) if m >= 16 else np.zeros(lvl + 1)
    fseg = inst_freq(seg, fs)
    fseg = (fseg - np.median(fseg)) / 1e5
    m2 = 1 << int(np.floor(np.log2(max(2, len(fseg)))))
    settle = wavelets.scale_energies(fseg[:m2], "db4", lvl) if m2 >= 16 else np.zeros(lvl + 1)
    return np.concatenate([[cfo, imb * 10, rise_us], ramp, settle]).astype(np.float64)


class FingerprintBook:
    """Enrolled devices: a centroid and spread per label. Nearest-centroid matching with a
    per-feature scaled distance; unknown packets are counted, never stored."""

    def __init__(self, entries: dict | None = None):
        self.entries = entries or {}

    def enroll(self, label: str, vectors: list[np.ndarray]) -> dict:
        V = np.array(vectors)
        if len(V) < 5:
            raise ValueError("need at least 5 packets to enroll a device")
        med = np.median(V, axis=0)
        mad = 1.4826 * np.median(np.abs(V - med), axis=0)
        # Spread floors: CFO 3 kHz (crystals drift with temperature), I/Q 0.01, rise 0.1 us,
        # wavelet shares 0.02. Tighter than this would reject the same device on a warm day.
        floors = np.full(V.shape[1], 0.02)
        floors[:3] = [0.3, 0.1, 0.1]
        self.entries[label] = {"centroid": med.tolist(), "spread": np.maximum(mad, floors).tolist(),
                               "n": len(V)}
        return self.entries[label]

    def match(self, v: np.ndarray, max_dist: float = 3.0, max_z: float = 5.0) -> tuple[str | None, float]:
        """Nearest enrolled device by RMS scaled distance. A packet also fails a device if any
        single feature is more than `max_z` spreads off (an RMS over many quiet features would
        otherwise hide one decisive mismatch, such as a 15 kHz carrier offset)."""
        best, best_d = None, np.inf
        for label, e in self.entries.items():
            c, s = np.array(e["centroid"]), np.array(e["spread"])
            if len(c) != len(v):
                continue
            z = np.abs((v - c) / s)
            d = float(np.sqrt(np.mean(z ** 2)))
            if z.max() > max_z:
                d = max(d, max_dist + float(z.max()))
            if d < best_d:
                best, best_d = label, d
        return (best, best_d) if best_d <= max_dist else (None, best_d)


def count_clusters(vectors: list[np.ndarray], radius: float = 3.0) -> int:
    """Rough number of distinct transmitters among unmatched packets (leader clustering on
    robust-scaled vectors). Only the count leaves this function."""
    if not vectors:
        return 0
    V = np.array(vectors)
    s = 1.4826 * np.median(np.abs(V - np.median(V, axis=0)), axis=0) + 0.05
    leaders: list[np.ndarray] = []
    for v in V / s:
        if not any(np.sqrt(np.mean((v - L) ** 2)) <= radius for L in leaders):
            leaders.append(v)
    return len(leaders)

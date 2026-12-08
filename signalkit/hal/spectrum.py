"""Spectrum helpers shared by every streaming device. They only need `read(n, discard)`,
`tune(hz)`, `.freq` and `.rate`, so a new backend gets `power_spectrum` and `sweep` for free."""
from __future__ import annotations

import numpy as np


def power_spectrum(dev, n_fft: int = 1024, n_avg: int = 16) -> tuple[np.ndarray, np.ndarray]:
    """Averaged spectrum around the current frequency: (absolute Hz, dBFS)."""
    x = dev.read(n_fft * n_avg, discard=n_fft * 4)
    if x.ndim > 1:                                  # multichannel: first channel
        x = x[0]
    win = np.hanning(n_fft).astype(np.float32)
    frames = x[: n_fft * n_avg].reshape(n_avg, n_fft) * win
    p = np.mean(np.abs(np.fft.fftshift(np.fft.fft(frames, axis=1), axes=1)) ** 2, axis=0)
    p /= (np.sum(win) ** 2)
    f = dev.freq + np.fft.fftshift(np.fft.fftfreq(n_fft, 1 / dev.rate))
    return f, 10 * np.log10(p + 1e-20)


def sweep(dev, start_hz: float, stop_hz: float, bin_hz: float = 10_000, n_avg: int = 8,
          keep: float = 0.75) -> tuple[np.ndarray, np.ndarray]:
    """Hop across a band and stitch the middle `keep` fraction of each hop (rtl_power-style)."""
    n_fft = int(2 ** np.ceil(np.log2(dev.rate / bin_hz)))
    span = dev.rate * keep
    freqs, power = [], []
    center = start_hz + span / 2
    while center - span / 2 < stop_hz:
        dev.tune(center)
        f, p = dev.power_spectrum(n_fft, n_avg)
        m = np.abs(f - center) <= span / 2
        freqs.append(f[m]); power.append(p[m])
        center += span
    f, p = np.concatenate(freqs), np.concatenate(power)
    m = (f >= start_hz) & (f <= stop_hz)
    return f[m], p[m]

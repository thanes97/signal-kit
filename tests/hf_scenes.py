"""Synthetic HF scenes for the simulator: WWV with a real time code, plain carriers, IBP beacons."""
import datetime as dt

import numpy as np

from signalkit.apps.wwv_clock import encode_frame

WIDTH_S = {0: 0.170, 1: 0.470, "M": 0.770, None: 0.0}


def wwv_scene(utc0: float, f0: float = 10e6, level: float = 0.2, noise: float = 0.01,
              seed: int = 1):
    """WWV-like AM: carrier, 5 ms 1000 Hz ticks (none at :29/:59), 100 Hz BCD pulses.

    utc0 is the UTC (unix seconds) at simulator time 0.
    """
    rng = np.random.default_rng(seed)
    frames: dict[int, list] = {}

    def frame(minute_start):
        if minute_start not in frames:
            frames[minute_start] = encode_frame(dt.datetime.fromtimestamp(minute_start, dt.timezone.utc))
        return frames[minute_start]

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        abs_t = utc0 + t
        sec = np.floor(abs_t).astype(np.int64)
        frac = abs_t - sec
        som = sec % 60
        width = np.zeros(n)
        for s in np.unique(sec):
            sym = frame(int(s - s % 60))[int(s % 60)]
            width[sec == s] = WIDTH_S[sym]
        tick = ((frac < 0.005) & (som != 29) & (som != 59)) * np.sin(2 * np.pi * 1000 * abs_t)
        sub = ((frac >= 0.030) & (frac < 0.030 + width)) * np.sin(2 * np.pi * 100 * abs_t)
        am = 1 + 0.5 * tick + 0.3 * sub
        x = np.zeros(n, dtype=np.complex128)
        if abs(f0 - center) < 0.45 * rate:
            x = level * am * np.exp(2j * np.pi * (f0 - center) * t)
        x = x + noise * (rng.normal(size=n) + 1j * rng.normal(size=n))
        return x.astype(np.complex64)
    return scene


def carriers_scene(carriers: dict, noise: float = 0.01, seed: int = 2, level_fn=None):
    """Unmodulated carriers {freq_hz: amplitude}. level_fn(freq, t) can scale them over time."""
    rng = np.random.default_rng(seed)

    def scene(center, rate, n, t0):
        t = t0 + np.arange(n) / rate
        x = noise * (rng.normal(size=n) + 1j * rng.normal(size=n))
        for f, a in carriers.items():
            if abs(f - center) < rate / 2:
                amp = a * (level_fn(f, t) if level_fn else 1.0)
                x = x + amp * np.exp(2j * np.pi * (f - center) * t)
        return x.astype(np.complex64)
    return scene

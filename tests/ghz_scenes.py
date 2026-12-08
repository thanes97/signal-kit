"""Synthetic 2.4 GHz scenes for the ESP-SDR simulator: Wi-Fi OFDM, Bluetooth-like GFSK devices
with individual turn-on transients, and a microwave-oven magnetron."""
import numpy as np


def gfsk(rng, fs, n_bits, rate=1e6, dev=250e3):
    sps = int(fs / rate)
    bits = rng.integers(0, 2, n_bits) * 2 - 1
    f = np.repeat(bits, sps).astype(float)
    g = np.exp(-0.5 * (np.arange(-2 * sps, 2 * sps + 1) / (0.6 * sps)) ** 2)
    f = np.convolve(f, g / g.sum(), "same") * dev
    return f


class Device:
    """A Bluetooth-ish transmitter with its own CFO, ramp, settling wobble and I/Q imbalance."""

    def __init__(self, cfo_hz, rise_us, settle_hz, imb, amp=0.5, rate_per_snapshot=0.8, seed=0):
        self.cfo, self.rise, self.settle, self.imb, self.amp = cfo_hz, rise_us, settle_hz, imb, amp
        self.p = rate_per_snapshot
        self.seed = seed

    def packet(self, rng, fs, n_bits=200):
        f = gfsk(rng, fs, n_bits)
        n = len(f)
        t = np.arange(n) / fs
        f = f + self.cfo + self.settle * np.exp(-t / 2e-6) * np.cos(2 * np.pi * 1.5e6 * t)
        ph = 2 * np.pi * np.cumsum(f) / fs
        env = 1 - np.exp(-t / (self.rise * 1e-6 / 2.2))
        x = env * np.exp(1j * ph)
        x = x + self.imb * np.conj(x)
        return self.amp * x


def ofdm_packet(rng, fs, n, bw=16.6e6, amp=0.3):
    X = (rng.normal(size=n) + 1j * rng.normal(size=n))
    f = np.fft.fftfreq(n, 1 / fs)
    X[np.abs(f) > bw / 2] = 0
    x = np.fft.ifft(X)
    return amp * x / (np.sqrt(np.mean(np.abs(x) ** 2)) + 1e-12)


def scene(devices=(), wifi=None, magnetron=False, noise=0.01, ble_mhz=2426, seed=7):
    """wifi: {center_mhz: duty} OFDM traffic; devices transmit on `ble_mhz`."""
    rng = np.random.default_rng(seed)
    wifi = wifi or {}

    def fn(center, fs, n, t0):
        x = noise * (rng.normal(size=n) + 1j * rng.normal(size=n))
        t = t0 + np.arange(n) / fs
        for mhz, duty in wifi.items():
            off = mhz * 1e6 - center
            if abs(off) > fs / 2 + 8e6:
                continue
            pos = 0
            while pos < n:
                L = int(rng.uniform(40e-6, 600e-6) * fs)
                if rng.random() < duty:
                    seg = ofdm_packet(rng, fs, min(L, n - pos))
                    x[pos:pos + len(seg)] += seg * np.exp(2j * np.pi * off * t[pos:pos + len(seg)])
                pos += L + int(16e-6 * fs)
        off_ble = ble_mhz * 1e6 - center
        if abs(off_ble) < fs / 2 - 1e6:
            for d in devices:
                if rng.random() < d.p:
                    pkt = d.packet(rng, fs)
                    start = int(rng.uniform(0.05, 0.6) * max(1, n - len(pkt)))
                    seg = pkt[: n - start]
                    x[start:start + len(seg)] += seg * np.exp(2j * np.pi * off_ble * t[start:start + len(seg)])
        if magnetron and abs(2450e6 - center) < fs / 2 - 2e6:
            on = (t % (1 / 60)) < (1 / 120)
            if on.any():
                f = 2450e6 - center + 1.5e6 * np.sin(2 * np.pi * 3e3 * t) + 300e3 * np.sin(2 * np.pi * 47e3 * t)
                ph = 2 * np.pi * np.cumsum(f) / fs
                x = x + on * 0.4 * np.exp(1j * ph)
        return x.astype(np.complex64)
    return fn

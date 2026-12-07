"""GPS L1 C/A: code generator and FFT-based acquisition (which satellites are in view, and how strong).

Acquisition answers "which PRNs can I hear, at what Doppler and code phase, how strong?" from raw
IQ recorded at 1575.42 MHz. That alone maps sky obstructions; a full position fix needs tracking
and navigation decoding, which the `gps` app hands to GNSS-SDR.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

L1_HZ = 1_575_420_000
CHIP_RATE = 1_023_000
CODE_LEN = 1023

# G2 output taps (1-based) for PRN 1-32 (IS-GPS-200 table 3-Ia).
G2_TAPS = {
    1: (2, 6), 2: (3, 7), 3: (4, 8), 4: (5, 9), 5: (1, 9), 6: (2, 10), 7: (1, 8), 8: (2, 9),
    9: (3, 10), 10: (2, 3), 11: (3, 4), 12: (5, 6), 13: (6, 7), 14: (7, 8), 15: (8, 9),
    16: (9, 10), 17: (1, 4), 18: (2, 5), 19: (3, 6), 20: (4, 7), 21: (5, 8), 22: (6, 9),
    23: (1, 3), 24: (4, 6), 25: (5, 7), 26: (6, 8), 27: (7, 9), 28: (8, 10), 29: (1, 6),
    30: (2, 7), 31: (3, 8), 32: (4, 9),
}


def ca_code(prn: int) -> np.ndarray:
    """1023-chip C/A code as 0/1."""
    g1 = [1] * 10
    g2 = [1] * 10
    s1, s2 = G2_TAPS[prn]
    out = np.empty(CODE_LEN, dtype=np.uint8)
    for i in range(CODE_LEN):
        out[i] = g1[9] ^ g2[s1 - 1] ^ g2[s2 - 1]
        f1 = g1[2] ^ g1[9]
        f2 = g2[1] ^ g2[2] ^ g2[5] ^ g2[7] ^ g2[8] ^ g2[9]
        g1 = [f1] + g1[:9]
        g2 = [f2] + g2[:9]
    return out


def sampled_code(prn: int, fs: float, n: int, code_freq: float = CHIP_RATE) -> np.ndarray:
    """±1 code sampled at fs for n samples."""
    chips = 1 - 2 * ca_code(prn).astype(np.float32)
    idx = (np.floor(np.arange(n) * code_freq / fs)).astype(int) % CODE_LEN
    return chips[idx]


@dataclass
class Acquisition:
    prn: int
    detected: bool
    doppler_hz: float
    code_phase_samples: int
    peak_ratio: float          # peak / mean of the search grid
    cn0_dbhz: float            # rough C/N0 estimate

    def as_dict(self) -> dict:
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def acquire(iq: np.ndarray, fs: float, prns=range(1, 33), doppler_max: float = 10_000,
            doppler_step: float = 500, n_ms: int = 10, threshold: float = 2.5) -> list[Acquisition]:
    """Parallel code-phase search over Doppler, `n_ms` 1-ms blocks combined non-coherently."""
    n = int(round(fs * 1e-3))
    blocks = iq[: n * n_ms].reshape(n_ms, n)
    t = np.arange(n) / fs
    dopplers = np.arange(-doppler_max, doppler_max + doppler_step / 2, doppler_step)
    results = []
    for prn in prns:
        code_fft = np.conj(np.fft.fft(sampled_code(prn, fs, n)))
        grid = np.zeros((len(dopplers), n))
        for k, fd in enumerate(dopplers):
            wipe = np.exp(-2j * np.pi * fd * (t[None, :] + np.arange(n_ms)[:, None] * 1e-3))
            corr = np.fft.ifft(np.fft.fft(blocks * wipe, axis=1) * code_fft, axis=1)
            grid[k] = np.sum(np.abs(corr) ** 2, axis=0)
        k, p = np.unravel_index(np.argmax(grid), grid.shape)
        peak = grid[k, p]
        # second-highest peak away from the main one (±1 chip) in the same Doppler row
        chip = int(np.ceil(fs / CHIP_RATE))
        row = grid[k].copy()
        row[max(0, p - chip):p + chip + 1] = 0
        ratio = float(peak / (np.max(row) + 1e-20))
        noise = float(np.mean(row))
        snr = max(peak / (noise + 1e-20) - 1, 1e-9)
        cn0 = 10 * np.log10(snr / (n_ms * 1e-3))          # rough: post-correlation SNR per second
        results.append(Acquisition(prn, ratio >= threshold, float(dopplers[k]), int(p), ratio,
                                   float(cn0)))
    return results

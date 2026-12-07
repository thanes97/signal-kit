"""Wavelets for radio signals: orthogonal DWT (Haar, db2, db4), denoising, scale energies,
and a Morlet continuous wavelet transform for scalograms. numpy only; uses PyWavelets if you
want more families (`pip install PyWavelets`), but nothing here needs it.

Periodic boundary handling makes the DWT exactly orthonormal: idwt(dwt(x)) == x.
"""
from __future__ import annotations

import numpy as np

# Orthonormal low-pass decomposition filters (sum = sqrt 2, sum of squares = 1).
FILTERS = {
    "haar": np.array([0.7071067811865476, 0.7071067811865476]),
    "db2": np.array([-0.12940952255092145, 0.22414386804185735,
                     0.836516303737469, 0.48296291314469025]),
    "db4": np.array([-0.010597401784997278, 0.032883011666982945, 0.030841381835986965,
                     -0.18703481171888114, -0.02798376941698385, 0.6308807679295904,
                     0.7148465705525415, 0.23037781330885523]),
}


def _filters(name: str) -> tuple[np.ndarray, np.ndarray]:
    h = FILTERS[name]
    g = h[::-1] * (-1) ** np.arange(len(h))                 # quadrature-mirror high-pass
    return h, g


def dwt(x: np.ndarray, wavelet: str = "db4") -> tuple[np.ndarray, np.ndarray]:
    """One level: (approximation, detail). len(x) must be even."""
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n % 2:
        raise ValueError("dwt needs an even-length signal")
    h, g = _filters(wavelet)
    idx = (2 * np.arange(n // 2)[:, None] + np.arange(len(h))[None, :]) % n
    seg = x[idx]
    return seg @ h, seg @ g


def idwt(a: np.ndarray, d: np.ndarray, wavelet: str = "db4") -> np.ndarray:
    h, g = _filters(wavelet)
    n = 2 * len(a)
    x = np.zeros(n)
    k = np.arange(len(a))
    for j in range(len(h)):
        np.add.at(x, (2 * k + j) % n, a * h[j] + d * g[j])
    return x


def wavedec(x: np.ndarray, wavelet: str = "db4", level: int | None = None) -> list[np.ndarray]:
    """Multi-level DWT: [cA_n, cD_n, ..., cD_1]. Pads (edge) to a multiple of 2**level."""
    x = np.asarray(x, dtype=np.float64)
    if level is None:
        level = max(1, int(np.log2(len(x) / len(FILTERS[wavelet]))))
    pad = (-len(x)) % (2 ** level)
    if pad:
        x = np.pad(x, (0, pad), mode="edge")
    coeffs, a = [], x
    for _ in range(level):
        a, d = dwt(a, wavelet)
        coeffs.append(d)
    return [a] + coeffs[::-1]


def waverec(coeffs: list[np.ndarray], wavelet: str = "db4") -> np.ndarray:
    a = coeffs[0]
    for d in coeffs[1:]:
        a = idwt(a, d, wavelet)
    return a


def denoise(x: np.ndarray, wavelet: str = "db4", level: int | None = None,
            mode: str = "soft", k: float = 1.0) -> np.ndarray:
    """Wavelet shrinkage with the universal threshold sigma*sqrt(2 ln N), sigma from finest-scale MAD."""
    n = len(x)
    coeffs = wavedec(x, wavelet, level)
    sigma = np.median(np.abs(coeffs[-1])) / 0.6745 + 1e-12
    thr = k * sigma * np.sqrt(2 * np.log(max(n, 2)))
    out = [coeffs[0]]
    for d in coeffs[1:]:
        if mode == "soft":
            out.append(np.sign(d) * np.maximum(np.abs(d) - thr, 0))
        else:
            out.append(d * (np.abs(d) > thr))
    return waverec(out, wavelet)[:n]


def scale_energies(x: np.ndarray, wavelet: str = "db4", level: int = 6) -> np.ndarray:
    """Fraction of signal energy in each detail scale (finest first) plus the approximation.

    A fingerprint of *when* things happen at which timescale: 2 ms bursts load the fine scales,
    slow fades load the coarse ones. Sums to 1.
    """
    x = np.asarray(x, dtype=np.float64)
    x = x - x.mean()
    coeffs = wavedec(x, wavelet, level)
    e = np.array([np.sum(c ** 2) for c in coeffs[1:][::-1]] + [np.sum(coeffs[0] ** 2)])
    return e / (e.sum() + 1e-20)


def cwt_morlet(x: np.ndarray, fs: float, freqs: np.ndarray, w0: float = 6.0) -> np.ndarray:
    """Complex Morlet CWT via FFT. Returns |coeffs| with shape (len(freqs), len(x))."""
    x = np.asarray(x)
    n = len(x)
    nfft = int(2 ** np.ceil(np.log2(2 * n)))
    X = np.fft.fft(x, nfft)
    omega = 2 * np.pi * np.fft.fftfreq(nfft, 1 / fs)
    out = np.empty((len(freqs), n))
    for i, f in enumerate(freqs):
        s = w0 / (2 * np.pi * f)                               # scale for centre frequency f
        psi_hat = np.pi ** -0.25 * np.exp(-0.5 * (s * omega - w0) ** 2) * (omega > 0)
        out[i] = np.abs(np.fft.ifft(X * psi_hat * np.sqrt(2 * np.pi * s * fs))[:n])
    return out


def save_scalogram(path, x: np.ndarray, fs: float, fmin: float | None = None,
                   fmax: float | None = None, n_freqs: int = 64, title: str = "") -> str:
    """Render a CWT scalogram PNG (needs matplotlib). Returns the path."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fmax = fmax or fs / 4
    fmin = fmin or max(fs / len(x) * 8, fmax / 512)
    freqs = np.geomspace(fmin, fmax, n_freqs)
    S = cwt_morlet(x, fs, freqs)
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.imshow(20 * np.log10(S + 1e-9), aspect="auto", origin="lower", cmap="magma",
              extent=[0, len(x) / fs, 0, n_freqs])
    ticks = np.linspace(0, n_freqs - 1, 6).astype(int)
    ax.set_yticks(ticks)
    ax.set_yticklabels([f"{freqs[t]:.3g}" for t in ticks])
    ax.set_xlabel("time (s)")
    ax.set_ylabel("frequency (Hz)")
    ax.set_title(title or "Morlet scalogram")
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return str(path)

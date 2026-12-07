"""Core DSP building blocks (numpy only)."""
from __future__ import annotations

import wave

import numpy as np


def firwin_lowpass(num_taps: int, cutoff_hz: float, fs: float) -> np.ndarray:
    """Hamming-windowed sinc low-pass, unity DC gain."""
    n = np.arange(num_taps) - (num_taps - 1) / 2
    h = np.sinc(2 * cutoff_hz / fs * n) * np.hamming(num_taps)
    return (h / h.sum()).astype(np.float32)


def freq_shift(x: np.ndarray, shift_hz: float, fs: float, t0: float = 0.0) -> np.ndarray:
    """Multiply by exp(-j2*pi*f*t): moves a signal at +shift_hz down to 0 Hz."""
    t = t0 + np.arange(len(x)) / fs
    return (x * np.exp(-2j * np.pi * shift_hz * t)).astype(np.complex64)


def decimate(x: np.ndarray, factor: int, fs: float, taps: int = 127) -> np.ndarray:
    """Low-pass then keep every `factor`-th sample.

    Short inputs use a windowed-sinc FIR. Long inputs (or big factors) filter in the frequency
    domain with a raised-cosine edge, which is both sharper and far faster than a long FIR.
    """
    if factor == 1:
        return x
    if len(x) < 65_536 and factor <= 16:
        h = firwin_lowpass(taps, 0.45 * fs / factor, fs)
        return np.convolve(x, h, mode="same")[::factor]
    n = len(x)
    nfft = 1 << int(np.ceil(np.log2(n)))
    X = np.fft.fft(x, nfft)
    f = np.abs(np.fft.fftfreq(nfft, 1 / fs))
    out_fs = fs / factor
    lo, hi = 0.40 * out_fs, 0.50 * out_fs
    mask = np.clip((hi - f) / (hi - lo), 0, 1)
    mask = 0.5 - 0.5 * np.cos(np.pi * mask)                    # raised-cosine transition
    y = np.fft.ifft(X * mask)[:n]
    return y[::factor].astype(np.complex64 if np.iscomplexobj(x) else np.float32)


def channelize(x: np.ndarray, fs: float, offset_hz: float, out_fs: float) -> tuple[np.ndarray, float]:
    """Shift a channel at `offset_hz` to baseband and decimate to roughly `out_fs`."""
    factor = max(1, int(round(fs / out_fs)))
    return decimate(freq_shift(x, offset_hz, fs), factor, fs), fs / factor


def fft_channelize(x: np.ndarray, fs: float, offsets_hz, out_fs: float,
                   passband_hz: float | None = None) -> tuple[list[np.ndarray], float]:
    """Extract several channels from one block with a single FFT.

    Each channel is the band around its offset, shifted to 0 Hz, with a raised-cosine edge
    between `passband_hz/2` and `out_fs/2`, returned at about `out_fs`. Much cheaper than one
    channelize() per station when you track many at once.
    """
    n = len(x)
    m = max(8, int(round(n * out_fs / fs)))
    X = np.fft.fft(x)
    df = fs / n
    k = np.fft.fftfreq(m, 1 / m).astype(int)                  # output bin order: 0..m/2, -m/2..-1
    f_rel = k * df
    half_pass = (passband_hz or 0.8 * out_fs) / 2
    edge = np.clip((out_fs / 2 - np.abs(f_rel)) / max(out_fs / 2 - half_pass, df), 0, 1)
    taper = 0.5 - 0.5 * np.cos(np.pi * edge)
    out = []
    for off in offsets_hz:
        centre = int(round(off / df))
        bins = X[(centre + k) % n] * taper
        out.append((np.fft.ifft(bins) * (m / n)).astype(np.complex64))
    return out, fs * m / n


def fm_demod(x: np.ndarray) -> np.ndarray:
    """Instantaneous frequency in radians/sample (multiply by fs/2pi for Hz)."""
    return np.angle(x[1:] * np.conj(x[:-1])).astype(np.float32)


def am_demod(x: np.ndarray) -> np.ndarray:
    env = np.abs(x).astype(np.float32)
    return env - env.mean()


def deemphasis(audio: np.ndarray, fs: float, tau: float = 75e-6) -> np.ndarray:
    a = np.exp(-1 / (fs * tau))
    try:
        from scipy.signal import lfilter
        return lfilter([1 - a], [1, -a], audio).astype(np.float32)
    except ImportError:
        y = np.empty_like(audio)
        acc = 0.0
        for i, v in enumerate(audio):
            acc = (1 - a) * v + a * acc
            y[i] = acc
        return y


def resample_linear(x: np.ndarray, fs_in: float, fs_out: float) -> np.ndarray:
    n_out = int(len(x) * fs_out / fs_in)
    return np.interp(np.arange(n_out) * fs_in / fs_out, np.arange(len(x)), x).astype(np.float32)


def psd_db(x: np.ndarray, fs: float, n_fft: int = 1024) -> tuple[np.ndarray, np.ndarray]:
    """Welch-averaged power spectral density, centered (Hz offsets, dB)."""
    n = (len(x) // n_fft) * n_fft
    win = np.hanning(n_fft)
    frames = x[:n].reshape(-1, n_fft) * win
    p = np.mean(np.abs(np.fft.fftshift(np.fft.fft(frames, axis=1), axes=1)) ** 2, axis=0)
    return np.fft.fftshift(np.fft.fftfreq(n_fft, 1 / fs)), 10 * np.log10(p / np.sum(win) ** 2 + 1e-20)


def frame_power_db(x: np.ndarray, frame: int) -> np.ndarray:
    """Mean power per non-overlapping frame, dB."""
    n = (len(x) // frame) * frame
    return 10 * np.log10(np.mean(np.abs(x[:n].reshape(-1, frame)) ** 2, axis=1) + 1e-20)


def tone_power(x: np.ndarray, freq_hz: float, fs: float) -> float:
    """Single-bin DFT power (Goertzel-equivalent) at freq_hz."""
    n = np.arange(len(x))
    return float(np.abs(np.sum(x * np.exp(-2j * np.pi * freq_hz * n / fs))) ** 2 / len(x) ** 2)


def robust_noise(x: np.ndarray) -> tuple[float, float]:
    """(median, sigma) with sigma from the median absolute deviation."""
    med = float(np.median(x))
    return med, float(1.4826 * np.median(np.abs(x - med)) + 1e-12)


def segments_above(mask: np.ndarray, min_len: int = 1, max_gap: int = 0) -> list[tuple[int, int]]:
    """[start, end) index runs where mask is true, merging gaps up to max_gap."""
    idx = np.flatnonzero(mask)
    if idx.size == 0:
        return []
    runs, start, prev = [], idx[0], idx[0]
    for i in idx[1:]:
        if i - prev > max_gap + 1:
            runs.append((start, prev + 1))
            start = i
        prev = i
    runs.append((start, prev + 1))
    return [(a, b) for a, b in runs if b - a >= min_len]


def write_wav(path, audio: np.ndarray, fs: int) -> None:
    a = np.asarray(audio, dtype=np.float32)
    peak = float(np.max(np.abs(a))) or 1.0
    pcm = (a / peak * 0.9 * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(fs))
        w.writeframes(pcm.tobytes())

"""ADALM-Pluto and Pluto+ (AD9363/AD9364 + Zynq) through libiio, with the same streaming API as
`hal.Radio`, so streaming apps run on it unchanged.

    from signalkit.hal.iio import IioRadio
    with IioRadio.open({"driver": "iio", "uri": "ip:192.168.2.1", "model": "pluto+"}) as r:
        r.tune(2437e6); r.set_sample_rate(4e6); r.set_gain(40)
        x = r.capture(0.1)                   # complex64, scaled to [-1, 1]
        a, b = r.read_channels(4096)         # Pluto+ / two-channel: phase-locked pair

Backends: `PyAdiBackend` (pyadi-iio; `pip install pyadi-iio`) for hardware, `SimIioBackend` for
tests and `uri = "sim"`. The hardware backend follows pyadi-iio's documented attributes but has
not been run on a real Pluto yet; `signalkit info --device NAME` is the first thing to try.

What differs from an RTL dongle, and how it's handled:
- No HF: 70 MHz-6 GHz (Pluto+ / ad9364) or 325 MHz-3.8 GHz (stock Pluto). Caps say so, so the
  arbiter never hands it an HF app.
- 12-bit samples, gain 0-73 dB in 1 dB steps, hardware AGC ("slow_attack") for gain None.
- Gapless streaming tops out at the link (USB 2 ~4-6 MS/s, Ethernet more). `stream()` warns
  once if asked to stream faster than `caps.stream_rate_hz`; snapshots can use the full 61.44 MS/s.
- Crystal correction (`set_ppm`) is applied to the LO in software; ±25 ppm on a stock Pluto is
  ±60 kHz at 2.4 GHz, so calibrate before trusting absolute frequencies (Pluto+: 0.5 ppm).
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Iterator

import numpy as np

from . import spectrum as _spectrum
from .caps import Caps, caps_for

log = logging.getLogger("signalkit.iio")
C = 299_792_458.0
FULL_SCALE = 2048.0                     # AD936x: 12-bit samples sign-extended to 16 bits


# ------------------------------------------------------------------------------- backends
class PyAdiBackend:
    """pyadi-iio wrapper. One- or two-channel receive."""

    def __init__(self, uri: str, channels: int = 1):
        try:
            import adi  # type: ignore
        except ImportError as ex:
            raise RuntimeError("Pluto support needs pyadi-iio: pip install pyadi-iio "
                               "(and libiio: apt install libiio0 / brew install libiio)") from ex
        self.channels = channels
        self.sdr = adi.ad9361(uri) if channels > 1 else adi.Pluto(uri)
        if channels > 1:
            self.sdr.rx_enabled_channels = [0, 1]
        self._buf = 0

    def set_lo(self, hz: int) -> None:
        self.sdr.rx_lo = int(hz)

    def set_rate(self, hz: float) -> float:
        self.sdr.sample_rate = int(hz)
        self.sdr.rx_rf_bandwidth = int(min(hz, 56e6))
        return float(self.sdr.sample_rate)

    def set_gain(self, db: float | None) -> None:
        for ch in range(self.channels):
            if db is None:
                setattr(self.sdr, f"gain_control_mode_chan{ch}", "slow_attack")
            else:
                setattr(self.sdr, f"gain_control_mode_chan{ch}", "manual")
                setattr(self.sdr, f"rx_hardwaregain_chan{ch}", float(db))

    def read(self, n: int) -> np.ndarray:
        if n != self._buf:
            self.sdr.rx_buffer_size = int(n)
            self._buf = n
        x = self.sdr.rx()
        x = np.vstack(x) if isinstance(x, (list, tuple)) else np.asarray(x)[None, :]
        return (x / FULL_SCALE).astype(np.complex64)

    def close(self) -> None:
        try:
            self.sdr.rx_destroy_buffer()
        except Exception:
            pass


Scene = Callable[[float, float, int, float], np.ndarray]


class SimIioBackend:
    """Simulated Pluto. `scene(center_hz, fs, n, t0) -> complex samples` (same signature as the
    ESP-SDR simulator's). `read_gap_s` models host time between separate reads (snapshot use:
    retunes and processing; ESP-SDR's simulator does the same). With two channels, a source at `aoa_deg` reaches antenna 2 with the
    phase lag of an `spacing_m` baseline, plus a fixed `chan_offset_rad` (cable/IC mismatch,
    which is what calibration removes)."""

    def __init__(self, scene: Scene | None = None, channels: int = 1, xo_ppm: float = 0.0,
                 aoa_deg: float | None = None, spacing_m: float | None = None,
                 chan_offset_rad: float = 0.7, noise: float = 0.01, seed: int = 0,
                 read_gap_s: float = 0.0):
        self.scene = scene or (lambda c, fs, n, t0: np.zeros(n, complex))
        self.channels = channels
        self.xo_ppm = xo_ppm
        self.aoa_deg, self.spacing_m, self.offset = aoa_deg, spacing_m, chan_offset_rad
        self.noise = noise
        self.rng = np.random.default_rng(seed)
        self.lo = 0.0
        self.rate = 4e6
        self.gain_db: float | None = None
        self.t = 0.0
        self.reads = 0
        self.read_gap_s = read_gap_s        # host time between separate reads (0 = back to back)

    def set_lo(self, hz: int) -> None:
        self.lo = float(hz)

    def set_rate(self, hz: float) -> float:
        self.rate = float(hz)
        return self.rate

    def set_gain(self, db: float | None) -> None:
        self.gain_db = db

    def read(self, n: int) -> np.ndarray:
        true_lo = self.lo * (1 + self.xo_ppm / 1e6)
        sig = np.asarray(self.scene(true_lo, self.rate, n, self.t), dtype=np.complex128)
        self.t += n / self.rate + self.read_gap_s
        self.reads += 1
        out = np.empty((self.channels, n), dtype=np.complex64)
        def noise():
            return self.noise * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)) / np.sqrt(2)
        out[0] = sig + noise()
        for ch in range(1, self.channels):
            phase = self.offset
            if self.aoa_deg is not None:
                lam = C / max(true_lo, 1.0)
                d = self.spacing_m or lam / 2
                phase += 2 * np.pi * d * np.sin(np.radians(self.aoa_deg)) / lam
            out[ch] = sig * np.exp(1j * phase) + noise()
        return out

    def close(self) -> None:
        pass


# ------------------------------------------------------------------------------- radio
class IioRadio:
    def __init__(self, backend, caps: Caps, ppm: float = 0.0, name: str = ""):
        self.b = backend
        self.caps = caps
        self.name = name
        self.freq = 0.0
        self.rate = 0.0
        self.gain_db: float | None = None
        self.ppm = 0.0
        self.clip_fraction = 0.0
        self.samples_streamed = 0
        self.digital_agc = False
        self.bias_tee = False
        self.direct_sampling = 0
        self._warned_rate = False
        self.set_sample_rate(min(4e6, caps.max_rate_hz))
        self.tune(max(caps.ranges_hz[0][0], 100e6))
        self.set_gain(None)
        if ppm:
            self.set_ppm(ppm)

    @classmethod
    def open(cls, spec: dict, ppm: float = 0.0, sim_scene: Scene | None = None, **sim_kw) -> "IioRadio":
        caps = caps_for({"driver": "iio", **spec})
        uri = str(spec.get("uri", "ip:192.168.2.1"))
        import os
        if sim_scene is not None or uri == "sim" or os.environ.get("SIGNALKIT_SIM") == "1":
            backend = SimIioBackend(sim_scene, channels=caps.channels, **sim_kw)
        else:
            backend = PyAdiBackend(uri, channels=caps.channels)
        return cls(backend, caps, ppm=ppm, name=spec.get("name", ""))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self.b.close()

    @property
    def serial(self) -> str | None:
        return self.name or None

    # ---------------------------------------------------------------- tuning
    def tune(self, freq_hz: float) -> None:
        freq_hz = float(freq_hz)
        if not self.caps.covers(freq_hz):
            raise ValueError(f"{freq_hz / 1e6:.3f} MHz is outside this device's range "
                             f"{[(a / 1e6, b / 1e6) for a, b in self.caps.ranges_hz]} MHz")
        self.b.set_lo(int(round(freq_hz / (1 + self.ppm / 1e6))))
        self.freq = freq_hz

    def set_sample_rate(self, rate_hz: float) -> float:
        rate_hz = min(float(rate_hz), self.caps.max_rate_hz)
        self.rate = self.b.set_rate(rate_hz)
        return self.rate

    def set_ppm(self, ppm: float) -> float:
        self.ppm = float(ppm)
        if self.freq:
            self.tune(self.freq)
        return self.ppm

    # ---------------------------------------------------------------- gain
    @staticmethod
    def gains_db() -> list[float]:
        return [float(g) for g in range(0, 74)]

    def set_gain(self, db: float | None) -> float | None:
        db = None if db is None else float(min(73, max(0, round(db))))
        self.b.set_gain(db)
        self.gain_db = db
        return db

    def set_digital_agc(self, on: bool) -> None:
        self.digital_agc = False                 # AD936x has no separate digital AGC: no-op

    def measurement_mode(self, gain_db: float | None = 40.0, stages: dict | None = None) -> dict:
        self.set_gain(gain_db if gain_db is not None else 40.0)
        return {"gain_db": self.gain_db, "agc": False}

    def set_bias_tee(self, on: bool) -> None:
        if on:
            raise RuntimeError("Pluto has no bias tee; power the antenna/LNA separately")

    def set_direct_sampling(self, mode: int) -> None:
        if mode:
            raise RuntimeError("Pluto has no HF direct sampling (70 MHz minimum)")

    def check_stream(self, seconds: float = 2.0, **_) -> dict:
        """No counter test pattern on the AD936x: time sustained reads instead. ok means the host
        kept up with the configured rate for `seconds` (a hint, not a sample-exact proof)."""
        n = 1 << 16
        need = int(seconds * self.rate)
        t0 = time.perf_counter()
        got = 0
        while got < need:
            got += self.read(n).shape[-1]
        elapsed = time.perf_counter() - t0
        rate = got / max(elapsed, 1e-9)
        return {"samples": got, "achieved_sps": rate, "ok": rate >= self.rate * 0.98,
                "rated_stream_sps": self.caps.stream_rate_hz}

    # ---------------------------------------------------------------- samples
    def _read_all(self, n: int) -> np.ndarray:
        x = self.b.read(int(n))
        self.clip_fraction = float(np.mean((np.abs(x.real) > 0.99) | (np.abs(x.imag) > 0.99)))
        return x

    def read(self, n_samples: int, discard: int = 0) -> np.ndarray:
        """First channel, complex64 in [-1, 1] (same as `Radio.read`)."""
        if discard:
            self._read_all(discard)
        return self._read_all(n_samples)[0]

    def read_channels(self, n_samples: int, discard: int = 0) -> np.ndarray:
        """All channels, shape (channels, n). On a two-channel device the pair shares one LO, so
        their phase difference is the geometry (plus a fixed offset to calibrate out)."""
        if discard:
            self._read_all(discard)
        return self._read_all(n_samples)

    def stream(self, chunk_samples: int = 1 << 16) -> Iterator[np.ndarray]:
        if self.rate > self.caps.stream_rate_hz and not self._warned_rate:
            log.warning("streaming at %.2f MS/s, above this link's rated gapless %.2f MS/s: expect gaps",
                        self.rate / 1e6, self.caps.stream_rate_hz / 1e6)
            self._warned_rate = True
        self.samples_streamed = 0
        while True:
            iq = self._read_all(chunk_samples)[0]
            self.samples_streamed += len(iq)
            yield iq

    def capture(self, seconds: float, discard_s: float = 0.05) -> np.ndarray:
        return self.read(int(seconds * self.rate), discard=int(discard_s * self.rate))

    def capture_to_file(self, path, seconds: float, fmt: str = "cf32") -> int:
        """Record IQ: 'cf32' (complex float32, SigMF ci/cf32_le) or 'cs16' (int16 pairs)."""
        total = int(seconds * self.rate)
        written = 0
        with open(path, "wb") as f:
            for iq in self.stream(min(1 << 16, total)):
                iq = iq[: total - written]
                if fmt == "cs16":
                    v = np.empty(2 * len(iq), dtype=np.int16)
                    v[0::2] = np.round(iq.real * FULL_SCALE)
                    v[1::2] = np.round(iq.imag * FULL_SCALE)
                    f.write(v.tobytes())
                else:
                    f.write(iq.astype(np.complex64).tobytes())
                written += len(iq)
                if written >= total:
                    break
        return written

    def power_spectrum(self, n_fft: int = 1024, n_avg: int = 16):
        return _spectrum.power_spectrum(self, n_fft, n_avg)

    def sweep(self, start_hz: float, stop_hz: float, bin_hz: float = 10_000, n_avg: int = 8,
              keep: float = 0.75):
        return _spectrum.sweep(self, start_hz, stop_hz, bin_hz, n_avg, keep)

    def status(self) -> dict:
        return {"device": self.name, "driver": "iio", "model": self.caps.model,
                "freq_hz": self.freq, "rate_hz": self.rate, "gain_db": self.gain_db,
                "ppm": self.ppm, "channels": self.caps.channels, "coherent": self.caps.coherent,
                "clip_fraction": self.clip_fraction}

"""Snapshot view: the `BurstRadio` contract on top of any streaming radio.

Snapshot apps (`appliance_radar`, `tx_fingerprint`, `wifi_weather`) are written against a small
API: tune, set_rate(MS/s), set_gain/mid_gain, capture(n) -> Burst, bursts(), fs, family,
dual_band. An ESP32 running ESP-SDR implements it natively (`hal.BurstRadio`). This wraps a
streaming radio (a Pluto, or an RTL dongle for snapshots inside its range) so the same apps run
on it unchanged, just with more bandwidth or a better clock.
"""
from __future__ import annotations

import time

import numpy as np

from .burst import Burst
from .caps import Caps

DEFAULT_SAMPLES = 16380          # the ESP-SDR snapshot length the apps were tuned with


class SnapshotView:
    def __init__(self, radio, caps: Caps, name: str = "", default_samples: int | None = None,
                 mid_gain_db: float | None = None):
        self.radio = radio
        self.caps = caps
        self.name = name
        self.max_samples = min(int(default_samples or DEFAULT_SAMPLES), caps.snapshot_samples)
        self._mid = mid_gain_db if mid_gain_db is not None else {"iio": 40.0, "rtl": 29.7}.get(caps.driver, 30.0)
        self.center_hz = float(getattr(radio, "freq", 0.0) or 0.0)
        self.gain_index: float | None = None
        self.captures = 0
        self.info = {"family": f"{caps.driver.upper()}:{caps.model or name}", "max_samples": self.max_samples}
        self.limits = {"gain": [0, 73] if caps.driver == "iio" else [0, 50], "rates": None}

    # -- BurstRadio contract ---------------------------------------------------------------
    @property
    def family(self) -> str:
        return self.info["family"]

    @property
    def dual_band(self) -> bool:
        return self.caps.covers(5180e6, 5825e6)

    @property
    def fs(self) -> float:
        return float(self.radio.rate)

    def tune(self, freq_hz: float) -> float:
        self.radio.tune(freq_hz)
        self.center_hz = float(freq_hz)
        return self.center_hz

    def set_rate(self, msps: float) -> float:
        rate = min(float(msps) * 1e6, self.caps.max_rate_hz)
        return self.radio.set_sample_rate(rate)

    def set_gain(self, value) -> None:
        """dB on these devices (ESP-SDR uses an index); `mid_gain()` gives a sane fixed value."""
        self.radio.set_gain(None if value is None else float(value))
        if hasattr(self.radio, "set_digital_agc"):
            self.radio.set_digital_agc(False)
        self.gain_index = value

    def mid_gain(self) -> float:
        return self._mid

    def capture(self, n: int | None = None, bits: int = 8) -> Burst:
        n = int(n or self.max_samples)
        t0 = time.perf_counter()
        iq = self.radio.read(n, discard=min(1024, n))
        if iq.ndim > 1:
            iq = iq[0]
        self.captures += 1
        return Burst(np.asarray(iq, dtype=np.complex64), self.fs, self.center_hz, time.time(),
                     (time.perf_counter() - t0) * 1e6)

    def bursts(self, count: int, n: int | None = None, interval_s: float = 0.0):
        for _ in range(count):
            yield self.capture(n)
            if interval_s:
                time.sleep(interval_s)

    def status(self) -> dict:
        return {**self.info, "center_hz": self.center_hz, "fs": self.fs, "gain": self.gain_index,
                "captures": self.captures, "dual_band": self.dual_band}

    def close(self) -> None:
        self.radio.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

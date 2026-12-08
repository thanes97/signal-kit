"""High-level API for ESP-SDR boards: tune, pick a rate, grab bursts.

    from signalkit.hal import BurstRadio
    with BurstRadio.open("/dev/ttyACM1") as b:
        b.tune(2437e6); b.set_rate(20)
        burst = b.capture()          # Burst: iq, fs, center_hz, t (host time), duration_s
        for burst in b.bursts(50):   # 50 snapshots, gaps between them

Built only from `signalkit.ll.espsdr.EspSdr` calls. What the hardware gives: snapshots of up to
16,380 complex samples (0.2 ms at 80 MS/s, 0.8 ms at 20 MS/s, 4 ms at 4 MS/s on a C5), with
gaps between them set by the USB/UART link. Treat every result as a random sample of time.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np

from ..ll.espsdr import RATE_CODES_MSPS, EspSdr, SimEspSdrPort, open_esp_port

WIFI24_MHZ = {ch: 2407 + 5 * ch for ch in range(1, 14)}
WIFI5_MHZ = {ch: 5000 + 5 * ch for ch in list(range(36, 65, 4)) + list(range(100, 145, 4)) +
             list(range(149, 166, 4))}
BLE_ADV_MHZ = {37: 2402, 38: 2426, 39: 2480}


@dataclass
class Burst:
    iq: np.ndarray
    fs: float
    center_hz: float
    t: float              # host time when the capture returned (ms-level accuracy)
    capture_us: float

    @property
    def duration_s(self) -> float:
        return len(self.iq) / self.fs


class BurstRadio:
    def __init__(self, dev: EspSdr, sync: bool = True):
        self.dev = dev
        if sync:
            dev.sync()
        self.info = dev.info()
        try:
            self.limits = dev.limits()
        except Exception:
            self.limits = {"rates": list(RATE_CODES_MSPS), "gain": None}
        self.rates = [c for c in self.limits.get("rates") or RATE_CODES_MSPS if c in RATE_CODES_MSPS]
        self.rate_code = self.rates[0]
        self.center_hz = 2437e6
        self.gain_index: int | None = None
        self.captures = 0

    @classmethod
    def open(cls, device: str | None = None, baud: int = 2_000_000, sim_scene=None) -> "BurstRadio":
        port = SimEspSdrPort(sim_scene) if sim_scene is not None else open_esp_port(device, baud)
        return cls(EspSdr(port))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        try:
            self.dev.release()
        except Exception:
            pass
        self.dev.port.close()

    @property
    def family(self) -> str:
        return self.info["family"]

    @property
    def dual_band(self) -> bool:
        return "C5" in self.family.upper()

    @property
    def fs(self) -> float:
        return RATE_CODES_MSPS[self.rate_code] * 1e6

    def tune(self, freq_hz: float) -> float:
        """Whole-MHz tuning (the firmware's step). Returns the frequency actually set."""
        mhz = int(round(freq_hz / 1e6))
        self.dev.set_freq(mhz)
        self.center_hz = mhz * 1e6
        return self.center_hz

    def set_rate(self, msps: float) -> float:
        self.rate_code = min(self.rates, key=lambda c: abs(RATE_CODES_MSPS[c] - msps))
        return self.fs

    def set_gain(self, index: int | None) -> None:
        """None = hardware AGC. Measurements that compare levels across captures (duty cycles,
        fingerprints) should freeze the gain; `mid_gain()` is a reasonable start."""
        self.dev.set_gain(index)
        self.gain_index = index

    def mid_gain(self) -> int | None:
        g = self.limits.get("gain")
        return int((g[0] + g[1]) // 2) if g else None

    def capture(self, n: int | None = None, bits: int = 8) -> Burst:
        iq, us = self.dev.capture(n or self.dev.max_samples, self.rate_code, bits)
        self.captures += 1
        return Burst(iq, self.fs, self.center_hz, time.time(), us)

    def bursts(self, count: int, n: int | None = None, interval_s: float = 0.0):
        for _ in range(count):
            yield self.capture(n)
            if interval_s:
                time.sleep(interval_s)

    def status(self) -> dict:
        return {**self.info, "center_hz": self.center_hz, "fs": self.fs, "gain_index": self.gain_index,
                "captures": self.captures, "dual_band": self.dual_band}

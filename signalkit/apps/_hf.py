"""Shared pieces for the HF apps (wwv_clock, flare_watch, propagation, ft8_map, am_dx, ...).

Direct sampling (Q branch) on an RTL-SDR Blog V3 covers roughly 0.5-28.8 MHz with no RF gain
stage, so these apps watch `radio.clip_fraction` for ADC overload and measure carriers with
narrowband FFTs, which needs no gain control at all.
"""
from __future__ import annotations

import json
import time
import urllib.request

import numpy as np

from ..dsp.hf import carrier_level, maidenhead_to_latlon

# Standard time and frequency stations: atomic-referenced carriers, perfect propagation probes.
TIME_STATIONS = [
    {"call": "WWV", "freq_hz": 2.5e6, "lat": 40.68, "lon": -105.04},
    {"call": "CHU", "freq_hz": 3.330e6, "lat": 45.30, "lon": -75.76},
    {"call": "WWV", "freq_hz": 5.0e6, "lat": 40.68, "lon": -105.04},
    {"call": "CHU", "freq_hz": 7.850e6, "lat": 45.30, "lon": -75.76},
    {"call": "WWV", "freq_hz": 10.0e6, "lat": 40.68, "lon": -105.04},
    {"call": "CHU", "freq_hz": 14.670e6, "lat": 45.30, "lon": -75.76},
    {"call": "WWV", "freq_hz": 15.0e6, "lat": 40.68, "lon": -105.04},
    {"call": "WWV", "freq_hz": 20.0e6, "lat": 40.68, "lon": -105.04},
    {"call": "WWV", "freq_hz": 25.0e6, "lat": 40.68, "lon": -105.04},
]
WWVH = {"call": "WWVH", "lat": 21.99, "lon": -159.76}

# NCDXF/IARU International Beacon Project: 18 beacons, 5 bands, 10 s each, 3-minute cycle.
# Slot order and grid squares from ncdxf.org (beacon locations page).
IBP_BANDS_HZ = [14.100e6, 18.110e6, 21.150e6, 24.930e6, 28.200e6]
IBP_BEACONS = [
    ("4U1UN", "New York", "FN30as"), ("VE8AT", "Inuvik", "CP38gh"),
    ("W6WX", "Mt. Umunhum", "CM97bd"), ("KH6RS", "Maui", "BL10ts"),
    ("ZL6B", "Masterton", "RE78tw"), ("VK6RBP", "Rolystone", "OF87av"),
    ("JA2IGY", "Mt. Asama", "PM84jk"), ("RR9O", "Novosibirsk", "NO14kx"),
    ("VR2B", "Hong Kong", "OL72bg"), ("4S7B", "Colombo", "MJ96wv"),
    ("ZS6DN", "Pretoria", "KG33xi"), ("5Z4B", "Kimathi", "KI88kv"),
    ("4X6TU", "Tel Aviv", "KM72jb"), ("OH2B", "Lohja", "KP20eh"),
    ("CS3B", "Sao Jorge, Madeira", "IM12jt"), ("LU4AA", "Buenos Aires", "GF05tj"),
    ("OA4B", "Lima", "FH17mw"), ("YV5B", "Caracas", "FK60nd"),
]


def ibp_beacon(band_index: int, t_unix: float) -> int:
    """Index into IBP_BEACONS of the beacon transmitting on band `band_index` at time t.

    Beacon i starts on 14.100 MHz at i*10 s into each 3-minute cycle, then moves up one band
    every 10 s, so on band b the slot s belongs to beacon (s - b) mod 18.
    """
    slot = int((t_unix % 180) // 10)
    return (slot - band_index) % 18


def ibp_location(i: int) -> tuple[float, float]:
    return maidenhead_to_latlon(IBP_BEACONS[i][2])


def measure_carrier(radio, freq_hz: float, seconds: float = 2.0, offset_hz: float = 10_000.0,
                    search_hz: float | None = None) -> dict:
    """Tune so the carrier lands `offset_hz` above center (away from DC), capture, measure."""
    radio.tune(freq_hz - offset_hz)
    iq = radio.capture(seconds)
    search = search_hz or max(60.0, 25e-6 * freq_hz)           # covers +/-25 ppm uncalibrated
    if abs(radio.ppm) > 0:
        search = search_hz or max(20.0, 2e-6 * freq_hz)
    r = carrier_level(iq, radio.rate, offset_hz, search_hz=search)
    r.update({"freq_hz": freq_hz, "clip_fraction": radio.clip_fraction, "t": time.time()})
    return r


# ---------------------------------------------------------------- NOAA GOES X-ray ground truth
GOES_URL = "https://services.swpc.noaa.gov/json/goes/primary/xrays-6-hour.json"


def fetch_goes(url: str = GOES_URL, timeout: float = 20.0) -> list[dict]:
    """1-minute GOES X-ray flux. Rows: time_tag, satellite, flux, energy ('0.1-0.8nm' is the
    long channel that defines flare class)."""
    req = urllib.request.Request(url, headers={"User-Agent": "signalkit"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def goes_long_channel(rows: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    """(unix times, W/m^2) for the 0.1-0.8 nm channel."""
    import calendar
    ts, fx = [], []
    for row in rows:
        if row.get("energy") != "0.1-0.8nm" or row.get("flux") is None:
            continue
        tt = row["time_tag"].replace("Z", "")
        ts.append(calendar.timegm(time.strptime(tt[:19], "%Y-%m-%dT%H:%M:%S")))
        fx.append(float(row["flux"]))
    order = np.argsort(ts)
    return np.asarray(ts, float)[order], np.asarray(fx, float)[order]


def flare_class(flux_wm2: float) -> str:
    """GOES class from peak 0.1-0.8 nm flux: A<1e-7<=B<1e-6<=C<1e-5<=M<1e-4<=X."""
    for letter, base in (("X", 1e-4), ("M", 1e-5), ("C", 1e-6), ("B", 1e-7), ("A", 1e-8)):
        if flux_wm2 >= base:
            return f"{letter}{flux_wm2 / base:.1f}"
    return "A0.0"

"""High-level layer: one API per kind of job, any hardware underneath.

Streaming (ctx.radio): `Radio` (RTL-SDR, built from `signalkit.ll` register calls) and
`IioRadio` (ADALM-Pluto / Pluto+ via libiio) share tune / set_sample_rate / set_gain / read /
stream / capture / sweep.

Snapshots (ctx.burst): `BurstRadio` (ESP32 running ESP-SDR) natively, and `SnapshotView` on top
of any streaming radio, share tune / set_rate / set_gain / mid_gain / capture -> Burst / bursts.

`caps_for(spec)` says what a configured device can do without opening it; the arbiter uses
it to match apps to devices. `open_stream` / `open_snapshot` open one from its config table.
"""
from .burst import BLE_ADV_MHZ, WIFI24_MHZ, WIFI5_MHZ, Burst, BurstRadio
from .caps import DRIVERS, Caps, caps_for
from .iio import IioRadio, SimIioBackend
from .radio import DEFAULT_RATE, Radio
from .snapshot import SnapshotView


def open_stream(spec: dict, ppm: float = 0.0):
    """Open a streaming device from its config table (driver rtl or iio)."""
    driver = spec.get("driver", "rtl")
    if driver == "rtl":
        return Radio.open(serial=spec.get("serial"), ppm=ppm)
    if driver == "iio":
        return IioRadio.open(spec, ppm=ppm)
    raise ValueError(f"driver {driver!r} can't stream (snapshots only)")


def open_snapshot(spec: dict, ppm: float = 0.0):
    """Open a snapshot-capable device: ESP-SDR natively, anything else through SnapshotView."""
    driver = spec.get("driver", "rtl")
    if driver == "espsdr":
        return BurstRadio.open(spec.get("port"), int(spec.get("baud", 2_000_000)))
    return SnapshotView(open_stream(spec, ppm), caps_for(spec), spec.get("name", ""),
                        default_samples=spec.get("snapshot_n"))


__all__ = ["Radio", "DEFAULT_RATE", "IioRadio", "SimIioBackend", "BurstRadio", "Burst",
           "SnapshotView", "Caps", "caps_for", "DRIVERS", "open_stream", "open_snapshot",
           "WIFI24_MHZ", "WIFI5_MHZ", "BLE_ADV_MHZ"]

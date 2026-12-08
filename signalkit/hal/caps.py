"""What a device can do, known *before* opening it.

The arbiter matches apps to devices with these, so it must not need the hardware: a dongle
owned by `rtl_433` can't be opened just to ask. Each driver has defaults; any field can be
overridden in the device's config table (`[devices.pluto] stream_rate_hz = 10e6`).

    caps_for({"driver": "iio", "model": "pluto+"})
    Caps(driver='iio', ranges_hz=((70e6, 6e9),), max_rate_hz=61.44e6, stream_rate_hz=4e6,
         channels=2, coherent=True, bits=12, ppm_accuracy=0.5, ...)
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace

DRIVERS = ("rtl", "espsdr", "iio")


@dataclass(frozen=True)
class Caps:
    driver: str
    ranges_hz: tuple[tuple[float, float], ...]   # tunable centre frequencies
    max_rate_hz: float                           # fastest sample rate at all
    stream_rate_hz: float                        # fastest *gapless* rate; 0 = snapshots only
    snapshot_samples: int                        # longest single capture
    channels: int = 1
    coherent: bool = False                       # channels share one LO (phase-comparable)
    bits: int = 8
    hf_direct: bool = False                      # HF by direct sampling (below the tuner range)
    bias_tee: bool | None = None                 # None = unknown
    ppm_accuracy: float | None = None            # clock accuracy (ppm), if known
    model: str = ""

    @property
    def streams(self) -> bool:
        return self.stream_rate_hz > 0

    def covers(self, lo_hz: float, hi_hz: float | None = None) -> bool:
        hi_hz = lo_hz if hi_hz is None else hi_hz
        return any(a <= lo_hz and hi_hz <= b for a, b in self.ranges_hz)

    def as_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def _rtl(spec: dict) -> Caps:
    hf = bool(spec.get("hf_direct", True))       # RTL-SDR Blog V3/V4, Nooelec SMArt v5
    ranges = ((24e6, 1766e6),)
    if hf:
        ranges = ((0.1e6, 28.8e6),) + ranges
    return Caps("rtl", ranges, max_rate_hz=3.2e6, stream_rate_hz=2.56e6, snapshot_samples=1 << 24,
                bits=8, hf_direct=hf, bias_tee=spec.get("bias_tee"), ppm_accuracy=spec.get("ppm_accuracy"),
                model=spec.get("model", "rtl-sdr"))


def _espsdr(spec: dict) -> Caps:
    family = str(spec.get("family", "C5SDR")).upper()
    dual = bool(spec.get("dual_band", "C5" in family))
    ranges = ((2400e6, 2500e6),) + (((4900e6, 5925e6),) if dual else ())
    return Caps("espsdr", ranges, max_rate_hz=80e6, stream_rate_hz=0.0, snapshot_samples=16380,
                bits=10, model=family)


def _iio(spec: dict) -> Caps:
    model = str(spec.get("model", "pluto")).lower()
    plus = model in ("pluto+", "plutoplus", "pluto-plus")
    # AD9363 is rated 325 MHz-3.8 GHz; the "ad9364" setting widens it to 70 MHz-6 GHz
    # (Pluto+ ships that way). Wider coverage works in practice but isn't guaranteed.
    wide = bool(spec.get("ad9364", plus))
    ranges = ((70e6, 6000e6),) if wide else ((325e6, 3800e6),)
    channels = int(spec.get("channels", 2 if plus else 1))
    # Gapless over USB 2 is ~4-6 MS/s; gigabit Ethernet (Pluto+) more. Measure yours with
    # `signalkit streamcheck --device NAME` and set stream_rate_hz.
    stream = float(spec.get("stream_rate_hz", 4e6))
    return Caps("iio", ranges, max_rate_hz=61.44e6, stream_rate_hz=stream,
                snapshot_samples=int(spec.get("snapshot_samples", 1 << 21)), channels=channels,
                coherent=channels > 1, bits=12, bias_tee=False, ppm_accuracy=0.5 if plus else 25.0,
                model="pluto+" if plus else model)


_BUILDERS = {"rtl": _rtl, "espsdr": _espsdr, "iio": _iio}
_OVERRIDABLE = {f.name for f in fields(Caps)} - {"driver", "ranges_hz"}


def caps_for(spec: dict) -> Caps:
    driver = spec.get("driver", "rtl")
    if driver not in _BUILDERS:
        raise ValueError(f"unknown device driver {driver!r} (known: {', '.join(DRIVERS)})")
    caps = _BUILDERS[driver](spec)
    over = {k: spec[k] for k in _OVERRIDABLE if k in spec and k not in ("model",)}
    if "ranges_hz" in spec:
        over["ranges_hz"] = tuple(tuple(map(float, r)) for r in spec["ranges_hz"])
    if "channels" in over:
        over["coherent"] = spec.get("coherent", int(over["channels"]) > 1)
    return replace(caps, **over) if over else caps

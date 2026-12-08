"""Device arbiter: lends receivers to apps, one borrower at a time.

v0.7: devices are matched by capability, not by kind. Every configured device (RTL dongle,
ESP-SDR board, Pluto, ...; see `Config.devices`) has `hal.caps_for(spec)`; an app's `Needs`
say what it requires (streaming or snapshots, frequency span, rate, channels, HF). `fits()`
checks one against the other, and `lease("any", ...)` walks the borrow order taking the first
free device that fits. Pin a device with `[apps.<name>] radio = "<device>"`.

Policy: a non-RTL streaming device (a Pluto) only takes "any" apps that declare where they tune
(freq_hz / freq_range_hz), so an RTL-band app that tunes itself (detect sweeps 24 MHz up) never
lands on hardware that can't reach its band. Set `serves = "all"` on the device to lift that.

Each radio normally runs a *resident* decoder as a systemd unit (readsb on A, rtl_433 on B).
When an app leases a radio, the arbiter stops that unit, hands the USB device over, and starts
the unit again when the lease ends. Set `arbiter.manage_residents = false` to skip systemctl
(for example when testing, or when the radios have no residents).

Antennas: each radio may declare `antenna = "vhf" | "hf" | "both"` (both = HF/VHF diplexer).
An app asking for radio "any" with a band ("hf"/"vhf") is offered matching radios first, then
the rest (an HF app on a VHF dipole still works, just deafer).
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from ..hal.caps import Caps, caps_for

log = logging.getLogger("signalkit.arbiter")


@dataclass
class Lease:
    role: str
    serial: str
    ppm: float
    holder: str
    since: float
    antenna: str = "vhf"
    driver: str = "rtl"
    spec: dict = field(default_factory=dict)
    caps: Caps | None = None

    @property
    def name(self) -> str:
        return self.role


ANTENNA_BANDS = {"vhf": {"vhf"}, "hf": {"hf"}, "both": {"hf", "vhf"}, "wideband": {"hf", "vhf"}}


def antenna_covers(antenna: str | None, band: str | None) -> bool:
    return band is None or band in ANTENNA_BANDS.get(antenna or "vhf", {"vhf"})


def fits(spec: dict, needs, kind: str | None, app_cfg: dict | None = None,
         pinned: bool = False) -> str | None:
    """None if the device can serve the app; otherwise the reason it can't."""
    app_cfg = app_cfg or {}
    caps = caps_for(spec)
    if kind == "external":
        return None if caps.driver == "rtl" else "external decoders open RTL dongles by serial"
    f = app_cfg.get("freq_hz")
    span = (f, f) if f else needs.tunes
    if kind == "stream":
        if not caps.streams:
            return "snapshots only, no streaming"
        if app_cfg.get("direct_sampling", needs.direct_sampling) and not caps.hf_direct:
            return "no HF direct sampling"
        rate = app_cfg.get("rate_hz") or needs.rate_hz or needs.min_rate_hz
        if rate and rate > caps.stream_rate_hz * 1.001:
            return f"can't stream {rate / 1e6:g} MS/s gaplessly (max {caps.stream_rate_hz / 1e6:g})"
        if caps.driver != "rtl" and not pinned and not span and spec.get("serves") != "all":
            return "app doesn't declare a frequency (set serves = \"all\" or pin the app)"
    elif kind == "snapshot":
        if caps.driver != "espsdr" and not span and not pinned:
            return "app doesn't declare a frequency span"
        rate = needs.min_rate_hz
        if rate and rate > caps.max_rate_hz:
            return f"max {caps.max_rate_hz / 1e6:g} MS/s"
    if span and not caps.covers(*span):
        return f"{span[0] / 1e6:g}-{span[1] / 1e6:g} MHz is out of range"
    if needs.channels > caps.channels:
        return f"needs {needs.channels} channels, has {caps.channels}"
    if needs.coherent and not caps.coherent:
        return "needs phase-coherent channels"
    if (needs.bias_tee or app_cfg.get("bias_tee")) and caps.bias_tee is False:
        return "no bias tee"
    return None


class Arbiter:
    def __init__(self, radios: dict, borrow_order: list[str], manage_residents: bool = True,
                 systemctl=None):
        self.radios = radios
        self.order = borrow_order
        self.manage = manage_residents
        self._locks = {r: threading.Lock() for r in radios}
        self._leases: dict[str, Lease] = {}
        self._systemctl = systemctl or _systemctl

    @classmethod
    def from_config(cls, cfg) -> "Arbiter":
        a = cfg["arbiter"]
        devices = cfg.devices if hasattr(cfg, "devices") else cfg["radios"]
        return cls(devices, a["borrow_order"], a["manage_residents"],
                   systemctl=resident_backend(a.get("residents", "auto")))

    def status(self) -> dict:
        def brief(lease):
            return {k: v for k, v in vars(lease).items() if k not in ("spec", "caps")}
        return {r: (brief(self._leases[r]) if r in self._leases else None) for r in self.radios}

    def candidates(self, want: str, band: str | None = None, needs=None, kind: str | None = None,
                   app_cfg: dict | None = None) -> list[str]:
        """Devices to try, in order. With `needs`, only devices that fit (see `fits`); for "any",
        devices whose antenna covers `band` come first."""
        if want != "any":
            if needs is not None and want in self.radios:
                why = fits(self.radios[want], needs, kind, app_cfg, pinned=True)
                if why:
                    raise LookupError(f"device {want!r} can't run this app: {why}")
            return [want]
        roles = list(self.order) + [r for r in self.radios if r not in self.order]
        if needs is not None:
            reasons = {r: fits(self.radios[r], needs, kind, app_cfg) for r in roles}
            roles = [r for r in roles if reasons[r] is None]
            if not roles:
                detail = "; ".join(f"{r}: {w}" for r, w in reasons.items()) or "no devices configured"
                raise LookupError(f"no configured device fits ({detail})")
        good = [r for r in roles if antenna_covers(self.radios.get(r, {}).get("antenna"), band)]
        return good + [r for r in roles if r not in good]

    @contextmanager
    def lease(self, want: str, holder: str, timeout_s: float = 600, band: str | None = None,
              needs=None, kind: str | None = None, app_cfg: dict | None = None):
        """Block until a device matching `want` (a device name, or "any") is free, then hold it."""
        roles = self.candidates(want, band, needs, kind, app_cfg)
        unknown = [r for r in roles if r not in self.radios]
        if unknown:
            raise KeyError(f"unknown radio role(s) {unknown}; configure them under [radios]")
        deadline = time.monotonic() + timeout_s
        role = None
        while role is None:
            for r in roles:
                if self._locks[r].acquire(blocking=False):
                    role = r
                    break
            else:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"no radio free for {holder} (wanted {want})")
                time.sleep(1)
        spec = self.radios[role]
        resident = spec.get("resident") if self.manage else None
        try:
            if resident:
                log.info("pausing %s for %s", resident, holder)
                self._systemctl("stop", resident)
                time.sleep(1.0)                       # let the USB device be released
            self._leases[role] = Lease(role, spec.get("serial"), float(spec.get("ppm", 0) or 0), holder,
                                       time.time(), spec.get("antenna", "vhf"),
                                       spec.get("driver", "rtl"), dict(spec), caps_for(spec))
            yield self._leases[role]
        finally:
            self._leases.pop(role, None)
            if resident:
                log.info("resuming %s", resident)
                self._systemctl("start", resident)
            self._locks[role].release()


def _launchctl(action: str, unit: str) -> None:
    """macOS: residents are per-user LaunchAgents named net.signalkit.<unit> (setup.sh writes
    them). bootout stops one for good (KeepAlive would restart a plain kill); bootstrap
    brings it back."""
    import os
    label = unit if "." in unit else f"net.signalkit.{unit}"
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    domain = f"gui/{os.getuid()}"
    args = ["launchctl", "bootout", f"{domain}/{label}"] if action == "stop" else \
           ["launchctl", "bootstrap", domain, plist]
    try:
        subprocess.run(args, check=False, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        log.warning("launchctl not found; cannot %s %s", action, unit)


def resident_backend(name: str = "auto"):
    import sys
    if name == "auto":
        name = "launchd" if sys.platform == "darwin" else "systemd"
    return {"systemd": _systemctl, "launchd": _launchctl}.get(name, lambda a, u: None)


def _systemctl(action: str, unit: str) -> None:
    try:
        subprocess.run(["systemctl", action, unit], check=False, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        log.warning("systemctl not found; cannot %s %s", action, unit)

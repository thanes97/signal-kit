"""Radio arbiter: lends the two radios to apps, one borrower at a time.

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
from dataclasses import dataclass

log = logging.getLogger("signalkit.arbiter")


@dataclass
class Lease:
    role: str
    serial: str
    ppm: float
    holder: str
    since: float
    antenna: str = "vhf"


ANTENNA_BANDS = {"vhf": {"vhf"}, "hf": {"hf"}, "both": {"hf", "vhf"}, "wideband": {"hf", "vhf"}}


def antenna_covers(antenna: str | None, band: str | None) -> bool:
    return band is None or band in ANTENNA_BANDS.get(antenna or "vhf", {"vhf"})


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
        return cls(cfg["radios"], a["borrow_order"], a["manage_residents"],
                   systemctl=resident_backend(a.get("residents", "auto")))

    def status(self) -> dict:
        return {r: (vars(self._leases[r]) if r in self._leases else None) for r in self.radios}

    def candidates(self, want: str, band: str | None = None) -> list[str]:
        """Roles to try, in order: for "any", radios whose antenna covers `band` come first."""
        if want != "any":
            return [want]
        roles = list(self.order) + [r for r in self.radios if r not in self.order]
        good = [r for r in roles if antenna_covers(self.radios.get(r, {}).get("antenna"), band)]
        return good + [r for r in roles if r not in good]

    @contextmanager
    def lease(self, want: str, holder: str, timeout_s: float = 600, band: str | None = None):
        """Block until a radio matching `want` ("A", "B" or "any") is free, then hold it."""
        roles = self.candidates(want, band)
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
                                       time.time(), spec.get("antenna", "vhf"))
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

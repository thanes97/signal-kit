"""Radio arbiter: lends the two radios to apps, one borrower at a time.

Each radio normally runs a *resident* decoder as a systemd unit (readsb on A, rtl_433 on B).
When an app leases a radio, the arbiter stops that unit, hands the USB device over, and starts
the unit again when the lease ends. Set `arbiter.manage_residents = false` to skip systemctl
(for example when testing, or when the radios have no residents).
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
    ppm: int
    holder: str
    since: float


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
        return cls(cfg["radios"], a["borrow_order"], a["manage_residents"])

    def status(self) -> dict:
        return {r: (vars(self._leases[r]) if r in self._leases else None) for r in self.radios}

    @contextmanager
    def lease(self, want: str, holder: str, timeout_s: float = 600):
        """Block until a radio matching `want` ("A", "B" or "any") is free, then hold it."""
        roles = list(self.order) if want == "any" else [want]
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
            self._leases[role] = Lease(role, spec.get("serial"), spec.get("ppm", 0), holder, time.time())
            yield self._leases[role]
        finally:
            self._leases.pop(role, None)
            if resident:
                log.info("resuming %s", resident)
                self._systemctl("start", resident)
            self._locks[role].release()


def _systemctl(action: str, unit: str) -> None:
    try:
        subprocess.run(["systemctl", action, unit], check=False, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        log.warning("systemctl not found; cannot %s %s", action, unit)

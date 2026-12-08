"""Configuration: one TOML file (see config.example.toml).

Search order: $SIGNALKIT_CONFIG, ./signalkit.toml, ~/.config/signalkit/config.toml, /etc/signalkit.toml.
"""
from __future__ import annotations

import copy
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "station": {"lat": None, "lon": None, "alt_m": 0.0, "tz": "UTC"},
    "paths": {"db": "~/signals.db", "data": "~/signalkit-data"},
    "radios": {
        "A": {"serial": "00001090", "resident": "readsb", "ppm": 0, "antenna": "vhf"},
        "B": {"serial": "00000433", "resident": "rtl433", "ppm": 0, "antenna": "vhf"},
    },
    # auto_ppm: when a radio's ppm is 0, use the latest wwv_clock calibration for its serial
    "calibration": {"auto_ppm": True, "max_age_days": 60},
    # ESP32 running ESP-SDR firmware (raw 2.4/5 GHz bursts) for wifi_weather, appliance_radar,
    # tx_fingerprint. A second ESP32 can run esp-csi for wifi_csi at the same time.
    "espsdr": {"port": "/dev/ttyACM0", "baud": 2_000_000},
    # residents: "auto" = systemd on Linux, launchd on macOS; or "systemd", "launchd", "none"
    "arbiter": {"borrow_order": ["B", "A"], "manage_residents": True, "lease_timeout_s": 600,
                "residents": "auto"},
    "daemon": {"enabled": ["feeds", "basics", "adsb_weather"]},
    "apps": {},
}

SEARCH = ["./signalkit.toml", "~/.config/signalkit/config.toml", "/etc/signalkit.toml"]

RADIO_DEFAULTS = {"serial": None, "resident": None, "ppm": 0, "antenna": "vhf"}

if sys.platform == "darwin":                    # Homebrew rtl_433 under launchd, per-user paths
    DEFAULTS["apps"] = {"feeds": {"sensor_log": "~/Library/Logs/signalkit/rtl433.jsonl"}}


def _apply_user(user: dict) -> dict:
    """Merge a user config over DEFAULTS. [radios] is *replaced*, not merged: a one-dongle
    setup must not inherit a phantom radio B from the defaults."""
    data = _merge(DEFAULTS, {k: v for k, v in user.items() if k != "radios"})
    if "radios" in user:
        data["radios"] = {role: _merge(RADIO_DEFAULTS, spec) for role, spec in user["radios"].items()}
        order = [r for r in data["arbiter"].get("borrow_order", []) if r in data["radios"]]
        data["arbiter"]["borrow_order"] = order or sorted(data["radios"])
    return data


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass
class Config:
    data: dict = field(default_factory=lambda: copy.deepcopy(DEFAULTS))
    path: Path | None = None

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        candidates = [path] if path else [os.environ.get("SIGNALKIT_CONFIG"), *SEARCH]
        for c in candidates:
            if c and Path(c).expanduser().is_file():
                p = Path(c).expanduser()
                with open(p, "rb") as f:
                    return cls(_apply_user(tomllib.load(f)), p)
        return cls()

    def __getitem__(self, key):
        return self.data[key]

    @property
    def db_path(self) -> Path:
        return Path(os.environ.get("SIGNAL_DB", self.data["paths"]["db"])).expanduser()

    @property
    def data_dir(self) -> Path:
        p = Path(self.data["paths"]["data"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def station(self) -> dict:
        return self.data["station"]

    @classmethod
    def from_dict(cls, user: dict) -> "Config":
        return cls(_apply_user(user))

    @property
    def devices(self) -> dict:
        """Every receiver, by name, each with a `driver` (rtl, espsdr, iio).

        Three places feed it, newest last (a later name wins):
          [radios.<role>]   RTL-SDR dongles (driver defaults to rtl; any driver allowed)
          [espsdr]          the single ESP-SDR board of v0.5/v0.6 configs, named "espsdr"
          [devices.<name>]  anything: driver = "rtl" | "espsdr" | "iio"
        """
        out: dict[str, dict] = {}
        for role, spec in self.data.get("radios", {}).items():
            out[role] = {"driver": "rtl", **spec, "name": role}
        esp = self.data.get("espsdr") or {}
        if esp.get("port"):
            out["espsdr"] = {"driver": "espsdr", **esp, "name": "espsdr"}
        for name, spec in (self.data.get("devices") or {}).items():
            spec = dict(spec)
            spec.setdefault("driver", "rtl")
            if spec["driver"] == "rtl":
                spec = {**RADIO_DEFAULTS, **spec}
            out[name] = {**spec, "name": name}
        return out

    def app_config(self, name: str, defaults: dict) -> dict:
        return _merge(defaults, self.data.get("apps", {}).get(name, {}))

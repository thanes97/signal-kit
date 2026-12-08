"""What an app receives when it runs."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..hal import Radio
    from .app import App
    from .store import Store


@dataclass
class Context:
    app: "App"
    config: dict                       # this app's merged config ([apps.<name>] over defaults)
    store: "Store"
    station: dict                      # lat, lon, alt_m, tz
    data_dir: Path                     # per-app folder for WAVs, PNGs, IQ files
    stop: threading.Event = field(default_factory=threading.Event)
    radio: "Radio | None" = None       # open Radio when Needs.radio is set and not external
    radio_serial: str | None = None    # device serial when Needs.external
    radio_role: str | None = None
    burst: object = None               # hal.BurstRadio for Needs(burst=True) apps
    antenna: str | None = None         # the leased radio's configured antenna (vhf/hf/both)
    device: str | None = None          # name of the leased device (Config.devices key)
    caps: object = None                # its hal.Caps: what it can do
    end_time: float | None = None      # epoch seconds when the window closes
    args: dict = field(default_factory=dict)   # CLI/agent overrides for on-demand runs
    log: logging.Logger = None

    def __post_init__(self):
        if self.log is None:
            self.log = logging.getLogger(f"signalkit.apps.{self.app.name}")

    # ---------------------------------------------------------------- helpers
    def emit(self, kind: str, **data: Any) -> int:
        """Record an event the agent can query (`app_events` MCP tool)."""
        return self.store.add_event(self.app.name, kind, data)

    def running(self) -> bool:
        return not self.stop.is_set() and (self.end_time is None or time.time() < self.end_time)

    def sleep(self, seconds: float) -> bool:
        """Sleep unless stopped or the window ends; returns False when the app should exit."""
        if self.end_time is not None:
            seconds = min(seconds, max(0.0, self.end_time - time.time()))
        self.stop.wait(seconds)
        return self.running()

    def remaining(self, default: float) -> float:
        return default if self.end_time is None else max(0.0, self.end_time - time.time())

    def path(self, *parts: str) -> Path:
        p = self.data_dir.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def option(self, key: str, default=None):
        """Run-time argument first, then config."""
        return self.args.get(key, self.config.get(key, default))

    def has_location(self) -> bool:
        return self.station.get("lat") is not None and self.station.get("lon") is not None

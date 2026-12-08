"""The plugin contract. An app is a class with a manifest and a `run(ctx)` method.

    from signalkit.core import App, Needs, Every, register

    @register
    class Hello(App):
        name = "hello"
        title = "Say hi to 433 MHz"
        tier = "weekend"
        needs = Needs(radio="any", freq_hz=433.92e6, rate_hz=1.024e6)
        schedule = Every(minutes=30, duration_s=10)
        defaults = {"gain_db": 30}

        def run(self, ctx):
            ctx.radio.set_gain(ctx.config["gain_db"])
            power = float((abs(ctx.radio.capture(1.0)) ** 2).mean())
            ctx.emit("power", watts_ish=power)

Third-party packages register apps through the `signalkit.apps` entry-point group, e.g. in
pyproject.toml:  [project.entry-points."signalkit.apps"] my_app = "my_pkg.module:MyApp"
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Iterable, Literal

if TYPE_CHECKING:
    from .context import Context

Tier = Literal["weekend", "project", "research"]


@dataclass(frozen=True)
class Needs:
    """What an app needs from the radio arbiter.

    radio:     None (no radio), "A", "B", or "any" (whichever is free, in config borrow order)
    external:  True when an external program opens the USB device itself (by serial); the app
               then gets `ctx.radio_serial` instead of an open `ctx.radio`
    freq_hz / rate_hz / gain_db / bias_tee / direct_sampling: applied to the Radio before run()
    burst:     True for apps that use an ESP32 running ESP-SDR ([espsdr] port): the app gets
               `ctx.burst` (a hal.BurstRadio) and no RTL-SDR
    band:      "hf" or "vhf": which antenna the app wants. With radio="any" the arbiter prefers
               radios whose configured `antenna` covers this band (see [radios] in the config).

    Device-agnostic requirements (v0.7). The arbiter offers an app any configured device whose
    capabilities (`hal.caps_for`) satisfy them, so one app runs on an RTL dongle, a Pluto or an
    ESP32 without knowing which:
    freq_range_hz: (lo, hi) the app tunes within, e.g. (2.4e9, 2.5e9). freq_hz alone implies it.
    channels / coherent: receive channels needed, and whether they must share one LO (phase).
    min_rate_hz:   the sample rate the app needs (streaming apps: gapless).
    """
    radio: str | None = None
    external: bool = False
    freq_hz: float | None = None
    rate_hz: float | None = None
    gain_db: float | None = None
    bias_tee: bool = False
    direct_sampling: int = 0
    band: str | None = None
    burst: bool = False
    freq_range_hz: tuple[float, float] | None = None
    channels: int = 1
    coherent: bool = False
    min_rate_hz: float | None = None

    @property
    def kind(self) -> str | None:
        """What sort of device the app leases: None, "stream", "snapshot" or "external"."""
        if self.burst:
            return "snapshot"
        if not self.radio:
            return None
        return "external" if self.external else "stream"

    @property
    def tunes(self) -> tuple[float, float] | None:
        """The frequency span the app declares, if any."""
        if self.freq_range_hz:
            return tuple(self.freq_range_hz)
        if self.freq_hz:
            return (self.freq_hz, self.freq_hz)
        return None


# ---------------------------------------------------------------- schedules
class Schedule:
    """Yields (start, end) windows; end=None means run until stopped."""

    def windows(self, now: dt.datetime, ctx_config: dict) -> Iterable[tuple[dt.datetime, dt.datetime | None]]:
        raise NotImplementedError


@dataclass
class OnDemand(Schedule):
    """Only runs from `signalkit run <app>` or the agent's `run_app` tool."""

    def windows(self, now, cfg):
        return []


@dataclass
class Continuous(Schedule):
    def windows(self, now, cfg):
        yield now, None


@dataclass
class Every(Schedule):
    minutes: float = 60
    duration_s: float | None = None

    def windows(self, now, cfg):
        period = dt.timedelta(minutes=cfg.get("every_minutes", self.minutes))
        dur = cfg.get("duration_s", self.duration_s)
        t = now
        while True:
            yield t, (t + dt.timedelta(seconds=dur)) if dur else None
            t += period


@dataclass
class Daily(Schedule):
    """Fixed times of day (UTC unless tz given), e.g. Daily(["23:00", "11:00"], duration_s=9000)."""
    times: list[str] = field(default_factory=lambda: ["06:00"])
    duration_s: float | None = None
    tz: str = "UTC"

    def windows(self, now, cfg):
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cfg.get("tz", self.tz))
        times = cfg.get("times", self.times)
        dur = cfg.get("duration_s", self.duration_s)
        day = now.astimezone(tz).date()
        while True:
            for hhmm in sorted(times):
                h, m = map(int, hhmm.split(":"))
                start = dt.datetime.combine(day, dt.time(h, m), tz).astimezone(dt.timezone.utc)
                end = start + dt.timedelta(seconds=dur) if dur else None
                if (end or start) >= now:
                    yield max(start, now), end
            day += dt.timedelta(days=1)


@dataclass
class Windows(Schedule):
    """Computed windows, e.g. satellite passes: fn(now, config) -> iterable of (start, end)."""
    fn: Callable[[dt.datetime, dict], Iterable[tuple[dt.datetime, dt.datetime]]] = None

    def windows(self, now, cfg):
        return self.fn(now, cfg)


# ---------------------------------------------------------------- app base
class App:
    name: str = ""
    title: str = ""
    summary: str = ""
    tier: Tier = "weekend"
    needs: Needs = Needs()
    schedule: Schedule = OnDemand()
    defaults: dict = {}
    requires: list[str] = []          # external programs or python modules, checked by `doctor`

    def run(self, ctx: "Context") -> None:
        raise NotImplementedError

    # optional hooks
    def setup(self, ctx: "Context") -> None:
        """Called once before the first run in a process (create tables, load models)."""

    def describe(self) -> dict:
        return {"name": self.name, "title": self.title, "summary": self.summary,
                "tier": self.tier, "radio": self.needs.radio, "external": self.needs.external,
                "band": self.needs.band, "burst": self.needs.burst,
                "schedule": type(self.schedule).__name__, "requires": self.requires}


def effective_schedule(app_cls: type["App"], cfg: dict) -> Schedule:
    """The app's schedule, unless its config overrides it:
        continuous = true                      run all the time (e.g. on a dedicated dongle)
        every_minutes = N, duration_s = D      time-slice: run D seconds every N minutes
        on_demand = true                       never scheduled; `signalkit run` / the agent only
    Time-slicing is how one radio or one ESP32 is shared between several apps."""
    if cfg.get("on_demand"):
        return OnDemand()
    if cfg.get("continuous"):
        return Continuous()
    if cfg.get("every_minutes"):
        return Every(float(cfg["every_minutes"]), cfg.get("duration_s"))
    return app_cls.schedule


# ---------------------------------------------------------------- registry
_REGISTRY: dict[str, type[App]] = {}


def register(cls: type[App]) -> type[App]:
    if not cls.name:
        raise ValueError(f"{cls.__name__} needs a name")
    if cls.name in _REGISTRY and _REGISTRY[cls.name] is not cls:
        raise ValueError(f"duplicate app name {cls.name!r}")
    _REGISTRY[cls.name] = cls
    return cls


def load_apps() -> dict[str, type[App]]:
    """Built-in apps plus anything published under the `signalkit.apps` entry-point group."""
    from .. import apps  # noqa: F401  (imports register the built-ins)
    try:
        from importlib.metadata import entry_points
        for ep in entry_points(group="signalkit.apps"):
            cls = ep.load()
            if isinstance(cls, type) and issubclass(cls, App) and cls.name not in _REGISTRY:
                register(cls)
    except Exception:
        pass
    return dict(sorted(_REGISTRY.items()))

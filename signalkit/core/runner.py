"""Running apps: one-shot (`signalkit run`) and the scheduler daemon (`signalkit daemon`)."""
from __future__ import annotations

import datetime as dt
import logging
import signal
import threading
import time
import traceback
from typing import Callable

from .app import App, Continuous, OnDemand, Windows, effective_schedule, load_apps
from .arbiter import Arbiter
from .config import Config
from .context import Context
from .store import Store

log = logging.getLogger("signalkit.runner")

RadioFactory = Callable[[str | None, int], "object"]


def default_radio_factory(serial: str | None, ppm: float):
    from ..hal import Radio
    return Radio.open(serial=serial, ppm=ppm)


_BURST_LOCKS: dict[str, threading.Lock] = {}


def default_burst_factory(config: Config):
    """Open the configured ESP-SDR board ([espsdr] port/baud)."""
    from ..hal import BurstRadio
    spec = config.data.get("espsdr", {})
    return BurstRadio.open(spec.get("port"), int(spec.get("baud", 2_000_000)))


def _prepare_radio(radio, app: App, cfg: dict) -> None:
    n = app.needs
    if n.direct_sampling or cfg.get("direct_sampling"):
        radio.set_direct_sampling(cfg.get("direct_sampling", n.direct_sampling))
    rate = cfg.get("rate_hz", n.rate_hz)
    if rate:
        radio.set_sample_rate(rate)
    freq = cfg.get("freq_hz", n.freq_hz)
    if freq:
        radio.tune(freq)
    gain = cfg.get("gain_db", n.gain_db)
    radio.set_gain(gain)
    if n.bias_tee or cfg.get("bias_tee"):
        radio.set_bias_tee(True)


def calibrated_ppm(store: Store, serial: str | None, config: Config) -> float | None:
    """Latest wwv_clock crystal calibration for this dongle, if recent enough."""
    cal = config.data.get("calibration", {})
    if not cal.get("auto_ppm", True) or not serial:
        return None
    max_age = float(cal.get("max_age_days", 60)) * 86400
    for ev in store.events("wwv_clock", "calibration", limit=50):
        d = ev["data"]
        if d.get("serial") == serial and d.get("ppm") is not None:
            if time.time() - float(ev.get("ts", time.time())) <= max_age:
                return float(d["ppm"])
            return None
    return None


def run_app(app_cls: type[App], config: Config, store: Store, arbiter: Arbiter | None = None,
            args: dict | None = None, end_time: float | None = None,
            stop: threading.Event | None = None,
            radio_factory: RadioFactory = default_radio_factory,
            burst_factory=default_burst_factory) -> None:
    app = app_cls()
    app_cfg = config.app_config(app.name, app.defaults)
    ctx = Context(app=app, config=app_cfg, store=store, station=config.station,
                  data_dir=config.data_dir / app.name, args=args or {},
                  end_time=end_time, stop=stop or threading.Event())
    ctx.data_dir.mkdir(parents=True, exist_ok=True)
    app.setup(ctx)
    if app.needs.burst:
        # One client at a time per ESP-SDR board (the firmware leases the receiver too).
        port = str(config.data.get("espsdr", {}).get("port"))
        lock = _BURST_LOCKS.setdefault(port, threading.Lock())
        if not lock.acquire(timeout=config["arbiter"]["lease_timeout_s"]):
            raise TimeoutError(f"ESP-SDR board {port} busy")
        try:
            ctx.burst = burst_factory(config)
            try:
                app.run(ctx)
            finally:
                ctx.burst.close()
        finally:
            lock.release()
        return
    want = app_cfg.get("radio", app.needs.radio)
    if not want:
        app.run(ctx)
        return
    arbiter = arbiter or Arbiter.from_config(config)
    timeout = config["arbiter"]["lease_timeout_s"]
    with arbiter.lease(want, app.name, timeout_s=timeout, band=app.needs.band) as lease:
        ctx.radio_role, ctx.radio_serial = lease.role, lease.serial
        ctx.antenna = lease.antenna
        if app.needs.external:
            app.run(ctx)
            return
        ppm = lease.ppm
        if not ppm:
            ppm = calibrated_ppm(store, lease.serial, config) or 0.0
        radio = radio_factory(lease.serial, ppm)
        try:
            _prepare_radio(radio, app, {**ctx.config, **ctx.args})
            ctx.radio = radio
            app.run(ctx)
        finally:
            radio.close()


# ---------------------------------------------------------------- daemon
class Daemon:
    def __init__(self, config: Config, enabled: list[str] | None = None,
                 radio_factory: RadioFactory = default_radio_factory,
                 burst_factory=default_burst_factory):
        self.config = config
        self.store = Store(config.db_path)
        self.arbiter = Arbiter.from_config(config)
        self.apps = load_apps()
        self.enabled = enabled or config["daemon"]["enabled"]
        self.stop = threading.Event()
        self.radio_factory = radio_factory
        self.burst_factory = burst_factory
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        for name in self.enabled:
            if name not in self.apps:
                log.error("unknown app %r in daemon.enabled", name)
                continue
            sched = effective_schedule(self.apps[name], self.config.app_config(name, self.apps[name].defaults))
            if isinstance(sched, OnDemand):
                log.warning("%s is on-demand only (set continuous = true to run it always)", name)
                continue
            th = threading.Thread(target=self._loop, args=(self.apps[name],), name=name, daemon=True)
            th.start()
            self.threads.append(th)
            log.info("started %s", name)

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        self.start()
        while not self.stop.wait(1):
            pass
        log.info("stopping")
        for th in self.threads:
            th.join(timeout=10)

    def _loop(self, app_cls: type[App]) -> None:
        app_cfg = {**self.config.app_config(app_cls.name, app_cls.defaults),
                   "_station": self.config.station}             # schedules may need location
        sched = effective_schedule(app_cls, app_cfg)
        backoff = 5
        windows = iter(sched.windows(dt.datetime.now(dt.timezone.utc), app_cfg))
        while not self.stop.is_set():
            try:
                start, end = next(windows)
            except StopIteration:
                if not isinstance(sched, Windows):
                    return
                if self.stop.wait(3600):                    # nothing predicted: look again later
                    return
                windows = iter(sched.windows(dt.datetime.now(dt.timezone.utc), app_cfg))
                continue
            except Exception:
                log.error("%s schedule failed:\n%s", app_cls.name, traceback.format_exc())
                if self.stop.wait(3600):
                    return
                windows = iter(sched.windows(dt.datetime.now(dt.timezone.utc), app_cfg))
                continue
            now = dt.datetime.now(dt.timezone.utc)
            if end is not None and end <= now:
                continue
            if self.stop.wait(max(0.0, (start - now).total_seconds())):
                return
            try:
                run_app(app_cls, self.config, self.store, self.arbiter,
                        end_time=end.timestamp() if end else None, stop=self.stop,
                        radio_factory=self.radio_factory, burst_factory=self.burst_factory)
                backoff = 5
            except Exception:
                log.error("%s crashed:\n%s", app_cls.name, traceback.format_exc())
                self.store.add_event(app_cls.name, "error", {"traceback": traceback.format_exc()[-2000:]})
                if self.stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 600)
            if isinstance(sched, Continuous):
                windows = iter(sched.windows(dt.datetime.now(dt.timezone.utc), app_cfg))
            elif isinstance(sched, Windows):
                # Computed windows (satellite passes) go stale: recompute after each one.
                windows = iter(sched.windows(dt.datetime.now(dt.timezone.utc), app_cfg))

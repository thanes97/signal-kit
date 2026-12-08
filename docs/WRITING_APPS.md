# Writing a Signal Kit app

An app is one class: a manifest plus `run(ctx)`. The daemon schedules it, the arbiter lends it a radio, and whatever it `emit`s shows up for the agent through `app_events`.

## The manifest

```python
from signalkit.core import App, Needs, Every, register

@register
class PagerQuiet(App):
    name = "pager_quiet"                 # unique id: CLI, config section, events
    title = "Is the 929 MHz band quiet tonight?"
    summary = "One line for list_apps."
    tier = "weekend"                     # weekend | project | research
    needs = Needs(radio="any", freq_hz=929.5e6, rate_hz=2.4e6, gain_db=33.8)
    schedule = Every(minutes=60, duration_s=30)
    defaults = {"threshold_db": 10}      # overridable under [apps.pager_quiet]
    requires = []                        # external programs/modules, shown by `doctor`

    def run(self, ctx):
        f, p = ctx.radio.power_spectrum(4096, 32)
        busy = int((p > p.mean() + ctx.config["threshold_db"]).sum())
        ctx.emit("survey", busy_bins=busy)
```

### `Needs`

| Field | Meaning |
| --- | --- |
| `radio` | `None` (database-only), `"A"`, `"B"`, any configured role, or `"any"` (first free in `borrow_order`) |
| `external` | `True` if an external program opens the device itself; you get `ctx.radio_serial` instead of `ctx.radio` |
| `freq_hz`, `rate_hz`, `gain_db` | Applied before `run()`. Config keys with the same names override them. `gain_db=None` means tuner AGC |
| `bias_tee` | Turn on 4.5 V for an active antenna or LNA (switched off on close) |
| `direct_sampling` | `2` for the V3's HF input (Q branch), `1` for the I branch |
| `band` | `"hf"` or `"vhf"`: with `radio="any"`, radios whose configured `antenna` covers the band are tried first (`ctx.antenna` tells you what you got) |

The runner also opens each radio with its crystal correction: the `ppm` in `[radios]`, or, when
that is 0, the latest `wwv_clock` calibration for that serial. Read it as `ctx.radio.ppm`.

### Schedules

| Schedule | When it runs |
| --- | --- |
| `OnDemand()` | Only `signalkit run` or the agent's `run_app` |
| `Continuous()` | Forever, restarted with backoff if it crashes |
| `Every(minutes, duration_s)` | Periodically, for a window |
| `Daily(times=["22:00"], duration_s, tz)` | Fixed times of day |
| `Windows(fn)` | Computed windows, e.g. satellite passes: `fn(now, cfg)` yields `(start, end)`; `cfg["_station"]` holds the location |

Users can override `every_minutes`, `duration_s`, `times` and `tz` in the app's config section, and `continuous = true` turns any app (even an on-demand one) into an always-on service, typically paired with `radio = "C"` for a dedicated dongle.

### Radio features worth knowing

| Call | Why |
| --- | --- |
| `ctx.radio.measurement_mode(gain_db)` | Freezes tuner and digital AGC so amplitude comparisons are meaningful |
| `ctx.radio.set_gain_stages(lna, mixer, vga)` | Raw R820T2 gain codes |
| `ctx.radio.check_stream(seconds)` | Counter test mode: confirms USB delivers gapless data before phase-sensitive work |
| `ctx.radio.stream(n)` + `ctx.radio.samples_streamed` | Back-to-back chunks with an exact sample-count time base |
| `signalkit.dsp.fft_channelize` | Many channels from one FFT |

If an app needs something the `Radio` doesn't expose yet, add it to `signalkit.ll` first (one method per register operation), then wrap it in `signalkit.hal.Radio`. Apps never touch registers directly.

### The context (`ctx`)

| Member | Use |
| --- | --- |
| `ctx.radio` | A `signalkit.hal.Radio`, already tuned per `Needs` |
| `ctx.config` | Your `defaults` merged with `[apps.<name>]` |
| `ctx.option(key)` | Run-time `--arg` first, then config |
| `ctx.emit(kind, **data)` | Record an event (JSON-serializable data) |
| `ctx.store` | The SQLite store: `query`, `execute`, `events`; tables `aircraft`, `sensors`, `events` |
| `ctx.running()` / `ctx.sleep(s)` / `ctx.remaining(default)` | Respect the window and shutdown. Loop on `ctx.running()` |
| `ctx.path(*parts)` | A file path in your app's data folder (parents created) |
| `ctx.station` | `lat`, `lon`, `alt_m`, `tz` |
| `ctx.log` | A logger named for your app |

Each scheduled window gets a fresh app instance. Keep state that must persist in `ctx.store`: your own tables, created in `setup(ctx)`, or past events.

## Testing without hardware

```python
from signalkit.core import Config, Store, run_app
from signalkit.hal import Radio
from signalkit.ll import SimTransport
import numpy as np

def scene(center_hz, rate_hz, n, t0):        # what the antenna "hears"
    t = t0 + np.arange(n) / rate_hz
    return (0.3 * np.exp(2j * np.pi * (929.6e6 - center_hz) * t)).astype(np.complex64)

cfg = Config(); cfg.data["arbiter"]["manage_residents"] = False
run_app(PagerQuiet, cfg, Store("/tmp/t.db"),
        radio_factory=lambda serial, ppm: Radio(SimTransport(serial=serial, scene=scene)))
```

The simulator runs the full register-level driver, so your app goes through exactly the code paths it will use on hardware.

## Shipping an app as its own package

```toml
# your pyproject.toml
[project.entry-points."signalkit.apps"]
pager_quiet = "my_signal_apps.pager:PagerQuiet"
```

`pip install` it into the Signal Kit venv (`/opt/signalkit/venv/bin/pip install .`), add the name to `[daemon] enabled`, and restart the service.

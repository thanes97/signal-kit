# Signal Kit 📡

**Two radios, one agent.** Two RTL-SDR Blog V3 dongles turn an always-on Linux box into a listening post: every aircraft overhead, the neighborhood's sensor chatter, weather alerts, meteors, satellites, and your own experiments on the raw signal. Everything only receives.

Signal Kit is three things in one package:

- **A register-level driver** for the RTL2832U + R820T2, in Python (`signalkit.ll`)
- **A high-level `Radio` API** built only on those register calls (`signalkit.hal`)
- **A plugin framework** with 18 built-in apps, a radio arbiter that shares two dongles between them, and an MCP server so an agent can use all of it (`signalkit.core`, `signalkit.apps`)

```
 agent ◄── MCP: planes_overhead · app_events · run_app · sql_query ...
                              │
                         signals.db
                              ▲
 ┌──────────── signalkit daemon ──────────────────────────────────────────┐
 │  apps: feeds basics detect meteors tower same_alerts gps meteor_m ...  │
 │  arbiter: lends radio A/B to an app, pauses the resident, resumes it   │
 └───────┬────────────────────────────────────────────────┬───────────────┘
         │ signalkit.hal.Radio  (tune · rate · gain · stream · sweep)
         │ signalkit.ll         (RTL2832U demod/USB/SYS regs · R820T2 over I²C)
   Radio A 00001090                                 Radio B 00000433
   resident: readsb (1090 MHz)                      resident: rtl_433 (433 MHz)
```

## Quick start

1. **Label the radios** (one plugged in at a time), then replug both:
   ```bash
   sudo apt install rtl-sdr
   rtl_eeprom -d 0 -s 00001090   # Radio A: aircraft
   rtl_eeprom -d 0 -s 00000433   # Radio B: sensors
   ```
2. **Antennas:** both vertical, high, near a window. Dipole arms about **6.9 cm** each for A, **17.3 cm** each for B.
3. **Install** (Debian, Ubuntu, Raspberry Pi OS):
   ```bash
   git clone <this repo> signal-kit && cd signal-kit && sudo ./install.sh
   ```
4. **Set your location** in `/etc/signalkit.toml` (`[station] lat/lon`), then `sudo systemctl restart signalkit`.
5. Open `http://<host>/tar1090` for the live plane map, and run `signalkit doctor` and `signalkit events --hours 1`.

Add `--extras` to the installer for redsea, multimon-ng, skyfield and faster-whisper.

## The apps

The ranked list of ideas, implemented. 🟢 weekend · 🟡 project · 🔴 research. *radio* = which dongle it borrows (`-` = none, reads the database).

| # | App | Effort | Radio | Runs | What it does | Extra software |
|---|-----|--------|-------|------|--------------|----------------|
| 2 | `detect` | 🟢 | any | every 30 min | Sweeps bands, flags signals above a learned baseline, wavelet fingerprints, Morlet scalogram PNGs, clusters "seen before" vs new, optional `classify_cmd` hook for a vision model | — |
| 3 | `house_scan` | 🟢 | - | daily | RF CT scan: distance-corrected signal by direction, lit by aircraft. Dips = walls, trees, hills | — |
| 6 | `grid_meter` | 🔴 | any | on demand* | Grid frequency to ~1 mHz from the 120 Hz pulse in switch-mode RF hash: stream-integrity check, HF direct sampling, hunts for the noisiest band, phase-tracks harmonics; `stress` events on big deviations | — |
| 5 | `phone_audit` | 🟡 | any | on demand | Your own phone's LTE uplink bursts per band, duty cycle per minute, activity markers | — |
| 7 | `adsb_weather` | 🟡 | - | daily | Hourly reception range vs inversion strength (Open-Meteo), ducting hints | — |
| 8 | `am_sing` | 🟢 | any | on demand | Direct-sampling (Q-branch) AM receiver for System Bus Radio near 1580 kHz; WAV + tone SNR | — |
| 9 | `balloons` | 🟡 | any | 23:00 & 11:00 UTC | Lends a radio to radiosonde_auto_rx; sonde positions and landing predictions | radiosonde_auto_rx |
| 10 | `gps` | 🟡 | any | on demand | Bias tee on, records L1, native C/A acquisition, expected-vs-heard sky map, optional GNSS-SDR fix | skyfield, gnss-sdr (optional) |
| 12 | `meteors` | 🟢 | any | nightly | Forward-scatter pings off a distant FM carrier, wavelet-denoised, hourly rates | — |
| 13 | `tower` | 🟢 | any | continuous | Squelched airband AM recordings, Whisper transcripts, spoken callsigns matched to ADS-B | faster-whisper (optional) |
| 14 | `meteor_m` | 🟡 | any | satellite passes | Predicts Meteor-M passes, records them, SatDump decodes the images | skyfield, satdump |
| 15 | `motion` | 🔴 | any | on demand* | Device-free motion sensor: tracks several FM stations' strength at 1 kHz with every gain stage frozen; wavelet energy in 1–16 Hz scales vs a learned baseline gives `activity_start/end`, level shifts give `step` (doors) | — |
| 17 | `mlat` | 🟢 | - | continuous | Feeds an MLAT network via mlat-client | mlat-client |
| 18 | `same_alerts` | 🟢 | any | every 5 min | NOAA Weather Radio: picks the strongest channel, decodes SAME alert headers natively | — |
| 19 | `acars` | 🟢 | any | hourly | ACARS / VDL2 airline messages | acarsdec or dumpvdl2 |
| 20 | `rds_playlist` | 🟢 | any | hourly | Finds FM stations, decodes RDS (station names, now playing) | redsea |
| 21 | `basics` | 🟢 | - | every 30 s | Helicopter alerts, low planes, daily digest | — |
| — | `feeds` | 🟢 | - | continuous | Copies readsb aircraft and rtl_433 sensor events into `signals.db` | — |

\* Set `continuous = true` in an app's config section to run it around the clock, ideally on a dedicated third dongle (`[radios.C]` + `radio = "C"`).

Research-grade ideas not built in (yet): seeing your own monitor via TempestSDR, passive radar (needs a shared-clock mod), transient-level radio fingerprinting, and hydrogen-line astronomy (needs a horn and an LNA). Each would be one more app module.

**Two radios, many apps.** Radio A normally runs readsb and radio B runs rtl_433. When an app needs a radio, the arbiter stops that radio's resident service, hands the device over, and restarts the service afterwards. `borrow_order = ["B", "A"]` means sensors pause before planes do. Apps that must never miss anything (like `same_alerts`) can get a dedicated third dongle as `[radios.C]`.

## Using it

```bash
signalkit apps                                   # what's installed
signalkit run am_sing                            # run one app now (pauses a resident briefly)
signalkit run phone_audit --arg minutes=10 --arg mark="opened maps"
signalkit run detect --arg 'bands=[[430e6,440e6]]'
signalkit events --app meteors --kind ping --hours 12
signalkit sweep 88M 108M --serial 00000433       # quick spectrum survey
signalkit streamcheck --rate 2.4M                # is the USB path gapless at this rate?
signalkit run grid_meter --arg minutes=5         # grid frequency, live
signalkit run motion --arg calibrate=true        # leave the room for the first minute
signalkit daemon --apps feeds,basics             # foreground daemon with a subset
```

Every radio command takes `--sim` to run against the built-in simulator instead of hardware.

## Connect your agent

`signalkit-mcp` is an MCP server (stdio):

| Tool | Answers |
| --- | --- |
| `planes_overhead`, `lowest_plane`, `helicopters` | Live aircraft, with distance and bearing |
| `sensor_latest`, `sensor_census`, `new_devices` | rtl_433 sensors |
| `list_apps`, `app_events` | What each app does, and its results (pings, alerts, transcripts, scalograms...) |
| `run_app` | Run an app now. Radio apps require `[mcp] allow_radio_runs = true` |
| `sql_query` | Anything else, read-only |

```json
{ "mcpServers": { "signal-kit": { "command": "/usr/local/bin/signalkit-mcp",
    "env": { "SIGNALKIT_CONFIG": "/etc/signalkit.toml" } } } }
```

## The layers

### Low level: registers (`signalkit.ll`)

A Python port of librtlsdr's register sequences. USB vendor control transfers reach the RTL2832U's USB, SYS and demodulator pages; I²C through the chip reaches the R820T2 (with its shadow registers, bit-reversed status reads, PLL, mux and filter calibration).

```python
from signalkit.ll import open_transport, RTL2832U, R820T
rtl = RTL2832U(open_transport(serial="00000433"))
rtl.init_baseband()
rtl.demod_read(1, 0x15)                  # spectrum inversion
rtl.set_bias_tee(True)                   # GPIO 0 -> 4.5 V on the antenna port
rtl.set_test_mode(True)                  # demod outputs a byte counter instead of samples
RTL2832U.check_counter(buf)              # -> (discontinuities, bytes lost, next byte)
with rtl.i2c():
    rtl.i2c_read_reg(0x34, 0x00)         # tuner chip ID: 0x69
R820T.pll_plan(437_490_000)              # pure math: dividers, N, SDM for a LO frequency
# tuner = R820T(rtl); tuner.set_gain_stages(lna=7, mixer=5, vga=9)   # raw gain codes, no AGC
```

From the shell: `signalkit regs dump`, `signalkit regs read demod 1 0x15`, `signalkit regs write block 2 0x3001 0x01`, and `signalkit regs trace --freq 433.92M`, which prints every transfer a tune makes (23 of them).

### High level: `Radio` (`signalkit.hal`)

Built only from the calls above.

```python
from signalkit.hal import Radio
with Radio.open(serial="00000433") as r:
    r.set_sample_rate(1.024e6); r.tune(433.92e6); r.set_gain(29.7)
    iq = r.capture(1.0)                          # complex64
    f, db = r.sweep(400e6, 470e6)                # stitched spectrum
    r.set_direct_sampling(2); r.tune(1.58e6)     # HF via the V3's Q branch
    r.measurement_mode(20.7)                     # freeze tuner + digital AGC for amplitude work
    r.check_stream(2.0)                          # counter test mode: any USB drops?
    for iq in r.stream(1 << 16): ...             # gapless; r.samples_streamed / r.rate = time
```

### DSP (`signalkit.dsp`)

Numpy only: channelizer, one-FFT multi-channel extractor, decimator, FM/AM demodulation, orthonormal DWT (Haar, db2, db4) with perfect reconstruction, wavelet denoising, scale-energy fingerprints, Morlet CWT scalograms, a SAME encoder/decoder, and a GPS C/A code generator with FFT acquisition.

### Write your own app

```python
from signalkit.core import App, Needs, Every, register

@register
class Fridge(App):
    name = "fridge"
    title = "Is the fridge door open?"
    tier = "weekend"
    needs = Needs(radio=None)
    schedule = Every(minutes=5)

    def run(self, ctx):
        rows = ctx.store.query("SELECT raw FROM sensors WHERE model LIKE 'Acurite%' "
                               "ORDER BY rowid DESC LIMIT 1")
        ...
        ctx.emit("door", open=True)
```

See [docs/WRITING_APPS.md](docs/WRITING_APPS.md) for `Needs`, schedules, the context object, config, and packaging an app as its own pip package.

## Status: read this

- **Tested against a simulator, not yet on hardware.** 68 tests cover the register wire formats, PLL math at 10 frequencies, the resampler, R820T2 init and calibration, gain, bias tee, direct sampling, every DSP block (SAME decoded in noise, GPS acquired in noise, DWT perfect reconstruction), the arbiter, schedules, and end-to-end app runs on synthetic signals (including a 59.972 Hz grid read back within 3 mHz from simulated RF hash, and walking-then-door patterns in simulated FM multipath). Real-hardware quirks (USB timing, R820T2 corner cases) may still surface on first plug-in: `signalkit regs trace` and `signalkit info` are the first things to run.
- **External decoders' flags vary by version.** `acars`, `balloons`, `meteor_m` and `gps` (GNSS-SDR) take command templates from the config for that reason.
- **`phone_audit`, `detect` and `motion` measure energy only.** They never decode anyone's traffic.
- **`motion` and `grid_meter` are research-grade.** How strongly people disturb FM multipath, and how clean the local RF hash is, varies a lot between homes: expect to tune `activity_ratio`, `step_db`, `gain_db` and `hf_hz`.

## Troubleshooting

- **No radio found / `Resource busy`:** blacklist step not applied (reboot), or a resident still owns it (`systemctl status readsb rtl433`).
- **Only one radio listed:** the serials clash; relabel one at a time.
- **No planes:** antenna vertical, short arms, at a window. Give it a few minutes.
- **An app crashed:** `signalkit events --kind error` shows the traceback.

## The legal line

Everything here only receives. In the US, receiving ADS-B, NOAA, airband voice and unencrypted ISM broadcasts is routine hobby practice. Keep the experiments to your own devices, don't publish neighbors' device or meter IDs, and don't try to tie tire-pressure IDs to people. Not legal advice; local rules vary.

## Credits

The register layer is a Python port of [librtlsdr](https://github.com/osmocom/rtl-sdr)'s RTL2832U and R82xx register sequences, so Signal Kit is GPL-2.0-or-later like librtlsdr. Built to work alongside [rtl_433](https://github.com/merbanan/rtl_433), [readsb](https://github.com/wiedehopf/readsb), [tar1090](https://github.com/wiedehopf/tar1090), [redsea](https://github.com/windytan/redsea), [radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx), [SatDump](https://github.com/SatDump/SatDump), [GNSS-SDR](https://gnss-sdr.org), and [RTL-SDR Blog](https://www.rtl-sdr.com) hardware.

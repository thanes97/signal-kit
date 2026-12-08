# Signal Kit 📡

> New here with the stoke-build box? Open **[START_HERE.md](START_HERE.md)**.

**Radios in, one agent out.** One RTL-SDR dongle plus two $10 ESP32-C5 boards (the "stoke build"), or the classic pair of RTL-SDR dongles, turn an always-on Linux box into a listening post: every aircraft overhead, the neighborhood's sensor chatter, weather alerts, meteors, satellites, and your own experiments on the raw signal. Add an HF loop and the ionosphere joins in (solar flares, world beacons, an atomic clock); add a $10 ESP32 and Wi-Fi itself becomes a room sensor, or a raw 2.4/5 GHz receiver. Everything only receives.

Signal Kit is three things in one package:

- **A register-level driver** for the RTL2832U + R820T2, in Python (`signalkit.ll`)
- **A high-level `Radio` API** built only on those register calls (`signalkit.hal`)
- **A driver for ESP32 boards running ESP-SDR** (raw I/Q bursts from the Wi-Fi radio, `signalkit.ll.espsdr` + `signalkit.hal.BurstRadio`)
- **Radio-agnostic devices** (v0.7): RTL-SDR dongles, ESP-SDR boards and ADALM-Pluto / Pluto+ behind two shared APIs, with capabilities the arbiter matches apps against ([docs/DEVICES.md](docs/DEVICES.md))
- **A plugin framework** with 31 built-in apps, an arbiter that lends devices to apps by capability, and an MCP server so an agent can use all of it (`signalkit.core`, `signalkit.apps`)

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

## Quick start: the stoke build (1 dongle + 2 XIAO ESP32-C5)

Nooelec NESDR SMArt v5 + two Seeed XIAO ESP32-C5 on a Linux box (a VM with USB pass-through works). Full walkthrough with pictures-in-words: [docs/STOKE_SETUP.md](docs/STOKE_SETUP.md).

```bash
git clone https://github.com/thanes97/signal-kit && cd signal-kit
sudo ./setup.sh              # packages, udev, venv, detects everything, writes /etc/signalkit.toml
sudo ./setup.sh flash-sdr    # board 1 -> ESP-SDR (raw 2.4/5 GHz I/Q), via the browser flasher
sudo ./setup.sh flash-csi    # board 2 -> Wi-Fi sensing; asks for your Wi-Fi locally, builds in Docker
signalkit doctor --hardware
```

What runs: `rtl_433` lives on the dongle (433 MHz sensors) and lends it out for scans; the ESP-SDR board is time-shared by `appliance_radar`, `tx_fingerprint` and `wifi_weather`; the esp-csi board feeds `wifi_csi` (presence, walking, breathing); `rf_nervous_system` fuses it all. The HF apps work too once a loop antenna is on the dongle.

## Quick start: two dongles (classic)

1. **Label the radios** (one plugged in at a time), then replug both:
   ```bash
   sudo apt install rtl-sdr
   rtl_eeprom -d 0 -s 00001090   # Radio A: aircraft
   rtl_eeprom -d 0 -s 00000433   # Radio B: sensors
   ```
2. **Antennas:** both vertical, high, near a window. Dipole arms about **6.9 cm** each for A, **17.3 cm** each for B.
3. **Install** (Debian, Ubuntu, Raspberry Pi OS):
   ```bash
   git clone https://github.com/thanes97/signal-kit && cd signal-kit && sudo ./setup.sh --adsb
   ```
4. **Set your location** in `/etc/signalkit.toml` (`[station] lat/lon`), then `sudo systemctl restart signalkit`.
5. Open `http://<host>/tar1090` for the live plane map, and run `signalkit doctor` and `signalkit events --hours 1`.

Extras (redsea, multimon-ng, skyfield, faster-whisper): `sudo /opt/signalkit/venv/bin/pip install '.[all]'` and `sudo apt install multimon-ng`.

### Optional add-ons

| Add | Unlocks | Notes |
| --- | --- | --- |
| **HF active loop** (MLA-30+ class, 0.5–30 MHz) on radio B's SMA port | the 🌐 HF apps below | Direct sampling (Q branch) covers ~0.5–28.8 MHz; set `antenna = "hf"` (or `"both"` with an HF/VHF diplexer, so `rtl_433` keeps its dipole). The loop's own USB power injector feeds it; leave the bias tee off. |
| **ESP32 board running ESP-SDR** (ESP32-C5: 2.4 + 5 GHz) on USB | 🛰️ raw-GHz apps below | `sudo ./setup.sh flash-sdr` (browser flasher), then `sudo ./setup.sh detect`. |
| **ESP32 board running esp-csi** (ESP32-C5 for 2.4 + 5 GHz; S3/C6 for 2.4 GHz) on USB | 📶 `wifi_csi` | `sudo ./setup.sh flash-csi` builds and flashes it for a C5; other chips: [docs/HF_AND_WIFI.md](docs/HF_AND_WIFI.md). |
| **WSJT-X** (`apt install wsjtx`) | `ft8_map` decoding | Provides `jt9` and `wsprd`. |

After the loop is up, run `signalkit run wwv_clock` once: it measures each dongle's crystal error against WWV's atomic carrier and every later app uses it.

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

**🌐 HF (needs the loop).** All use direct sampling and log CSVs under the data folder.

| App | Effort | Runs | What it does | Extra software |
|-----|--------|------|--------------|----------------|
| `wwv_clock` | 🟡 | on demand | Crystal calibration against WWV's atomic carrier (~0.1 ppm, saved and auto-applied per dongle) and a native decoder for WWV's 100 Hz BCD time code; host-clock sanity check | — |
| `flare_watch` | 🔴 | daylight | Solar-flare detector: carrier strength of WWV/CHU (and broadcasters) every 30 s; sudden multi-frequency fadeouts become `fadeout` events, cross-checked against NOAA GOES X-ray flux; GOES M/X flares logged with "did we see it" | — |
| `propagation` | 🟡 | hourly | Which WWV/CHU frequencies are audible (MUF proxy) and which of the 18 NCDXF/IARU beacons you hear, with bearing and distance: the open paths around the world right now | — |
| `ft8_map` | 🟡 | hourly | Records FT8 (or WSPR) slots with a native SSB demodulator, decodes with WSJT-X, logs every station with grid, km and bearing; `record` events for new farthest contacts per band | wsjtx (jt9, wsprd) |
| `am_dx` | 🟡 | hourly | The whole AM band in one capture: every carrier per channel to 0.1 Hz. Night brings co-channel skywave stations, each with its own frequency fingerprint | — |
| `sferics` | 🟡 | on demand | Lightning crashes and power-line arcing from broadband impulses; `storm` events, mains-periodicity test separates arcing from lightning | — |
| `wefax` | 🟡 | on demand | HF weather-fax charts: start/stop tones, FM discriminator, slant measured from the phasing pulse and corrected, PNG out. US stations may end soon (NWS proposal, 2026) | — |

**🛰️ Raw GHz (an ESP32 with ESP-SDR firmware, or a Pluto).** Bursts of up to 16,380 samples (0.2 ms at 80 MS/s, 0.8 ms at 20 MS/s) with gaps between them: statistics over many snapshots, not continuous streams. On a Pluto the same apps run unchanged with up to 61.44 MS/s and a 12-bit ADC (5 GHz needs a Pluto+ or the ad9364 setting).

| App | Effort | Runs | What it does | Extra software |
|-----|--------|------|--------------|----------------|
| `wifi_weather` | 🟡 | every 30 min | Airtime with 95 % intervals, packet mix (Wi-Fi OFDM vs Bluetooth/802.15.4-style), duration bins and Haar-wavelet "texture" per channel, 2.4 and 5 GHz; recommends the quietest channel | — |
| `appliance_radar` | 🟡 | continuous | Microwave ovens (wandering constant-envelope magnetron), frequency hoppers, continuous wideband senders; `on`/`off` events with durations, scalogram PNG + `classify_cmd` hook | — |
| `tx_fingerprint` | 🔴 | continuous | Recognises **your enrolled** devices by their Bluetooth turn-on transients (data-independent CFO from the squared-MSK line pair, I/Q imbalance, ramp time, db4 wavelet energies of ramp and settling); `seen`/`arrived`/`left`; strangers are only counted, never stored. Enrollments are kept per receiver | — |

**🧭 Two coherent channels (Pluto+, or a two-channel AD936x).**

| App | Effort | Runs | What it does | Extra software |
|-----|--------|------|--------------|----------------|
| `aoa_compass` | 🔴 | on demand | Bearing to a transmitter from the phase difference between two antennas half a wavelength apart (6.2 cm at 2.4 GHz); one-shot calibration removes the receiver's own channel phase; reports front/back pair and coherence | `pyadi-iio` |

**🧠 Fusion (no radio).**

| App | Effort | Runs | What it does | Extra software |
|-----|--------|------|--------------|----------------|
| `rf_nervous_system` | 🔴 | continuous | Reads every app's events plus rtl_433 sensor rows and fuses them with declarative rules into `episode` events: arrivals and departures (fingerprint + door sensor + Wi-Fi motion), strangers, cooking, resting (breathing), storms, flares, Wi-Fi weather. Add your own rules in config | — |

**📶 Wi-Fi sensing (needs an ESP32, no radio).**

| App | Effort | Runs | What it does | Extra software |
|-----|--------|------|--------------|----------------|
| `wifi_csi` | 🔴 | continuous | Channel state information from an ESP32: presence, walking vs still, breathing rate (DWT bands 0.08–0.6 Hz vs 0.6–2.5 Hz) when someone is still, and `environment_change` when a door opens or furniture moves | pyserial (`pip install 'signal-kit[csi]'`) |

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
signalkit run wwv_clock                          # calibrate the crystal on WWV (HF loop)
signalkit run propagation --arg 'ibp_bands_hz=[14.1e6,18.11e6,21.15e6]'
signalkit run ft8_map --arg bands='["20m"]' --arg slots_per_band=8
signalkit run wefax --arg freq_hz=8682e3 --arg wait_s=1800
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
    r.set_ppm(-1.37)                             # fractional ppm (0.06 ppm steps): register + NCO + PLL
    r.clip_fraction                              # share of railed ADC bytes in the last read
    r.check_stream(2.0)                          # counter test mode: any USB drops?
    for iq in r.stream(1 << 16): ...             # gapless; r.samples_streamed / r.rate = time
```

### Devices: one API per job, any hardware (`signalkit.hal`, v0.7)

Apps never name hardware. They state what they need (`Needs`: streaming or snapshots, frequency span, gapless rate, channels, phase coherence, HF), every configured device declares what it can do (`hal.caps_for`), and the arbiter lends each app the first free device that fits.

| Driver | Hardware | Streams (`ctx.radio`) | Snapshots (`ctx.burst`) | Range | Notes |
|---|---|---|---|---|---|
| `rtl` | RTL-SDR Blog V3/V4, Nooelec SMArt v5 | ✅ ≤ 2.56 MS/s gapless | via `SnapshotView` | 0.1–28.8 MHz (direct) + 24–1766 MHz | 8-bit; the register-level driver above |
| `espsdr` | ESP32-C5/S3/... running ESP-SDR | — | ✅ native, ≤ 80 MS/s, 16,380 samples | 2.4 GHz (+5 GHz on C5) | the cheapest raw-GHz eyes |
| `iio` | ADALM-Pluto, Pluto+ | ✅ ≤ link rate (USB 2 ~4 MS/s; set `stream_rate_hz`) | ✅ via `SnapshotView`, ≤ 61.44 MS/s | 325 MHz–3.8 GHz; Pluto+ 70 MHz–6 GHz | 12-bit; Pluto+ has 2 phase-locked channels |

```toml
[devices.pluto]          # next to the existing [radios] / [espsdr]; nothing else changes
driver = "iio"
uri = "ip:192.168.2.1"   # or the Pluto+'s Ethernet address
model = "pluto+"
```

Then `signalkit devices` shows every device's capabilities, `signalkit info --device pluto` opens it, and the snapshot apps can run on either board (whichever is free). Adding a driver is one class plus a capabilities entry: [docs/DEVICES.md](docs/DEVICES.md).

### DSP (`signalkit.dsp`)

Numpy only: channelizer, one-FFT multi-channel extractor, decimator, a streaming shift-filter-decimate stage that keeps exact sample time, streaming SSB, precise tone and Welch carrier finders, Maidenhead grids, solar elevation, a dependency-free PNG writer, FM/AM demodulation, orthonormal DWT (Haar, db2, db4) with perfect reconstruction, wavelet denoising, scale-energy fingerprints, Morlet CWT scalograms, a SAME encoder/decoder, and a GPS C/A code generator with FFT acquisition.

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

- **Tested against a simulator, not yet on hardware.** 131 tests cover the register wire formats, PLL math at 10 frequencies, the resampler, R820T2 init and calibration, gain, bias tee, direct sampling, every DSP block (SAME decoded in noise, GPS acquired in noise, DWT perfect reconstruction), the arbiter, schedules, and end-to-end app runs on synthetic signals (including a 59.972 Hz grid read back within 3 mHz from simulated RF hash, walking-then-door patterns in simulated FM multipath, a simulated WWV signal whose time code decodes and whose 3.7 ppm crystal error is measured and then corrected on the next run, a slanted weather fax straightened, breathing at 15/min recovered from synthetic CSI, the ESP-SDR protocol including CRC recovery, firmware probing of ESP32 boards, the generated single-dongle config, capability matching across RTL/ESP-SDR/Pluto, the appliance radar running unchanged on a simulated Pluto, a 30° bearing recovered by two-channel direction finding after calibration, synthetic Bluetooth devices told apart by their transients while a stranger is rejected, a simulated microwave oven detected, and arrival episodes fused from fingerprint + door + motion events). Real-hardware quirks (USB timing, R820T2 corner cases) may still surface on first plug-in: `signalkit regs trace` and `signalkit info` are the first things to run.
- **External decoders' flags vary by version.** `acars`, `balloons`, `meteor_m` and `gps` (GNSS-SDR) take command templates from the config for that reason.
- **`phone_audit`, `detect` and `motion` measure energy only.** They never decode anyone's traffic.
- **ESP-SDR is new (Oct 2026) and partly AI-written by its authors;** the protocol here follows its docs/protocol.md. `tx_fingerprint` is research-grade: expect it to work for a handful of your own devices nearby, and re-enroll if matching drifts.
- **`flare_watch`, `wifi_csi`, `sferics` thresholds are first guesses.** Real fadeouts, real rooms and real storms will need tuning (`drop_db`, `breath_quality`, `k_sigma`).
- **Crystal correction before v0.4 only adjusted the sample rate,** not the tuned frequency. v0.4 corrects all three (resampler, DDC, tuner PLL) like librtlsdr does.
- **`motion` and `grid_meter` are research-grade.** How strongly people disturb FM multipath, and how clean the local RF hash is, varies a lot between homes: expect to tune `activity_ratio`, `step_db`, `gain_db` and `hf_hz`.

## Troubleshooting

- **`git clone` fails ("mismatched algorithms", "unknown repository extension"):** this repository uses git's SHA-256 object format; it needs git 2.29 or newer (Debian 12, Ubuntu 22.04 and Raspberry Pi OS bookworm are fine).
- **No radio found / `Resource busy`:** blacklist step not applied (reboot), or a resident still owns it (`systemctl status readsb rtl433`).
- **Only one radio listed:** the serials clash; relabel one at a time.
- **No planes:** antenna vertical, short arms, at a window. Give it a few minutes.
- **An app crashed:** `signalkit events --kind error` shows the traceback.
- **ESP32 board resets or vanishes:** ModemManager (setup.sh installs a rule that excludes Espressif boards; replug once), a charge-only USB-C cable, or a weak hub: ESP-SDR's radio start pulls a current spike, so give the board a powered port.
- **2.4 GHz apps see a noise floor that moves when the disk is busy:** USB 3 ports, cables and hubs radiate broadband noise at 2.4–2.5 GHz. Keep the XIAO boards and their antennas a metre or more from USB 3 gear (a USB 2 port or a long cable is the easy fix).
- **`wifi_csi` silent after flash-csi:** wrong Wi-Fi password or out of range; re-run `sudo ./setup.sh flash-csi`.

## The legal line

Everything here only receives. In the US, receiving ADS-B, NOAA, airband voice and unencrypted ISM broadcasts is routine hobby practice. Keep the experiments to your own devices, don't publish neighbors' device or meter IDs, and don't try to tie tire-pressure IDs to people. Not legal advice; local rules vary.

## Credits

The register layer is a Python port of [librtlsdr](https://github.com/osmocom/rtl-sdr)'s RTL2832U and R82xx register sequences, so Signal Kit is GPL-2.0-or-later like librtlsdr. HF timing and beacon data come from NIST (WWV time-code format, SP 250-67), NCDXF (beacon schedule and locations) and NOAA SWPC (GOES X-ray JSON). Raw-GHz capture relies on [ESP-SDR](https://github.com/ESPARGOS/esp-sdr) by the ESPARGOS project (GPL-3.0). Built to work alongside [WSJT-X](https://wsjt.sourceforge.io), [Espressif esp-csi](https://github.com/espressif/esp-csi), [rtl_433](https://github.com/merbanan/rtl_433), [readsb](https://github.com/wiedehopf/readsb), [tar1090](https://github.com/wiedehopf/tar1090), [redsea](https://github.com/windytan/redsea), [radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx), [SatDump](https://github.com/SatDump/SatDump), [GNSS-SDR](https://gnss-sdr.org), and [RTL-SDR Blog](https://www.rtl-sdr.com) hardware.

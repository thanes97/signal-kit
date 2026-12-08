# Changelog

## 0.7.0: radio-agnostic
- **Devices, not dongles.** Every receiver is a device with a driver (`rtl`, `espsdr`, `iio`) and capabilities known before opening it (`hal.caps_for`): frequency ranges, gapless stream rate, snapshot length, channels, phase coherence, bits, HF direct sampling, bias tee, clock accuracy. Override any of them per device.
- **Apps state requirements.** `Needs` gains `freq_range_hz`, `channels`, `coherent` and `min_rate_hz`. The arbiter lends each app the first free device that fits (`core.arbiter.fits` says why one doesn't), so the same app runs on an RTL dongle, an ESP32 or a Pluto.
- **ADALM-Pluto / Pluto+ backend** (`hal.IioRadio`, pyadi-iio). It follows the same streaming API as the RTL `Radio`, with two-channel `read_channels`, software ppm correction and a simulator.
- **`SnapshotView`** puts the snapshot API on any streaming radio. `appliance_radar`, `tx_fingerprint` and `wifi_weather` run unchanged on a Pluto, at up to 61.44 MS/s and 12 bits.
- **New app `aoa_compass`:** direction finding from two phase-locked channels. It calibrates once, then reports bearings with a coherence score.
- **Config:** `[devices.<name>]` sits alongside `[radios]` and `[espsdr]` (v0.6 configs work unchanged), and `Config.devices` merges them. `signalkit devices` shows capabilities, `--device NAME` works on `info`, `sweep` and `streamcheck` for any driver, and `doctor` lists devices. `setup` detects Plutos on USB and keeps hand-added devices across re-runs.
- `tx_fingerprint` keeps enrollments per receiver.
- CI on GitHub Actions; CONTRIBUTING.md; docs/DEVICES.md (including how to add a driver).
- `sudo ./setup.sh update [TAG]` pulls the latest (or a tagged version), reinstalls and restarts, and prints a one-line rollback. Releases are tagged.

## 0.6.1
- `START_HERE.md`: setup in four steps and a first-hour tour.
- `signalkit run` on an ESP32 app (`wifi_csi`, `appliance_radar`, `tx_fingerprint`, `wifi_weather`) pauses the daemon, which holds the boards' serial ports, and resumes it afterwards (needs sudo).
- Setup guide: antenna fitting and mounting, and the cable notes for the stoke build.

## 0.6.0: the stoke build
- Hardened for one Nooelec NESDR SMArt v5 plus two Seeed XIAO ESP32-C5 boards.
- `setup.sh` (Linux) does the following:
  - installs packages, udev rules (including a ModemManager exclusion for ESP32s) and the venv;
  - detects the hardware and writes the config;
  - adds an `rtl_433` service for the detected dongle and logrotate for its log;
  - `flash-sdr` walks through the ESP-SDR browser flasher;
  - `flash-csi` builds Espressif's esp-csi in Docker and flashes it. It asks for Wi-Fi credentials locally and never saves them.
- `signalkit setup` and `signalkit devices --probe` find RTL dongles and identify ESP32 firmware.
- `signalkit doctor --hardware`.
- A `[radios]` table in your config now replaces the defaults, so one-dongle stations work.
- Per-app schedule overrides (`every_minutes`, `duration_s`, `on_demand`) let several apps time-share one ESP-SDR board.
- Dongles are identified from their EEPROM strings, and the bias tee is refused on dongles without one.
- Serial ports are opened exclusively, and stable `/dev/serial/by-id` paths are supported.

## 0.5.0
- ESP-SDR driver (raw 2.4/5 GHz I/Q snapshots).
- New apps: `wifi_weather`, `appliance_radar`, `tx_fingerprint` (transient fingerprints, strangers counted only) and `rf_nervous_system` (event fusion).

## 0.4.0
- HF via direct sampling: `wwv_clock` (atomic-clock ppm calibration), `flare_watch`, `propagation`, `ft8_map`, `am_dx`, `sferics`, `wefax`.
- Wi-Fi CSI sensing (`wifi_csi`, wavelet breathing/walking bands).
- Fractional ppm correction across the resampler, DDC and tuner PLL.

## 0.3.0, 0.2.0, 0.1.0
- Register-level RTL2832U + R820T2 driver, the `Radio` API, the app framework, the arbiter, the daemon, the MCP server and the first 17 apps.

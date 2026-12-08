# Devices: how Signal Kit stays radio-agnostic

One repo, any receivers. An RTL dongle, an ESP32 running ESP-SDR, an ADALM-Pluto or a Pluto+
are all just *devices* with *capabilities*. Apps state requirements and never name hardware,
so an app written on one person's setup runs on another's without branches.

```
 apps ── Needs(kind, freq span, rate, channels, coherent, HF) ──┐
                                                                ▼
 arbiter ── fits(device caps, needs)? first free match in borrow order ── lease
                                                                │
 hal  ── stream contract (ctx.radio)        snapshot contract (ctx.burst)
           Radio (rtl)   IioRadio (iio)      BurstRadio (espsdr)   SnapshotView(any stream radio)
 ll   ── RTL2832U + R820T registers         ESP-SDR serial protocol        pyadi-iio / libiio
```

## The two contracts

**Streaming** (`ctx.radio`, apps with `Needs(radio="any", ...)`):
`tune(hz)`, `set_sample_rate(hz) -> actual`, `set_gain(db | None)`, `read(n, discard=0)`,
`capture(seconds)`, `stream(chunk)` (gapless; `samples_streamed` counts), `power_spectrum`,
`sweep`, `set_ppm`, `measurement_mode`, `set_digital_agc` (no-op where it doesn't exist),
`status()`, `close()`, plus `.freq`, `.rate`, `.gain_db`, `.clip_fraction`. Two-channel
devices add `read_channels(n) -> (channels, n)`.

**Snapshots** (`ctx.burst`, apps with `Needs(burst=True, ...)`):
`tune(hz)`, `set_rate(msps)`, `set_gain(x)` / `mid_gain()`, `capture(n) -> Burst`,
`bursts(count)`, `.fs`, `.family`, `.dual_band`, `status()`, `close()`. ESP-SDR implements it
natively; `SnapshotView` implements it on top of any streaming radio.

All samples are complex64 scaled to [-1, 1], whatever the ADC width.

## Capabilities

`hal.caps_for(spec)` turns a device's config table into a `Caps`, *without opening it*
(a dongle that `rtl_433` owns can't be opened just to ask). Fields: frequency ranges,
`max_rate_hz`, `stream_rate_hz` (gapless; 0 = snapshots only), `snapshot_samples`,
`channels`, `coherent`, `bits`, `hf_direct`, `bias_tee`, `ppm_accuracy`, `model`.
Driver defaults live in `signalkit/hal/caps.py`; any field can be overridden per device:

```toml
[devices.pluto]
driver = "iio"
uri = "ip:192.168.1.50"
model = "pluto+"
stream_rate_hz = 12e6      # what `signalkit streamcheck --device pluto` measured on your link
```

## How an app gets a device

`core.arbiter.fits(spec, needs, kind)` says whether a device can serve an app, or why not:

- **stream** apps need a streaming device whose gapless rate covers `rate_hz`, HF direct
  sampling if they use it, and a range covering `freq_hz` / `freq_range_hz`.
- **snapshot** apps need a range covering their span and enough sample rate; ESP-SDR, Pluto
  and (in range) RTL all qualify.
- **external** apps (acars, balloons, ...) run RTL command-line tools, so they need an RTL.
- `channels` / `coherent` must be met (aoa_compass needs 2 phase-locked channels).
- **Policy:** a non-RTL streaming device only takes "any" apps that *declare* where they tune.
  `detect` sweeps from 24 MHz, so it stays on RTL unless you pin it or set `serves = "all"`.

`lease("any")` walks `[arbiter] borrow_order` (then every other device) and takes the first
free device that fits, so two snapshot apps can run at once on an ESP32 and a Pluto.
Pin an app to a device with `[apps.<app>] radio = "<device>"`.

## Configuration

`Config.devices` merges three sources (later names win), so v0.6 configs keep working:

```toml
[radios.A]            # RTL dongles (driver defaults to rtl)
serial = "38923712"
resident = "rtl433"

[espsdr]              # the single ESP-SDR board of v0.5/v0.6, becomes device "espsdr"
port = "/dev/serial/by-id/usb-Espressif_..."

[devices.pluto]       # anything else
driver = "iio"
uri = "ip:192.168.2.1"
model = "pluto"
```

## Adding a driver (e.g. HackRF, Airspy, bladeRF, USRP)

1. **Capabilities:** add a builder to `_BUILDERS` in `hal/caps.py` with honest defaults (gapless
   rate as measured, not the datasheet maximum).
2. **Device class:** implement the streaming contract (and/or a native snapshot one), in
   `hal/<driver>.py`. Share `hal/spectrum.py` for `power_spectrum`/`sweep`.
3. **Simulator:** a backend driven by the same `scene(center_hz, fs, n, t0)` functions the tests
   use, so every app can be tested on your driver without hardware.
4. **Opening:** route the driver in `hal.open_stream` / `hal.open_snapshot`.
5. **Detection (optional):** recognise it in `core/devices.py` so `signalkit setup` writes its
   `[devices]` entry.
6. **Tests:** capabilities, the contract (tune / rate / gain / read / stream / sweep), and at
   least one existing app running end to end on the simulator (see `tests/test_v07.py`).

## Hardware-specific notes

- **Pluto (`iio`)** needs `pip install pyadi-iio` and libiio (`apt install libiio-utils`).
  Stock Pluto: 325 MHz-3.8 GHz, ±25 ppm crystal, so run a calibration before trusting absolute
  frequency. `ad9364 = true` widens to 70 MHz-6 GHz (works in practice, not guaranteed).
  Pluto+: 0.5 ppm TCXO, two channels, gigabit Ethernet. The `iio` backend is tested against its
  simulator; on first contact with real hardware run `signalkit info --device pluto` and
  `signalkit streamcheck --device pluto --rate 4M`.
- **Fingerprints are per receiver:** `tx_fingerprint` keeps enrollments per device, because a
  device's fingerprint includes the receiver's own imperfections.

# HF loop and Wi-Fi sensing setup

## HF: the loop antenna

The RTL-SDR Blog V3 hears HF through **direct sampling**: the tuner is bypassed and the 28.8 MS/s
ADC samples the antenna port directly (Q branch). Signal Kit's `Radio.set_direct_sampling(2)`
does this from the register layer; the HF apps ask for it themselves.

- **What you get:** roughly 0.5–28.8 MHz. Below 14.4 MHz it is clean; 14.4–28.8 MHz arrives as
  an alias of 28.8 MHz minus f, so a strong signal near 28.8 − f can leak in. A tuned or
  band-limited antenna helps.
- **No RF gain stage.** Every HF app reports `clip_fraction`; above ~0.001, a nearby AM
  broadcaster is railing the 8-bit ADC. Turn the loop (it is directional) or move it.
- **Placement:** an active loop rejects local noise best away from the house wiring: a window,
  a balcony, or outside on a short mast. Rotate it for the strongest WWV carrier.
- **Power:** MLA-30-style loops come with a USB power injector between the loop and the radio.
  Keep Signal Kit's bias tee off for them.

### Sharing radio B between HF and 433 MHz

Two ways:

1. **Swap cables:** set `antenna = "hf"` on radio B while the loop is connected.
2. **Diplexer:** an HF/VHF diplexer joins the loop (HF port) and the 433 MHz dipole (VHF
   port) onto radio B's single input. Set `antenna = "both"`; `rtl_433` keeps working and HF
   apps borrow the radio as usual.

### First steps

```bash
signalkit run wwv_clock          # 2 minutes: crystal calibration + time-code check
signalkit events --app wwv_clock # ppm, carrier offset, decoded UTC
signalkit run propagation        # ~7 minutes: time stations + 2 beacon bands
signalkit run am_dx              # 10 s at night vs midday: count the co-channel stations
```

Then add `flare_watch`, `propagation` and `am_dx` to `[daemon] enabled`.

## Wi-Fi sensing: the ESP32

`wifi_csi` reads channel state information (CSI) from an ESP32: the complex gain of each Wi-Fi
subcarrier for every frame it hears. It is not a spectrum analyzer. It tells you how the room's
multipath shapes one Wi-Fi channel, and people change that shape.

| Board | Bands | Notes |
| --- | --- | --- |
| ESP32-S3 / ESP32-C3 / ESP32 | 2.4 GHz | cheapest, plenty for room sensing |
| ESP32-C6 | 2.4 GHz (Wi-Fi 6) | |
| ESP32-C5 | 2.4 + 5 GHz (Wi-Fi 6) | 5 GHz has shorter wavelength: finer motion sensitivity, shorter range |

### Firmware

Use Espressif's [esp-csi](https://github.com/espressif/esp-csi) project (ESP-IDF). Its
getting-started examples include a receiver that associates with your router and prints
`CSI_DATA,...` lines over USB serial, which is exactly what `wifi_csi` parses. Pairs of boards
(one sending at a fixed rate, one receiving) give a steady frame rate, which helps breathing
detection; the [esp-csi-rs](https://crates.io/crates/esp-csi-rs) Rust crate also ships a
command-line firmware with emitter and sniffer roles. Folder names and flags change between
releases: follow the repository README for the version you flash.

Check the output first:

```bash
python3 -m serial.tools.miniterm /dev/ttyACM0 921600   # expect CSI_DATA lines
```

### Run it

```toml
[apps.wifi_csi]
source = "serial:/dev/ttyACM0:921600"
# mac = "aa:bb:cc:dd:ee:ff"    # only use frames from your router or emitter board
```

```bash
pip install 'signal-kit[csi]'
signalkit run wifi_csi            # leave the room for the first minute: it learns the empty floor
signalkit events --app wifi_csi --kind presence
```

Placement: put the receiver so people cross the line between it and the transmitter (router or
second board), 2–5 m apart, at chest height. Breathing shows best with the sleeper or sitter
near that line.

What it reports, every 10 s over the last minute:

| Event | Meaning |
| --- | --- |
| `activity` | `empty_or_still`, `still` or `moving`; `breathing_bpm` when someone is still and the 0.1–0.5 Hz line is clear |
| `presence` | the activity state changed |
| `environment_change` | the room's mean subcarrier profile jumped and stayed: a door, a moved chair |
| `baseline` | the learned empty-room motion floor (saved at the end of a run) |

Privacy: CSI says nothing about what anyone transmits; it only measures how the room bends
radio waves. It does reveal when people are home and moving, so treat the event log like a
motion-sensor log.

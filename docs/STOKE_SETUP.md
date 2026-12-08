# Stoke build setup: 1 dongle + 2 XIAO ESP32-C5

About 30 minutes, most of it waiting on downloads. Everything only receives.

## What's in the box

| Part | Job in Signal Kit |
| --- | --- |
| **Nooelec NESDR SMArt v5** + its whip antennas | 0.1 MHz–1.75 GHz: `rtl_433` home sensors all the time, scans and HF apps on a schedule |
| **XIAO ESP32-C5 #1** | **ESP-SDR**: raw I/Q snapshots at 2.4 and 5 GHz → `appliance_radar`, `tx_fingerprint`, `wifi_weather` |
| **XIAO ESP32-C5 #2** | **esp-csi**: Wi-Fi channel state from your router, 100×/s → `wifi_csi` (presence, walking, breathing) |
| **3× dual-band FPC antennas** (2.4 + 5 GHz, U.FL/IPEX1) | one per XIAO, one spare |
| **2× USB-A → USB-C cables** (USB 2.0, 6 ft) | one per XIAO; the Nooelec plugs straight in |

### Antennas: before anything is plugged in

1. Line the antenna's tiny gold plug up over the **U.FL socket** on the XIAO (the little round gold button near the edge) and **press straight down** with a fingernail until it clicks. To remove: lift straight up. Never pry sideways; the socket is good for a few dozen matings, which is why there's a spare.
2. Stick each antenna's adhesive patch to **plastic, wood or glass, not metal**, a few centimetres from the board and its cable.
3. **Tape everything down.** A wobbling antenna looks like motion to `wifi_csi` and smears `tx_fingerprint`'s device signatures. Same spot, same orientation, every day.
4. Never run a XIAO without its antenna attached.

## 1. A Linux machine

Debian, Ubuntu or Raspberry Pi OS (a Pi 4/5 is plenty). On a Mac or Windows box, a Linux VM works: pass all three USB devices through to the VM (in UTM/VirtualBox/VMware, "USB devices → connect to VM"; the XIAOs show up as *Espressif USB JTAG/serial debug unit*, the dongle as *Realtek RTL2838*).

## 2. Plug in and install

Use the included USB-A → USB-C cables (they carry data; random charge-only cables are the #1 "board not found" cause). USB 2 ports are ideal for the XIAOs; see "USB and noise".

```bash
git clone https://github.com/thanes97/signal-kit && cd signal-kit
sudo ./setup.sh
```

It installs packages, keeps the kernel TV driver off the dongle, adds udev rules (USB access, and keeps ModemManager from poking the ESP32s), creates `/opt/signalkit`, asks for your location (optional; lat,lon to two decimals is plenty), detects the hardware and writes `/etc/signalkit.toml`, and starts `rtl433` and `signalkit`. New boards are reported as "no recognised firmware": that's next.

## 3. Board #1: ESP-SDR

```bash
sudo ./setup.sh flash-sdr
```

ESP-SDR is installed from its own web page (Chrome, Edge or Chromium, which can talk to USB serial ports). The script opens it and prints which port to pick. Choose the **ESP32-C5** profile, Connect, Install, then press Enter in the terminal. Setup checks the board answers and adds it to the config.

## 4. Board #2: Wi-Fi sensing

```bash
sudo ./setup.sh flash-csi
```

The board joins your Wi-Fi and pings the router 100 times a second; the shape of each reply is the sensor. The script asks for the network name and password in the terminal (the password isn't shown), builds Espressif's esp-csi firmware for the C5 in Docker (it offers to install Docker; the first build downloads about 4 GB), flashes it, and waits until CSI is flowing.

Where the password goes: into the board's firmware, because that's how the board joins the network. It's not written into Signal Kit's config or logs; the build happens in a private temporary folder that's deleted right after, even if something fails. Anyone who has the board could read it back out of the flash, same as any Wi-Fi gadget; use a guest network if that matters to you.

Placement: the router and this board are the two ends of the "tripwire". Put the board across the room (or a wall) from the router, at table height, so people walk *between* them.

## 5. Check and play

```bash
signalkit doctor --hardware        # devices, firmware, services
signalkit events --hours 1         # what the apps have seen
signalkit run tx_fingerprint --arg enroll="My phone"   # teach it your own gadgets
signalkit run wifi_csi --seconds 120                   # watch presence/breathing live
```

Connect an agent to `signalkit-mcp` (README, "Connect your agent").

## How one dongle and one ESP-SDR board are shared

- `rtl_433` owns the dongle. When an app needs it (`detect` every 2 h, the HF apps, anything you `signalkit run`), the arbiter stops `rtl_433`, lends the dongle, and starts `rtl_433` again afterwards.
- `appliance_radar` and `tx_fingerprint` each get 4 minutes in every 10; `wifi_weather` gets 5 minutes an hour. They queue for the board rather than fight over it. Change the slices in `/etc/signalkit.toml` (`[apps.appliance_radar] every_minutes`, `duration_s`; `continuous = true` if you add a second ESP-SDR board).
- `wifi_csi` has its board to itself, all the time.

## USB and noise

USB 3 ports, cables and hubs throw broadband noise into 2.4–2.5 GHz, right where the XIAOs listen. Keep the XIAO boards and their antennas a metre or more from USB 3 gear: plug them into USB 2 ports or use 1–2 m cables. The RTL dongle doesn't care. ESP-SDR draws a current spike when its radio starts, so give that board a port that can deliver it (a powered hub or the computer itself).

## Staying current

`sudo ./setup.sh update` pulls the newest Signal Kit, reinstalls and restarts (your config,
enrollments and data stay put). `sudo ./setup.sh update v0.6.1` pins a tagged version; every
update prints its rollback command. What changed: `CHANGELOG.md`.

## Re-running

`sudo ./setup.sh detect` re-detects (after moving boards between ports, adding a second dongle, …) and rewrites the config, keeping your location and each dongle's measured ppm. The previous file is kept as `/etc/signalkit.toml.bak`.

## The Nooelec specifics

- 0.5 ppm TCXO, so frequencies are right out of the box; `wwv_clock` still measures the residual if you add an HF antenna.
- **No bias tee.** Signal Kit refuses to switch one on for this dongle. Active antennas (HF loops, LNAs) need their own power injector, which most include.
- HF (0.1–25 MHz) is built in: the v5 has a diplexer and Q-branch direct sampling behind its one SMA port, and its R860 tuner is register-compatible with the R820T2 driver. The bundled whips are VHF/UHF, so HF apps are off by default. With a real HF antenna (a loop or long wire), set `antenna = "both"` under `[radios.A]` and enable the HF apps you want, time-sliced so `rtl_433` keeps most of the day, e.g. `[apps.propagation] every_minutes = 120, duration_s = 600`. Avoid enabling `flare_watch` on a single dongle unless you're fine with `rtl_433` pausing for its daytime windows.

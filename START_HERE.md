# 🎁 Start here

Merry Christmas! In the box: one software-defined radio, two tiny 5 GHz ESP32 radios, and Signal Kit, an open-source stack that turns them into a listening post your home agent can query. It only receives, nothing transmits.

**What it does, once it's running**

- 📡 **Hears the neighborhood's sensors.** Weather stations, tire-pressure sensors, doorbells, utility meters at 433 MHz.
- 🧍 **Senses people through walls with Wi-Fi.** It picks up presence, walking, and breathing from how your router's signal bends around bodies.
- 🍿 **Appliance radar.** It spots the microwave, the cordless phone, and the baby monitor by their radio signatures at 2.4/5 GHz.
- 🔏 **Recognizes your own gadgets by their radio "fingerprint"** (enroll them once). Unknown transmitters get counted, never stored.
- 🌦️ **Wi-Fi weather.** How crowded each Wi-Fi channel is, hour by hour.
- 🧠 **RF nervous system.** It fuses all of that into events like "someone came home", which an agent can read over MCP.
- 🌐 **Bonus with an HF antenna later:** solar flares, an atomic clock from Colorado, and shortwave beacons from around the world.

## 30-minute setup (Linux, or a Linux VM)

1. **Antennas first.** Click one flat antenna onto each XIAO board's tiny gold socket: press straight down, never sideways. Keep the third as a spare. Details: [docs/STOKE_SETUP.md](docs/STOKE_SETUP.md#antennas-before-anything-is-plugged-in).
2. **Plug in** the Nooelec dongle and both XIAOs (with the included cables), then run:
   ```bash
   git clone https://github.com/thanes97/signal-kit && cd signal-kit
   sudo ./setup.sh
   ```
3. **Give each board its brain:**
   ```bash
   sudo ./setup.sh flash-sdr     # board 1: raw radio "eyes" (opens a browser page; 2 min)
   sudo ./setup.sh flash-csi     # board 2: Wi-Fi sensing (asks for your Wi-Fi; ~10 min first time)
   ```
4. **Check it:** `signalkit doctor --hardware` should say *all good*.

Signal Kit keeps growing (new apps, new radios). **`sudo ./setup.sh update`** pulls the latest and reinstalls; `sudo ./setup.sh update v0.7.0` (or any tag) pins a version, and the update prints the one-line rollback. Everything is simulated-tested on every change, and what's new is in [CHANGELOG.md](CHANGELOG.md).

## The first hour

```bash
signalkit events --hours 1                                    # everything the apps have noticed
sudo signalkit run wifi_csi --seconds 120                     # sit still, then walk around: watch it change
sudo signalkit run appliance_radar --seconds 120              # start the microwave during this one
sudo signalkit run tx_fingerprint --arg enroll="My phone" --arg seconds=60   # phone next to board 1, Bluetooth on
signalkit apps                                                # all 31 apps and what they need
```

Then point your agent at `signalkit-mcp` (see the README, "Connect your agent"). Ask it things like *"when did someone last walk past the kitchen?"*, *"what's been on 433 MHz today?"* or *"is the microwave running?"*

If something's off, the troubleshooting section of [README.md](README.md#troubleshooting) and `journalctl -u signalkit -f` are your friends. Everything is hackable: apps are short Python files in `signalkit/apps/`.

Have fun 📻

*— your Secret Santa*

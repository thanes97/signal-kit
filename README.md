# Signal Kit 📡

**Two radios, one agent.** Two $45 software-defined radios turn an always-on computer into a listening post: every aircraft overhead, the neighborhood's sensor chatter, and twenty-one experiments on the raw signal. Everything here only receives.

```
Radio A (1090 MHz) ─► readsb ─────► aircraft.json ─┐
                                                    ├─► signal_ingest.py ─► signals.db ─► signal_mcp.py ─► your agent
Radio B (433 MHz) ──► rtl_433 ────► rtl433.jsonl ──┘
```

## Quick start

1. Label the radios (one plugged in at a time), then replug both:
   ```bash
   rtl_eeprom -d 0 -s 00001090   # Radio A: aircraft
   rtl_eeprom -d 0 -s 00000433   # Radio B: sensors
   ```
2. Set the antennas: both vertical, high, near a window. Dipole arms about **6.9 cm** each for Radio A, **17.3 cm** each for Radio B.
3. Install everything (Debian, Ubuntu or Raspberry Pi OS):
   ```bash
   git clone <this repo> && cd signal-kit && sudo ./install.sh
   ```
4. Open `http://<host>/tar1090` and watch planes appear. Sensor events land in `/var/log/rtl433.jsonl`; both feeds merge into `~/signals.db`.
5. Connect your agent (below) and ask: *"What's flying over me right now?"*

## What's in the box

| Part | Job |
| --- | --- |
| RTL-SDR Blog V3 + dipole kit | Radio A: aircraft (ADS-B, 1090 MHz), 24/7 |
| RTL-SDR Blog V3 + dipole kit | Radio B: rtl_433 sensors (315/433/915 MHz), 24/7 |

**Nice add-ons:** a powered USB hub (keeps both radios off the PC's ports, with enough current), an AcuRite 06002M/592TXR outdoor sensor and an AcuRite 06044M indoor sensor (your own private climate feeds; rtl_433 decodes both).

**Needs:** a computer that stays on. A Raspberry Pi 4/5 or any Linux box is ideal. On a Mac, `brew install rtl_433` runs Radio B natively; run the aircraft side on Linux.

## Connect your agent

`mcp/signal_mcp.py` is an MCP server with read-only tools over `signals.db`:

| Tool | Answers |
| --- | --- |
| `planes_overhead(minutes)` | Everything heard recently, nearest first |
| `lowest_plane(minutes)` | The lowest airborne aircraft |
| `helicopters(minutes)` | Rotorcraft (ADS-B category A7) |
| `sensor_latest(model_contains, limit)` | Latest rtl_433 events |
| `sensor_census(hours)` | Distinct devices by model |
| `new_devices(hours)` | Devices heard for the first time |
| `sql_query(sql)` | Anything else, read-only |

Add it to an MCP client config (Claude Desktop, Claude Code and others use this shape):

```json
{
  "mcpServers": {
    "signal-kit": {
      "command": "python3",
      "args": ["/path/to/signal-kit/mcp/signal_mcp.py"],
      "env": { "RX_LAT": "<antenna latitude>", "RX_LON": "<antenna longitude>" }
    }
  }
}
```

`pip install mcp` first. Set `RX_LAT`/`RX_LON` to the antenna's location to get distance and bearing on every aircraft. If the agent runs on another machine, copy `signals.db` over or run the server on the radio box.

## Applications, ranked by how sick they are

🟢 Weekend · 🟡 Project (a few weeks) · 🔴 Research (open-ended). House rule: your own devices only, and nothing transmitted.

1. 🔴 **See your own monitor through the wall.** Screens and video cables leak RF; [TempestSDR](https://github.com/martinmarinov/TempestSDR) rebuilds a blurry copy of the picture from it.
2. 🟢 **Auto-detect and identify any signal.** A DWT on the `rtl_power` heatmap catches 2 ms bursts and 20-minute patterns alike, so the agent flags anything it has never seen and clusters it. Turn each burst into a CWT scalogram and a vision model names it: "LoRa chirp," "car key fob."
3. 🟢 **RF CT scan of the house, lit by airplanes.** Aircraft report exact positions, so signal strength by direction reveals every wall, tree and hill. Ready to run: [`projects/house_scan.py`](projects/house_scan.py).
4. 🔴 **Passive radar from FM towers.** Correlate a station's direct signal with its echoes to watch aircraft move. Needs both V3s made phase-coherent with a shared-clock mod.
5. 🟡 **Phone RF audit.** Watch your own phone's low-band LTE uplink bursts (~700–850 MHz) and line them up with what it's doing. Which apps phone home while it sleeps?
6. 🔴 **Grid-stress meter from RF hash.** LED drivers and chargers emit noise that pulses at 120 Hz. Track that pulse precisely and you're reading grid frequency, which sags when demand outruns supply.
7. 🟡 **ADS-B range as a weather instrument.** Temperature inversions bend radio and stretch range. The agent compares daily max range with forecasts and learns to call fog and inversions.
8. 🟢 **Make a computer sing on AM radio.** [System Bus Radio](https://github.com/fulldecent/system-bus-radio) pulses memory traffic so the machine emits an AM tune near 1580 kHz. Catch it in the V3's direct-sampling mode.
9. 🟡 **Weather-balloon hunting.** The National Weather Service launches radiosondes twice a day (~400–406 MHz). [radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx) tracks them and predicts where they land.
10. 🟡 **Your own GPS receiver.** GPS L1 (1575.42 MHz) is in range. Power an active GPS antenna from the V3's bias tee and let [GNSS-SDR](https://gnss-sdr.org) compute a fix from raw samples. Per-satellite strength maps what blocks the sky.
11. 🔴 **Fingerprint your own radios.** Wavelet (Morlet CWT) features of each transmitter's turn-on transient tell "identical" devices apart.
12. 🟢 **Meteor counter.** Tune a distant FM station; meteor trails reflect it for a split second. Wavelet denoising cleans up the counts. Geminids peak around Dec 13–14, Quadrantids around Jan 3–4.
13. 🟢 **Tower chatter as text.** Record the aircraft voice band (118–137 MHz AM), transcribe with Whisper, and match callsigns to the ADS-B map.
14. 🟡 **Photos of Earth from orbit.** Russia's Meteor-M satellites send images near 137.9 MHz. Needs a V-dipole or QFH antenna.
15. 🔴 **Device-free motion sensor.** Sample a local FM station's strength about 1,000 times a second; people moving shift the multipath. Wavelet decomposition separates doors from footsteps.
16. 🔴 **Hydrogen-line radio astronomy.** Measure the Milky Way's rotation at 1420 MHz with a homemade horn antenna and an LNA.
17. 🟢 **Join an MLAT network.** Timing across four or more receivers locates aircraft that broadcast no position.
18. 🟢 **Offline emergency alerts.** Decode NOAA Weather Radio alert codes (162.40–162.55 MHz) with multimon-ng.
19. 🟢 **Airline text messages.** ACARS and VDL2 (~131 and 136.9 MHz) carry weather, gate and engine reports.
20. 🟢 **City-wide playlist.** Log song titles from every FM station's RDS text.
21. 🟢 **Day-one basics.** Lowest plane overhead, helicopter alerts, a morning digest, and a daily neighborhood sensor census. All built into the MCP tools.

## Troubleshooting

- **Radios not detected:** run `rtl_test -t`. An `error -6` means the TV driver grabbed them; reboot after install. Only one radio listed means the serials clash; redo the labels one at a time.
- **No planes:** antenna vertical, short (~6.9 cm) arms, at a window. Give it a few minutes.
- **Sensor missing:** fresh batteries, and the channel switch on A.

## The legal line

Everything here only receives. In the US, receiving ADS-B and unencrypted ISM-band broadcasts is routine hobby practice. Don't publish neighbors' device or meter IDs, and don't try to tie tire-pressure IDs to people. Not legal advice; local rules vary.

## Credits

Built on [rtl_433](https://github.com/merbanan/rtl_433), [readsb install scripts](https://github.com/wiedehopf/adsb-scripts), [tar1090](https://github.com/wiedehopf/tar1090) and [RTL-SDR Blog](https://www.rtl-sdr.com). MIT licensed.

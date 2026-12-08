"""Find the hardware and work out what each piece is for, then write a matching config.

    signalkit setup                  detect, probe, print the plan
    signalkit setup --write PATH     ...and write the config there

RTL-SDR dongles are found on USB (VID/PID) and named from their USB strings. ESP32 boards are
found as Espressif serial ports (VID 0x303A) and *probed*: an ESP-SDR board answers `SYNC`; a
board running esp-csi streams `CSI_DATA` lines; anything else is reported as "needs firmware".
Linux paths are the stable /dev/serial/by-id names, so the config survives reboots and
re-plugging; macOS uses /dev/cu.usbmodem<serial>.
"""
from __future__ import annotations

import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

RTL_IDS = {(0x0BDA, 0x2838), (0x0BDA, 0x2832)}
ESPRESSIF_VID = 0x303A
PLUTO_IDS = {(0x0456, 0xB673)}          # ADALM-Pluto firmware (Pluto+ runs the same); 0xB674 is DFU


@dataclass
class RtlDongle:
    index: int
    manufacturer: str | None = None
    product: str | None = None
    serial: str | None = None
    bus: int | None = None
    address: int | None = None


@dataclass
class EspBoard:
    device: str                 # what to open (stable path when available)
    serial_number: str | None = None
    description: str | None = None
    role: str = "unknown"       # espsdr | csi | unknown | busy (held open, e.g. by the daemon)
    family: str | None = None   # from ESP-SDR INFO, e.g. C5SDR
    detail: dict = field(default_factory=dict)


# ---------------------------------------------------------------- discovery
def list_rtl() -> list[RtlDongle]:
    try:
        import usb.core
        import usb.util
    except ImportError:
        return []
    out = []
    devs = [d for vid, pid in RTL_IDS for d in (usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or [])]
    for i, d in enumerate(devs):
        info = RtlDongle(i, bus=getattr(d, "bus", None), address=getattr(d, "address", None))
        for attr, idx in (("manufacturer", d.iManufacturer), ("product", d.iProduct), ("serial", d.iSerialNumber)):
            try:
                setattr(info, attr, usb.util.get_string(d, idx) if idx else None)
            except Exception:
                pass                      # needs udev permissions; setup.sh installs them
        out.append(info)
    return out


def list_pluto() -> list[dict]:
    """Plutos on USB. (A Pluto+ on Ethernet only shows up on the network: add it by hand.)"""
    try:
        import usb.core
    except ImportError:
        return []
    out = []
    for vid, pid in PLUTO_IDS:
        try:
            found = list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or [])
        except Exception:                       # no libusb backend, no permissions
            found = []
        for d in found:
            try:
                serial = d.serial_number
            except Exception:
                serial = None
            out.append({"serial": serial, "bus": getattr(d, "bus", None), "address": getattr(d, "address", None)})
    return out


def _stable_path(device: str) -> str:
    """/dev/ttyACM0 -> /dev/serial/by-id/usb-Espressif_..._<mac>-if00 when it exists."""
    by_id = Path("/dev/serial/by-id")
    if by_id.is_dir():
        for p in by_id.iterdir():
            try:
                if os.path.realpath(p) == os.path.realpath(device):
                    return str(p)
            except OSError:
                pass
    return device


def list_esp_ports() -> list[EspBoard]:
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    out = []
    for p in list_ports.comports():
        if p.vid != ESPRESSIF_VID:
            continue
        dev = p.device
        if sys.platform == "darwin" and dev.startswith("/dev/tty."):
            dev = dev.replace("/dev/tty.", "/dev/cu.", 1)
        out.append(EspBoard(_stable_path(dev), p.serial_number, p.description))
    return out


# ---------------------------------------------------------------- probing
def probe_port(port, settle_s: float = 1.5, listen_s: float = 3.0, clock=time.monotonic) -> tuple[str, dict]:
    """Decide what firmware a board runs, from an open serial-like object.

    Opening the port can reset the board, so boot chatter is drained first. Then SYNC: ESP-SDR
    echoes it and answers INFO. Otherwise listen: esp-csi prints CSI_DATA lines continuously.
    """
    deadline = clock() + settle_s
    while clock() < deadline:
        if not port.readline():
            break
    nonce = secrets.token_hex(4)
    port.write(f"SYNC {nonce}\n".encode())
    csi_lines = 0
    deadline = clock() + listen_s
    while clock() < deadline:
        line = port.readline().decode(errors="replace").strip()
        if not line:
            continue
        if line == f"SYNC {nonce}":
            port.write(b"INFO\n")
            info = port.readline().decode(errors="replace").split()
            return "espsdr", {"family": info[0] if info else None,
                              "max_samples": int(info[3]) if len(info) > 3 and info[3].isdigit() else None}
        if line.startswith("CSI_DATA"):
            csi_lines += 1
            if csi_lines >= 3:
                return "csi", {}
    return "unknown", {}


def probe(board: EspBoard, opener=None) -> EspBoard:
    """Open the board's port (pyserial by default) and fill in its role."""
    if opener is None:
        import serial  # type: ignore

        def opener(dev):
            return serial.Serial(dev, 2_000_000, timeout=0.3, exclusive=True)
    try:
        port = opener(board.device)
    except Exception as ex:
        msg = str(ex)
        busy = any(k in msg.lower() for k in ("busy", "resource temporarily unavailable", "lock"))
        board.role = "busy" if busy else "unknown"
        board.detail = {"error": msg}
        return board
    try:
        board.role, board.detail = probe_port(port)
        board.family = board.detail.get("family")
    finally:
        try:
            port.close()
        except Exception:
            pass
    return board


# ---------------------------------------------------------------- profiles
STOKE_DAEMON = ["feeds", "wifi_csi", "rf_nervous_system", "appliance_radar", "wifi_weather",
                "tx_fingerprint", "detect"]


def plan_config(rtls: list[RtlDongle], boards: list[EspBoard], lat=None, lon=None,
                platform: str = sys.platform, plutos: list[dict] | None = None) -> tuple[dict, list[str]]:
    """Config dict + human notes for whatever was found. One dongle -> rtl_433 resident on A;
    two -> the classic A (readsb) / B (rtl_433) layout. ESP-SDR and esp-csi boards are wired to
    their apps, and apps that share one radio or one ESP32 are time-sliced."""
    notes: list[str] = []
    cfg: dict = {"station": {}, "radios": {}, "arbiter": {}, "apps": {}, "daemon": {}}
    if lat is not None and lon is not None:
        cfg["station"] = {"lat": float(lat), "lon": float(lon)}
    else:
        notes.append("Set [station] lat/lon (enables sky, sun and distance features).")
    enabled: list[str] = []
    rtl_rules = sorted(rtls, key=lambda r: r.index)
    if len(rtl_rules) >= 2:
        cfg["radios"] = {"A": {"serial": rtl_rules[0].serial, "resident": "readsb"},
                         "B": {"serial": rtl_rules[1].serial, "resident": "rtl433"}}
        cfg["arbiter"]["borrow_order"] = ["B", "A"]
        enabled += ["feeds", "basics", "detect"]
        notes.append("Two dongles: A runs readsb (aircraft), B runs rtl_433 (sensors).")
    elif len(rtl_rules) == 1:
        r = rtl_rules[0]
        cfg["radios"] = {"A": {"serial": r.serial, "resident": "rtl433"}}
        cfg["arbiter"]["borrow_order"] = ["A"]
        enabled += ["feeds", "detect"]
        cfg["apps"]["detect"] = {"every_minutes": 120}
        cfg["apps"]["feeds"] = {"aircraft_url": ""}       # no readsb: don't poll for aircraft
        notes.append(f"One dongle ({r.manufacturer or '?'} {r.product or ''}, serial {r.serial}): "
                     "rtl_433 is resident; radio apps borrow it briefly.")
        if r.manufacturer and "nooelec" in r.manufacturer.lower():
            notes.append("Nooelec SMArt v5: no bias tee (gps app's active-antenna option is disabled).")
    else:
        notes.append("No RTL-SDR found (check the USB connection and `signalkit doctor`).")
    sdr = [b for b in boards if b.role == "espsdr"]
    csi = [b for b in boards if b.role == "csi"]
    blank = [b for b in boards if b.role == "unknown"]
    if sdr:
        cfg["espsdr"] = {"port": sdr[0].device, "baud": 2_000_000}
        enabled += ["appliance_radar", "wifi_weather", "tx_fingerprint"]
        # One board, three apps: take turns (the runner queues them on the board's lock).
        cfg["apps"]["appliance_radar"] = {"every_minutes": 10, "duration_s": 240}
        cfg["apps"]["tx_fingerprint"] = {"every_minutes": 10, "duration_s": 240}
        cfg["apps"]["wifi_weather"] = {"every_minutes": 60, "duration_s": 300}
        notes.append(f"ESP-SDR board ({sdr[0].family or 'ESP32'}) at {sdr[0].device}.")
    if csi:
        cfg["apps"]["wifi_csi"] = {"source": f"serial:{csi[0].device}:921600"}
        enabled += ["wifi_csi"]
        notes.append(f"Wi-Fi sensing board (esp-csi) at {csi[0].device}.")
    for b in blank:
        notes.append(f"ESP32 at {b.device} has no recognised firmware: flash ESP-SDR from "
                     "https://espargos.net/espsdr/app/flash.html, or run `./setup.sh flash-csi` "
                     "for Wi-Fi sensing.")
    for i, p in enumerate(plutos or []):
        name = "pluto" if i == 0 else f"pluto{i + 1}"
        cfg.setdefault("devices", {})[name] = {"driver": "iio", "uri": "ip:192.168.2.1" if i == 0 else "",
                                               "model": "pluto"}
        notes.append(f"Pluto on USB (serial {p.get('serial') or '?'}) as device '{name}' at ip:192.168.2.1. "
                     "Pluto+: set model = \"pluto+\" (adds 70 MHz-6 GHz, 2 coherent channels) and its "
                     "Ethernet uri; measure gapless rate with `signalkit streamcheck --device pluto`.")
        if not sdr:
            enabled += ["appliance_radar", "wifi_weather", "tx_fingerprint"]
            for a, sl in (("appliance_radar", (10, 240)), ("tx_fingerprint", (10, 240)), ("wifi_weather", (60, 300))):
                cfg["apps"].setdefault(a, {"every_minutes": sl[0], "duration_s": sl[1]})
    if sdr or csi or cfg["radios"] or plutos:
        enabled.append("rf_nervous_system")
    if sdr:
        notes.append('Enroll your own devices: signalkit run tx_fingerprint --arg enroll="My phone"')
    cfg["daemon"]["enabled"] = [a for a in dict.fromkeys(enabled)]
    if platform == "darwin":
        cfg["apps"].setdefault("feeds", {})["sensor_log"] = "~/Library/Logs/signalkit/rtl433.jsonl"
        cfg["paths"] = {"db": "~/Library/Application Support/signalkit/signals.db",
                        "data": "~/Library/Application Support/signalkit/data"}
    else:
        cfg["paths"] = {"db": "/var/lib/signalkit/signals.db", "data": "/var/lib/signalkit/data"}
    if not cfg["station"]:
        del cfg["station"]
    return cfg, notes


# ---------------------------------------------------------------- TOML out (stdlib has no writer)
def _tv(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_tv(x) for x in v) + "]"
    if v is None:
        return '""'
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def to_toml(d: dict, prefix: str = "") -> str:
    """Minimal TOML for nested dicts of scalars and lists. None values are left out."""
    lines, tables = [], []
    for k, v in d.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif v is not None:
            lines.append(f"{k} = {_tv(v)}")
    out = "\n".join(lines)
    for k, v in tables:
        name = f"{prefix}.{k}" if prefix else k
        body = to_toml(v, name)
        has_scalars = any(not isinstance(x, dict) and x is not None for x in v.values())
        out += ("\n\n" if out else "") + (f"[{name}]\n" if has_scalars or not v else "") + body.lstrip("\n")
    return out.strip("\n") + "\n"

"""signalkit command line.

  signalkit apps                          list apps (tier, radio, schedule)
  signalkit run detect --arg bands='[[433e6,435e6]]'
  signalkit daemon                        run the enabled apps on their schedules
  signalkit devices                       RTL2832U devices on USB
  signalkit info --serial 00000433        open a radio and print its state
  signalkit sweep 88M 108M                quick spectrum sweep, top peaks
  signalkit streamcheck --rate 2.4M       verify gapless USB streaming (counter test mode)
  signalkit regs dump|read|write|trace    raw register access (see `signalkit regs -h`)
  signalkit events --app basics --hours 24
  signalkit doctor                        check optional programs and modules

Add --sim to any radio command to use the built-in simulator instead of hardware.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import shutil
from pathlib import Path
import subprocess
import sys
import time

from . import __version__


def parse_freq(s: str) -> float:
    s = s.strip().lower().replace("hz", "")
    mult = {"k": 1e3, "m": 1e6, "g": 1e9}.get(s[-1], 1)
    return float(s[:-1] if s[-1] in "kmg" else s) * mult


def parse_value(v: str):
    try:
        return json.loads(v)
    except json.JSONDecodeError:
        return v


def _radio(args, cfg=None):
    """The streaming device to use: --device NAME (any driver, from the config), else an RTL
    dongle by --serial (or the first one)."""
    from .hal import Radio, open_stream
    name = getattr(args, "device", None)
    if name:
        devices = cfg.devices if cfg is not None else {}
        if name not in devices:
            sys.exit(f"no device {name!r} in the config (have: {', '.join(devices) or 'none'})")
        spec = devices[name]
        if args.sim and spec.get("driver") == "iio":
            spec = {**spec, "uri": "sim"}
        if spec.get("driver", "rtl") == "rtl":
            return Radio.open(serial=spec.get("serial"), sim=args.sim, ppm=float(spec.get("ppm", 0) or 0))
        return open_stream(spec, float(spec.get("ppm", 0) or 0))
    return Radio.open(serial=args.serial, sim=args.sim, trace=getattr(args, "trace", False))


# ---------------------------------------------------------------- commands
def cmd_apps(args, cfg):
    from .core import load_apps
    rows = [cls().describe() for cls in load_apps().values()]
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        radio = r["radio"] or "-"
        print(f"{r['name']:<14} {r['tier']:<8} radio={radio:<4} {r['schedule']:<11} {r['title']}")


def cmd_run(args, cfg):
    from .core import Store, load_apps, run_app
    apps = load_apps()
    if args.app not in apps:
        sys.exit(f"unknown app {args.app!r}; try `signalkit apps`")
    if args.no_pause:
        cfg.data["arbiter"]["manage_residents"] = False
    extra = dict(kv.split("=", 1) for kv in args.arg)
    extra = {k: parse_value(v) for k, v in extra.items()}
    end = time.time() + args.seconds if args.seconds else None
    store = Store(cfg.db_path)
    before = time.time()
    resume = _pause_daemon_for(apps[args.app], args)
    try:
        run_app(apps[args.app], cfg, store, args=extra, end_time=end)
    except KeyboardInterrupt:
        pass
    finally:
        if resume:
            subprocess.run(["systemctl", "start", "signalkit"], check=False)
            print("(signalkit daemon resumed)", file=sys.stderr)
    for e in reversed(store.events(app=args.app, since=before, limit=50)):
        print(json.dumps(e, default=str))


def _pause_daemon_for(app_cls, args) -> bool:
    """The daemon holds the ESP32 serial ports exclusively. A one-off run of an app that needs
    one (ESP-SDR apps, wifi_csi) pauses the daemon for the duration and resumes it after.
    Returns True if it paused it."""
    needs_port = app_cls.needs.burst or app_cls.name == "wifi_csi"
    if args.sim or not needs_port or not shutil.which("systemctl"):
        return False
    active = subprocess.run(["systemctl", "is-active", "--quiet", "signalkit"]).returncode == 0
    if not active:
        return False
    if os.geteuid() != 0:
        sys.exit(f"The signalkit daemon is using the ESP32 boards. Run this with sudo "
                 f"(it pauses the daemon and resumes it afterwards): sudo signalkit run {app_cls.name} ...")
    subprocess.run(["systemctl", "stop", "signalkit"], check=False)
    print("(signalkit daemon paused for this run; Ctrl-C to stop early)", file=sys.stderr)
    return True


def cmd_daemon(args, cfg):
    from .core import Daemon
    enabled = args.apps.split(",") if args.apps else None
    Daemon(cfg, enabled).run_forever()


def cmd_devices(args, cfg):
    if args.sim:
        print(json.dumps([{"serial": "SIM00001", "sim": True}]))
        return
    from dataclasses import asdict
    from .core.devices import list_esp_ports, list_pluto, list_rtl, probe
    from .hal import caps_for
    configured = {}
    for name, spec in cfg.devices.items():
        try:
            c = caps_for(spec).as_dict()
        except ValueError as ex:
            c = {"error": str(ex)}
        configured[name] = {"driver": spec.get("driver", "rtl"), "caps": c,
                            **{k: spec[k] for k in ("serial", "port", "uri", "resident") if spec.get(k)}}
    out = {"configured": configured,
           "detected": {"rtl_sdr": [asdict(r) for r in list_rtl()],
                        "esp32": [asdict(probe(b) if args.probe else b) for b in list_esp_ports()],
                        "pluto": list_pluto()}}
    print(json.dumps(out, indent=2, default=str))


def cmd_setup(args, cfg):
    """Detect hardware, probe ESP32 firmware, print the plan, optionally write the config."""
    from .core.devices import list_esp_ports, list_pluto, list_rtl, plan_config, probe, to_toml
    rtls = list_rtl()
    plutos = list_pluto()
    boards = [probe(b) for b in list_esp_ports()]
    lat = lon = None
    old = {}
    if args.write and Path(args.write).expanduser().exists():
        import tomllib
        try:
            old = tomllib.loads(Path(args.write).expanduser().read_text())
        except Exception:
            old = {}
    if args.station:
        lat, lon = (float(x) for x in args.station.split(","))
    elif old.get("station", {}).get("lat") is not None:       # keep the location on re-runs
        lat, lon = old["station"]["lat"], old["station"].get("lon")
    plan, notes = plan_config(rtls, boards, lat, lon, plutos=plutos)
    for name, spec in (old.get("devices") or {}).items():     # keep hand-added devices (Pluto+ on Ethernet)
        plan.setdefault("devices", {}).setdefault(name, spec)
    for role, spec in plan.get("radios", {}).items():         # keep measured ppm per dongle
        for o in old.get("radios", {}).values():
            if o.get("serial") == spec.get("serial") and o.get("ppm"):
                spec["ppm"] = o["ppm"]
    print(f"RTL-SDR dongles: {len(rtls)}")
    for r in rtls:
        print(f"  #{r.index}: {r.manufacturer or '?'} {r.product or '?'}  serial {r.serial or '?'}")
    if plutos:
        print(f"Plutos: {len(plutos)}")
    print(f"ESP32 boards: {len(boards)}")
    for b in boards:
        print(f"  {b.device}: {b.role}{' (' + b.family + ')' if b.family else ''}")
    print()
    for n in notes:
        print(f"- {n}")
    text = "# Written by `signalkit setup`. Edit freely; re-run setup to regenerate.\n\n" + to_toml(plan)
    if args.write:
        path = Path(args.write).expanduser()
        if path.exists() and not args.force:
            print(f"\n{path} exists; use --force to overwrite (a .bak copy is kept).")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.with_suffix(path.suffix + ".bak").write_text(path.read_text())
        path.write_text(text)
        print(f"\nwrote {path}")
    else:
        print("\n--- config (use --write PATH to save) ---\n" + text)


def cmd_info(args, cfg):
    with _radio(args, cfg) as r:
        print(json.dumps(r.status(), indent=2))


def cmd_streamcheck(args, cfg):
    with _radio(args, cfg) as r:
        if args.rate:
            r.set_sample_rate(parse_freq(args.rate))
        print(json.dumps(r.check_stream(args.seconds), indent=2))


def cmd_sweep(args, cfg):
    import numpy as np
    with _radio(args, cfg) as r:
        r.set_gain(args.gain)
        f, p = r.sweep(parse_freq(args.start), parse_freq(args.stop), bin_hz=args.bin)
        floor = float(np.median(p))
        top = np.argsort(-p)[: args.top]
        print(f"floor {floor:.1f} dBFS over {len(f)} bins")
        for i in sorted(top, key=lambda i: f[i]):
            print(f"{f[i] / 1e6:12.4f} MHz  {p[i]:7.1f} dBFS  (+{p[i] - floor:.1f} dB)")


def cmd_regs(args, cfg):
    from .ll import NAMED_REGS, RTL2832U, open_transport, TracingTransport
    if args.action == "trace":
        from .hal import Radio
        t = TracingTransport(open_transport(args.serial, sim=args.sim))
        r = Radio(t)
        if args.freq:
            mark = len(t.log)
            r.tune(parse_freq(args.freq))
            print(f"# tune({args.freq}) = {len(t.log) - mark} transfers")
        log = list(t.log)
        r.close()
        for e in log[-args.last:]:
            kind = _describe_transfer(e.value, e.index)
            print(f"{e.op:3} value=0x{e.value:04x} index=0x{e.index:04x} data={e.data.hex():<8} {kind}")
        return
    t = open_transport(args.serial, sim=args.sim)
    rtl = RTL2832U(t)
    try:
        if args.action == "dump":
            for name, (space, page, addr, width, desc) in NAMED_REGS.items():
                v = rtl.demod_read(page, addr, width) if space == "demod" else rtl.read_reg(page, addr, width)
                print(f"{name:<14} {space:5} {int(page):>2}:0x{int(addr):04x} = 0x{v:0{2 * width}x}  {desc}")
            with rtl.i2c():
                ident = rtl.i2c_read_reg(0x34, 0x00)
            print(f"{'tuner_id':<14} i2c    0x34:0x00 = 0x{ident:02x}  (0x69 = R820T/R820T2)")
            return
        space, page, addr = args.space, int(args.page, 0), int(args.addr, 0)
        if args.action == "read":
            if space == "demod":
                v = rtl.demod_read(page, addr, args.len)
            elif space == "i2c":
                with rtl.i2c():
                    v = rtl.i2c_read_reg(page, addr)
            else:
                v = rtl.read_reg(page, addr, args.len)
            print(f"0x{v:0{2 * args.len}x}")
        elif args.action == "write":
            val = int(args.value, 0)
            if space == "demod":
                rtl.demod_write(page, addr, val, args.len)
            elif space == "i2c":
                with rtl.i2c():
                    rtl.i2c_write_reg(page, addr, val)
            else:
                rtl.write_reg(page, addr, val, args.len)
            print("ok")
    finally:
        t.close()


def _describe_transfer(value: int, index: int) -> str:
    block, write = index >> 8, bool(index & 0x10)
    if block == 6:
        return f"I2C {'write' if write else 'read'} dev 0x{value:02x}"
    if block == 0:
        return f"demod page {index & 0x0F} reg 0x{value >> 8:02x}"
    return f"block {block} reg 0x{value:04x}"


def cmd_events(args, cfg):
    from .core import Store
    store = Store(cfg.db_path)
    for e in reversed(store.events(app=args.app, kind=args.kind,
                                   since=time.time() - args.hours * 3600, limit=args.limit)):
        print(json.dumps(e, default=str))


def cmd_doctor(args, cfg):
    from .core import load_apps
    checks = {"pyusb": importlib.util.find_spec("usb") is not None,
              "matplotlib": importlib.util.find_spec("matplotlib") is not None,
              "mcp": importlib.util.find_spec("mcp") is not None,
              "skyfield": importlib.util.find_spec("skyfield") is not None,
              "faster_whisper": importlib.util.find_spec("faster_whisper") is not None,
              "pyserial (wifi_csi)": importlib.util.find_spec("serial") is not None,
              "pyadi-iio (Pluto)": importlib.util.find_spec("adi") is not None}
    for prog in ["rtl_433", "readsb", "redsea", "mlat-client", "acarsdec", "dumpvdl2", "satdump",
                 "gnss-sdr", "jt9", "wsprd", "systemctl", "launchctl", "docker", "iio_info"]:
        checks[prog] = shutil.which(prog) is not None
    for k, ok in checks.items():
        print(f"{'ok ' if ok else '-- '} {k}")
    print(f"\nconfig: {cfg.path or '(defaults)'}   db: {cfg.db_path}   apps: {len(load_apps())}")
    if cfg.station.get("lat") is None:
        print("note: set [station] lat/lon for house_scan, adsb_weather, mlat, gps, meteor_m, "
              "flare_watch, propagation, ft8_map")
    from .hal import caps_for
    for name, spec in cfg.devices.items():
        try:
            c = caps_for(spec)
        except ValueError as ex:
            print(f"device {name}: !! {ex}")
            continue
        span = ", ".join(f"{a / 1e6:g}-{b / 1e6:g}" for a, b in c.ranges_hz)
        mode = f"stream <= {c.stream_rate_hz / 1e6:g} MS/s" if c.streams else "snapshots"
        where = spec.get("serial") or spec.get("port") or spec.get("uri") or ""
        print(f"device {name}: {c.driver} {where}  {span} MHz  {mode}  ch {c.channels}"
              f"{' coherent' if c.coherent else ''}  ppm {spec.get('ppm', 0)}"
              f"{'  resident ' + spec['resident'] if spec.get('resident') else ''}")
    if args.hardware:
        _doctor_hardware(cfg)


def _doctor_hardware(cfg):
    """Is the configured hardware actually there and running the expected firmware?"""
    from .core.devices import list_esp_ports, list_rtl, probe
    problems = []
    rtls = list_rtl()
    want = [s.get("serial") for s in cfg["radios"].values()]
    have = {r.serial for r in rtls}
    for w in want:
        if w and w not in have:
            problems.append(f"radio serial {w} not found (found: {sorted(x for x in have if x) or 'none'})")
    if len(rtls) < len(want):
        problems.append(f"{len(want)} radios configured, {len(rtls)} plugged in")
    boards = {b.device: b for b in list_esp_ports()}
    esp = cfg.data.get("espsdr", {}).get("port")
    csi = cfg.data.get("apps", {}).get("wifi_csi", {}).get("source", "")
    daemon = cfg["daemon"]["enabled"]
    if any(a in daemon for a in ("appliance_radar", "wifi_weather", "tx_fingerprint")):
        if esp not in boards:
            problems.append(f"ESP-SDR board {esp} not present")
        else:
            role = probe(boards[esp]).role
            if role == "busy":
                print(f"  .. {esp} is busy (in use, normally by the daemon); not probed")
            elif role != "espsdr":
                problems.append(f"{esp} is not answering as ESP-SDR (flash it, or check ModemManager)")
    if "wifi_csi" in daemon and csi.startswith("serial:"):
        from .apps.wifi_csi import split_serial_spec
        dev = split_serial_spec(csi[len("serial:"):])[0]
        if dev not in boards:
            problems.append(f"Wi-Fi sensing board {dev} not present")
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        for unit in {s.get("resident") for s in cfg["radios"].values()} - {None}:
            r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
            if r.stdout.strip() != "active":
                problems.append(f"resident {unit} is {r.stdout.strip() or 'missing'}")
    print("\nhardware: " + ("all good" if not problems else ""))
    for p_ in problems:
        print(f"  !! {p_}")
    return 1 if problems else 0


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="signalkit", description="Two radios, one agent.")
    p.add_argument("--config", help="path to signalkit.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def radio_opts(sp):
        sp.add_argument("--device", help="device name from the config (any driver: rtl, iio, ...)")
        sp.add_argument("--serial", help="RTL dongle serial (e.g. 00000433)")
        sp.add_argument("--sim", action="store_true", help="use the simulator instead of hardware")

    s = sub.add_parser("apps", help="list apps"); s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_apps)
    s = sub.add_parser("run", help="run one app now")
    s.add_argument("app"); s.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE")
    s.add_argument("--seconds", type=float, help="stop after this many seconds")
    s.add_argument("--no-pause", action="store_true", help="don't stop resident decoders")
    s.add_argument("--sim", action="store_true"); s.set_defaults(fn=cmd_run)
    s = sub.add_parser("daemon", help="run enabled apps on their schedules")
    s.add_argument("--apps", help="comma-separated override of daemon.enabled")
    s.add_argument("--sim", action="store_true"); s.set_defaults(fn=cmd_daemon)
    s = sub.add_parser("devices", help="configured devices with capabilities, plus what's plugged in")
    radio_opts(s)
    s.add_argument("--probe", action="store_true", help="open each ESP32 and identify its firmware")
    s.set_defaults(fn=cmd_devices)
    s = sub.add_parser("setup", help="detect hardware and write a matching config")
    s.add_argument("--write", metavar="PATH", help="write the config here")
    s.add_argument("--force", action="store_true", help="overwrite an existing config (keeps .bak)")
    s.add_argument("--station", metavar="LAT,LON", help="station location, e.g. 51.48,-0.00")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("info", help="open a radio and show its state"); radio_opts(s); s.set_defaults(fn=cmd_info)
    s = sub.add_parser("streamcheck", help="verify gapless USB streaming (counter test mode)")
    radio_opts(s); s.add_argument("--seconds", type=float, default=5)
    s.add_argument("--rate", help="sample rate to test, e.g. 2.4M"); s.set_defaults(fn=cmd_streamcheck)
    s = sub.add_parser("sweep", help="spectrum sweep"); radio_opts(s)
    s.add_argument("start"); s.add_argument("stop")
    s.add_argument("--bin", type=float, default=25_000); s.add_argument("--gain", type=float, default=33.8)
    s.add_argument("--top", type=int, default=15); s.set_defaults(fn=cmd_sweep)
    s = sub.add_parser("regs", help="raw register access"); radio_opts(s)
    s.add_argument("action", choices=["dump", "read", "write", "trace"])
    s.add_argument("space", nargs="?", choices=["demod", "block", "i2c"],
                   help="demod: PAGE=page; block: PAGE=block number (1 USB, 2 SYS); i2c: PAGE=device addr")
    s.add_argument("page", nargs="?"); s.add_argument("addr", nargs="?"); s.add_argument("value", nargs="?")
    s.add_argument("--len", type=int, default=1, choices=[1, 2])
    s.add_argument("--freq", help="trace: tune here after init"); s.add_argument("--last", type=int, default=60)
    s.set_defaults(fn=cmd_regs)
    s = sub.add_parser("events", help="show recent events")
    s.add_argument("--app"); s.add_argument("--kind"); s.add_argument("--hours", type=float, default=24)
    s.add_argument("--limit", type=int, default=50); s.set_defaults(fn=cmd_events)
    s = sub.add_parser("doctor", help="check dependencies (and --hardware: devices, firmware, services)")
    s.add_argument("--hardware", action="store_true"); s.set_defaults(fn=cmd_doctor)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if getattr(args, "sim", False):
        os.environ["SIGNALKIT_SIM"] = "1"
    from .core import Config
    cfg = Config.load(args.config)
    if os.environ.get("SIGNALKIT_SIM") == "1":
        cfg.data["arbiter"]["manage_residents"] = False
    return args.fn(args, cfg) or 0


if __name__ == "__main__":
    raise SystemExit(main())

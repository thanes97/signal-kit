"""balloons (#9): weather-balloon hunting with radiosonde_auto_rx.

The National Weather Service launches radiosondes about 23:00 and 11:00 UTC (00Z/12Z flights).
During those windows this app lends a radio to radiosonde_auto_rx, which scans 400-406 MHz,
decodes the sonde, and predicts its landing spot. auto_rx's "payload summary" UDP output
(enable it in its station.cfg) becomes `sonde` events: id, position, altitude, speed, and
landing prediction when available.

auto_rx opens the SDR itself: set its station.cfg [sdr_1] device_idx to this radio's serial.
"""
from __future__ import annotations

import json
import socket
import subprocess
import time

from ..core import App, Daily, Needs, register
from ._common import format_cmd


@register
class Balloons(App):
    name = "balloons"
    title = "Weather-balloon hunting"
    summary = "Runs radiosonde_auto_rx around launch times; sonde positions and landing predictions."
    tier = "project"
    needs = Needs(radio="any", external=True)
    schedule = Daily(times=["22:50", "10:50"], duration_s=3 * 3600)
    requires = ["radiosonde_auto_rx"]
    defaults = {"auto_rx_dir": "~/radiosonde_auto_rx/auto_rx",
                "command": ["python3", "auto_rx.py"], "udp_port": 55673, "emit_every_s": 30}

    def run(self, ctx):
        import os
        workdir = os.path.expanduser(ctx.option("auto_rx_dir"))
        if not os.path.isdir(workdir):
            raise RuntimeError(f"radiosonde_auto_rx not found at {workdir}")
        cmd = format_cmd(ctx.option("command"), serial=ctx.radio_serial)
        proc = subprocess.Popen(cmd, cwd=workdir, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", int(ctx.option("udp_port"))))
        sock.settimeout(1.0)
        last_emit: dict[str, float] = {}
        try:
            while ctx.running() and proc.poll() is None:
                try:
                    pkt, _ = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                try:
                    msg = json.loads(pkt)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") != "PAYLOAD_SUMMARY":
                    continue
                sid = str(msg.get("callsign") or msg.get("id"))
                if time.time() - last_emit.get(sid, 0) < ctx.option("emit_every_s"):
                    continue
                last_emit[sid] = time.time()
                ctx.emit("sonde", id=sid, lat=msg.get("latitude"), lon=msg.get("longitude"),
                         alt_m=msg.get("altitude"), speed_kph=msg.get("speed"),
                         heading=msg.get("heading"), freq=msg.get("freq"),
                         model=msg.get("model"), temp_c=msg.get("temp"),
                         pred_landing_lat=msg.get("pred_lat"), pred_landing_lon=msg.get("pred_lon"))
        finally:
            sock.close()
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()

"""acars (#19): airline text messages (ACARS on ~131 MHz, VDL Mode 2 on ~136.9 MHz).

Wraps acarsdec and/or dumpvdl2, which open the radio themselves (by serial) during the leased
window. Their JSON output lines become `message` events. Command templates are configurable
because flags differ between versions: run `acarsdec -h` / `dumpvdl2 --help` and adjust.
"""
from __future__ import annotations

from ..core import App, Every, Needs, register
from ._common import format_cmd, json_or_text, require_programs, supervise

DECODERS = {
    "acarsdec": ["acarsdec", "-o", "4", "-r", "{serial}", "131.550", "130.025", "129.125"],
    "dumpvdl2": ["dumpvdl2", "--rtlsdr", "{serial}", "--gain", "40",
                 "--output", "decoded:json:file:path=-", "136650000", "136975000", "136800000"],
}


@register
class Acars(App):
    name = "acars"
    title = "Airline text messages"
    summary = "ACARS/VDL2 messages (weather, gate, engine reports) via acarsdec or dumpvdl2."
    tier = "weekend"
    needs = Needs(radio="any", external=True)
    schedule = Every(minutes=60, duration_s=600)
    requires = ["acarsdec or dumpvdl2"]
    defaults = {"decoder": "dumpvdl2", "command": None}

    def run(self, ctx):
        decoder = ctx.option("decoder")
        template = ctx.option("command") or DECODERS[decoder]
        require_programs(template[0] if isinstance(template, list) else template.split()[0])
        cmd = format_cmd(template, serial=ctx.radio_serial)

        def on_line(line):
            msg = json_or_text(line)
            if "text" in msg and len(msg) == 1 and not line.startswith(("{", "[")):
                ctx.log.debug("%s: %s", decoder, line)              # banner / status lines
                return
            ctx.emit("message", decoder=decoder, **_flatten(msg))

        supervise(cmd, ctx, on_line)


def _flatten(msg: dict) -> dict:
    """Pull the commonly useful fields up; keep the full message under `raw`."""
    vdl = msg.get("vdl2", {})
    acars = msg.get("acars") or vdl.get("avlc", {}).get("acars", {}) or {}
    return {"flight": msg.get("flight") or acars.get("flight"),
            "tail": msg.get("tail") or acars.get("reg"),
            "label": msg.get("label") or acars.get("label"),
            "text": msg.get("text") or acars.get("msg_text"),
            "freq_mhz": msg.get("freq") or (vdl.get("freq", 0) / 1e6 if vdl.get("freq") else None),
            "raw": msg}

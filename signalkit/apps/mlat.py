"""mlat (#17): feed a multilateration network so it can locate aircraft that send no position.

Runs `mlat-client` against the local readsb Beast output. Pick a network that accepts hobby
feeders (for example adsb.fi or adsb.lol) and put its server and your station details in the config.
"""
from __future__ import annotations

from ..core import App, Continuous, Needs, register
from ._common import format_cmd, require_programs, supervise


@register
class Mlat(App):
    name = "mlat"
    title = "Join an MLAT network"
    summary = "Runs mlat-client against readsb; results come back as positions in readsb."
    tier = "weekend"
    needs = Needs(radio=None)
    schedule = Continuous()
    requires = ["mlat-client"]
    defaults = {
        "server": "",                       # e.g. "feed.adsb.fi:31090"
        "user": "signalkit",
        "beast_input": "127.0.0.1:30005",
        "results": "beast,connect,127.0.0.1:30104",
        "command": ["mlat-client", "--input-type", "dump1090", "--input-connect", "{beast_input}",
                    "--server", "{server}", "--user", "{user}", "--lat", "{lat}", "--lon", "{lon}",
                    "--alt", "{alt}m", "--results", "{results}"],
    }

    def run(self, ctx):
        require_programs("mlat-client")
        if not ctx.config["server"] or not ctx.has_location():
            raise RuntimeError("set apps.mlat.server and [station] lat/lon/alt_m first")
        cmd = format_cmd(ctx.config["command"], **ctx.config, lat=ctx.station["lat"],
                         lon=ctx.station["lon"], alt=ctx.station.get("alt_m", 0))
        supervise(cmd, ctx, lambda line: ctx.log.info("mlat: %s", line))
        ctx.emit("stopped")

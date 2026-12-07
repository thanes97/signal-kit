"""Built-in apps. Importing this package registers them.

To add your own, drop a module here (or publish one under the `signalkit.apps` entry point):
subclass `signalkit.core.App`, decorate with `@register`, implement `run(ctx)`.
"""
from . import (acars, adsb_weather, am_sing, balloons, basics, detect, feeds, gps, grid_meter,
               house_scan, meteor_m, meteors, mlat, motion, phone_audit, rds_playlist, same_alerts,
               tower)

__all__ = ["acars", "adsb_weather", "am_sing", "balloons", "basics", "detect", "feeds", "gps",
           "grid_meter", "house_scan", "motion", "meteor_m", "meteors", "mlat", "phone_audit", "rds_playlist",
           "same_alerts", "tower"]

"""Built-in apps. Importing this package registers them.

To add your own, drop a module here (or publish one under the `signalkit.apps` entry point):
subclass `signalkit.core.App`, decorate with `@register`, implement `run(ctx)`.
"""
from . import (acars, adsb_weather, am_dx, am_sing, balloons, basics, detect, feeds, flare_watch,
               ft8_map, gps, grid_meter, house_scan, meteor_m, meteors, mlat, motion, phone_audit,
               propagation, rds_playlist, same_alerts, sferics, tower, wefax, wifi_csi, wwv_clock)

__all__ = ["acars", "adsb_weather", "am_dx", "am_sing", "balloons", "basics", "detect", "feeds",
           "flare_watch", "ft8_map", "gps", "grid_meter", "house_scan", "meteor_m", "meteors",
           "mlat", "motion", "phone_audit", "propagation", "rds_playlist", "same_alerts",
           "sferics", "tower", "wefax", "wifi_csi", "wwv_clock"]

"""Built-in apps. Importing this package registers them.

To add your own, drop a module here (or publish one under the `signalkit.apps` entry point):
subclass `signalkit.core.App`, decorate with `@register`, implement `run(ctx)`.
"""
from . import (acars, adsb_weather, aoa_compass, am_dx, appliance_radar, am_sing, balloons, basics, detect, feeds, flare_watch,
               ft8_map, gps, grid_meter, house_scan, meteor_m, meteors, mlat, motion, phone_audit,
               propagation, rds_playlist, rf_nervous_system, same_alerts, sferics, tower,
               tx_fingerprint, wefax, wifi_csi, wifi_weather, wwv_clock)

__all__ = ["acars", "adsb_weather", "aoa_compass", "am_dx", "appliance_radar", "am_sing", "balloons", "basics", "detect", "feeds",
           "flare_watch", "ft8_map", "gps", "grid_meter", "house_scan", "meteor_m", "meteors",
           "mlat", "motion", "phone_audit", "propagation", "rds_playlist", "rf_nervous_system",
           "same_alerts", "sferics", "tower", "tx_fingerprint", "wefax", "wifi_csi",
           "wifi_weather", "wwv_clock"]

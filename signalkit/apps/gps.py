"""gps (#10): your own GPS receiver, from raw samples.

1. Turns on the bias tee (register-level GPIO 0) to power an active GPS antenna.
2. Records IQ at 1575.42 MHz, 2.048 MS/s.
3. Runs native C/A acquisition (signalkit.dsp.gps): which satellites are audible, Doppler, C/N0.
4. If skyfield is installed, compares against where GPS satellites *should* be (Celestrak
   GPS-ops TLEs): satellites high in the sky but not heard reveal obstructed directions.
5. If GNSS-SDR is installed, writes a config for the recording and runs it for a position fix.
"""
from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import time

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp.gps import L1_HZ, acquire

GPS_TLE_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=gps-ops&FORMAT=tle"

GNSS_SDR_CONF = """[GNSS-SDR]
GNSS-SDR.internal_fs_sps={fs}
SignalSource.implementation=File_Signal_Source
SignalSource.filename={iq}
SignalSource.item_type=ibyte
SignalSource.sampling_frequency={fs}
SignalSource.samples=0
SignalSource.repeat=false
SignalConditioner.implementation=Signal_Conditioner
DataTypeAdapter.implementation=Ibyte_To_Complex
InputFilter.implementation=Pass_Through
InputFilter.item_type=gr_complex
Resampler.implementation=Pass_Through
Resampler.item_type=gr_complex
Channels_1C.count=8
Channels.in_acquisition=1
Channel.signal=1C
Acquisition_1C.implementation=GPS_L1_CA_PCPS_Acquisition
Acquisition_1C.item_type=gr_complex
Acquisition_1C.pfa=0.01
Acquisition_1C.doppler_max=10000
Acquisition_1C.doppler_step=250
Tracking_1C.implementation=GPS_L1_CA_DLL_PLL_Tracking
Tracking_1C.item_type=gr_complex
Tracking_1C.pll_bw_hz=35.0
Tracking_1C.dll_bw_hz=2.0
TelemetryDecoder_1C.implementation=GPS_L1_CA_Telemetry_Decoder
Observables.implementation=Hybrid_Observables
PVT.implementation=RTKLIB_PVT
PVT.positioning_mode=Single
PVT.output_rate_ms=1000
PVT.display_rate_ms=1000
PVT.nmea_dump_filename={outdir}/fix.nmea
PVT.flag_nmea_tty_port=false
PVT.output_path={outdir}
"""


@register
class Gps(App):
    name = "gps"
    title = "Your own GPS receiver"
    summary = "Records L1, acquires satellites natively, maps sky obstructions, optional GNSS-SDR fix."
    tier = "project"
    needs = Needs(radio="any", freq_hz=L1_HZ, rate_hz=2.048e6, gain_db=49.6)
    schedule = OnDemand()
    requires = ["skyfield (optional)", "gnss-sdr (optional)"]
    defaults = {"seconds": 60, "active_antenna": True, "acq_ms": 10, "min_elevation_deg": 15}

    def run(self, ctx):
        r = ctx.radio
        if ctx.option("active_antenna"):
            r.set_bias_tee(True)
            time.sleep(0.5)                                           # let the LNA power up
        stamp = time.strftime("%Y%m%d_%H%M%S")
        iq_path = ctx.path(f"gps_{stamp}.cs8")
        when = time.time()
        r.capture_to_file(iq_path, float(ctx.option("seconds")), fmt="cs8")
        raw = np.fromfile(iq_path, dtype=np.int8, count=2 * int(r.rate * 0.2))
        iq = (raw[0::2] + 1j * raw[1::2]).astype(np.complex64) / 128
        acq = acquire(iq, r.rate, n_ms=int(ctx.option("acq_ms")))
        heard = [a.as_dict() for a in acq if a.detected]
        result = {"recording": str(iq_path), "heard": heard, "heard_prns": [a["prn"] for a in heard]}
        if ctx.has_location():
            sky = self._expected_sky(ctx, when)
            if sky is not None:
                result["expected"] = sky
                result["missing_high"] = [s for s in sky if s["prn"] not in result["heard_prns"]
                                          and s["elevation_deg"] >= 40]
        if shutil.which("gnss-sdr"):
            result["fix"] = self._gnss_sdr(ctx, iq_path, r.rate)
        ctx.emit("survey", **result)

    def _expected_sky(self, ctx, when: float):
        try:
            from skyfield.api import load, wgs84
        except ImportError:
            return None
        ts = load.timescale()
        sats = load.tle_file(GPS_TLE_URL, filename=str(ctx.path("gps-ops.tle")), reload=True)
        here = wgs84.latlon(ctx.station["lat"], ctx.station["lon"], ctx.station.get("alt_m", 0))
        t = ts.from_datetime(dt.datetime.fromtimestamp(when, dt.timezone.utc))
        out = []
        for sat in sats:
            m = re.search(r"PRN (\d+)", sat.name)
            if not m:
                continue
            alt, az, _ = (sat - here).at(t).altaz()
            if alt.degrees >= ctx.option("min_elevation_deg"):
                out.append({"prn": int(m.group(1)), "elevation_deg": round(alt.degrees, 1),
                            "azimuth_deg": round(az.degrees, 1)})
        return sorted(out, key=lambda s: -s["elevation_deg"])

    def _gnss_sdr(self, ctx, iq_path, fs) -> dict:
        outdir = ctx.path(iq_path.stem)
        outdir.mkdir(exist_ok=True)
        conf = outdir / "gnss-sdr.conf"
        conf.write_text(GNSS_SDR_CONF.format(fs=int(fs), iq=iq_path, outdir=outdir))
        try:
            subprocess.run(["gnss-sdr", f"--config_file={conf}"], cwd=outdir, timeout=900,
                           capture_output=True)
        except subprocess.TimeoutExpired:
            return {"status": "gnss-sdr timed out"}
        nmea = outdir / "fix.nmea"
        if nmea.exists():
            for line in reversed(nmea.read_text(errors="replace").splitlines()):
                if line.startswith(("$GPGGA", "$GNGGA")):
                    f = line.split(",")
                    if f[6] not in ("", "0"):
                        lat = float(f[2][:2]) + float(f[2][2:]) / 60
                        lon = float(f[4][:3]) + float(f[4][3:]) / 60
                        return {"status": "fix", "lat": lat * (-1 if f[3] == "S" else 1),
                                "lon": lon * (-1 if f[5] == "W" else 1),
                                "satellites": int(f[7] or 0), "alt_m": float(f[9] or 0)}
        return {"status": "no fix (60 s recordings often end before the first navigation subframes)"}

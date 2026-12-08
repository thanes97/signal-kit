"""am_dx: the whole AM broadcast band at once, and the night it fills with distant stations.

By day the D layer absorbs medium wave, so you hear local AM stations by ground wave only.
After sunset the D layer fades and the band fills with skywave stations hundreds to thousands
of kilometres away, several per channel. Their carriers are never exactly on frequency, so on a
10 s capture each channel shows separate spectral lines a fraction of a hertz to tens of hertz
apart: a fingerprint per station that repeats night after night.

One direct-sampling capture at 2.4 MS/s centred on 1.115 MHz covers 0-2.3 MHz, so every
channel from 530 to 1700 kHz is measured simultaneously: an FFT channelizer cuts each 10 kHz
channel to 400 S/s, then a 0.1 Hz-resolution spectrum finds the carriers. Run wwv_clock first:
with the crystal calibrated, offsets are absolute to about 0.1 Hz at 1 MHz.
"""
from __future__ import annotations

import csv
import datetime as dt
import time

import numpy as np

from ..core import App, Every, Needs, register
from ..dsp.basic import fft_channelize
from ..dsp.hf import solar_elevation

RATE = 2_400_000
CENTER_HZ = 1_115_000.0
CH_FS = 400.0


def channel_carriers(z: np.ndarray, fs: float, search_hz: float = 25.0, min_snr_db: float = 15.0,
                     min_sep_hz: float = 0.4, max_carriers: int = 6,
                     max_below_db: float = 55.0) -> list[dict]:
    """Distinct carriers near 0 Hz in one channel: list of {offset_hz, snr_db}, strongest first.

    Over a few hundred independent bins the largest noise-only peak sits ~9 dB over the median,
    so 15 dB leaves a wide margin. US AM carriers must hold +/-20 Hz, hence the 25 Hz search.
    Lines more than `max_below_db` under the channel's strongest are dropped: that is beyond an
    8-bit ADC's spurious-free range, where intermodulation of the strong carriers lives.
    """
    n = len(z)
    nfft = 1 << int(np.ceil(np.log2(n * 4)))
    w = np.hanning(n)
    p = np.abs(np.fft.fftshift(np.fft.fft(z * w, nfft))) ** 2 / np.sum(w) ** 2
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / fs))
    pdb = 10 * np.log10(p + 1e-30)
    noise = float(np.median(pdb[np.abs(f) <= min(fs / 2, 4 * search_hz)]))
    sel = np.abs(f) <= search_hz
    idx = np.flatnonzero(sel)
    df = fs / nfft
    guard = max(1, int(min_sep_hz / df))
    cands = []
    for i in idx[1:-1]:
        if pdb[i] >= pdb[i - 1] and pdb[i] >= pdb[i + 1] and pdb[i] - noise >= min_snr_db:
            lo, hi = max(0, i - guard), min(len(pdb), i + guard + 1)
            if pdb[i] >= pdb[lo:hi].max():
                cands.append((float(pdb[i] - noise), float(f[i])))
    cands.sort(reverse=True)
    if cands:
        cands = [c for c in cands if c[0] >= cands[0][0] - max_below_db]
    out: list[dict] = []
    for snr, off in cands:
        if all(abs(off - c["offset_hz"]) >= min_sep_hz for c in out):
            out.append({"offset_hz": round(off, 2), "snr_db": round(snr, 1)})
        if len(out) >= max_carriers:
            break
    return out


def channel_grid(lo_hz: float = 530e3, hi_hz: float = 1700e3, spacing_hz: float = 10e3) -> list[float]:
    n = int(round((hi_hz - lo_hz) / spacing_hz))
    return [lo_hz + i * spacing_hz for i in range(n + 1)]


@register
class AmDx(App):
    name = "am_dx"
    title = "AM band census: day vs night skywave"
    summary = "Captures 530-1700 kHz at once and lists every carrier per channel to 0.1 Hz; night shows co-channel skywave stations."
    tier = "project"
    needs = Needs(radio="any", rate_hz=RATE, freq_hz=CENTER_HZ, direct_sampling=2, band="hf")
    schedule = Every(minutes=60, duration_s=60)
    defaults = {"seconds": 10, "lo_hz": 530e3, "hi_hz": 1700e3, "spacing_hz": 10e3,
                "min_snr_db": 15.0, "search_hz": 25.0}

    def run(self, ctx):
        r = ctx.radio
        r.set_digital_agc(False)
        r.tune(CENTER_HZ)
        chans = channel_grid(ctx.option("lo_hz"), ctx.option("hi_hz"), ctx.option("spacing_hz"))
        offsets = [c - CENTER_HZ for c in chans]
        block = int(r.rate)                                       # 1 s blocks keep phase continuous
        per_chan: list[list[np.ndarray]] = [[] for _ in chans]
        buf, blocks, clip = [], 0, 0.0
        have = 0
        for iq in r.stream(1 << 16):
            buf.append(iq); have += len(iq)
            clip = max(clip, r.clip_fraction)
            while have >= block:
                x = np.concatenate(buf)
                y, x = x[:block], x[block:]
                buf, have = [x], len(x)
                outs, _ = fft_channelize(y, r.rate, offsets, CH_FS, passband_hz=0.8 * CH_FS)
                for i, o in enumerate(outs):
                    per_chan[i].append(o)
                blocks += 1
            if blocks >= int(ctx.option("seconds")) or not ctx.running():
                break
        if blocks < 2:
            return
        rows = []
        for c, parts in zip(chans, per_chan):
            z = np.concatenate(parts)
            cars = channel_carriers(z, CH_FS, ctx.option("search_hz"), ctx.option("min_snr_db"))
            rows.append({"khz": c / 1e3, "carriers": cars})
        self._save(ctx, rows)
        st = ctx.station
        sun = (round(solar_elevation(st["lat"], st["lon"], time.time()), 1)
               if st.get("lat") is not None else None)
        busy = [x for x in rows if x["carriers"]]
        multi = [x for x in rows if len(x["carriers"]) >= 2]
        strongest = sorted(busy, key=lambda x: -x["carriers"][0]["snr_db"])[:10]
        ctx.emit("census", seconds=blocks, channels=len(rows), with_carrier=len(busy),
                 co_channel=len(multi), sun_elevation_deg=sun,
                 night=(sun is not None and sun < -6), clip_fraction=round(clip, 5),
                 strongest=[{"khz": x["khz"], "snr_db": x["carriers"][0]["snr_db"]} for x in strongest],
                 most_crowded=[{"khz": x["khz"], "n": len(x["carriers"]),
                                "offsets_hz": [c["offset_hz"] for c in x["carriers"]]}
                               for x in sorted(multi, key=lambda x: -len(x["carriers"]))[:10]])

    def _save(self, ctx, rows):
        now = dt.datetime.now(dt.timezone.utc)
        p = ctx.path(f"census-{now:%Y%m%d}.csv")
        new = not p.exists()
        with open(p, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["utc", "khz", "offset_hz", "snr_db"])
            for x in rows:
                for c in x["carriers"]:
                    w.writerow([now.isoformat(timespec="seconds"), x["khz"], c["offset_hz"], c["snr_db"]])

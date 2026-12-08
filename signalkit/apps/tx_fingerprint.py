"""tx_fingerprint: recognise YOUR devices by how their radios switch on, not by their addresses.

Phones and watches randomise their Bluetooth and Wi-Fi MAC addresses, but the analogue
hardware can't hide: every transmitter's power amplifier ramps up a little differently, its
synthesiser settles with its own wobble, its crystal sits a few kHz off, and its I/Q mixer has
its own imbalance. Captured at up to 80 MS/s, the first microseconds of each Bluetooth
advertising packet carry that signature (`dsp.bursts.transient_vector`):

  cfo            carrier offset from the channel grid (tens of kHz scale)
  iq_imb         transmitter I/Q imbalance
  rise           10-90 % ramp time, microseconds
  ramp_scales    db4 wavelet energies of the turn-on envelope
  settle_scales  db4 wavelet energies of the frequency settling

Two modes:
  enroll   `signalkit run tx_fingerprint --arg enroll="My phone" --arg seconds=60`
           Hold the device next to the ESP32 (Bluetooth on). The strongest packets in the window
           belong to it; their median vector and spread are saved under that label.
  watch    the default. Every `window_s`, packets are matched to enrolled devices; `seen` events
           report which known devices are around, and `arrived` / `left` fire on transitions.

Privacy by construction: fingerprints are stored only for devices you enroll. Packets that match
nothing are counted (with a rough number of distinct transmitters) and then discarded. Do not
enroll other people's devices without their agreement.

How well can this work? Research systems separate dozens of devices with lab-grade receivers.
Here the ADC is 8-10 bits, the board's own crystal drifts with temperature (it shifts every
device's CFO equally, so comparisons survive), and snapshots catch only packets that happen to
start inside them. Expect: reliable for a handful of your own devices in the same room or two,
weaker through walls, and re-enroll if matching degrades. Gain is frozen during runs because the
hardware AGC would reshape the very ramps being measured.
"""
from __future__ import annotations

import json
import time

import numpy as np

from ..core import App, Continuous, Needs, register
from ..dsp.bursts import FingerprintBook, count_clusters, segment, transient_vector
from ..hal.burst import BLE_ADV_MHZ


def packet_vectors(iq: np.ndarray, fs: float, floor: float | None, min_power_db: float | None = None):
    """(vector, power_db) for every complete constant-envelope packet whose start is captured."""
    segs, fl = segment(iq, fs, floor, thresh_db=10.0)
    out = []
    for a, b in segs:
        x = iq[a:b]
        amp = np.abs(x)
        if np.std(amp) / (np.mean(amp) + 1e-12) > 0.2:      # OFDM etc.: not a ramp we can read
            continue
        v = transient_vector(iq, fs, a, b)
        if v is None:
            continue
        p = float(10 * np.log10(np.mean(amp ** 2) + 1e-20))
        if min_power_db is not None and p < min_power_db:
            continue
        out.append((v, p))
    return out, fl


@register
class TxFingerprint(App):
    name = "tx_fingerprint"
    title = "Transmitter fingerprints for your own devices"
    summary = "Learns your enrolled devices' Bluetooth turn-on transients from ESP32 raw I/Q; reports which are present, arrivals and departures."
    tier = "research"
    needs = Needs(radio=None, burst=True, freq_range_hz=(2400e6, 2500e6))
    schedule = Continuous()
    defaults = {"enroll": None, "seconds": 60, "freqs_mhz": list(BLE_ADV_MHZ.values()), "rate_msps": 20,
                "window_s": 60, "max_dist": 3.0, "absent_s": 900, "strongest_frac": 0.3,
                "gain_index": "mid", "max_windows": None, "max_captures": None}

    # ------------------------------------------------------------ storage
    @staticmethod
    def _book_file(ctx) -> str:
        """Fingerprints include the receiver's own imperfections, so each device keeps its own
        enrollments (the original ESP-SDR board keeps the v0.5 file name)."""
        dev = getattr(ctx, "device", None)
        return "enrolled.json" if dev in (None, "espsdr") else f"enrolled-{dev}.json"

    def _book(self, ctx) -> FingerprintBook:
        p = ctx.path(self._book_file(ctx))
        return FingerprintBook(json.loads(p.read_text()) if p.exists() else {})

    def _save(self, ctx, book: FingerprintBook):
        ctx.path(self._book_file(ctx)).write_text(json.dumps(book.entries, indent=1))

    def _collect(self, ctx, seconds: float):
        b = ctx.burst
        vecs, floor = [], None
        t_end = time.time() + seconds
        caps = 0
        while ctx.running() and (time.time() < t_end or caps == 0):
            for mhz in ctx.option("freqs_mhz"):
                b.tune(mhz * 1e6)
                bu = b.capture()
                caps += 1
                got, fl = packet_vectors(bu.iq, bu.fs, floor)
                floor = fl if floor is None else min(floor, fl)
                vecs += got
            if ctx.option("max_captures") and caps >= ctx.option("max_captures"):
                break
        return vecs

    # ------------------------------------------------------------ run
    def run(self, ctx):
        b = ctx.burst
        g = ctx.option("gain_index")
        b.set_gain(b.mid_gain() if g == "mid" else g)
        b.set_rate(ctx.option("rate_msps"))
        book = self._book(ctx)
        label = ctx.option("enroll")
        if label:
            vecs = self._collect(ctx, ctx.option("seconds"))
            if len(vecs) < 5:
                ctx.emit("enroll_failed", label=label, packets=len(vecs),
                         hint="hold the device next to the board with Bluetooth on, and try again")
                return
            powers = np.array([p for _, p in vecs])
            cut = np.quantile(powers, 1 - ctx.option("strongest_frac"))
            mine = [v for v, p in vecs if p >= cut]
            entry = book.enroll(label, mine)
            self._save(ctx, book)
            ctx.emit("enrolled", label=label, packets=entry["n"], of=len(vecs))
            return
        if not book.entries:
            ctx.emit("no_devices", hint='enroll first: signalkit run tx_fingerprint --arg enroll="My phone"')
            return
        last_seen = {lab: d["t"] for lab, d in self._last_seen(ctx).items()}
        present = {lab for lab, t in last_seen.items() if time.time() - t < ctx.option("absent_s")}
        windows = 0
        while ctx.running():
            vecs = self._collect(ctx, ctx.option("window_s"))
            hits: dict[str, list[float]] = {}
            unknown = []
            for v, p in vecs:
                lab, d = book.match(v, ctx.option("max_dist"))
                if lab:
                    hits.setdefault(lab, []).append(d)
                else:
                    unknown.append(v)
            now = time.time()
            for lab, ds in hits.items():
                ctx.emit("seen", label=lab, packets=len(ds), mean_dist=round(float(np.mean(ds)), 2), t=now)
                if lab not in present:
                    present.add(lab)
                    ctx.emit("arrived", label=lab)
                last_seen[lab] = now
            for lab in list(present):
                if now - last_seen.get(lab, 0) >= ctx.option("absent_s"):
                    present.discard(lab)
                    ctx.emit("left", label=lab, last_seen=last_seen.get(lab))
            ctx.emit("window", packets=len(vecs), known=sorted(hits), unknown_packets=len(unknown),
                     unknown_transmitters_est=count_clusters(unknown))
            unknown.clear()                                  # never kept
            windows += 1
            if ctx.option("max_windows") and windows >= ctx.option("max_windows"):
                break

    def _last_seen(self, ctx) -> dict:
        out = {}
        for e in ctx.store.events(self.name, "seen", limit=200):
            lab = e["data"]["label"]
            out.setdefault(lab, {"t": e["ts"]})
        return out

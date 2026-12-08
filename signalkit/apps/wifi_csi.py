"""wifi_csi: presence, walking, breathing and door events from Wi-Fi channel state information.

An ESP32 (any of ESP32, -S3, -C3, -C6 on 2.4 GHz; ESP32-C5 adds 5 GHz) reports CSI for every
Wi-Fi frame it hears: the complex gain of each OFDM subcarrier (64 per 20 MHz channel, 312.5 kHz
apart). That is not a spectrum of the band; it is how the room's multipath reshapes one channel.
People change the multipath: walking scrambles it, sitting still leaves a slow sway, and even
breathing moves the chest enough to modulate a few subcarriers by a fraction of a dB.

Input: lines from Espressif's esp-csi firmware (`CSI_DATA,...,"[i0,r0,i1,r1,...]"`) over USB
serial, a TCP socket, or a log file. Source string:
    serial:/dev/ttyACM0:921600     needs pyserial (pip install pyserial)
    tcp:192.168.1.50:5000
    file:/path/to/csi.log          replay (tests, or a capture from another machine)

Processing, every `report_s` over the last `window_s`:
  1. Amplitude per subcarrier, normalised per frame (cancels the receiver's AGC steps), binned to
     a uniform `fs_hz` grid (frames arrive irregularly).
  2. Principal component of the subcarrier amplitudes: the one time series that captures how the
     room is changing.
  3. A DWT on it (Daubechies-4). At 20 Hz the detail levels are octave bands:
        d1-d2  2.5-10 Hz    jitter, fans, fast hand motion
        d3-d4  0.6-2.5 Hz   walking (step rate ~1.5-2 Hz), gestures
        d5-d7  0.08-0.6 Hz  breathing (0.1-0.5 Hz = 6-30 breaths/min), slow sway
     Breathing rate = the spectral peak of the d5-d7 reconstruction, reported only when the
     walking band is quiet and the peak stands well above its neighbours.
  4. Presence from total variation against a learned empty-room floor; a door opening or
     furniture moving shows as a lasting jump in the mean subcarrier profile.
"""
from __future__ import annotations

import re
import socket
import time
from collections import deque
from typing import Iterator

import numpy as np

from ..core import App, Continuous, Needs, register
from ..dsp import wavelets

LIST_RE = re.compile(r"\[([-\d,\s]+)\]")
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


def parse_csi_line(line: str) -> dict | None:
    """One esp-csi style line -> {mac, rssi, csi (complex64)}; None if it isn't CSI."""
    if "CSI_DATA" not in line:
        return None
    m = LIST_RE.search(line)
    if not m:
        return None
    vals = np.array([int(v) for v in m.group(1).replace(" ", "").split(",") if v != ""], dtype=np.float32)
    if len(vals) < 4 or len(vals) % 2:
        return None
    csi = (vals[1::2] + 1j * vals[0::2]).astype(np.complex64)   # Espressif order: imag, real
    head = [h.strip().strip('"') for h in line[: m.start()].split(",")]
    mac, rssi = None, None
    for i, h in enumerate(head):
        if MAC_RE.match(h):
            mac = h.lower()
            if i + 1 < len(head):
                try:
                    rssi = int(head[i + 1])
                except ValueError:
                    pass
            break
    return {"mac": mac, "rssi": rssi, "csi": csi}


class CsiAnalyzer:
    """Rolling CSI analysis. Feed (t, csi) with push(); call analyze() for the current state."""

    def __init__(self, fs_hz: float = 20.0, window_s: float = 60.0):
        self.fs = fs_hz
        self.window_s = window_s
        self.frames: deque = deque()
        self.profile_hist: deque = deque(maxlen=600)          # (t, mean profile) every report

    def push(self, t: float, csi: np.ndarray) -> None:
        amp = np.abs(csi).astype(np.float32)
        self.frames.append((t, amp))
        while self.frames and t - self.frames[0][0] > self.window_s:
            self.frames.popleft()

    def matrix(self) -> tuple[np.ndarray, np.ndarray]:
        """(uniform times, T x K amplitude matrix) binned to fs; empty bins filled by hold."""
        if len(self.frames) < 10:
            return np.zeros(0), np.zeros((0, 0))
        k = min(len(a) for _, a in self.frames)
        t = np.array([f[0] for f in self.frames])
        A = np.stack([f[1][:k] for f in self.frames])
        good = A.mean(axis=0) > 0.05 * A.mean()                 # drop null/guard subcarriers
        A = A[:, good]
        A = A / (A.mean(axis=1, keepdims=True) + 1e-6)          # per-frame normalisation (AGC)
        grid = np.arange(t[0], t[-1], 1 / self.fs)
        idx = np.clip(np.searchsorted(t, grid, side="right") - 1, 0, len(t) - 1)
        bins = np.floor((t - t[0]) * self.fs).astype(int)
        M = np.zeros((len(grid), A.shape[1]), np.float32)
        cnt = np.zeros(len(grid))
        ok = bins < len(grid)
        np.add.at(M, bins[ok], A[ok])
        np.add.at(cnt, bins[ok], 1)
        filled = cnt > 0
        M[filled] /= cnt[filled, None]
        M[~filled] = A[idx[~filled]]
        return grid, M

    def analyze(self) -> dict | None:
        grid, M = self.matrix()
        if len(grid) < self.fs * 16:
            return None
        X = M - M.mean(axis=0)
        u, s, vt = np.linalg.svd(X, full_matrices=False)
        pc = (u[:, 0] * s[0]).astype(np.float64)
        level = 7
        n = 1 << int(np.floor(np.log2(len(pc))))
        pc_n = pc[-n:]
        coeffs = wavelets.wavedec(pc_n, "db4", level=level)        # [a7, d7, d6, ..., d1]
        details = {level - i + 1: c for i, c in enumerate(coeffs[1:], start=1)}   # {7: d7, ..., 1: d1}
        e = {j: float(np.sum(d ** 2)) / n for j, d in details.items()}
        bands = {"fast": e[1] + e[2], "walking": e[3] + e[4], "breathing": e[5] + e[6] + e[7]}
        total_var = float(np.mean(np.var(np.diff(M, axis=0), axis=0)))
        out = {"t": float(grid[-1]), "bands": bands, "motion": total_var, "breathing_bpm": None,
               "breath_quality": 0.0}
        # breathing: reconstruct d5-d7 only, find the spectral peak in 0.1-0.5 Hz
        keep = [np.zeros_like(c) for c in coeffs]
        for j in (5, 6, 7):
            keep[level - j + 1] = coeffs[level - j + 1]
        br = wavelets.waverec(keep, "db4")[:n]
        spec = np.abs(np.fft.rfft(br * np.hanning(n), 8 * n)) ** 2
        f = np.fft.rfftfreq(8 * n, 1 / self.fs)
        sel = (f >= 0.1) & (f <= 0.5)
        if sel.any() and spec[sel].sum() > 0:
            i = np.argmax(spec[sel])
            fpk = float(f[sel][i])
            q = float(spec[sel][i] / (np.mean(spec[sel]) + 1e-12))     # tone ~20, noise ~3-4
            out["breath_quality"] = round(q, 1)
            out["breathing_bpm"] = round(fpk * 60, 1)
        self.profile_hist.append((float(grid[-1]), M[-int(self.fs * 5):].mean(axis=0)))
        return out

    def profile_jump(self, gap_s: float = 20.0) -> float:
        """Relative change of the mean subcarrier profile now vs gap_s ago (door/furniture)."""
        if len(self.profile_hist) < 2:
            return 0.0
        t_now, p_now = self.profile_hist[-1]
        older = [p for t, p in self.profile_hist if t_now - t >= gap_s]
        if not older or len(older[-1]) != len(p_now):
            return 0.0
        p_old = older[-1]
        return float(np.linalg.norm(p_now - p_old) / (np.linalg.norm(p_old) + 1e-9))


def classify(state: dict, floor: float, k_presence: float = 3.0, min_quality: float = 8.0) -> dict:
    """Map analyzer output to empty / still / moving, and decide whether breathing is credible."""
    motion = state["motion"]
    b = state["bands"]
    walking_share = b["walking"] / (sum(b.values()) + 1e-12)
    if motion < k_presence * floor:
        activity = "empty_or_still"
    elif walking_share > 0.35:
        activity = "moving"
    else:
        activity = "still"
    breathing = (state["breathing_bpm"] if state["breath_quality"] >= min_quality
                 and activity != "moving" else None)
    if breathing is not None and activity == "empty_or_still":
        activity = "still"                  # a breathing line means somebody is there
    return {"activity": activity, "walking_share": round(walking_share, 2), "breathing_bpm": breathing}


def split_serial_spec(rest: str, default_baud: int = 921600) -> tuple[str, int]:
    """'/dev/ttyACM0:921600' -> (dev, 921600). Stable Linux names contain colons (Espressif's
    USB serial number is the MAC: .../usb-Espressif_USB_JTAG_serial_debug_unit_AA:BB:...-if00),
    so only a trailing all-digits field counts as the baud rate."""
    dev, _, baud = rest.rpartition(":")
    if dev and baud.isdigit():
        return dev, int(baud)
    return rest, default_baud


def open_source(spec: str, ctx) -> Iterator[str]:
    kind, _, rest = spec.partition(":")
    if kind == "file":
        with open(rest) as f:
            for line in f:
                yield line
        return
    if kind == "tcp":
        host, _, port = rest.rpartition(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            s.settimeout(2.0)
            buf = b""
            while ctx.running():
                try:
                    data = s.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    return
                buf += data
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    yield ln.decode(errors="replace")
        return
    if kind == "serial":
        try:
            import serial  # type: ignore
        except ImportError as ex:
            raise RuntimeError("serial source needs pyserial: pip install pyserial") from ex
        dev, baud = split_serial_spec(rest)
        with serial.Serial(dev, int(baud), timeout=1, exclusive=True) as ser:
            while ctx.running():
                ln = ser.readline()
                if ln:
                    yield ln.decode(errors="replace")
        return
    raise ValueError(f"unknown CSI source {spec!r} (use serial:, tcp: or file:)")


@register
class WifiCsi(App):
    name = "wifi_csi"
    title = "Wi-Fi sensing: presence, walking, breathing (ESP32 CSI)"
    summary = "Reads ESP32 channel state information and reports room activity, breathing rate when someone is still, and door/furniture changes."
    tier = "research"
    needs = Needs(radio=None)
    schedule = Continuous()
    defaults = {"source": "serial:/dev/ttyACM0:921600", "fs_hz": 20.0, "window_s": 60.0,
                "report_s": 10.0, "mac": None, "door_jump": 0.08, "replay_rate": None,
                "breath_quality": 8.0}

    def run(self, ctx):
        an = CsiAnalyzer(ctx.option("fs_hz"), ctx.option("window_s"))
        floor = self._floor(ctx)
        last_report, last_activity, frames = None, None, 0
        replay = ctx.option("source").startswith("file:")
        t_virtual = 0.0
        quiet_motion = deque(maxlen=360)
        for line in open_source(ctx.option("source"), ctx):
            if not ctx.running():
                break
            rec = parse_csi_line(line)
            if rec is None or (ctx.option("mac") and rec["mac"] != ctx.option("mac").lower()):
                continue
            if replay:                                   # replay: frames are 1/fs apart unless stamped
                ts = _stamp(line)
                t_virtual = ts if ts is not None else t_virtual + 1 / ctx.option("fs_hz")
                t = t_virtual
            else:
                t = time.time()
            an.push(t, rec["csi"])
            frames += 1
            if last_report is None:
                last_report = t
            if t - last_report < ctx.option("report_s"):
                continue
            last_report = t
            st = an.analyze()
            if st is None:
                continue
            quiet_motion.append(st["motion"])
            if floor is None and len(quiet_motion) >= 6:
                floor = float(np.percentile(quiet_motion, 10))
            cls = classify(st, floor or st["motion"], min_quality=ctx.option("breath_quality"))
            ctx.emit("activity", activity=cls["activity"], breathing_bpm=cls["breathing_bpm"],
                     walking_share=cls["walking_share"], motion=round(st["motion"], 6),
                     breath_quality=st["breath_quality"], rssi=rec["rssi"], frames=frames)
            if cls["activity"] != last_activity:
                ctx.emit("presence", state=cls["activity"], previous=last_activity)
                last_activity = cls["activity"]
            jump = an.profile_jump()
            if jump >= ctx.option("door_jump"):
                ctx.emit("environment_change", jump=round(jump, 3),
                         note="door opened/closed or something moved")
                an.profile_hist.clear()
        if quiet_motion:
            ctx.emit("baseline", motion_floor=float(np.percentile(quiet_motion, 10)))

    def _floor(self, ctx):
        ev = ctx.store.events(self.name, "baseline", limit=1)
        return ev[0]["data"]["motion_floor"] if ev else None


def _stamp(line: str) -> float | None:
    """Optional leading host timestamp 'T=<seconds> ' that our own logger writes."""
    if line.startswith("T="):
        try:
            return float(line[2:].split()[0])
        except ValueError:
            return None
    return None

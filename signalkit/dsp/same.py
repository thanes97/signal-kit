"""SAME (Specific Area Message Encoding) decoder and encoder.

NOAA Weather Radio and the Emergency Alert System prefix every alert with a burst of AFSK:
mark 2083.3 Hz = 1, space 1562.5 Hz = 0, 520.83 baud, bytes sent LSB first, 16 x 0xAB preamble,
then ASCII "ZCZC-ORG-EEE-PSSCCC-...+TTTT-JJJHHMM-LLLLLLLL-", repeated three times.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import numpy as np

MARK_HZ = 2083.0 + 1 / 3
SPACE_HZ = 1562.5
BAUD = 520.0 + 5 / 6
PREAMBLE = 0xAB

HEADER_RE = re.compile(r"ZCZC-([A-Z]{3})-([A-Z]{3})((?:-\d{6})+)\+(\d{4})-(\d{7})-([^-]{1,8})-")

ORIGINATORS = {"WXR": "National Weather Service", "EAS": "EAS participant",
               "CIV": "Civil authorities", "PEP": "Primary Entry Point"}
EVENTS = {
    "TOR": "Tornado Warning", "TOA": "Tornado Watch", "SVR": "Severe Thunderstorm Warning",
    "SVA": "Severe Thunderstorm Watch", "FFW": "Flash Flood Warning", "FFA": "Flash Flood Watch",
    "FLW": "Flood Warning", "WSW": "Winter Storm Warning", "BZW": "Blizzard Warning",
    "HWW": "High Wind Warning", "EWW": "Extreme Wind Warning", "HUW": "Hurricane Warning",
    "TSW": "Tsunami Warning", "EQW": "Earthquake Warning", "FRW": "Fire Warning",
    "CEM": "Civil Emergency Message", "EVI": "Evacuation Immediate", "SPS": "Special Weather Statement",
    "SMW": "Special Marine Warning", "DSW": "Dust Storm Warning", "RWT": "Required Weekly Test",
    "RMT": "Required Monthly Test", "NPT": "National Periodic Test", "EAN": "Emergency Action Notification",
}


@dataclass
class SameMessage:
    raw: str
    originator: str
    event: str
    locations: list[str] = field(default_factory=list)
    duration: str = ""
    issued: str = ""
    sender: str = ""

    @property
    def event_name(self) -> str:
        return EVENTS.get(self.event, self.event)

    def as_dict(self) -> dict:
        return {"raw": self.raw, "originator": self.originator,
                "originator_name": ORIGINATORS.get(self.originator, self.originator),
                "event": self.event, "event_name": self.event_name,
                "locations": self.locations, "duration_hhmm": self.duration,
                "issued_jjjhhmm": self.issued, "sender": self.sender.strip()}


def parse_header(text: str) -> SameMessage | None:
    m = HEADER_RE.search(text)
    if not m:
        return None
    org, eee, locs, dur, issued, sender = m.groups()
    return SameMessage(m.group(0), org, eee, locs.strip("-").split("-"), dur, issued, sender)


def encode(text: str, fs: float = 22050, preamble_bytes: int = 16) -> np.ndarray:
    """Continuous-phase AFSK burst for `text` (used by tests and for checking a receive chain)."""
    data = bytes([PREAMBLE] * preamble_bytes) + text.encode("ascii")
    bits = [(b >> i) & 1 for b in data for i in range(8)]       # LSB first
    spb = fs / BAUD
    n = int(len(bits) * spb)
    idx = np.minimum((np.arange(n) / spb).astype(int), len(bits) - 1)
    f = np.where(np.array(bits)[idx] == 1, MARK_HZ, SPACE_HZ)
    return np.sin(2 * np.pi * np.cumsum(f) / fs).astype(np.float32)


def _soft_bits(audio: np.ndarray, fs: float) -> np.ndarray:
    """Per-sample mark-minus-space energy over a one-bit sliding window."""
    t = np.arange(len(audio)) / fs
    win = np.ones(max(1, int(round(fs / BAUD)))) / max(1, int(round(fs / BAUD)))
    m = np.abs(np.convolve(audio * np.exp(-2j * np.pi * MARK_HZ * t), win, mode="same"))
    s = np.abs(np.convolve(audio * np.exp(-2j * np.pi * SPACE_HZ * t), win, mode="same"))
    return m - s


def decode(audio: np.ndarray, fs: float) -> list[SameMessage]:
    """Find every SAME header (and the NNNN end-of-message) in demodulated audio."""
    soft = _soft_bits(np.asarray(audio, dtype=np.float32), fs)
    spb = fs / BAUD
    found: dict[str, SameMessage] = {}
    for phase in np.arange(0, spb, spb / 8):
        pos = phase + spb / 2 + np.arange(int((len(soft) - phase - spb / 2) / spb)) * spb
        bits = (soft[pos.astype(int)] > 0).astype(np.uint8)
        for shift in range(8):
            b = bits[shift:]
            nbytes = len(b) // 8
            if nbytes < 8:
                continue
            by = np.packbits(b[: nbytes * 8].reshape(-1, 8)[:, ::-1], axis=1).ravel()
            text = by.tobytes().decode("ascii", errors="replace")
            msg = parse_header(text)
            if msg:
                found.setdefault(msg.raw, msg)
            if "NNNN" in text and "NNNN" not in found:
                found["NNNN"] = SameMessage("NNNN", "", "EOM")
    return list(found.values())

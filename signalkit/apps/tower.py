"""tower (#13): air-traffic voice as text.

Listens to one or more airband channels (AM, 118-137 MHz) that fit in one capture, cuts each
transmission out with a squelch, saves WAVs, transcribes them with Whisper when installed
(`pip install faster-whisper`), and matches spoken callsigns to aircraft on the ADS-B feed.
"""
from __future__ import annotations

import re
import time

import numpy as np

from ..core import App, Continuous, Needs, register
from ..dsp import am_demod, channelize, segments_above, write_wav

AUDIO_RATE = 16_000
DIGITS = {"zero": "0", "one": "1", "two": "2", "three": "3", "tree": "3", "four": "4", "fower": "4",
          "five": "5", "fife": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "niner": "9"}
# A few airline telephony designators; extend in config (apps.tower.telephony).
TELEPHONY = {"united": "UAL", "american": "AAL", "delta": "DAL", "southwest": "SWA",
             "alaska": "ASA", "jetblue": "JBU", "spirit": "NKS", "frontier": "FFT",
             "skywest": "SKW", "horizon": "QXE", "fedex": "FDX", "ups": "UPS", "speedbird": "BAW",
             "cactus": "AWE", "air canada": "ACA"}


def spoken_callsigns(text: str, telephony: dict) -> list[str]:
    """'united four two one' -> ['UAL421']; 'november one two three' -> ['N123']."""
    words = re.findall(r"[a-z]+|\d+", text.lower())
    out = []
    for i, w in enumerate(words):
        prefix = telephony.get(w) or ("N" if w == "november" else None)
        if prefix:
            digits = ""
            for nxt in words[i + 1:i + 6]:
                if nxt.isdigit():
                    digits += nxt
                elif nxt in DIGITS:
                    digits += DIGITS[nxt]
                else:
                    break
            if digits:
                out.append(prefix + digits)
    return out


def transmissions(audio_env: np.ndarray, fs: float, squelch_db: float = 8.0) -> list[tuple[int, int]]:
    """Squelch: sample ranges where the 20 ms carrier level is `squelch_db` over the noise floor.

    The floor is the 10th percentile of frame levels, so a busy channel (carrier up most of the
    time) still squelches correctly.
    """
    frame = int(0.02 * fs)
    n = (len(audio_env) // frame) * frame
    if n < 20 * frame:
        return []
    level = 20 * np.log10(audio_env[:n].reshape(-1, frame).mean(axis=1) + 1e-12)
    floor = np.percentile(level, 10)
    runs = segments_above(level > floor + squelch_db, min_len=10, max_gap=15)     # >=0.2 s
    return [(a * frame, b * frame) for a, b in runs]


@register
class Tower(App):
    name = "tower"
    title = "Tower chatter as text"
    summary = "Squelched airband recordings, Whisper transcripts, callsigns matched to ADS-B."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=1.024e6, gain_db=40.2)
    schedule = Continuous()
    requires = ["faster_whisper (optional)"]
    defaults = {"channels_hz": [], "chunk_s": 5, "squelch_db": 8.0, "whisper_model": "base.en",
                "telephony": {}}

    def setup(self, ctx):
        self._model = None
        try:
            from faster_whisper import WhisperModel
            self._model = WhisperModel(ctx.option("whisper_model"), compute_type="int8")
        except Exception:
            ctx.log.info("faster-whisper not available; saving audio without transcripts")

    def run(self, ctx):
        chans = [float(c) for c in ctx.option("channels_hz")]
        if not chans:
            raise RuntimeError("set apps.tower.channels_hz, e.g. [119.1e6, 124.35e6]")
        span = max(chans) - min(chans)
        if span > 0.6e6:
            raise RuntimeError("channels must fit within 600 kHz of each other")
        r = ctx.radio
        center = (max(chans) + min(chans)) / 2 + 150_000          # keep channels off DC
        r.tune(center)
        telephony = {**TELEPHONY, **ctx.option("telephony")}
        while ctx.running():
            dur = min(ctx.option("chunk_s"), ctx.remaining(ctx.option("chunk_s")))
            if dur < 1.0:
                break
            t0 = time.time()
            iq = r.capture(dur)
            for f in chans:
                ch, fs = channelize(iq, r.rate, f - center, AUDIO_RATE)
                env = np.abs(ch)
                audio = am_demod(ch)
                for a, b in transmissions(env, fs, ctx.option("squelch_db")):
                    self._handle(ctx, f, audio[a:b], fs, t0 + a / fs, telephony)

    def _handle(self, ctx, freq, audio, fs, ts, telephony):
        wav = ctx.path(time.strftime("%Y%m%d", time.gmtime(ts)),
                       f"{time.strftime('%H%M%S', time.gmtime(ts))}_{freq / 1e6:.3f}.wav")
        write_wav(wav, audio, int(fs))
        text = ""
        if self._model is not None:
            segs, _ = self._model.transcribe(str(wav), language="en", vad_filter=True)
            text = " ".join(s.text.strip() for s in segs)
        calls = spoken_callsigns(text, telephony) if text else []
        flights = {row[0] for row in ctx.store.execute(
            "SELECT DISTINCT flight FROM aircraft WHERE ts >= ? AND flight != ''", (time.time() - 600,))}
        matched = [c for c in calls if c in flights]
        ctx.emit("transmission", freq_hz=freq, ts_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
                 duration_s=round(len(audio) / fs, 1), wav=str(wav), transcript=text,
                 callsigns=calls, matched_flights=matched)

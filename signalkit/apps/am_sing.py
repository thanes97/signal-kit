"""am_sing (#8): hear a computer "sing" on AM radio.

Run System Bus Radio (https://github.com/fulldecent/system-bus-radio) on a computer near the
antenna: its memory-bus traffic radiates an AM tune around 1580 kHz. This app switches the
receiver into direct-sampling mode (Q branch, the RTL-SDR Blog V3's HF input) through the
register layer, AM-demodulates, records a WAV, and reports how far the tune stands above the
noise. A long wire on the antenna port helps; the dipole works at close range.
"""
from __future__ import annotations

import time

import numpy as np

from ..core import App, Needs, OnDemand, register
from ..dsp import am_demod, channelize, psd_db, write_wav


@register
class AmSing(App):
    name = "am_sing"
    title = "Make a computer sing on AM radio"
    summary = "Direct-sampling AM receiver for System Bus Radio's ~1580 kHz emissions; saves a WAV."
    tier = "weekend"
    needs = Needs(radio="any", rate_hz=1.024e6, direct_sampling=2, gain_db=None)
    schedule = OnDemand()
    defaults = {"freq_hz": 1_580_000, "seconds": 20, "audio_rate": 16_000, "channel_hz": 10_000}

    def run(self, ctx):
        r = ctx.radio
        f0 = ctx.option("freq_hz")
        r.tune(f0 + 100_000)                                     # NCO offset keeps the tune off DC
        iq = r.capture(ctx.option("seconds"))
        # Direct sampling can mirror the spectrum, so take whichever side holds the carrier.
        f, p = psd_db(iq[: 1 << 18], r.rate, 8192)
        side = max((-100_000, 100_000), key=lambda o: p[np.argmin(np.abs(f - o))])
        ch, afs = channelize(iq, r.rate, side, ctx.option("audio_rate"))
        audio = am_demod(ch)
        wav = ctx.path(time.strftime("am_%Y%m%d_%H%M%S.wav"))
        write_wav(wav, audio, int(afs))
        # Tone strength: peak of the audio spectrum vs its median (System Bus Radio plays tones).
        f, p = psd_db(audio.astype(np.complex64), afs, 4096)
        m = (f > 200) & (f < 4000)
        peak_hz = float(f[m][np.argmax(p[m])])
        snr = float(np.max(p[m]) - np.median(p[m]))
        ctx.emit("recording", wav=str(wav), freq_hz=f0, peak_tone_hz=round(peak_hz),
                 tone_snr_db=round(snr, 1), heard=snr > 15)

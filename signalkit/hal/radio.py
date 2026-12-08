"""High-level radio API, built only from the low-level register layer.

    from signalkit.hal import Radio
    with Radio.open(serial="00000433") as r:
        r.tune(433.92e6); r.set_sample_rate(1.024e6); r.set_gain(30)
        iq = r.read(1 << 18)                      # complex64, |x| <= 1
        freqs, db = r.sweep(88e6, 108e6)          # stitched power spectrum

Every call below is a sequence of RTL2832U/R820T register operations from `signalkit.ll`;
nothing goes through librtlsdr.
"""
from __future__ import annotations

import time
from typing import Iterator

import numpy as np

from ..ll import (GAINS_TENTHS_DB, R820T, RTL2832U, Transport, TracingTransport,
                  open_transport)
from ..ll.r820t import TUNER_XTAL_HZ

DEFAULT_RATE = 2_048_000
DEFAULT_CHUNK = 16 * 32 * 512          # 256 KiB, librtlsdr's default buffer


KNOWN_DONGLES = [
    # (manufacturer contains, product contains) -> capabilities
    (("rtl-sdr blog", ""), {"model": "RTL-SDR Blog V3/V4", "bias_tee": True, "tcxo_ppm": 1.0}),
    (("nooelec", "smart"), {"model": "Nooelec NESDR SMArt", "bias_tee": False, "tcxo_ppm": 0.5}),
    (("nooelec", ""), {"model": "Nooelec NESDR", "bias_tee": False, "tcxo_ppm": None}),
]


def dongle_capabilities(strings: dict) -> dict:
    m = (strings.get("manufacturer") or "").lower()
    p = (strings.get("product") or "").lower()
    for (mk, pk), caps in KNOWN_DONGLES:
        if mk in m and pk in p:
            return dict(caps)
    return {"model": strings.get("product") or "unknown RTL2832U", "bias_tee": None, "tcxo_ppm": None}


class Radio:
    def __init__(self, transport: Transport, ppm: float = 0.0):
        self.t = transport
        self.rtl = RTL2832U(transport)
        self.freq = 0.0
        self.rate = 0.0
        self.gain_db: float | None = None
        self.ppm = 0.0
        self.clip_fraction = 0.0           # share of ADC bytes at 0 or 255 in the last read
        self.direct_sampling = 0           # 0 off, 1 I-branch, 2 Q-branch (V3 HF input)
        self.bias_tee = False
        self.digital_agc = False
        self.samples_streamed = 0          # running count from stream(): an exact time base

        self.rtl.init_baseband()
        found = R820T.probe(self.rtl)
        if not found:
            raise RuntimeError("No R820T/R828D tuner answered on I2C")
        addr, is_r828d = found
        self.tuner = R820T(self.rtl, addr, is_r828d=is_r828d)
        self.tuner_name = "R828D" if is_r828d else "R820T"
        self._setup_tuner_path()
        self.tuner.init()
        self.set_sample_rate(DEFAULT_RATE)
        self.tune(100e6)
        self.set_gain(None)
        if ppm:
            self.set_ppm(ppm)

    # ---------------------------------------------------------------- construction
    @classmethod
    def open(cls, serial: str | None = None, index: int = 0, sim: bool = False,
             trace: bool = False, ppm: float = 0.0) -> "Radio":
        t = open_transport(serial=serial, index=index, sim=sim)
        if trace:
            t = TracingTransport(t)
        return cls(t, ppm=ppm)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        try:
            if self.bias_tee:
                self.set_bias_tee(False)
            self.tuner.standby()
            self.rtl.deinit_baseband()
        finally:
            self.t.close()

    @property
    def serial(self) -> str | None:
        return self.t.serial

    def _setup_tuner_path(self) -> None:
        """R82xx output a low IF: I-only ADC, low-IF mode, spectrum inversion."""
        self.rtl.set_zero_if(False)
        self.rtl.set_adc_input(i_only=True, swap_iq=False)
        self.rtl.set_if_freq(self.tuner.int_freq)
        self.rtl.set_spectrum_inversion(True)

    # ---------------------------------------------------------------- tuning
    def tune(self, freq_hz: float) -> None:
        freq_hz = float(freq_hz)
        if self.direct_sampling:
            self.rtl.set_if_freq(int(freq_hz))                    # NCO picks the HF signal
        else:
            self.tuner.set_freq(int(freq_hz))
        self.freq = freq_hz
        self.t.notify("tuned", freq=freq_hz)

    def set_sample_rate(self, rate_hz: float) -> float:
        real = self.rtl.set_sample_rate_regs(rate_hz)
        self.rate = real
        if not self.direct_sampling:
            if_hz = self.tuner.set_bandwidth(int(rate_hz))
            self.rtl.set_if_freq(if_hz)
            if self.freq:
                self.tuner.set_freq(int(self.freq))
        self.rtl.soft_reset()
        self.t.notify("rate", rate=real)
        return real

    def set_ppm(self, ppm: float) -> float:
        """Correct the dongle's crystal error, in ppm (fractions allowed; resolution 0.06 ppm).

        Three things move together, as in librtlsdr's rtlsdr_set_freq_correction: the RTL2832U
        sample-rate correction register, the crystal value the DDC/NCO math uses, and the crystal
        value the R820T PLL plan uses. The current frequency is then re-tuned. `wwv_clock` measures
        the error against WWV's atomic carrier and the runner applies it automatically.
        """
        real = self.rtl.set_ppm(ppm)
        self.tuner.xtal = int(round(TUNER_XTAL_HZ * (1 + real / 1e6)))
        self.ppm = real
        self.t.notify("ppm", ppm=real)
        if self.freq:
            if not self.direct_sampling:
                self.rtl.set_if_freq(self.tuner.int_freq)
            self.tune(self.freq)
        return real

    # ---------------------------------------------------------------- gain
    @staticmethod
    def gains_db() -> list[float]:
        return [g / 10 for g in GAINS_TENTHS_DB]

    def set_gain(self, db: float | None) -> float | None:
        """Manual gain in dB (snapped to the nearest supported step), or None for tuner AGC."""
        if db is None:
            self.tuner.set_gain(None)
            self.gain_db = None
            return None
        nearest = min(GAINS_TENTHS_DB, key=lambda g: abs(g - db * 10))
        self.tuner.set_gain(nearest)
        self.gain_db = nearest / 10
        return self.gain_db

    def set_digital_agc(self, on: bool) -> None:
        self.rtl.set_digital_agc(on)
        self.digital_agc = on

    def set_gain_stages(self, lna: int, mixer: int, vga: int) -> dict:
        """Raw tuner gain codes (0-15 each). See R820T.set_gain_stages."""
        res = self.tuner.set_gain_stages(lna, mixer, vga)
        self.gain_db = res["lna_mixer_db"]
        return res

    def measurement_mode(self, gain_db: float | None = 20.7, stages: dict | None = None) -> dict:
        """Freeze every gain stage so amplitude means something: tuner AGC off (fixed gain or
        explicit stage codes) and RTL2832U digital AGC off. Returns the resulting gain codes."""
        if stages:
            self.set_gain_stages(stages["lna"], stages["mixer"], stages.get("vga", 8))
        else:
            self.set_gain(gain_db if gain_db is not None else 20.7)
        self.set_digital_agc(False)
        return self.tuner.gain_stages()

    def check_stream(self, seconds: float = 2.0, chunk_bytes: int = DEFAULT_CHUNK) -> dict:
        """Switch the demodulator to its counter test pattern and check the USB path drops nothing.

        Run it before anything that needs gapless sampling (grid_meter does). Same idea as
        `rtl_test -t`, built from the register layer.
        """
        self.rtl.set_test_mode(True)
        try:
            self.rtl.reset_buffer()
            total = int(seconds * self.rate * 2)
            got, jumps, lost, nxt = 0, 0, 0, None
            t0 = time.time()
            while got < total:
                buf = self.rtl.read_bulk(chunk_bytes)
                j, l, nxt = self.rtl.check_counter(buf, nxt)
                jumps, lost, got = jumps + j, lost + l, got + len(buf)
            elapsed = time.time() - t0
        finally:
            self.rtl.set_test_mode(False)
            if getattr(self, "digital_agc", False):
                self.rtl.set_digital_agc(True)
        return {"bytes": got, "discontinuities": jumps, "bytes_lost_min": lost,
                "ok": jumps == 0, "throughput_mbps": round(8 * got / max(elapsed, 1e-9) / 1e6, 1)}

    # ---------------------------------------------------------------- hardware features
    def identify(self) -> dict:
        """Who made this dongle and what it can do, from its EEPROM strings (read once)."""
        if getattr(self, "_identity", None) is None:
            try:
                strings = self.rtl.usb_strings()
            except Exception:
                strings = {}
            self._identity = {**strings, **dongle_capabilities(strings)}
        return self._identity

    def set_bias_tee(self, on: bool) -> None:
        """4.5 V on the antenna port (powers active antennas/LNAs). Off unless you need it.
        Refused on dongles known to have no bias tee (Nooelec SMArt v5): GPIO0 might be wired
        to something else there."""
        if on and self.identify().get("bias_tee") is False:
            raise RuntimeError(f"{self.identify().get('model', 'this dongle')} has no bias tee; "
                               "power the antenna/LNA separately")
        self.rtl.set_bias_tee(on)
        self.bias_tee = on

    def set_direct_sampling(self, mode: int) -> None:
        """0 = normal tuner path, 1 = I-branch, 2 = Q-branch (RTL-SDR Blog V3 HF input, <28.8 MHz)."""
        if mode:
            self.tuner.standby()
            self.rtl.set_zero_if(False)
            self.rtl.set_spectrum_inversion(False)
            self.rtl.set_adc_input(i_only=True, swap_iq=(mode == 2))
        else:
            self.tuner.init()
            self._setup_tuner_path()
            self.rtl.set_adc_input(i_only=True, swap_iq=False)
            self.tuner.set_bandwidth(int(self.rate or DEFAULT_RATE))
            self.rtl.set_if_freq(self.tuner.int_freq)
        self.direct_sampling = mode
        if self.freq:
            self.tune(self.freq)

    # ---------------------------------------------------------------- samples
    def read(self, n_samples: int, discard: int = 0) -> np.ndarray:
        """n_samples of complex64 IQ scaled to [-1, 1]. `discard` drops settling samples first."""
        if discard:
            self._read_raw(discard)
        return self._read_raw(n_samples)

    def _read_raw(self, n_samples: int) -> np.ndarray:
        nbytes = 2 * n_samples
        nbytes += (-nbytes) % 512
        self.rtl.reset_buffer()
        buf = bytearray()
        while len(buf) < nbytes:
            buf += self.rtl.read_bulk(min(DEFAULT_CHUNK, nbytes - len(buf)))
        raw = np.frombuffer(bytes(buf[:2 * n_samples]), dtype=np.uint8)
        self.clip_fraction = self._clip(raw)
        u8 = (raw.astype(np.float32) - 127.5) / 127.5
        return (u8[0::2] + 1j * u8[1::2]).astype(np.complex64)

    @staticmethod
    def _clip(raw: np.ndarray) -> float:
        """ADC overload indicator. In direct sampling there is no RF gain stage to turn down, so a
        strong AM broadcaster can rail the 8-bit ADC; apps warn when this passes ~1e-3."""
        if not len(raw):
            return 0.0
        return float(np.count_nonzero((raw == 0) | (raw == 255))) / len(raw)

    def stream(self, chunk_samples: int = DEFAULT_CHUNK // 2) -> Iterator[np.ndarray]:
        """Endless generator of back-to-back IQ chunks (one buffer reset, then continuous reads).

        `samples_streamed` counts every sample delivered since the stream started, so
        sample_index / rate is a time base as good as the dongle's crystal. Keep per-chunk
        processing faster than real time, or the device FIFO overflows between reads.
        """
        self.rtl.reset_buffer()
        self.samples_streamed = 0
        nbytes = 2 * chunk_samples
        nbytes += (-nbytes) % 512
        while True:
            raw = np.frombuffer(self.rtl.read_bulk(nbytes), dtype=np.uint8)
            self.clip_fraction = self._clip(raw)
            u8 = (raw.astype(np.float32) - 127.5) / 127.5
            iq = (u8[0::2] + 1j * u8[1::2]).astype(np.complex64)
            self.samples_streamed += len(iq)
            yield iq

    def capture(self, seconds: float, discard_s: float = 0.05) -> np.ndarray:
        return self.read(int(seconds * self.rate), discard=int(discard_s * self.rate))

    def capture_to_file(self, path, seconds: float, fmt: str = "cu8") -> int:
        """Record raw IQ. fmt 'cu8' = RTL native unsigned bytes, 'cs8' = signed (GNSS-SDR 'ibyte')."""
        total = int(seconds * self.rate)
        written = 0
        with open(path, "wb") as f:
            self.rtl.reset_buffer()
            while written < total:
                n = min(DEFAULT_CHUNK // 2, total - written)
                nbytes = 2 * n + ((-2 * n) % 512)
                raw = np.frombuffer(self.rtl.read_bulk(nbytes)[:2 * n], dtype=np.uint8)
                if fmt == "cs8":
                    raw = (raw.astype(np.int16) - 128).astype(np.int8)
                f.write(raw.tobytes())
                written += n
        return written

    # ---------------------------------------------------------------- spectrum
    def power_spectrum(self, n_fft: int = 1024, n_avg: int = 16) -> tuple[np.ndarray, np.ndarray]:
        """Averaged spectrum around the current frequency: (absolute Hz, dBFS)."""
        x = self.read(n_fft * n_avg, discard=n_fft * 4)
        win = np.hanning(n_fft).astype(np.float32)
        frames = x[: n_fft * n_avg].reshape(n_avg, n_fft) * win
        p = np.mean(np.abs(np.fft.fftshift(np.fft.fft(frames, axis=1), axes=1)) ** 2, axis=0)
        p /= (np.sum(win) ** 2)
        f = self.freq + np.fft.fftshift(np.fft.fftfreq(n_fft, 1 / self.rate))
        return f, 10 * np.log10(p + 1e-20)

    def sweep(self, start_hz: float, stop_hz: float, bin_hz: float = 10_000,
              n_avg: int = 8, keep: float = 0.75) -> tuple[np.ndarray, np.ndarray]:
        """Hop across a band and stitch the middle `keep` fraction of each hop (rtl_power-style)."""
        n_fft = int(2 ** np.ceil(np.log2(self.rate / bin_hz)))
        span = self.rate * keep
        freqs, power = [], []
        center = start_hz + span / 2
        while center - span / 2 < stop_hz:
            self.tune(center)
            f, p = self.power_spectrum(n_fft, n_avg)
            m = np.abs(f - center) <= span / 2
            freqs.append(f[m]); power.append(p[m])
            center += span
        f, p = np.concatenate(freqs), np.concatenate(power)
        m = (f >= start_hz) & (f <= stop_hz)
        return f[m], p[m]

    # ---------------------------------------------------------------- introspection
    def status(self) -> dict:
        return {"serial": self.serial, "tuner": self.tuner_name, "freq_hz": self.freq,
                "rate_hz": self.rate, "gain_db": self.gain_db, "ppm": self.ppm,
                "direct_sampling": self.direct_sampling, "bias_tee": self.bias_tee,
                "digital_agc": self.digital_agc, "gain_stages": self.tuner.gain_stages(),
                "tuner_if_hz": self.tuner.int_freq, "clip_fraction": self.clip_fraction,
                "xtal_corrected_hz": self.rtl.xtal_corrected, "pll_locked": self.tuner.has_lock,
                "filter_cal_code": self.tuner.fil_cal_code}


def sleep_settle(seconds: float = 0.02) -> None:
    time.sleep(seconds)

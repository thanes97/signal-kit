import numpy as np
import pytest

from signalkit.dsp import am_demod, fm_demod, segments_above
from signalkit.dsp import gps, same, wavelets


@pytest.mark.parametrize("name", list(wavelets.FILTERS))
def test_filters_are_orthonormal(name):
    h = wavelets.FILTERS[name]
    assert abs(h.sum() - np.sqrt(2)) < 1e-9 and abs((h ** 2).sum() - 1) < 1e-9


@pytest.mark.parametrize("name", list(wavelets.FILTERS))
def test_dwt_perfect_reconstruction(name):
    x = np.random.default_rng(0).normal(size=1000)
    rec = wavelets.waverec(wavelets.wavedec(x, name, 4), name)[:1000]
    assert np.allclose(rec, x, atol=1e-9)


def test_denoise_recovers_a_burst():
    rng = np.random.default_rng(1)
    clean = np.zeros(4096)
    clean[2000:2100] = 5.0
    noisy = clean + rng.normal(0, 1, 4096)
    den = wavelets.denoise(noisy, "haar")
    assert np.mean((den - clean) ** 2) < 0.5 * np.mean((noisy - clean) ** 2)


def test_scale_energies_separate_fast_and_slow():
    t = np.arange(4096)
    fast = np.sign(np.sin(2 * np.pi * t / 4))           # changes every 2 samples
    slow = np.sin(2 * np.pi * t / 1024)
    assert np.argmax(wavelets.scale_energies(fast, "haar")) == 0
    assert np.argmax(wavelets.scale_energies(slow, "haar")) >= 5


def test_cwt_peaks_at_tone_frequency():
    fs = 1000
    x = np.sin(2 * np.pi * 50 * np.arange(2000) / fs)
    freqs = np.geomspace(5, 200, 40)
    S = wavelets.cwt_morlet(x, fs, freqs)
    assert abs(freqs[np.argmax(S[:, 1000])] - 50) < 8


def test_demodulators():
    fs = 48_000
    t = np.arange(4800) / fs
    fm = np.exp(1j * 2 * np.pi * 1000 * t)
    assert abs(np.median(fm_demod(fm)) * fs / (2 * np.pi) - 1000) < 1
    am = (1 + 0.5 * np.sin(2 * np.pi * 400 * t)) * np.exp(1j * 0.3)
    assert np.corrcoef(am_demod(am), np.sin(2 * np.pi * 400 * t))[0, 1] > 0.99


def test_segments_above():
    m = np.array([0, 1, 1, 0, 0, 1, 0, 1, 1, 1])
    assert segments_above(m) == [(1, 3), (5, 6), (7, 10)]
    assert segments_above(m, min_len=2, max_gap=1) == [(1, 3), (5, 10)]


def test_same_roundtrip_with_noise():
    hdr = "ZCZC-WXR-TOR-041051-041067+0030-3401912-KPQR/NWS-"
    fs = 22050
    audio = np.concatenate([np.zeros(2000), same.encode(hdr, fs), np.zeros(2000)])
    audio = audio + np.random.default_rng(2).normal(0, 0.3, len(audio))
    msgs = same.decode(audio, fs)
    assert any(m.raw == hdr for m in msgs)
    m = next(m for m in msgs if m.raw == hdr)
    assert m.event_name == "Tornado Warning" and m.locations == ["041051", "041067"]


@pytest.mark.parametrize("prn,octal", [(1, "1440"), (2, "1620"), (3, "1710"), (4, "1744")])
def test_ca_code_first_chips(prn, octal):
    first10 = "".join(map(str, gps.ca_code(prn)[:10]))
    assert first10 == f"{int(octal, 8):010b}"


def test_gps_acquisition_finds_synthetic_satellite():
    fs = 2.048e6
    n = int(fs * 0.01)
    t = np.arange(n) / fs
    rng = np.random.default_rng(3)
    code = gps.sampled_code(7, fs, n + 500)[500:]           # code phase offset
    sig = 0.05 * code * np.exp(2j * np.pi * 2500 * t)
    iq = sig + (rng.normal(0, 1, n) + 1j * rng.normal(0, 1, n)) * 0.5
    res = {a.prn: a for a in gps.acquire(iq, fs, prns=[7, 12], n_ms=10)}
    assert res[7].detected and abs(res[7].doppler_hz - 2500) <= 500
    assert not res[12].detected

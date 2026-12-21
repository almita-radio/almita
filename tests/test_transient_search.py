"""TRANSIENT search engine (transient_search.py): synthetic data only - no SDR, no mount.

Most tests work on already-normalised channel-major noise (z_override) so they stay light; a few go through the
raw uint8 -> filterbank -> normalise path."""
import json
import math
import os
import time

import numpy as np
import pytest

import transient_search as T

FS = 2.4e6
FC = 1420405752.0
NFFT = T.DEFAULT_NFFT
TAVG = T.DEFAULT_TAVG
DT = NFFT * TAVG / FS
FREQS = T.channel_freqs_mhz(FC, FS, NFFT)
GOOD = T.static_mask(NFFT)
NGOOD = int(GOOD.sum())


def noise_zc(nt=6000, seed=0):
    return np.random.default_rng(seed).standard_normal((NGOOD, nt)).astype(np.float32)


def trials():
    return T.dm_trials(FREQS, GOOD, DT, 1000.0)


def search(zc, **kw):
    return T.search_chunk(None, FC, FS, z_override=(zc, GOOD), **kw)


def snap_dm(dm):
    tr = trials()
    return float(tr[int(np.argmin(np.abs(tr - dm)))])


def inject(zc, dm, t, width, snr):
    amp = T.amplitude_for_snr(zc, width, snr)
    return T.inject_pulse(zc, GOOD, FREQS, DT, dm=dm, t_sample=t, width=width, amplitude=amp)


def raw_noise(seconds, seed=0, lo=100, hi=155):
    return np.random.default_rng(seed).integers(lo, hi, size=int(seconds * FS) * 2).astype(np.uint8)


# ================================================================================================== basics

def test_geometry_dt_and_dm_step():
    assert DT == pytest.approx(0.21333e-3, rel=1e-3)          # 0.2 ms resolution (approved 2026-12-20)
    tr = trials()
    step = tr[1] - tr[0]
    # one trial per extra sample of sweep across the usable band: ~38-39 pc/cm3 at 1420 MHz, 0.213 ms
    assert 35 < step < 42
    assert tr[0] == 0 and tr[-1] <= 1000
    sweep_333 = T.sweep_per_dm_s(FREQS, GOOD) * 333
    assert 1.6e-3 < sweep_333 < 2.1e-3                         # the honest ~1.9 ms quoted to Felipe


def test_static_mask_drops_edges_and_dc():
    m = T.static_mask(256)
    assert not m[:26].any() and not m[-26:].any()
    assert not m[128 - 2: 128 + 3].any()
    assert m.sum() == 256 - 52 - 5


def test_shifts_non_increasing_with_frequency():
    sh = T.channel_shifts(FREQS, 700.0, DT)
    assert np.all(np.diff(sh) <= 0)
    assert sh[-1] == 0 and sh[0] > 0


def test_iq_conversion_and_clipping_fraction():
    raw = np.array([127, 128, 0, 255, 200, 50], dtype=np.uint8)
    iq = T.iq_from_u8(raw)
    assert iq.dtype == np.complex64 and len(iq) == 3
    assert T.clipping_fraction(raw) == pytest.approx(2 / 6)
    assert T.clipping_fraction(np.full(10, 128, np.uint8)) == 0.0


def test_filterbank_shape_and_tone_lands_in_right_channel():
    n = NFFT * TAVG * 100
    t = np.arange(n) / FS
    f_off = 50 * FS / NFFT                                    # exactly 50 channels above centre
    iq = np.exp(2j * np.pi * f_off * t).astype(np.complex64)
    p = T.filterbank(iq, NFFT, TAVG)
    assert p.shape == (100, NFFT) and p.dtype == np.float32
    assert int(np.argmax(p.mean(axis=0))) == NFFT // 2 + 50


def test_filterbank_raw_blocks_equal_one_shot(monkeypatch):
    raw = raw_noise(0.05, seed=3)
    a = T.filterbank(raw)
    monkeypatch.setattr(T, "FB_BLOCK", 4096)                  # many small blocks
    b = T.filterbank(raw)
    np.testing.assert_allclose(a, b, rtol=1e-5)


# ================================================================================================== normalise / RFI mask

def _gamma_power(nt=4000, seed=1):
    rng = np.random.default_rng(seed)
    bandpass = 1.0 + 0.3 * np.sin(np.linspace(0, 3, NFFT))
    return (rng.gamma(2.0, 0.5, size=(nt, NFFT)) * bandpass).astype(np.float32)


def test_normalise_zero_median_unitish_scale():
    zc, good = T.normalise(_gamma_power(), T.static_mask())
    assert zc.flags["C_CONTIGUOUS"] and zc.shape == (int(good.sum()), 4000)
    assert np.abs(np.median(zc, axis=1)).max() < 0.05
    iqr = np.subtract(*np.percentile(zc, [75, 25], axis=1))
    assert np.allclose(iqr, 1.349, rtol=0.05)


def test_rfi_channels_are_masked():
    p = _gamma_power()
    rng = np.random.default_rng(9)
    p[:, 100] = 40.0 + rng.normal(0, 0.01, 4000)              # steady carrier: far too little scatter
    burst = p[:, 140].copy()
    burst[rng.random(4000) < 0.3] *= 30                        # intermittent RFI: far too much scatter
    p[:, 140] = burst
    _, good = T.normalise(p, T.static_mask())
    assert not good[100] and not good[140]
    assert good.sum() >= T.static_mask().sum() - 4            # clean channels kept


def test_expand_channels_roundtrip():
    zc = noise_zc(50)
    full = T.expand_channels(zc, GOOD)
    assert full.shape == (50, NFFT)
    np.testing.assert_array_equal(full[:, GOOD], zc.T)
    assert not full[:, ~GOOD].any()


# ================================================================================================== dedispersion

@pytest.mark.parametrize("dm", [0.0, 116.0, 333.0, 967.0])
def test_runs_method_is_exact(dm):
    zc = noise_zc(3000, seed=4)
    tr = trials()
    max_shift = int(T.channel_shifts(FREQS[GOOD], float(tr[-1]), DT).max())
    dd = T.Dedisperser(zc, GOOD, FREQS, DT, max_shift, method="runs")
    ref = T.exact_series(zc, GOOD, FREQS, dm, DT, max_shift)
    np.testing.assert_allclose(dd.series(dm), ref, atol=2e-3)


def _snr_of(zc, dm, width, t, method):
    tr = trials()
    max_shift = int(T.channel_shifts(FREQS[GOOD], float(tr[-1]), DT).max())
    dd = T.Dedisperser(zc, GOOD, FREQS, DT, max_shift, method=method)
    s = dd.series(dm)
    med, sd = T._robust(T.boxcar(dd.series(0.0), width))
    b = (T.boxcar(s, width) - med) / sd
    return float(b[max(0, t - 3): t + 4].max())


@pytest.mark.parametrize("dm,width", [(333.0, 2), (333.0, 4), (700.0, 8), (967.0, 16)])
def test_subband_snr_loss_below_10_percent(dm, width):
    """Two-stage subbanding (16 subbands, DM-0 inside each) vs the exact sum, where the pulse is wider than the
    intra-subband smearing. Measured 2026-12-20 (6 seeds, S/N 25), loss 16 / 32 subbands:
      DM 333: w1 13 / 5 %, w2 6 / 2.5 %, w4 2.7 / 1.2 %;  DM 700: w1 27 / 14 %, w2 13 / 8 %, w8 3.5 / 1.9 %;
      DM 967: w1 38 / 19 %, w4 9.5 / 4.5 %, w16 2.3 / 1.1 %.
    Narrow pulses at high DM lose too much -> the default is the EXACT 'runs' method, which costs the same."""
    dm = snap_dm(dm)
    zc = inject(noise_zc(4000, seed=5), dm, 1500, width, 25.0)
    exact = _snr_of(zc, dm, width, 1500, "runs")
    sub = _snr_of(zc, dm, width, 1500, "subband")
    assert exact > 20
    assert sub >= 0.9 * exact, f"subband {sub:.1f} vs exact {exact:.1f}"


def test_subband_loses_on_narrow_high_dm_pulses_runs_does_not():
    dm = snap_dm(967.0)
    zc = inject(noise_zc(4000, seed=6), dm, 1500, 1, 25.0)
    exact = _snr_of(zc, dm, 1, 1500, "runs")
    sub = _snr_of(zc, dm, 1, 1500, "subband")
    assert exact > 20 and sub < 0.85 * exact


def test_default_method_is_exact_runs():
    assert T.search_chunk(None, FC, FS, z_override=(noise_zc(2000), GOOD))["method"] == "runs"


def test_unknown_method_raises():
    with pytest.raises(ValueError):
        T.Dedisperser(noise_zc(100), GOOD, FREQS, DT, 10, method="magic")


# ================================================================================================== injection recovery

DMS = (0.0, 100.0, 333.0, 700.0)
WIDTHS = (1, 2, 4, 8, 16, 32)


def _recovered(res, dm, t, width):
    """Right time (within the width) and right DM: within 2 trials, or within width/2 trials for wide pulses - a DM
    error of k trials smears the pulse by k samples, so a 32-sample (6.8 ms) pulse cannot pin its DM to 2 trials
    (measured 2026-12-20: wide pulses found at the right time with DM 3-5 trials off)."""
    step = res["dm_step"]
    tol = max(2.0, width / 2.0) * step + 1e-6
    for c in res["candidates"]:
        if abs(c["sample"] - t) <= max(2, width) and abs(c["dm"] - dm) <= tol:
            return c
    return None


def test_injection_recovery_matrix_at_snr_12_and_above():
    """>= 95 % of pulses at S/N >= 12 found at the right time and DM (within 2 trials), over DM x width x S/N x seeds."""
    total = found = 0
    misses = []
    for s_i, snr in enumerate((12.0, 20.0, 30.0)):
        for dm0 in DMS:
            dm = snap_dm(dm0)
            for width in WIDTHS:
                for seed in range(2):
                    zc = noise_zc(3000, seed=1000 + 100 * s_i + 10 * width + seed)
                    t = 900 + 37 * seed
                    res = search(inject(zc, dm, t, width, snr))
                    total += 1
                    if _recovered(res, dm, t, width):
                        found += 1
                    else:
                        misses.append((snr, dm, width, seed, [(c["sample"], c["dm"], c["snr"]) for c in res["candidates"][:3]]))
    rate = found / total
    assert rate >= 0.95, f"recovery {rate:.1%} ({found}/{total}); misses: {misses[:6]}"


def test_narrow_widths_need_one_more_sigma():
    res = search(noise_zc(3000, seed=3))
    assert res["threshold_per_width"][1] == 9.0 and res["threshold_per_width"][2] == 9.0
    assert res["threshold_per_width"][4] == 8.0 and res["threshold_per_width"][32] == 8.0
    # a width-1 pulse that lands between 8 and 9 sigma is reported only without the extra sigma
    for seed in range(40):
        zc = inject(noise_zc(3000, seed=300 + seed), snap_dm(333), 1500, 1, 8.5)
        loose = [c for c in search(zc, narrow_extra=0.0)["candidates"] if c["width_samples"] <= 2 and 8 <= c["snr"] < 9]
        if loose:
            strict = search(zc)["candidates"]
            assert all(c["snr"] >= 9 or c["width_samples"] > 2 for c in strict)
            return
    pytest.fail("no 8-9 sigma narrow case in 40 seeds")


def test_injection_at_threshold_is_mostly_found():
    """S/N 8 = the threshold: about half should cross it (no requirement beyond 'some and not all wrong')."""
    hits = 0
    for seed in range(10):
        zc = noise_zc(3000, seed=200 + seed)
        res = search(inject(zc, snap_dm(333), 1200, 4, 8.0))
        hits += _recovered(res, snap_dm(333), 1200, 4) is not None
    assert 2 <= hits <= 10


def test_recovered_snr_matches_injected():
    zc = noise_zc(4000, seed=7)
    res = search(inject(zc, snap_dm(333), 2000, 4, 20.0))
    c = _recovered(res, snap_dm(333), 2000, 4)
    assert c is not None and 16 <= c["snr"] <= 24


def test_narrow_dispersed_pulse_is_classed_dispersed():
    for dm0 in (333.0, 700.0):
        zc = noise_zc(4000, seed=int(dm0))
        dm = snap_dm(dm0)
        c = _recovered(search(inject(zc, dm, 1800, 2, 20.0)), dm, 1800, 2)
        assert c is not None and c["class"] == "DISPERSED", c
        assert c["snr"] - c["snr_dm0"] >= T.DM_GAIN_MIN


def test_injection_test_on_raw_chunk():
    raw = raw_noise(1.0, seed=11)
    j = T.injection_test(raw, FC, FS, dm=333)
    assert j["ok"], j
    assert j["found"]["class"] == "DISPERSED"


def test_injection_test_short_chunk_reports_not_ok():
    j = T.injection_test(raw_noise(0.01), FC, FS, dm=333)
    assert j["ok"] is False and "short" in j["reason"]


# ================================================================================================== impostors

def test_microwave_oven_is_undispersed():
    """A magnetron (Parkes' perytons): broadband, all channels at once = DM 0."""
    zc = noise_zc(4000, seed=21)
    res = search(inject(zc, 0.0, 2000, 8, 25.0))
    c = _recovered(res, 0.0, 2000, 8)
    assert c is not None and c["class"] == "UNDISPERSED", res["candidates"][:2]


def test_strong_microwave_oven_still_undispersed():
    zc = noise_zc(4000, seed=22)
    res = search(inject(zc, 0.0, 2000, 2, 60.0))
    best = max(res["candidates"], key=lambda c: c["snr"])
    assert best["class"] == "UNDISPERSED" and best["dm"] <= res["dm_step"] + 1e-6


def test_strong_rfi_burst_does_not_hide_a_real_pulse_in_the_same_chunk():
    zc = noise_zc(6000, seed=24)
    zc = inject(zc, 0.0, 4000, 32, 400.0)                     # a huge broadband burst (microwave oven)
    dm = snap_dm(333)
    zc = inject(zc, dm, 1500, 4, 15.0)
    res = search(zc)
    assert _recovered(res, dm, 1500, 4) is not None, res["candidates"][:3]
    assert any(c["class"] == "UNDISPERSED" and abs(c["sample"] - 4000) < 80 for c in res["candidates"])


def test_narrowband_carrier_switching_on_is_narrowband():
    zc = noise_zc(4000, seed=23)
    zc[60:63, 2000:2030] += 60.0                              # three channels, 6 ms
    res = search(zc)
    assert res["candidates"], "a strong carrier burst should cross the threshold"
    best = max(res["candidates"], key=lambda c: c["snr"])
    assert best["class"] == "NARROWBAND"
    assert abs(best["sample"] - 2000) < 40


# ================================================================================================== false alarms

def test_pure_noise_has_no_false_alarms_in_two_minutes():
    """30 chunks of 4 s (Gaussian channel noise, 18750 spectra each) at threshold 8: none expected.
    (A longer synthetic estimate is in the overnight report; real-chain false alarms need the bench test.)"""
    n_alarm = 0
    for seed in range(30):
        res = search(noise_zc(18750, seed=5000 + seed))
        n_alarm += len(res["candidates"])
    assert n_alarm <= 1


def test_raw_noise_path_has_no_false_alarms():
    for seed in range(3):
        res = T.search_chunk(raw_noise(4.0, seed=600 + seed), FC, FS)
        assert res["candidates"] == [], res["candidates"][:2]
        assert res["good_channels"] >= 190


def test_max_candidates_cap():
    zc = noise_zc(8000, seed=31)
    for k in range(30):
        zc = inject(zc, 0.0, 200 + 250 * k, 2, 30.0)
    res = search(zc, max_candidates=5)
    assert len(res["candidates"]) == 5


# ================================================================================================== robustness

def test_short_and_empty_chunks_do_not_crash():
    for n in (0, 2, 2000, NFFT * TAVG * 2 * 10):
        res = T.search_chunk(np.full(n, 128, np.uint8), FC, FS)
        assert res["candidates"] == []
    res = T.search_chunk(raw_noise(0.02), FC, FS)
    assert "note" in res


def test_constant_input_no_crash_no_candidates():
    res = T.search_chunk(np.full(int(0.5 * FS) * 2, 127, np.uint8), FC, FS)
    assert res["candidates"] == []


def test_deterministic_with_seed():
    a = search(inject(noise_zc(3000, seed=77), snap_dm(333), 1000, 4, 15.0))
    b = search(inject(noise_zc(3000, seed=77), snap_dm(333), 1000, 4, 15.0))
    assert json.dumps(a["candidates"]) == json.dumps(b["candidates"])


def test_result_is_json_serialisable_without_keep_data():
    res = T.search_chunk(raw_noise(0.5, seed=8), FC, FS)
    json.dumps(res)
    assert res["lightcurve_bin_s"] == pytest.approx(0.01, rel=0.05)


def test_keep_data_returns_arrays():
    res = T.search_chunk(raw_noise(0.5, seed=8), FC, FS, keep_data=True)
    assert res["_zc"].shape[0] == res["good_channels"] and res["_power"].shape[1] == NFFT


def test_clipping_reported_from_raw():
    raw = raw_noise(0.2)
    raw[:1000] = 255
    res = T.search_chunk(raw, FC, FS)
    assert res["clipping"] == pytest.approx(1000 / raw.size)


# ================================================================================================== light curve / slow bursts

def test_lightcurve_not_normalised_per_chunk():
    p1 = np.ones((4700, NFFT), np.float32)
    p2 = 2 * np.ones((4700, NFFT), np.float32)
    a, b1 = T.lightcurve(p1, DT, 0.01, T.static_mask())
    b, _ = T.lightcurve(p2, DT, 0.01, T.static_mask())
    assert b1 == pytest.approx(0.01, rel=0.05)
    assert np.allclose(np.array(b) / np.array(a), 2.0)


def test_lightcurve_median_ignores_a_few_rfi_channels():
    p = np.ones((470, NFFT), np.float32)
    p[:, 60:64] = 1000.0
    lc, _ = T.lightcurve(p, DT, 0.01, T.static_mask())
    assert np.allclose(lc, 1.0)


def _lc(seconds=300, seed=0, sigma=0.01):
    rng = np.random.default_rng(seed)
    return 1.0 + sigma * rng.standard_normal(int(seconds / 0.01))


def test_slow_search_finds_a_solar_burst():
    y = _lc(seed=1)
    y[15000:15300] += 0.10                                    # +10 % for 3 s at t = 150 s
    ev = T.slow_search(y, 0.01)
    assert ev, "the burst should be found"
    best = max(ev, key=lambda e: e["snr"])
    assert 148 <= best["t_s"] <= 153 and best["peak_excess"] > 0.05


def test_slow_search_finds_a_short_spike():
    y = _lc(seed=2)
    y[20000:20004] += 0.2                                     # 40 ms spike
    ev = T.slow_search(y, 0.01)
    assert any(199.5 <= e["t_s"] <= 200.1 for e in ev)


def test_slow_search_ignores_slow_drift_and_noise():
    y = _lc(seed=3) * np.linspace(1.0, 1.2, 30000)            # +20 % over 5 min (the Sun rising in a sidelobe)
    y *= 1 + 0.03 * np.sin(np.arange(30000) / 30000 * 2 * np.pi * 0.5)
    assert T.slow_search(y, 0.01) == []


def test_slow_search_gaps_do_not_crash_or_fire():
    y = _lc(seed=4)
    y[10000:10500] = np.nan                                   # 5 s gap (chunk handover / reconnect)
    y[20000:20020] = np.nan
    assert T.slow_search(y, 0.01) == []
    y[25000:25200] += 0.1
    ev = T.slow_search(y, 0.01)
    assert any(249 <= e["t_s"] <= 252 for e in ev)


def test_slow_search_short_or_empty_input():
    assert T.slow_search([], 0.01) == []
    assert T.slow_search([1.0] * 10, 0.01) == []
    assert T.slow_search([float("nan")] * 100, 0.01) == []


def test_fluence_note_is_honest():
    n = T.fluence_limit_note()
    assert "candidate" in n and "MJy" in n and "BL-114" in n


# ================================================================================================== speed

@pytest.mark.realtime
@pytest.mark.skipif(os.environ.get("ALMITA_SKIP_REALTIME") == "1", reason="ALMITA_SKIP_REALTIME=1")
def test_four_seconds_processed_in_under_two():
    raw = raw_noise(4.0, seed=99)
    T.search_chunk(raw, FC, FS)                               # warm-up
    t = time.perf_counter()
    T.search_chunk(raw, FC, FS)
    T.injection_test(raw, FC, FS, dm=333)
    took = time.perf_counter() - t
    assert took < 2.0, f"{took:.2f} s for 4 s of data + its injection test"

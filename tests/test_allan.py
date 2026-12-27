"""BL-113 Allan analysis: the mathematics against signals whose answer is known, and the run-directory analysis."""
import csv
import json

import numpy as np
import pytest

import allan
import allan_logger


def naive_oadev(y, m):
    """Textbook overlapping Allan deviation, written the slow way."""
    n = len(y)
    avgs = np.array([y[i:i + m].mean() for i in range(n - m + 1)])
    d = avgs[m:] - avgs[:-m]
    return np.sqrt(0.5 * np.mean(d ** 2))


def test_overlapping_adev_matches_textbook():
    y = np.random.default_rng(1).normal(size=200)
    ms = [1, 2, 5, 13, 40]
    fast, terms = allan.overlapping_adev(y, ms)
    for k, m in enumerate(ms):
        assert fast[k] == pytest.approx(naive_oadev(y, m), rel=1e-9)
        assert terms[k] == 200 - 2 * m + 1


def test_white_noise_falls_as_inverse_sqrt_tau_and_has_no_allan_time():
    rng = np.random.default_rng(2)
    y = 1 + 0.01 * rng.normal(size=20000)
    ms = allan.tau_factors(len(y))
    adev, _ = allan.overlapping_adev(y, ms)
    slope = np.polyfit(np.log(ms), np.log(adev), 1)[0]
    assert slope == pytest.approx(-0.5, abs=0.05)
    assert adev[0] == pytest.approx(0.01, rel=0.05)
    c = allan.characterise(ms * 1.0, adev, len(y))
    assert c["allan_time_is_lower_bound"] is True       # never rises beyond its error: only a lower bound
    assert c["white_limit_is_lower_bound"] is True


def test_white_plus_linear_drift_minimum_where_theory_says():
    # AVAR = s^2/m (white) + (d m)^2 / 2 (linear drift d per sample) -> minimum at m = (s^2 / d^2)^(1/3)
    rng = np.random.default_rng(3)
    n, s, d = 40000, 0.01, 2e-6
    y = 1 + s * rng.normal(size=n) + d * np.arange(n)
    ms = allan.tau_factors(n, points=60)
    adev, _ = allan.overlapping_adev(y, ms)
    c = allan.characterise(ms * 1.0, adev, n)
    expected = (s ** 2 / d ** 2) ** (1 / 3)
    assert c["allan_time_is_lower_bound"] is False
    assert expected / 1.6 < c["allan_time_s"] < expected * 1.6
    # at the minimum the drift variance is HALF the white one; it equals it later, at 2^(1/3) x the Allan time
    assert 1.0 < c["white_limit_s"] / c["allan_time_s"] < 1.6


def test_random_walk_rises():
    y = 1 + 1e-3 * np.cumsum(np.random.default_rng(4).normal(size=5000))
    ms = allan.tau_factors(len(y))
    adev, _ = allan.overlapping_adev(y, ms)
    assert np.polyfit(np.log(ms), np.log(adev), 1)[0] == pytest.approx(0.5, abs=0.1)


def test_block_spectrum_finds_a_tone_and_counts_clipping():
    fs, nfft, f_tone = 2.4e6, 1024, 300e3
    t = np.arange(int(fs * 0.05)) / fs
    z = 40 * np.exp(2j * np.pi * f_tone * t)
    raw = np.empty(2 * len(z), np.uint8)
    raw[0::2] = np.clip(np.round(127.4 + z.real), 0, 255)
    raw[1::2] = np.clip(np.round(127.4 + z.imag), 0, 255)
    r = allan_logger.block_spectrum(raw, nfft)
    k = int(np.argmax(r["spectrum"]))
    assert (k - nfft / 2) * fs / nfft == pytest.approx(f_tone, abs=fs / nfft)
    assert r["clipping_fraction"] == 0.0
    raw[:100] = 255
    assert allan_logger.block_spectrum(raw, nfft)["clipping_fraction"] > 0


def write_synthetic_run(d, n=1200, nfft=256, gain_walk=3e-3, bad_row=None, seed=5):
    """A run whose spectrum is white noise times a COMMON gain random walk: total power drifts, the spectral ratio
    (line / reference) must not (the common gain cancels)."""
    rng = np.random.default_rng(seed)
    d.mkdir(parents=True)
    meta = {"schema": "almita.allan_run.v1", "label": "synthetic", "center_frequency_hz": 1420405752,
            "sample_rate_hz": 2400000, "spectrum_nfft": nfft, "block_seconds": 1.0}
    (d / "run.json").write_text(json.dumps(meta))
    gain = np.exp(gain_walk * np.cumsum(rng.normal(size=n)))
    spectra = (1 + 0.05 * rng.normal(size=(n, nfft))) * gain[:, None]
    if bad_row is not None:
        spectra[bad_row] = np.nan
    spectra.astype("<f4").tofile(d / "spectra.f32")
    with open(d / "rows.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=allan_logger.ROW_FIELDS)
        w.writeheader()
        for i in range(n):
            w.writerow({"index": i + 1, "utc": f"2026-12-26T00:{i // 60 % 60:02d}:{i % 60:02d}.000Z",
                        "t_start_unix": f"{1798243200 + i:.4f}", "duration_s": 1.0, "dropped_s": 0.002,
                        "status": "OK" if i != bad_row else "FAILED"})
    return d


def test_analyse_common_gain_drift_hurts_total_power_not_the_spectral_ratio(tmp_path):
    d = write_synthetic_run(tmp_path / "run")
    rep = allan.analyse(d, temperature_dir=None, plot=False)
    tot, spec = rep["series"]["total_power"], rep["series"]["spectral_line_over_ref"]
    assert tot["allan_time_is_lower_bound"] is False
    assert spec["adev"][-1] < tot["adev"][-1] / 3        # the common gain walk cancels in the ratio
    assert rep["timing"]["tau0_s"] == pytest.approx(1.0)
    assert rep["timing"]["dead_time_fraction"] == pytest.approx(0.002, abs=1e-4)
    assert len([k for k in rep["series"] if k.startswith("subband_")]) == allan.N_SUBBANDS
    assert rep["per_channel"]["channels"] > 0 and rep["per_channel"]["allan_time_s_percentiles"]
    assert json.loads((d / allan.REPORT_NAME).read_text())["summary"]["total_power"]["allan_time_s"] == tot["allan_time_s"]


def test_analyse_uses_only_the_longest_good_stretch(tmp_path):
    d = write_synthetic_run(tmp_path / "run", n=600, bad_row=200)
    rep = allan.analyse(d, temperature_dir=None, plot=False)
    assert rep["rows_used"] == 399 and rep["rows_used_range"] == [201, 600]


def test_analyse_refuses_a_too_short_run(tmp_path):
    d = write_synthetic_run(tmp_path / "run", n=10)
    rep = allan.analyse(d, temperature_dir=None, plot=False)
    assert "error" in rep


def test_temperature_correlation_reads_the_logger_files(tmp_path):
    d = write_synthetic_run(tmp_path / "run", n=600, gain_walk=0)
    logs = tmp_path / "temps"
    logs.mkdir()
    with open(logs / "20261226.jsonl", "w") as fh:
        for k in range(12):
            fh.write(json.dumps({"utc": f"2026-12-26T00:{k:02d}:00+00:00",
                                 "readings": {"lna": {"c": 20 + k}, "sdr": {"c": 30.0}}}) + "\n")
    rep = allan.analyse(d, temperature_dir=logs, plot=False)
    corr = rep["temperature"]["correlation_with_total_power_db"]
    assert "slope_db_per_c" in corr["lna"] and "barely moved" in corr["sdr"]["note"]


def test_the_logger_is_known_as_an_sdr_user():
    import sdr_audio
    import transit_logger
    assert "allan_logger.py" in transit_logger.SDR_PROCESSES
    assert "allan_logger.py" in sdr_audio.OTHER_SAMPLERS


def test_busy_check_ignores_this_process_and_its_launchers():
    import os
    import transit_logger
    mine = transit_logger._self_and_ancestors()
    assert os.getpid() in mine and os.getppid() in mine and 1 not in mine

"""survey_readings: a tile's reading follows the window it was tuned to (operator 2026-12-24)."""
import json

import h5py
import numpy as np

import survey_readings as sr


def _point(tmp_path, window_topo, shift_kms=10.0):
    f = sr.F_REST * (1 - np.linspace(60, 240, 400) / sr.C_KMS)            # topocentric +60..+240 km/s
    v_topo = sr.C_KMS * (sr.F_REST - f) / sr.F_REST
    v_lsrk = v_topo + shift_kms
    y = np.exp(-0.5 * ((v_lsrk - 150.0) / 15.0) ** 2) * 0.02               # a 2 % SMC-like line at +150 LSRK
    d = tmp_path / "points" / "3"
    d.mkdir(parents=True)
    with h5py.File(d / "master_spectrum.h5", "w") as h:
        h["frequency_hz"], h["velocity_lsrk_m_s"] = f, v_lsrk * 1e3
        h["relative_intensity"], h["mask"] = y, np.zeros(f.size, dtype=np.int64)
    meta = {"point_index": 3, "ra_hours": 0.9, "dec_degrees": -72.8,
            "quality": {"metrics": {"fswitch_line_window_topo_km_s": window_topo}}}
    (d / "master_spectrum.json").write_text(json.dumps(meta))
    return d / "master_spectrum.h5"


def test_reading_integrates_the_tuned_window_in_lsrk(tmp_path, monkeypatch):
    class Flat:
        def spectrum_lsrk(self, ra, dec):
            v = np.arange(-300.0, 301.0)
            return v, np.where(np.abs(v - 150) < 30, 1.0, 0.0), "test sky"
    monkeypatch.setattr(sr, "_sky", Flat())
    p = sr.point_reading(_point(tmp_path, [90.0, 220.0]))
    assert abs(p["window_lsrk_km_s"][0] - 100.0) < 0.5 and abs(p["window_lsrk_km_s"][1] - 230.0) < 0.5
    expect = 2.0 * 15.0 * np.sqrt(2 * np.pi)                                 # % x km/s of the whole Gaussian
    assert abs(p["reading"] - expect) / expect < 0.02                       # the +-60 window would give ~0 here
    assert abs(p["reference"] - 60.0) < 1.5 and p["reference_source"] == "test sky"


def test_unswitched_point_has_no_window(tmp_path, monkeypatch):
    p = sr.point_reading(_point(tmp_path, None))
    assert p["window_lsrk_km_s"] is None and p["reading"] is None

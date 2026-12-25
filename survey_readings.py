#!/usr/bin/env python3
"""SURVEY readings by the survey's own capture criterion (operator 2026-12-24: "que se vea según el criterio de
captura y no según el criterio en que fue capturado originalmente").

Every survey tile is tuned to its own hydrogen (fswitch centre "hi4pi": the window follows the gas HI4PI/GASS
predicts there, the Magellanic Clouds included). Its reading must follow the same window, so here:

  reading   = the area of ALMITA's folded, baseline-subtracted spectrum inside the LINE WINDOW that point was tuned to
              (quality.metrics.fswitch_line_window_topo_km_s, moved to LSRK with the point's own frequency axis),
              in % x km/s. REDUCE already fitted the baseline outside that window, so nothing else is subtracted.
  reference = the same integral over the same LSRK window of the reference sky through the same 20 deg beam:
              GASS (Parkes, the southern half of HI4PI) wherever it covers the beam (Dec < +1), else the HI4PI tile
              model of demo/fake_instrument.py - the very sky the SDR SIM injects. K x km/s.

Both on the same tiles, so the map compares like with like (shapes: % of Tsys vs kelvin). The STATUS map's +-60 km/s
line_area (site_sky_export) is untouched. Display/comparison only; survey.json is never written. Results are cached
per reduced point in data/survey_readings/<survey_id>.json and only new points are computed.
"""
from __future__ import annotations

import json
import math
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

ROOT = Path(__file__).resolve().parent
SURVEYS_DIR = ROOT / "data" / "surveys"
CACHE_DIR = ROOT / "data" / "survey_readings"
C_KMS = 299792.458
F_REST = 1420405752.0
SCHEMA = 1

_sky = None
_lock = threading.Lock()


def reference_sky():
    """The 20 deg reference sky (GASS where it covers the beam, HI4PI tile model elsewhere), loaded once."""
    global _sky
    if _sky is None:
        sys.path.insert(0, str(ROOT / "demo"))
        import fake_instrument as fi
        gass = ROOT / "data" / "reference" / "hi" / "gass_south_rows" / "gass_sky.npz"
        _sky = fi.GassSky(gass) if gass.is_file() else fi.Sky()
    return _sky


def window_lsrk(meta: Dict[str, Any], freq_hz: np.ndarray, v_lsrk_kms: np.ndarray) -> Optional[list]:
    """The tuned line window of one point in LSRK km/s, or None when the point recorded none (unswitched)."""
    w = ((meta.get("quality") or {}).get("metrics") or {}).get("fswitch_line_window_topo_km_s")
    if not w or len(w) != 2:
        return None
    v_topo = C_KMS * (F_REST - freq_hz) / F_REST            # radio convention, as REDUCE's topocentric axis
    shift = float(np.nanmedian(v_lsrk_kms - v_topo))        # topocentric -> LSRK for this pointing and time
    return [round(float(w[0]) + shift, 2), round(float(w[1]) + shift, 2)]


def point_reading(h5_path: Path) -> Dict[str, Any]:
    import h5py
    meta = json.loads(h5_path.with_suffix(".json").read_text(encoding="utf-8"))
    with h5py.File(h5_path, "r") as f:
        fr = f["frequency_hz"][:].astype(float)
        v = f["velocity_lsrk_m_s"][:] / 1e3
        y = f["relative_intensity"][:] * 100.0
        m = f["mask"][:]
    win = window_lsrk(meta, fr, v)
    out: Dict[str, Any] = {"ra_hours": float(meta["ra_hours"]), "dec_deg": float(meta["dec_degrees"]),
                           "window_lsrk_km_s": win, "reading": None, "reference": None, "reference_source": None}
    if win is None:
        return out
    ok = (m == 0) & np.isfinite(y) & np.isfinite(v)
    o = np.argsort(v[ok])
    vv, yy = v[ok][o], y[ok][o]
    sel = (vv >= win[0]) & (vv <= win[1])
    if sel.sum() > 3:
        out["reading"] = round(float(np.trapezoid(yy[sel], vv[sel])), 3)
    rv, rt, src = reference_sky().spectrum_lsrk(out["ra_hours"] * 15.0, out["dec_deg"])
    rv, rt = np.asarray(rv, float), np.asarray(rt, float)
    rs = (rv >= win[0]) & (rv <= win[1])
    if rs.sum() > 1:
        out["reference"] = round(float(np.trapezoid(rt[rs], rv[rs])), 3)
    out["reference_source"] = src
    return out


def _pearson(a, b) -> Optional[float]:
    a, b = np.asarray(a, float), np.asarray(b, float)
    if a.size < 5 or np.std(a) == 0 or np.std(b) == 0:
        return None
    return round(float(np.corrcoef(a, b)[0, 1]), 3)


def build(survey_id: str, surveys_dir: Path = SURVEYS_DIR, cache_dir: Path = CACHE_DIR) -> Dict[str, Any]:
    """Per tile: mean reading and reference over its reduced passes, the windows used, and r between the two."""
    with _lock:
        st = json.loads((surveys_dir / survey_id / "survey.json").read_text(encoding="utf-8"))
        cache_path = cache_dir / f"{survey_id}.json"
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if cache.get("schema") != SCHEMA:
                cache = {}
        except (OSError, ValueError):
            cache = {}
        points = cache.get("points", {})
        runs = {b.get("campaign_id"): (b.get("reduce") or {}).get("output_dir") for b in st.get("batches", [])}
        changed = False
        tiles_out = {}
        for t in st["tiles"]:
            vals, refs, wins, srcs = [], [], [], set()
            for r in t.get("readings") or []:
                run = runs.get(r.get("campaign_id"))
                if not run or r.get("point_index") is None:
                    continue
                key = f"{Path(run).name}/{int(r['point_index'])}"
                if key not in points:
                    h5 = Path(run) / "points" / str(int(r["point_index"])) / "master_spectrum.h5"
                    try:
                        points[key] = point_reading(h5)
                    except (OSError, KeyError, ValueError) as exc:
                        points[key] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
                    changed = True
                p = points[key]
                if p.get("reading") is not None and p.get("reference") is not None:
                    vals.append(p["reading"])
                    refs.append(p["reference"])
                    wins.append(p["window_lsrk_km_s"])
                    srcs.add(p.get("reference_source"))
            if vals:
                tiles_out[t["id"]] = {"reading": round(float(np.mean(vals)), 3), "reference": round(float(np.mean(refs)), 3),
                                      "window_lsrk_km_s": wins[-1], "passes": len(vals), "reference_source": sorted(srcs)}
        if changed:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"schema": SCHEMA, "points": points}), encoding="utf-8")
            tmp.replace(cache_path)
        rd = [v["reading"] for v in tiles_out.values()]
        rf = [v["reference"] for v in tiles_out.values()]
        return {"survey_id": survey_id, "tiles": tiles_out, "n_tiles": len(tiles_out), "r": _pearson(rd, rf),
                "reading_unit": "% x km/s inside each tile's tuned LSRK window",
                "reference_unit": "K x km/s inside the same window, 20 deg beam",
                "reference": "GASS (Parkes) through the 20 deg beam where it covers it (Dec < +1), else the HI4PI tile model"}


if __name__ == "__main__":
    out = build(sys.argv[1] if len(sys.argv) > 1 else "Survey_SIM")
    print(json.dumps({k: v for k, v in out.items() if k != "tiles"}, indent=1))
    for tid in ("R2-01", "R2-02", "R3-05", "R3-04"):
        print(tid, out["tiles"].get(tid))

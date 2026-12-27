#!/usr/bin/env python3
"""ALMITA Allan analysis (BL-113): how long can the receiver integrate before drifts win over the thermal noise?

Input: a run directory written by allan_logger.py (run.json, rows.csv, spectra.f32: one mean power spectrum per
contiguous block of IQ, typically 1 s). Output, in the same directory:
  allan_report.json   every number below, with the method and its caveats
  allan.png           Allan deviation curves (total power, sub-bands, spectral) with the radiometer white-noise line

What is computed (all on RELATIVE fluctuations y = P / mean(P), so the curves are dimensionless):
  - total power: sum over the inner band (band edges and the DC spike out)
  - sub-bands: the inner band split in N_SUBBANDS equal parts (does stability depend on where in the band?)
  - per channel: every inner FFT channel; reported as the median curve and the spread of Allan times
  - spectral (differential): mean(LINE window) / mean(REFERENCE windows), the quantity a HI spectrum actually depends on
    (a common gain drift cancels; only drifts that change the band SHAPE remain)

Definitions:
  overlapping Allan deviation  sigma(tau): for averaging factor m (tau = m * tau0), with block averages ybar_i over m
                               consecutive samples, AVAR = 0.5 * mean((ybar_{i+m} - ybar_i)^2) over all i
  Allan time                   tau where the Allan VARIANCE is minimum: integrating longer makes it worse. The
                               minimum only counts if the curve then RISES by more than 2 sigma of its own statistical
                               error; otherwise only a lower bound is known (the longest tau measured).
  white limit                  first tau where sigma exceeds the white-noise extrapolation sigma(tau0)*sqrt(tau0/tau)
                               by sqrt(2) (same 2-sigma rule), i.e. where drift contributes as much variance as the
                               thermal noise. For white noise + linear drift the drift variance is HALF the white one at
                               the Allan time and equals it at 2^(1/3) x the Allan time, so white limit > Allan time.
  radiometer line              1/sqrt(B * tau). For one channel B is the channel width and the match is exact
                               (verified on the simulator: 0.0292 measured vs 0.0291). For a sum of channels B is the
                               bandpass-weighted width (sum p)^2/sum p^2, times sqrt(35/18) = 1.394 because Hann windowing
                               correlates neighbouring channels (checked numerically: 1.38). white_excess_over_radiometer
                               = measured / ideal at tau0: ~1 means thermal noise only; above it, extra noise (gain jumps,
                               RFI, a changing sky) already at the shortest tau

Honesty rules: the analysis uses only the longest stretch of consecutive good rows (a failed block breaks
continuity and is never interpolated); dead time between blocks is measured and reported; temperature correlation is
a correlation, not a cause (temperature and time are confounded in one run). The result depends on where the
receiver was (load indoors vs sky outdoors): the run's label and notes say which.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

REST_HZ = 1420405752.0
EDGE_FRACTION = 0.10          # each side of the band dropped (RTL anti-alias roll-off)
DC_HALF_HZ = 3000.0           # tuning-centre spike blanked
N_SUBBANDS = 8
LINE_HALF_HZ = 150e3          # LINE window: rest +- 150 kHz (~ +-32 km/s)
REF_INNER_HZ = 450e3          # REFERENCE windows: 450..750 kHz from rest, both sides
REF_OUTER_HZ = 750e3
WHITE_EXCESS = math.sqrt(2.0)
HANN_SUM_FACTOR = math.sqrt(35.0 / 18.0)   # noise of a SUM of Hann channels vs independent ones: sqrt(1 + 2*(4/9 + 1/36))
REPORT_NAME = "allan_report.json"
PLOT_NAME = "allan.png"


# ------------------------------------------------------------------ the mathematics
def tau_factors(n: int, max_fraction: float = 0.25, points: int = 40) -> np.ndarray:
    """Averaging factors m from 1 to n*max_fraction, roughly log-spaced, unique."""
    top = max(1, int(n * max_fraction))
    return np.unique(np.round(np.logspace(0, math.log10(top), points)).astype(int))


def overlapping_adev(y: np.ndarray, m_values: Sequence[int]) -> Tuple[np.ndarray, np.ndarray]:
    """Overlapping Allan deviation of y (axis 0 = time, any trailing axes = independent series) for each m.
    Returns (adev with shape (len(m_values),) + y.shape[1:], number of difference terms per m)."""
    y = np.asarray(y, dtype=np.float64)
    n = y.shape[0]
    x = np.concatenate([np.zeros((1,) + y.shape[1:]), np.cumsum(y, axis=0)], axis=0)
    out = np.full((len(m_values),) + y.shape[1:], np.nan)
    terms = np.zeros(len(m_values), dtype=int)
    for k, m in enumerate(m_values):
        m = int(m)
        if m < 1 or 2 * m > n:
            continue
        ybar = (x[m:] - x[:-m]) / m                    # n - m + 1 overlapping averages
        d = ybar[m:] - ybar[:-m]                       # n - 2m + 1 differences
        out[k] = np.sqrt(0.5 * np.mean(d * d, axis=0))
        terms[k] = d.shape[0]
    return out, terms


def adev_error(adev: np.ndarray, m_values: Sequence[int], n: int) -> np.ndarray:
    """Approximate 1-sigma error of an overlapping ADEV point: adev / sqrt(n/m) (number of independent pairs)."""
    m = np.asarray(m_values, dtype=float).reshape((-1,) + (1,) * (np.ndim(adev) - 1))
    return adev / np.sqrt(np.maximum(1.0, n / m - 1.0))


def characterise(taus: np.ndarray, adev: np.ndarray, n: Optional[int] = None) -> Dict[str, Any]:
    """Allan time (minimum of the variance) and white limit of ONE curve.

    A minimum only counts when the curve RISES after it by more than its own statistical error (2 sigma): at the
    longest taus there are few independent pairs and pure noise wiggles. Without such a rise the Allan time is
    reported as a lower bound (the longest tau measured). n = number of samples (default: from taus, tau0 = taus[0])."""
    ok = np.isfinite(adev)
    t, a = taus[ok], adev[ok]
    if len(t) < 3:
        return {"allan_time_s": None, "allan_time_is_lower_bound": None, "white_limit_s": None,
                "white_limit_is_lower_bound": None, "adev_at_tau0": None, "adev_min": None}
    m = t / t[0]
    n_eff = n if n is not None else int(round(4 * m[-1]))       # tau_factors stops at n/4
    rel_err = 1.0 / np.sqrt(np.maximum(1.0, n_eff / m - 1.0))
    i = int(np.argmin(a))
    later = np.arange(len(t)) > i
    rises = bool(np.any(later & (a > a[i] * (1 + 2 * np.hypot(rel_err, rel_err[i])))))
    if not rises:
        i = len(t) - 1
    white = a[0] * np.sqrt(t[0] / t)
    over = np.nonzero(a > WHITE_EXCESS * white * (1 + 2 * rel_err))[0]      # same 2-sigma rule as the minimum
    return {"allan_time_s": float(t[i]), "allan_time_is_lower_bound": not rises,
            "white_limit_s": float(t[over[0]]) if len(over) else float(t[-1]),
            "white_limit_is_lower_bound": not bool(len(over)),
            "adev_at_tau0": float(a[0]), "adev_min": float(a[i])}


# ------------------------------------------------------------------ reading a run
def load_run(run_dir: Path) -> Dict[str, Any]:
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "run.json").read_text())
    nfft = int(meta["spectrum_nfft"])
    raw = np.fromfile(run_dir / "spectra.f32", dtype="<f4")
    rows = list(csv.DictReader(open(run_dir / "rows.csv"))) if (run_dir / "rows.csv").is_file() else []
    n = min(len(raw) // nfft, len(rows)) if rows else len(raw) // nfft
    spectra = raw[:n * nfft].reshape(n, nfft)
    return {"dir": run_dir, "meta": meta, "rows": rows[:n], "spectra": spectra}


def longest_good_stretch(spectra: np.ndarray, rows: List[Dict[str, str]]) -> Tuple[int, int]:
    """[start, stop) of the longest run of consecutive rows that are finite and status OK."""
    good = np.all(np.isfinite(spectra), axis=1)
    if rows:
        good &= np.array([r.get("status") == "OK" for r in rows])
    best, start = (0, 0), None
    for i, g in enumerate(list(good) + [False]):
        if g and start is None:
            start = i
        elif not g and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    return best


def frequency_axis(meta: Dict[str, Any]) -> np.ndarray:
    nfft, fc, fs = int(meta["spectrum_nfft"]), float(meta["center_frequency_hz"]), float(meta["sample_rate_hz"])
    return fc + (np.arange(nfft) - nfft / 2) * fs / nfft


def band_masks(meta: Dict[str, Any], line_half_hz: float = LINE_HALF_HZ, ref_inner_hz: float = REF_INNER_HZ,
               ref_outer_hz: float = REF_OUTER_HZ, rest_hz: float = REST_HZ) -> Dict[str, np.ndarray]:
    f = frequency_axis(meta)
    fc, fs = float(meta["center_frequency_hz"]), float(meta["sample_rate_hz"])
    inner = (np.abs(f - fc) <= fs / 2 * (1 - 2 * EDGE_FRACTION)) & (np.abs(f - fc) >= DC_HALF_HZ)
    off = np.abs(f - rest_hz)
    line = inner & (off <= line_half_hz)
    ref = inner & (off >= ref_inner_hz) & (off <= ref_outer_hz)
    return {"inner": inner, "line": line, "ref": ref}


# ------------------------------------------------------------------ temperatures (optional)
def temperatures_for(utc: Sequence[str], log_dir: Path) -> Dict[str, np.ndarray]:
    """Each DS18 sensor interpolated onto the row times, from temperature_logger's JSONL files; {} if none overlap."""
    times = np.array([datetime.fromisoformat(u.replace("Z", "+00:00")).timestamp() for u in utc])
    if not len(times):
        return {}
    days = sorted({datetime.fromtimestamp(t, timezone.utc).strftime("%Y%m%d") for t in (times[0], times[-1])})
    series: Dict[str, List[Tuple[float, float]]] = {}
    for day in days:
        p = Path(log_dir) / f"{day}.jsonl"
        if not p.is_file():
            continue
        for line in p.read_text().splitlines():
            try:
                rec = json.loads(line)
                t = datetime.fromisoformat(rec["utc"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError):
                continue
            for role, r in (rec.get("readings") or {}).items():
                c = r.get("c") if isinstance(r, dict) else None
                if isinstance(c, (int, float)) and math.isfinite(c):
                    series.setdefault(role, []).append((t, float(c)))
    out = {}
    for role, pts in series.items():
        pts.sort()
        ts, cs = np.array([p[0] for p in pts]), np.array([p[1] for p in pts])
        inside = (ts >= times[0] - 120) & (ts <= times[-1] + 120)
        if inside.sum() >= 3:
            out[role] = np.interp(times, ts, cs)
    return out


def temperature_correlation(power_db: np.ndarray, temps: Dict[str, np.ndarray]) -> Dict[str, Any]:
    res = {}
    for role, c in temps.items():
        span = float(np.nanmax(c) - np.nanmin(c))
        if span < 0.2:
            res[role] = {"span_c": round(span, 3), "note": "temperature barely moved: no slope measurable"}
            continue
        slope, intercept = np.polyfit(c, power_db, 1)
        r = float(np.corrcoef(c, power_db)[0, 1])
        res[role] = {"span_c": round(span, 3), "slope_db_per_c": round(float(slope), 5), "r": round(r, 3)}
    return res


# ------------------------------------------------------------------ the analysis
def analyse(run_dir: Path, temperature_dir: Optional[Path] = None, plot: bool = True,
            line_half_hz: float = LINE_HALF_HZ, ref_inner_hz: float = REF_INNER_HZ,
            ref_outer_hz: float = REF_OUTER_HZ) -> Dict[str, Any]:
    run = load_run(run_dir)
    meta, rows, spectra = run["meta"], run["rows"], run["spectra"]
    a, b = longest_good_stretch(spectra, rows)
    n = b - a
    report: Dict[str, Any] = {"schema": "almita.allan_report.v1", "run_dir": str(run_dir), "label": meta.get("label"),
                              "notes": meta.get("notes"), "rows_total": int(len(spectra)), "rows_used": int(n),
                              "rows_used_range": [int(a), int(b)]}
    if n < 16:
        report["error"] = f"only {n} consecutive good rows: too short for an Allan analysis"
        (Path(run_dir) / REPORT_NAME).write_text(json.dumps(report, indent=2))
        return report
    s = spectra[a:b].astype(np.float64)
    used = rows[a:b] if rows else []
    if used and all(r.get("t_start_unix") for r in used):
        t = np.array([float(r["t_start_unix"]) for r in used])
        tau0 = float(np.median(np.diff(t))) if n > 1 else float(meta["block_seconds"])
        dead = np.array([float(r.get("dropped_s") or 0) for r in used])
        report["timing"] = {"tau0_s": round(tau0, 4), "block_seconds": meta.get("block_seconds"),
                            "dead_time_fraction": round(float(dead.sum() / max(t[-1] - t[0] + tau0, 1e-9)), 4),
                            "cadence_jitter_s": round(float(np.std(np.diff(t))), 4) if n > 2 else None,
                            "start_utc": used[0].get("utc"), "stop_utc": used[-1].get("utc")}
    else:
        tau0 = float(meta["block_seconds"])
        report["timing"] = {"tau0_s": tau0, "note": "no per-row timing: nominal block length assumed"}
    if report["timing"].get("dead_time_fraction", 0) > 0.10:
        report.setdefault("warnings", []).append("more than 10 % dead time between blocks: Allan values are biased")
    masks = band_masks(meta, line_half_hz, ref_inner_hz, ref_outer_hz)
    m_values = tau_factors(n)
    taus = m_values * tau0
    bin_hz = float(meta["sample_rate_hz"]) / int(meta["spectrum_nfft"])
    series: Dict[str, Dict[str, Any]] = {}

    mean_spec = s.mean(axis=0)

    def eff_bw(sel) -> float:
        """Noise bandwidth of a sum of channels weighted by the bandpass: (sum p)^2 / sum p^2 channels."""
        p = mean_spec[sel]
        return float(p.sum() ** 2 / (p * p).sum() * bin_hz)

    def add(name: str, y: np.ndarray, bandwidth_hz: Optional[float], what: str) -> None:
        rel = y / np.mean(y)
        adev, terms = overlapping_adev(rel, m_values)
        series[name] = {"what": what, "bandwidth_hz": bandwidth_hz, "tau_s": taus.tolist(),
                        "adev": [None if not np.isfinite(v) else float(v) for v in adev],
                        "adev_err": [None if not np.isfinite(v) else float(v) for v in adev_error(adev, m_values, n)],
                        "terms": terms.tolist(), **characterise(taus, adev, n)}
        if bandwidth_hz:
            ideal = HANN_SUM_FACTOR / math.sqrt(bandwidth_hz * tau0)
            series[name]["radiometer_adev_at_tau0"] = float(ideal)
            series[name]["white_excess_over_radiometer"] = round(float(adev[0] / ideal), 3)

    inner = masks["inner"]
    total = s[:, inner].sum(axis=1)
    add("total_power", total, eff_bw(inner), "sum over the inner band")
    idx = np.nonzero(inner)[0]
    f = frequency_axis(meta)
    for k, chunk in enumerate(np.array_split(idx, N_SUBBANDS)):
        add(f"subband_{k + 1}", s[:, chunk].sum(axis=1), eff_bw(chunk),
            f"{(f[chunk[0]] - REST_HZ) / 1e3:+.0f}..{(f[chunk[-1]] - REST_HZ) / 1e3:+.0f} kHz from rest")
    if masks["line"].sum() and masks["ref"].sum():
        ratio = s[:, masks["line"]].mean(axis=1) / s[:, masks["ref"]].mean(axis=1)
        add("spectral_line_over_ref", ratio, None,
            f"mean(rest +-{line_half_hz / 1e3:.0f} kHz) / mean({ref_inner_hz / 1e3:.0f}..{ref_outer_hz / 1e3:.0f} kHz "
            "both sides): common gain drift cancels")
    else:
        report.setdefault("warnings", []).append("line or reference window outside the inner band: no spectral Allan")
    # every channel at full resolution (vectorised); summarised, not listed
    ch = s[:, inner]
    adev_ch, _ = overlapping_adev(ch / ch.mean(axis=0), m_values)
    chars = [characterise(taus, adev_ch[:, j], n) for j in range(adev_ch.shape[1])]
    times = np.array([c["allan_time_s"] for c in chars if c["allan_time_s"] is not None])
    with_minimum = sum(1 for c in chars if c["allan_time_is_lower_bound"] is False)
    report["per_channel"] = {"channels": int(ch.shape[1]), "channel_hz": bin_hz,
                             "median_adev": [None if not np.isfinite(v) else float(v) for v in np.nanmedian(adev_ch, axis=1)],
                             "radiometer_adev_at_tau0": float(1.0 / math.sqrt(bin_hz * tau0)),
                             "allan_time_s_percentiles": {p: float(np.percentile(times, p)) for p in (10, 50, 90)} if len(times) else None,
                             "channels_with_a_real_minimum": int(with_minimum),
                             "note": "channels without a real minimum count at the longest tau (a lower bound)"}
    report["tau_s"] = taus.tolist()
    report["series"] = series
    report["summary"] = {k: {kk: v[kk] for kk in ("allan_time_s", "allan_time_is_lower_bound", "white_limit_s",
                                                  "white_limit_is_lower_bound")} for k, v in series.items()
                         if not k.startswith("subband_")}
    if temperature_dir is not None and used:
        temps = temperatures_for([r["utc"] for r in used], temperature_dir)
        if temps:
            report["temperature"] = {"correlation_with_total_power_db": temperature_correlation(10 * np.log10(total), temps),
                                     "caveat": "correlation, not cause: in one run temperature and time are confounded"}
        else:
            report["temperature"] = {"note": "no temperature log overlaps this run"}
    (Path(run_dir) / REPORT_NAME).write_text(json.dumps(report, indent=2))
    if plot:
        _plot(report, Path(run_dir) / PLOT_NAME)
    return report


def _plot(report: Dict[str, Any], path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    taus = np.array(report["tau_s"])
    fig, ax = plt.subplots(figsize=(8, 5.5))
    sub = [k for k in report["series"] if k.startswith("subband_")]
    for k in sub:
        ax.loglog(taus, np.array(report["series"][k]["adev"], dtype=float), color="0.75", lw=0.8)
    styles = {"total_power": ("C0", "total power"), "spectral_line_over_ref": ("C3", "spectral: line / reference")}
    for k, (c, lab) in styles.items():
        s = report["series"].get(k)
        if not s:
            continue
        a = np.array(s["adev"], dtype=float)
        ax.loglog(taus, a, color=c, lw=2, label=lab)
        ax.loglog(taus, a[0] * np.sqrt(taus[0] / taus), color=c, lw=0.8, ls=":")
        if s["allan_time_s"] and not s["allan_time_is_lower_bound"]:      # a lower bound has no minimum to mark
            ax.axvline(s["allan_time_s"], color=c, lw=0.8, ls="--")
    ax.loglog(taus, np.array(report["per_channel"]["median_adev"], dtype=float), color="C2", lw=1.2,
              label=f"median single channel ({report['per_channel']['channel_hz']:.0f} Hz)")
    if sub:
        ax.plot([], [], color="0.75", lw=0.8, label=f"{len(sub)} sub-bands")
    ax.plot([], [], color="k", lw=0.8, ls=":", label="white noise (slope -1/2)")
    ax.plot([], [], color="k", lw=0.8, ls="--", label="Allan time (only drawn if the curve turns up)")
    ax.set_xlabel("integration time tau [s]")
    ax.set_ylabel("Allan deviation of P / <P>")
    t = report.get("timing", {})
    ax.set_title(f"ALMITA Allan - {report.get('label') or ''} {t.get('start_utc', '')[:16]} UTC, "
                 f"{report['rows_used']} x {t.get('tau0_s', '?')} s")
    ax.grid(True, which="both", alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--temperature-dir", type=Path, default=Path(__file__).resolve().parent / "data" / "runtime" / "temperature")
    ap.add_argument("--no-plot", action="store_true")
    ap.add_argument("--line-half-khz", type=float, default=LINE_HALF_HZ / 1e3)
    ap.add_argument("--ref-khz", type=float, nargs=2, default=(REF_INNER_HZ / 1e3, REF_OUTER_HZ / 1e3))
    a = ap.parse_args(argv)
    rep = analyse(a.run_dir, a.temperature_dir, plot=not a.no_plot, line_half_hz=a.line_half_khz * 1e3,
                  ref_inner_hz=a.ref_khz[0] * 1e3, ref_outer_hz=a.ref_khz[1] * 1e3)
    print(json.dumps({k: rep.get(k) for k in ("label", "rows_used", "timing", "summary", "warnings", "error")}, indent=2))
    return 0 if "error" not in rep else 1


if __name__ == "__main__":
    raise SystemExit(main())

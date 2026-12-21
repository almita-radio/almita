"""ALMITA TRANSIENT search engine: millisecond pulses (FRBs, magnetar bursts) and slow bursts (the Sun) in raw IQ.

Pure numpy, no hardware: transient_watch.py feeds it live rtl_tcp chunks, tests feed it synthetic data.

Per chunk of raw IQ (interleaved uint8, as rtl_tcp sends it):
  1. filterbank: Hann-windowed FFTs of `nfft` samples, not overlapped, `tavg` consecutive spectra averaged
     -> one spectrum every nfft * tavg / fs (256 * 2 / 2.4 MS/s = 0.213 ms, the resolution Felipe approved
     2026-12-20). Done in blocks so memory stays bounded;
  2. normalise each channel to zero-mean, unit-scale power (median-based, robust to the pulse itself), then mask
     the DC bins, the anti-alias band edges and channels whose power is not stationary (narrow RFI). The masked
     channels are DROPPED and the rest stored channel-major (contiguous rows) - slicing a row-major array by
     column was 70 % of the draft's time (profile 2026-12-20);
  3. dedispersion over DM trials 0..dm_max, one trial per extra sample of sweep across the usable band (at
     1420 MHz over ~1.9 MHz that is ~38 pc/cm3 per trial at 0.213 ms: a 2.4 MHz band sees very little dispersion).
     Default method "runs": channels that share a delay are contiguous in frequency, so their sum is one slice of
     the channel-cumulative sum - EXACT and as fast as subbanding. Method "subband" (the classic two-stage
     scheme: 16 subbands formed at DM 0, then shifted) is kept for comparison; its S/N loss is measured in tests;
  4. boxcar search, widths 1..32 samples (0.2-6.8 ms). The scatter of each width is measured ONCE (on the DM-0
     series, median / MAD) and used for every DM: same channels, same noise. Widths 1-2 need threshold + 1 (the
     gamma tail of channel power: measured false-alarm rates in NARROW_EXTRA_SIGMA);
  5. candidates above the threshold, clustered in time (the strongest DM/width wins), each with its S/N at DM 0 and
     a class:
       DISPERSED    best DM clearly above 0 and better than DM 0 by >= DM_GAIN_MIN sigma - what a real FRB looks like
       UNDISPERSED  best at (or no better than) DM 0 - terrestrial RFI (a microwave oven's magnetron: Parkes'
                    "perytons"), or the Sun when the dish points at it
       NARROWBAND   most of the pulse in a few channels - a carrier switching on, not a sky burst
  6. a slow light curve: band power (linear, fixed gain, NOT normalised per chunk) in ~10 ms bins, for solar bursts
     that last seconds - searched over a whole batch by slow_search().

Honest limits (2026-12-20): one RTL-SDR, 2.4 MS/s, one polarisation; no absolute flux scale (BL-114). With a
90 x 60 cm dish the 10-sigma fluence limit for a 1 ms pulse is of order 0.4 MJy ms (SEFD ~1.8 MJy, assumed
A_eff ~0.3 m2, Tsys ~200 K): only a galactic magnetar burst like FRB 200428 (SGR 1935+2154, ~1.5 MJy ms at
1.4 GHz) is within reach. Extragalactic FRBs (0.1-100 Jy ms) are not. ALMITA alone can never CLAIM an FRB: with
2.4 MHz the sweep at DM 333 is only ~1.9 ms, and there is no second station - a DISPERSED event is a candidate.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

K_DM_S = 4.148808e3            # dispersion constant, s MHz^2 cm^3 / pc
DEFAULT_NFFT = 256
DEFAULT_TAVG = 2               # spectra averaged: 0.213 ms at 2.4 MS/s
DEFAULT_WIDTHS = (1, 2, 4, 8, 16, 32)
EDGE_FRACTION = 0.10           # each band edge masked (RTL2832 anti-alias roll-off)
DC_BINS = 2                    # +-bins around DC masked (the RTL's DC spike)
NONSTATIONARY = 1.6            # a channel whose robust scatter is off the band's typical by more than this factor is masked
DM_GAIN_MIN = 1.5              # sigma a pulse must gain over DM 0 to count as DISPERSED
NARROW_TOP_FRACTION = 0.6      # NARROWBAND if the top 10 % channels hold more than this fraction of the pulse
LIGHTCURVE_DT_S = 0.010
FB_BLOCK = 1 << 18             # complex samples per FFT block (bounded memory)
MAX_SEARCH_HITS = 4000
NARROW_EXTRA_SIGMA = 1.0      # widths 1-2 need threshold + this: channel power is gamma-distributed, its sum over
                              # ~200 channels still has a fat 8-sigma tail at 0.2 ms (synthetic raw noise, 1 h,
                              # 2026-12-20: threshold 8 -> 9 false alarms/h, all width 1-2; 9 -> 0/h)


# ================================================================================================== filterbank

def iq_from_u8(raw: np.ndarray) -> np.ndarray:
    """rtl_tcp interleaved uint8 I/Q -> complex64 (same offset as the rest of ALMITA's readers)."""
    x = (np.asarray(raw, dtype=np.float32) - 127.4) / 128.0
    n = len(x) // 2
    return (x[0:2 * n:2] + 1j * x[1:2 * n:2]).astype(np.complex64)


def clipping_fraction(raw: np.ndarray) -> float:
    raw = np.asarray(raw)
    return float(np.count_nonzero((raw == 0) | (raw == 255)) / max(1, raw.size))


def filterbank(raw_or_iq: np.ndarray, nfft: int = DEFAULT_NFFT, tavg: int = DEFAULT_TAVG) -> np.ndarray:
    """power[time, channel] (float32, channels ascending in frequency), tavg spectra averaged. Takes raw uint8
    (converted block by block - bounded memory) or complex IQ."""
    a = np.asarray(raw_or_iq)
    is_raw = a.dtype == np.uint8
    nsamp = (len(a) // 2) if is_raw else len(a)
    per = nfft * tavg
    nt = nsamp // per
    out = np.empty((nt, nfft), dtype=np.float32)
    if nt == 0:
        return out
    win = np.hanning(nfft).astype(np.float32)
    rows_per_block = max(1, FB_BLOCK // per)
    for r0 in range(0, nt, rows_per_block):
        r1 = min(nt, r0 + rows_per_block)
        s0, s1 = r0 * per, r1 * per
        iq = iq_from_u8(a[2 * s0: 2 * s1]) if is_raw else a[s0:s1].astype(np.complex64, copy=False)
        z = iq.reshape(-1, nfft) * win
        p = np.abs(np.fft.fft(z, axis=1)).astype(np.float32) ** 2
        p = np.fft.fftshift(p, axes=1)
        out[r0:r1] = p.reshape(r1 - r0, tavg, nfft).mean(axis=1)
    return out


def channel_freqs_mhz(center_hz: float, sample_rate_hz: float, nfft: int = DEFAULT_NFFT) -> np.ndarray:
    return (center_hz + (np.arange(nfft) - nfft // 2) * sample_rate_hz / nfft) / 1e6


def static_mask(nfft: int = DEFAULT_NFFT, edge_fraction: float = EDGE_FRACTION, dc_bins: int = DC_BINS) -> np.ndarray:
    """True = usable channel: band edges and DC removed."""
    good = np.ones(nfft, dtype=bool)
    e = int(round(nfft * edge_fraction))
    good[:e] = False
    good[nfft - e:] = False
    c = nfft // 2
    good[max(0, c - dc_bins): c + dc_bins + 1] = False
    return good


def normalise(power: np.ndarray, base_mask: Optional[np.ndarray] = None) -> Tuple[np.ndarray, np.ndarray]:
    """(zc, good): zc = the usable channels only, CHANNEL-MAJOR float32 [n_good, nt], each zero-median and scaled
    by its own robust scatter; good = boolean mask over all channels (base mask AND stationary)."""
    nt, nch = power.shape
    good = np.ones(nch, dtype=bool) if base_mask is None else base_mask.copy()
    pt = np.ascontiguousarray(power.T)                  # [nch, nt]
    med = np.median(pt, axis=1)
    good &= med > 0
    if nt >= 16:
        q75, q25 = np.percentile(pt, [75, 25], axis=1)
        rel = np.where(med > 0, (q75 - q25) / np.where(med > 0, med, 1.0), 0.0)
        typical = np.median(rel[good]) if good.any() else 0.0
        if typical > 0:
            good &= (rel > typical / NONSTATIONARY) & (rel < typical * NONSTATIONARY)
        scale = np.where(q75 - q25 > 0, (q75 - q25) / 1.349, 1.0)
    else:
        scale = np.where(med > 0, med, 1.0)
    zc = (pt[good] - med[good, None]) / scale[good, None]
    return np.ascontiguousarray(zc, dtype=np.float32), good


def expand_channels(zc: np.ndarray, good: np.ndarray) -> np.ndarray:
    """Channel-major usable rows -> [nt, nch] with zeros in masked channels (for waterfalls/snippets)."""
    out = np.zeros((zc.shape[1], good.size), dtype=np.float32)
    out[:, good] = zc.T
    return out


# ================================================================================================== dedispersion

def sweep_per_dm_s(freqs_mhz: np.ndarray, good: np.ndarray) -> float:
    f = freqs_mhz[good]
    if f.size < 2:
        return 0.0
    return K_DM_S * (f.min() ** -2 - f.max() ** -2)


def dm_trials(freqs_mhz: np.ndarray, good: np.ndarray, dt_s: float, dm_max: float) -> np.ndarray:
    """One trial per extra sample of sweep across the usable band, 0..dm_max."""
    per = sweep_per_dm_s(freqs_mhz, good)
    if per <= 0:
        return np.array([0.0])
    step = dt_s / per
    n = int(math.floor(dm_max / step + 1e-9)) + 1
    return np.round(np.arange(n) * step, 3)


def channel_shifts(freqs_mhz: np.ndarray, dm: float, dt_s: float) -> np.ndarray:
    """Samples each channel arrives LATER than the top of the band, for this DM."""
    return np.round(K_DM_S * dm * (freqs_mhz ** -2 - freqs_mhz.max() ** -2) / dt_s).astype(int)


class Dedisperser:
    """Dedispersed series of one chunk for any DM; built once per chunk.

    method "runs" (exact): channels sharing a delay are contiguous in frequency -> each run's sum is
    C[b] - C[a] of the channel-cumulative sum, shifted once. method "subband": n_sub subbands summed at DM 0,
    then shifted by the delay at each subband's centre (intra-subband smearing is the price)."""

    def __init__(self, zc: np.ndarray, good: np.ndarray, freqs_mhz: np.ndarray, dt_s: float, max_shift: int,
                 method: str = "runs", n_sub: int = 16):
        self.zc, self.dt, self.max_shift, self.method = zc, dt_s, max_shift, method
        self.f = freqs_mhz[good]                              # usable channels, ascending
        self.fmax_all = float(self.f.max()) if self.f.size else 0.0   # delays relative to the top USABLE channel
        self.n = zc.shape[1] - max_shift
        if method == "runs":
            c = np.zeros((zc.shape[0] + 1, zc.shape[1]), dtype=np.float32)
            np.cumsum(zc, axis=0, out=c[1:])
            self.C = c
        elif method == "subband":
            edges = np.linspace(0, zc.shape[0], n_sub + 1).round().astype(int)
            self.sub_edges = edges
            self.sub = np.stack([zc[a:b].sum(axis=0) for a, b in zip(edges[:-1], edges[1:])]).astype(np.float32)
            self.sub_f = np.array([self.f[a:b].mean() for a, b in zip(edges[:-1], edges[1:])])
        else:
            raise ValueError(f"unknown method {method!r}")

    def shifts(self, dm: float) -> np.ndarray:
        return np.round(K_DM_S * dm * (self.f ** -2 - self.fmax_all ** -2) / self.dt).astype(int)

    def series(self, dm: float) -> np.ndarray:
        n = self.n
        out = np.zeros(max(0, n), dtype=np.float32)
        if n <= 0:
            return out
        if self.method == "runs":
            sh = self.shifts(dm)
            # sh is non-increasing with channel index (low frequencies arrive later)
            bounds = np.flatnonzero(np.diff(sh)) + 1
            starts = np.concatenate(([0], bounds))
            ends = np.concatenate((bounds, [sh.size]))
            for a, b in zip(starts, ends):
                s = sh[a]
                out += self.C[b, s: s + n] - self.C[a, s: s + n]
        else:
            sh = np.round(K_DM_S * dm * (self.sub_f ** -2 - self.fmax_all ** -2) / self.dt).astype(int)
            for k, s in enumerate(sh):
                out += self.sub[k, s: s + n]
        return out


def exact_series(zc: np.ndarray, good: np.ndarray, freqs_mhz: np.ndarray, dm: float, dt_s: float, max_shift: int) -> np.ndarray:
    """Reference implementation (channel by channel) - for tests."""
    f = freqs_mhz[good]
    sh = np.round(K_DM_S * dm * (f ** -2 - f.max() ** -2) / dt_s).astype(int)
    n = zc.shape[1] - max_shift
    out = np.zeros(n, dtype=np.float64)
    for c in range(zc.shape[0]):
        out += zc[c, sh[c]: sh[c] + n]
    return out.astype(np.float32)


def _robust(x: np.ndarray) -> Tuple[float, float]:
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med))) * 1.4826
    return med, (mad if mad > 0 else (float(np.std(x)) or 1.0))


def boxcar(series: np.ndarray, width: int) -> np.ndarray:
    """Running sum of `width` samples; index = window start."""
    if width <= 1:
        return series
    c = np.concatenate(([0.0], np.cumsum(series, dtype=np.float64)))
    return (c[width:] - c[:-width]).astype(np.float32)


def boxcar_snr(series: np.ndarray, width: int, med_sd: Optional[Tuple[float, float]] = None) -> np.ndarray:
    """S/N of a running sum; scatter from `med_sd` if given (measured once per width) else from the series."""
    b = boxcar(series, width)
    med, sd = med_sd if med_sd is not None else _robust(b)
    return (b - med) / sd


# ================================================================================================== search

def search_chunk(raw: Optional[np.ndarray], center_hz: float, sample_rate_hz: float, *, nfft: int = DEFAULT_NFFT,
                 tavg: int = DEFAULT_TAVG, dm_max: float = 1000.0, widths: Sequence[int] = DEFAULT_WIDTHS,
                 threshold: float = 8.0, max_candidates: int = 20, power: Optional[np.ndarray] = None,
                 z_override: Optional[Tuple[np.ndarray, np.ndarray]] = None, method: str = "runs",
                 keep_data: bool = False, lightcurve_bin_s: float = LIGHTCURVE_DT_S,
                 narrow_extra: float = NARROW_EXTRA_SIGMA) -> Dict[str, Any]:
    """Search one chunk. Give raw uint8 IQ, or a ready filterbank `power` [nt, nch], or (zc, good) already
    normalised (tests, injections). Times are seconds from the chunk start (arrival at the top USABLE channel).
    keep_data=True adds "_zc"/"_good"/"_power" (for waterfall snippets) - not JSON."""
    dt = nfft * tavg / sample_rate_hz
    freqs = channel_freqs_mhz(center_hz, sample_rate_hz, nfft)
    clip = clipping_fraction(raw) if raw is not None else None
    if z_override is not None:
        zc, good = z_override
    else:
        if power is None:
            power = filterbank(raw, nfft, tavg)
        if power.shape[0] < 16:
            return {"n_spectra": int(power.shape[0]), "dt_s": dt, "good_channels": 0, "n_channels": int(nfft), "clipping": clip,
                    "candidates": [], "lightcurve": [], "lightcurve_bin_s": None, "method": method, "threshold": threshold,
                    "note": "chunk too short"}
        zc, good = normalise(power, static_mask(nfft))
    nt = zc.shape[1]
    res: Dict[str, Any] = {"n_spectra": int(nt), "dt_s": dt, "good_channels": int(good.sum()), "n_channels": int(nfft),
                           "clipping": clip, "candidates": [], "lightcurve": [], "lightcurve_bin_s": None,
                           "method": method, "threshold": threshold}
    if power is not None:
        lc, lc_bin = lightcurve(power, dt, lightcurve_bin_s, static_mask(nfft))
        res["lightcurve"], res["lightcurve_bin_s"] = lc, lc_bin
    if keep_data:
        res.update(_zc=zc, _good=good, _power=power)
    if good.sum() < 8:
        res["note"] = "too few usable channels"
        return res
    trials = dm_trials(freqs, good, dt, dm_max)
    max_shift = int(channel_shifts(freqs[good], float(trials[-1]), dt).max())
    res.update(dm_trials=int(len(trials)), dm_step=float(trials[1] - trials[0]) if len(trials) > 1 else None,
               dm_max=float(trials[-1]), max_shift=max_shift)
    if nt - max_shift < 4 * max(widths):
        res["note"] = "chunk too short"
        return res
    dd = Dedisperser(zc, good, freqs, dt, max_shift, method=method)
    s0 = dd.series(0.0)
    noise = {w: _robust(boxcar(s0, w)) for w in widths}       # measured ONCE per width, used for every DM
    snr0 = {w: (boxcar(s0, w) - noise[w][0]) / noise[w][1] for w in widths}
    res["noise_per_width"] = {int(w): round(noise[w][1], 4) for w in widths}
    sep = max(widths) + max_shift
    thr = {w: threshold + (narrow_extra if w <= 2 else 0.0) for w in widths}
    res["threshold_per_width"] = {int(w): thr[w] for w in widths}
    hits = []                                                   # (snr, start, dm_index, width)
    for k, dm in enumerate(trials):
        ser = s0 if k == 0 else dd.series(float(dm))
        for w in widths:
            snr = snr0[w] if k == 0 else (boxcar(ser, w) - noise[w][0]) / noise[w][1]
            idx = np.flatnonzero(snr >= thr[w])
            if idx.size:
                # one hit per group of neighbouring samples (its maximum): a strong RFI burst lights up hundreds of
                # samples at every DM and width, and must not crowd a real pulse elsewhere in the chunk out of the
                # hit list (found 2026-12-20: a 'microwave oven' burst hid the injection test in the same chunk)
                cuts = np.flatnonzero(np.diff(idx) > sep) + 1
                peaks = np.array([g[np.argmax(snr[g])] for g in np.split(idx, cuts)])
                if peaks.size > 4 * max_candidates:
                    peaks = peaks[np.argpartition(snr[peaks], -4 * max_candidates)[-4 * max_candidates:]]
                hits.extend((float(snr[i]), int(i), k, int(w)) for i in peaks)
        if len(hits) > MAX_SEARCH_HITS:
            hits.sort(key=lambda h: -h[0])
            del hits[MAX_SEARCH_HITS:]
    hits.sort(key=lambda h: -h[0])
    taken: List[Tuple[float, int, int, int]] = []
    for h in hits:
        if all(abs(h[1] - t[1]) > sep for t in taken):
            taken.append(h)
            if len(taken) >= max_candidates:
                break
    fg = freqs[good]
    for snr, start, k, w in taken:
        dm = float(trials[k])
        s0w = snr0[w]
        lo, hi = max(0, start - sep), min(len(s0w), start + sep + 1)
        snr_dm0 = float(s0w[lo:hi].max()) if hi > lo else float("nan")
        sh = np.round(K_DM_S * dm * (fg ** -2 - fg.max() ** -2) / dt).astype(int)
        per_ch = np.array([zc[c, start + sh[c]: start + sh[c] + w].sum() for c in range(zc.shape[0])])
        pos = np.clip(per_ch, 0, None)
        top_n = max(1, int(round(0.1 * pos.size)))
        top_frac = float(np.sort(pos)[::-1][:top_n].sum() / pos.sum()) if pos.sum() > 0 else 1.0
        if top_frac > NARROW_TOP_FRACTION:
            cls = "NARROWBAND"
        elif k == 0 or snr - snr_dm0 < DM_GAIN_MIN:
            cls = "UNDISPERSED"
        else:
            cls = "DISPERSED"
        res["candidates"].append({"t_s": round(start * dt, 6), "sample": int(start), "snr": round(snr, 2),
                                  "dm": dm, "width_samples": int(w), "width_ms": round(w * dt * 1e3, 3),
                                  "snr_dm0": round(snr_dm0, 2), "top10_fraction": round(top_frac, 3), "class": cls})
    return res


def lightcurve(power: np.ndarray, dt_s: float, bin_s: float = LIGHTCURVE_DT_S,
               mask: Optional[np.ndarray] = None) -> Tuple[List[float], float]:
    """Band power in ~bin_s bins: mean in time inside each bin, then MEDIAN over the (static) usable channels -
    robust to a few RFI channels; linear, NOT normalised per chunk (gain is fixed), so a solar burst longer than a
    chunk survives. Returns (values, actual bin seconds)."""
    if power.size == 0:
        return [], bin_s
    per = max(1, int(round(bin_s / dt_s)))
    p = power if mask is None else power[:, mask]
    n = p.shape[0] // per
    if n == 0:
        return [], per * dt_s
    b = p[: n * per].reshape(n, per, p.shape[1]).mean(axis=1)
    return [float(v) for v in np.median(b, axis=1)], per * dt_s


# ================================================================================================== injection

def inject_pulse(zc: np.ndarray, good: np.ndarray, freqs_mhz: np.ndarray, dt_s: float, *, dm: float, t_sample: int,
                 width: int, amplitude: float) -> np.ndarray:
    """A copy of zc (channel-major usable rows) with a dispersed top-hat pulse (normalised units per channel/sample)."""
    out = zc.copy()
    f = freqs_mhz[good]
    sh = np.round(K_DM_S * dm * (f ** -2 - f.max() ** -2) / dt_s).astype(int)
    for c in range(out.shape[0]):
        a = t_sample + sh[c]
        out[c, a: a + width] += amplitude
    return out


def amplitude_for_snr(zc: np.ndarray, width: int, target_snr: float) -> float:
    """Per-channel amplitude that gives ~target_snr at the right DM and width, from the DM-0 boxcar scatter."""
    s0 = zc.sum(axis=0)
    _, sd = _robust(boxcar(s0, width))
    return target_snr * sd / (zc.shape[0] * width)


def injection_test(raw: np.ndarray, center_hz: float, sample_rate_hz: float, *, dm: float, nfft: int = DEFAULT_NFFT,
                   tavg: int = DEFAULT_TAVG, dm_max: float = 1000.0, threshold: float = 8.0, target_snr: float = 15.0,
                   width: int = 4, method: str = "runs", power: Optional[np.ndarray] = None) -> Dict[str, Any]:
    """Put a fake dispersed pulse of ~target_snr into THIS chunk (a copy - the real search never sees it) and check
    that the search finds it at the right time and DM. Proves the chain from the live samples to a candidate works."""
    dt = nfft * tavg / sample_rate_hz
    freqs = channel_freqs_mhz(center_hz, sample_rate_hz, nfft)
    if power is None:
        power = filterbank(raw, nfft, tavg)
    zc, good = normalise(power, static_mask(nfft))
    if good.sum() < 8 or zc.shape[1] < 1000:
        return {"ok": False, "reason": "chunk too short or too few usable channels"}
    trials = dm_trials(freqs, good, dt, dm_max)
    k = int(np.argmin(np.abs(trials - dm)))
    t = zc.shape[1] // 3
    amp = amplitude_for_snr(zc, width, target_snr)
    zi = inject_pulse(zc, good, freqs, dt, dm=float(trials[k]), t_sample=t, width=width, amplitude=amp)
    r = search_chunk(None, center_hz, sample_rate_hz, nfft=nfft, tavg=tavg, dm_max=dm_max, threshold=threshold,
                     z_override=(zi, good), method=method)
    near = [x for x in r["candidates"] if abs(x["sample"] - t) <= width + 2]
    best = max(near, key=lambda x: x["snr"]) if near else None
    step = r.get("dm_step") or 0.0
    ok = bool(best) and abs(best["dm"] - float(trials[k])) <= 2 * step + 1e-6 and best["snr"] >= 0.6 * target_snr
    return {"ok": ok, "injected_dm": float(trials[k]), "injected_snr": target_snr, "width_samples": width,
            "found": best, "dm_step": step}


# ================================================================================================== slow bursts

def slow_search(lc: Sequence[float], bin_s: float = LIGHTCURVE_DT_S, *, detrend_s: float = 30.0,
                widths_s: Sequence[float] = (0.01, 0.04, 0.16, 0.64, 2.56), threshold: float = 6.0,
                max_events: int = 50) -> List[Dict[str, Any]]:
    """Bursts of 10 ms .. several s in a batch's light curve (linear band power; NaN = gap). Fractional excess over a
    running median (detrend_s), boxcar S/N from the robust scatter, events clustered (the strongest wins).
    A drift slower than detrend_s is absorbed by the running median and is NOT an event."""
    y = np.asarray(lc, dtype=np.float64)
    if y.size < 50 or not np.isfinite(y).any():
        return []
    k = max(3, int(round(detrend_s / bin_s)) | 1)
    fin = np.isfinite(y)
    fill = np.where(fin, y, np.nanmedian(y))
    pad = np.pad(fill, k // 2, mode="reflect" if fill.size > k // 2 else "edge")   # "edge" biased the first detrend_s/2
    trend = np.empty_like(fill)
    step = 4096
    for a in range(0, fill.size, step):
        b = min(fill.size, a + step)
        win = np.lib.stride_tricks.sliding_window_view(pad[a: b + k - 1], k)
        trend[a:b] = np.median(win, axis=1)
    r = np.where(fin & (trend > 0), fill / np.where(trend > 0, trend, 1.0) - 1.0, 0.0)
    events = []
    for ws in widths_s:
        w = max(1, int(round(ws / bin_s)))
        if w >= r.size:
            continue
        b = boxcar(r.astype(np.float32), w)
        cov = boxcar(fin.astype(np.float32), w)              # windows mostly inside a gap do not count
        med, sd = _robust(b)
        snr = (b - med) / sd
        for i in np.flatnonzero((snr >= threshold) & (cov >= 0.8 * w)):
            events.append((float(snr[i]), int(i), w))
    events.sort(key=lambda e: -e[0])
    taken = []
    for e in events:
        if all(e[1] + e[2] < t[1] or e[1] > t[1] + t[2] for t in taken):
            taken.append(e)
            if len(taken) >= max_events:
                break
    return [{"t_s": round(i * bin_s, 3), "snr": round(s, 2), "width_s": round(w * bin_s, 3),
             "peak_excess": round(float(r[i: i + w].max()), 5)} for s, i, w in sorted(taken, key=lambda e: e[1])]


def fluence_limit_note() -> str:
    return ("10-sigma 1 ms fluence limit ~0.4 MJy ms (assumed A_eff 0.3 m2, Tsys 200 K, 2.4 MHz, 1 pol; no absolute "
            "calibration yet, BL-114): only galactic magnetar bursts like FRB 200428 (~1.5 MJy ms) are within reach. "
            "ALMITA alone cannot claim an FRB: a DISPERSED event is a candidate until a second station sees it")

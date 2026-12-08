"""Make the /escuchar audio: ALMITA's real 19-11-2026 spectra along the Galactic plane, played through the AUDIO button's rules.

Source: the NUCLEO pilot of 19-11-2026 (REDUCE v2 averages, batches up to B0005, frequency switching 300 kHz), seven
directions l = -30 ... +30 deg, the same spectra as data/figures/epic_20261119.py. The sound follows console/sdr_audio.js:
16 hiss slices between 300 and 3000 Hz across a window that follows the excess (receding gas = lower slices), plus a
triangle tone for the mean velocity of the excess: 440 * 2^(-v/40) Hz here (the console uses v/150; 4x steeper so the
glide is audible on a phone), clamped to 180-1000 Hz.

What is NOT measured: the drift between the seven directions is interpolated (the dish did not sweep continuously), and
the empty sky at the start and the end is just the AUDIO bed with no hydrogen. The page says so.
Run from the repo root: .venv/bin/python demo/make_listen_audio.py   -> demo/static/audio/hidrogeno_20261119.{mp3,json}
"""
import json
import subprocess
import sys
import wave
from pathlib import Path

import h5py
import numpy as np
from astropy.coordinates import SkyCoord
import astropy.units as u
from scipy.signal import butter, sosfilt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import survey  # noqa: E402

OUT = ROOT / "demo" / "static" / "audio"
OUT.mkdir(parents=True, exist_ok=True)
SR = 22050
N_BANDS, AUDIO_LO, AUDIO_HI = 16, 300.0, 3000.0
BED, HISS_MAKEUP, TONE_MAX, MASTER = 0.012, 9.0, 0.35, 0.8
KMS_PER_HZ = 1 / 4738.0
OCTAVE_KMS = 40.0   # the console uses 150 km/s per octave; on the web page the glide is 4x steeper so it can be heard
MIN_W, MAX_W = 200e3 * KMS_PER_HZ, 1.0e6 * KMS_PER_HZ        # the console's 200 kHz - 1 MHz window, in km/s

# ---------------- the seven real spectra (same selection as the 19-11 figure) ----------------
st = survey.load("NUCLEO-20261120")
tiles = st["tiles"]
tc = SkyCoord([t["ra_hours"] for t in tiles] * u.hourangle, [t["dec_deg"] for t in tiles] * u.deg)
grid = np.arange(-160, 160.01, 0.5)
acc = {t["id"]: [] for t in tiles}
for b in st["batches"]:
    if b.get("status") != "DONE" or b["batch_id"] > "B0005":
        continue
    run = b["reduce"]["output_dir"]
    for p in b["points"]:
        t = tiles[int(np.argmin(SkyCoord(p["ra_hours"] * u.hourangle, p["dec_deg"] * u.deg).separation(tc).deg))]
        with h5py.File(f"{run}/points/{p['point_index']}/master_spectrum.h5") as f:
            v = f["velocity_lsrk_m_s"][:] / 1e3
            y = f["relative_intensity"][:].astype(float)
            m = f["mask"][:] == 0
        y[~m] = np.nan
        s = np.argsort(v)
        acc[t["id"]].append(np.interp(grid, v[s], y[s], left=np.nan, right=np.nan))

order = ["l-30", "l-20", "l-10", "C", "l+10", "l+20", "l+30"]
lon = np.array([-30, -20, -10, 0, 10, 20, 30], float)
spec = []
for tid in order:
    y = np.nanmean(np.vstack(acc[tid]), axis=0)
    y = np.where(np.isfinite(y), y, 0.0)
    y = np.convolve(y, np.ones(9) / 9, "same")               # ~4 km/s smoothing, like the console's
    y[np.abs(grid) > 110] = 0.0                               # the switching ghosts live beyond +-110 km/s: not sky
    spec.append(np.clip(y, 0, None))
    print(f"{tid}: {len(acc[tid])} spectra, peak {y.max()*100:.1f} %")
spec = np.array(spec)

# ---------------- timeline ----------------
T_BED, T_IN, T_SWEEP, T_OUT, T_END = 4.0, 5.0, 32.0, 5.0, 4.0
DUR = T_BED + T_IN + T_SWEEP + T_OUT + T_END
FR = 0.05
times = np.arange(0, DUR, FR)


def state_at(t):
    """(longitude or None, amplitude 0-1) at time t."""
    if t < T_BED:
        return None, 0.0
    t -= T_BED
    if t < T_IN:
        return -30.0, t / T_IN
    t -= T_IN
    if t < T_SWEEP:
        return -30.0 + 60.0 * t / T_SWEEP, 1.0
    t -= T_SWEEP
    if t < T_OUT:
        return 30.0, 1.0 - t / T_OUT
    return None, 0.0


def spectrum_at(l):
    i = int(np.clip(np.searchsorted(lon, l) - 1, 0, len(lon) - 2))
    w = (l - lon[i]) / (lon[i + 1] - lon[i])
    return (1 - w) * spec[i] + w * spec[i + 1]


frames = []
for t in times:
    l, amp = state_at(t)
    if l is None or amp <= 0:
        frames.append(dict(t=t, l=l, found=False, bands=[0.0] * N_BANDS, v=0.0, peak=0.0))
        continue
    e = amp * spectrum_at(l)
    sw = e.sum()
    vc = float((e * grid).sum() / sw)
    cum = np.cumsum(e) / sw
    lo, hi = grid[np.searchsorted(cum, 0.05)], grid[np.searchsorted(cum, 0.95)]
    width = float(np.clip(hi - lo, MIN_W, MAX_W))
    w0 = vc + width / 2                                        # band 0 = highest velocity = lowest radio frequency
    bands = []
    for b in range(N_BANDS):
        hi_v, lo_v = w0 - b * width / N_BANDS, w0 - (b + 1) * width / N_BANDS
        sel = (grid <= hi_v) & (grid > lo_v)
        bands.append(float(e[sel].mean()) if sel.any() else 0.0)
    frames.append(dict(t=t, l=l, found=True, bands=bands, v=vc, peak=float(e.max())))

# ---------------- sound ----------------
n = int(DUR * SR)
ts = np.arange(n) / SR
rng = np.random.default_rng(1420)
noise = rng.uniform(-1, 1, n)
ft = np.array([f["t"] for f in frames])
hiss = np.zeros(n)
for b in range(N_BANDS):
    fc = AUDIO_LO * (AUDIO_HI / AUDIO_LO) ** ((b + 0.5) / N_BANDS)
    bw = fc / 6.0
    sos = butter(2, [fc - bw / 2, fc + bw / 2], btype="bandpass", fs=SR, output="sos")
    # the console saturates each slice at 5 % excess; here the level follows the excess up to 20 % so the shape of the line
    # is heard, and each slice is scaled by sqrt(300/fc) so the wider high slices do not drown the low ones
    lvl = np.array([min(1.0, f["bands"][b] / 0.20) * 0.5 * np.sqrt(AUDIO_LO / fc) if f["found"] else 0.0 for f in frames])
    # the console glides with tau = 1.2 s; here a gentler 0.6 s, since the interpolated sweep already moves smoothly
    k = np.exp(-FR / 0.6)
    g = np.zeros_like(lvl)
    for i in range(1, len(lvl)):
        g[i] = k * g[i - 1] + (1 - k) * lvl[i]
    hiss += sosfilt(sos, noise) * (BED * np.sqrt(AUDIO_LO / fc) + np.interp(ts, ft, g))
hiss *= HISS_MAKEUP
hz = np.array([min(1000, max(180, 440 * 2 ** (-f["v"] / OCTAVE_KMS))) if f["found"] else 440 for f in frames])
ta = np.array([min(TONE_MAX, f["peak"] / 0.2 * TONE_MAX) if f["found"] else 0.0 for f in frames])
k = np.exp(-FR / 0.6)
for arr in (hz, ta):
    for i in range(1, len(arr)):
        arr[i] = k * arr[i - 1] + (1 - k) * arr[i]
phase = 2 * np.pi * np.cumsum(np.interp(ts, ft, hz)) / SR
tone = (np.sin(phase) + 0.12 * np.sin(3 * phase)) * np.interp(ts, ft, ta)   # a soft, alias-free cousin of the console's triangle
mix = MASTER * (hiss + tone)
mix = np.tanh(1.0 * mix / np.abs(mix).max()) / np.tanh(1.0)   # soft limiter, like the console's compressor
fade = np.minimum(1, np.minimum(ts / 0.5, (DUR - ts) / 1.0))
mix *= 0.89 * fade
wav = OUT / "hidrogeno_20261119.wav"
with wave.open(str(wav), "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes((mix * 32767).astype("<i2").tobytes())
mp3 = OUT / "hidrogeno_20261119.mp3"
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-codec:a", "libmp3lame", "-b:a", "96k", str(mp3)], check=True)
wav.unlink()
tl = [dict(t=round(f["t"], 2), l=None if f["l"] is None else round(f["l"], 1), v=round(f["v"], 1) if f["found"] else None,
           hz=round(float(h)) if f["found"] else None, pct=round(f["peak"] * 100, 1)) for f, h in zip(frames[::10], hz[::10])]
(OUT / "hidrogeno_20261119.json").write_text(json.dumps(dict(duration_s=DUR, source="ALMITA NUCLEO 19-11-2026", timeline=tl)))
print(f"{mp3} {mp3.stat().st_size // 1024} KB, {DUR:.0f} s")
for f in frames[::40]:
    if f["found"]:
        print(f"t={f['t']:5.1f}s l={f['l']:+6.1f} v={f['v']:+6.1f} km/s tone={440 * 2 ** (-f['v'] / OCTAVE_KMS):5.0f} Hz peak={f['peak']*100:4.1f} %")

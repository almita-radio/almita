"""Build the SDR simulator's sky from the coarse GASS download (demo/fetch_gass_rows.py).

Input : data/reference/hi/gass_south_rows/g<file>_c<chan>.npy + header_<file>.txt (every 12th row of the ZEA south
        cap, every 2nd channel, -250..+250 km/s LSR).
Output: data/reference/hi/gass_south_rows/gass_sky.npz
        ra_deg, dec_deg (N,)  pixel centres (every 12th row and column: ~1 deg, ZEA = equal area)
        v_km_s (C,)           LSR velocity, ascending
        t_k (N, C) float32    brightness temperature, K (pixels with any NaN dropped)
The simulator averages these pixels through ALMITA's 20 deg Gaussian beam (demo/fake_instrument.py GassSky).
Usage: python demo/build_gass_sky.py"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "reference" / "hi" / "gass_south_rows"
OUT = SRC / "gass_sky.npz"
STEP = 12
GASS_HDR = 8640   # true GASS header length (3 FITS blocks)


def main() -> int:
    from astropy.io import fits
    from astropy.wcs import WCS
    import json
    files = sorted({int(m.group(1)) for p in SRC.glob("g*_c*.npy") if (m := re.match(r"g(\d+)_c(\d+)\.npy$", p.name))})
    if not files:
        raise SystemExit(f"no GASS rows in {SRC} - run demo/fetch_gass_rows.py first")
    planes, vel, hdr0 = [], [], None
    for fi in files:
        h = fits.Header.fromstring((SRC / f"header_{fi:02d}.txt").read_bytes().decode("ascii", "replace"))
        hdr0 = hdr0 or h
        chans = sorted(int(re.search(r"_c(\d+)", p.name).group(1)) for p in SRC.glob(f"g{fi:02d}_c*.npy"))
        n3 = int(h["NAXIS3"])
        expected = list(range(0, n3, 2))
        if chans != expected:
            raise SystemExit(f"file {fi:02d}: {len(chans)} of {len(expected)} channels on disk - download not finished")
        for ch in chans:
            planes.append(np.load(SRC / f"g{fi:02d}_c{ch:02d}.npy"))
            vel.append((h["CRVAL3"] + (ch + 1 - h["CRPIX3"]) * h["CDELT3"]) / 1000.0)
    cube = np.stack(planes, axis=-1)                       # (rows, 2250, C)
    cube = cube[:, STEP // 2::STEP, :]                     # every 12th column too -> ~1 deg
    rows = np.arange(STEP // 2, 2250, STEP)
    cols = np.arange(STEP // 2, 2250, STEP)
    # The first download (2026-12-15) read rows as if the header were 1 block (2880 bytes); it is 3 (8640), so each
    # fetched "row" r is the flat pixel run starting 1440 px early: tail of row r-1 + head of row r. Map every sample
    # to its true pixel instead of re-downloading (1 px = 0.08 deg of y error at worst, irrelevant at ~1 deg).
    lay = SRC / "layout.json"
    off = json.loads(lay.read_text())["data_offset"] if lay.exists() else 2880
    shift = (GASS_HDR - off) // 4
    C, R = np.meshgrid(cols, rows)
    flat = R * 2250 + C - shift
    Y, X = flat // 2250, flat % 2250
    w = WCS(hdr0, naxis=2)
    ra, dec = w.wcs_pix2world(X.ravel(), Y.ravel(), 0)
    t = cube.reshape(-1, cube.shape[-1])
    ok = np.isfinite(t).all(axis=1) & np.isfinite(ra) & np.isfinite(dec)
    v = np.asarray(vel)
    order = np.argsort(v)
    np.savez_compressed(OUT, ra_deg=ra[ok].astype(np.float32), dec_deg=dec[ok].astype(np.float32),
                        v_km_s=v[order].astype(np.float32), pix_deg=np.float32(STEP * abs(hdr0["CDELT1"])), t_k=t[ok][:, order].astype(np.float32),
                        source="GASS III (Parkes), coarse copy: every 12th pixel (~1 deg), every 2nd channel")
    print(f"{OUT}: {ok.sum()} pixels, Dec {dec[ok].min():.1f}..{dec[ok].max():.1f}, "
          f"{v.size} channels {v.min():.1f}..{v.max():.1f} km/s, Tmax {np.nanmax(t[ok]):.1f} K")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Fetch a coarse copy of GASS III (Parkes, Dec < +1) for the SDR simulator: every STEP-th row of every 2nd channel,
-250..+250 km/s LSR, by HTTP multi-range requests (Felipe 2026-12-15: zenith 60x60 deg at any hour; CDS/HI4PI down).
Output: data/reference/hi/gass_south_rows/<file>_c<chan>.npy (rows x 2250 float32) + header_<file>.txt. Resumable."""
from __future__ import annotations
import concurrent.futures as cf, re, sys, time, urllib.request
from pathlib import Path
import numpy as np
URL = "https://www.parkes.atnf.csiro.au/research/GASS/SERVER/gass_{:02d}.zea.fits"
OUT = Path(__file__).resolve().parents[1] / "data" / "reference" / "hi" / "gass_south_rows"
N, HDR, ROW = 2250, 8640, 2250 * 4   # the GASS headers are 3 FITS blocks (END at byte 7440), checked 2026-12-15
STEP, PER_REQ = 12, 5   # the Parkes server hangs on >= 10 ranges per request (2026-12-15)
ROWS = list(range(STEP // 2, N, STEP))

def get(url, ranges):
    req = urllib.request.Request(url, headers={"Range": "bytes=" + ",".join(f"{a}-{b}" for a, b in ranges),
                                               "User-Agent": "almita-sdr-sim/1"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body, ctype = r.read(), r.headers.get("Content-Type", "")
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 4: raise
            time.sleep(3 * (attempt + 1))
    if len(ranges) == 1 and "multipart" not in ctype:
        return [body]
    bnd = re.search(r"boundary=(\S+)", ctype).group(1).encode()
    parts = []
    for chunk in body.split(b"--" + bnd)[1:]:
        if chunk.startswith(b"--"): break
        head, _, data = chunk.partition(b"\r\n\r\n")
        m = re.search(rb"Content-Range: bytes (\d+)-(\d+)", head, re.I)
        a, b = int(m.group(1)), int(m.group(2))
        parts.append((a, data[: b - a + 1]))
    parts.sort()
    return [p[1] for p in parts]

def plane(fi, ch):
    out = OUT / f"g{fi:02d}_c{ch:02d}.npy"
    if out.exists(): return out.name, "skip"
    base = HDR + ch * N * ROW
    rows = []
    for k in range(0, len(ROWS), PER_REQ):
        rr = ROWS[k:k + PER_REQ]
        rows += get(URL.format(fi), [(base + r * ROW, base + (r + 1) * ROW - 1) for r in rr])
    a = np.frombuffer(b"".join(rows), dtype=">f4").reshape(len(ROWS), N).astype(np.float32)
    np.save(out.with_suffix(".tmp.npy"), a); out.with_suffix(".tmp.npy").rename(out)
    return out.name, "ok"

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = []
    for fi in range(6, 16):
        hp = OUT / f"header_{fi:02d}.txt"
        if not hp.exists():
            hp.write_bytes(get(URL.format(fi), [(0, HDR - 1)])[0])
        lay = OUT / "layout.json"
        if not lay.exists():
            lay.write_text('{"data_offset": %d}\n' % HDR)  # byte offset the rows were read from; build_gass_sky.py corrects others
        n3 = int(re.search(rb"NAXIS3\s*=\s*(\d+)", hp.read_bytes()).group(1))
        jobs += [(fi, ch) for ch in range(0, n3, 2)]
    print("planes", len(jobs), "rows/plane", len(ROWS), flush=True)
    done = 0
    with cf.ThreadPoolExecutor(8) as ex:
        for name, st in ex.map(lambda j: plane(*j), jobs):
            done += 1
            if done % 10 == 0 or done == len(jobs): print(done, name, st, flush=True)
    print("DONE", done, flush=True)

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""ALMITA Allan logger (BL-113): hold the SDR and record one mean power spectrum per block of CONTIGUOUS IQ, for as
long as asked, so allan.py can tell how long the receiver can integrate before drifts win.

Same SDR discipline as every acquisition: rtl_tcp through the usual port (the notebook forwarder; with the web's SDR
switch on SIM that is the simulator), explicit tuning to the operating configuration (sdr_tuning.tune_explicitly,
rtl_tcp acknowledgement required), RTL AGC off, fixed gain. Nothing retunes during the run.

Blocks are pipelined: the next block is requested as soon as the previous one is complete and its FFT runs in a
worker thread meanwhile, so almost no IQ is lost between blocks. The IQ actually discarded between blocks is counted
from the consumer's telemetry and written per row (dropped_s), never guessed.

The raw IQ is NOT kept (4.8 MB/s). Output, data/allan/runs/<start UTC>_<label>/:
  run.json      configuration, observer, code commit, label/notes (WHERE the receiver was: load indoors, sky...),
                the tuning record, file layouts
  rows.csv      one row per block: utc, unix start, duration, dropped_s, status, power, ADC level, clipping
  spectra.f32   float32 little-endian, spectrum_nfft per row, mean |FFT|^2 (Hann), fftshifted; bin k is
                center_frequency_hz + (k - nfft/2) * sample_rate_hz / nfft; NaN row = failed block
At the end allan.py analyses the run (allan_report.json, allan.png) unless --no-analyze.

It never moves the mount. It refuses to start while another SDR user runs (capture.py, a web job, the TRANSIT
logger, the AUDIO sampler, the SURVEY or EXPERIMENT pilots). Stop with SIGINT (Ctrl-C): the current block is finished
and the run closed cleanly.

Examples:
  python allan_logger.py --minutes 120 --label load_indoor --notes "50 ohm load on the LNA input, box closed"
  python allan_logger.py --minutes 90 --label sky_cold --notes "roof, tracking a cold field, FS off"
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import signal
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

ROOT = Path(__file__).resolve().parent
RUNS_DIR = ROOT / "data" / "allan" / "runs"
DEFAULT_NFFT = 2048            # 1.17 kHz channels at 2.4 MS/s (~0.25 km/s): ~29 MB per hour of spectra
DEFAULT_BLOCK_S = 1.0
BLOCKING_UNITS = ("almita-transit-logger.service", "almita-sdr-audio.service", "almita-survey.service",
                  "almita-experiment.service")
ROW_FIELDS = ("index", "utc", "t_start_unix", "duration_s", "dropped_s", "status", "power_db", "adc_std_codes",
              "adc_mean_i", "adc_mean_q", "clipping_fraction", "error")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def block_spectrum(raw: np.ndarray, nfft: int) -> Dict[str, Any]:
    """Mean power spectrum (Hann, fftshifted, linear) and ADC level numbers from interleaved uint8 IQ."""
    x = np.asarray(raw, dtype=np.uint8)
    i_, q_ = x[0::2].astype(np.float32), x[1::2].astype(np.float32)
    z = (i_ - 127.4) + 1j * (q_ - 127.4)
    m = len(z) // nfft
    if m < 1:
        raise ValueError("block shorter than one FFT frame")
    frames = z[:m * nfft].reshape(m, nfft) * np.hanning(nfft).astype(np.float32)
    spec = np.fft.fftshift((np.abs(np.fft.fft(frames, axis=1)) ** 2).mean(axis=0)).astype(np.float32)
    clip = float(np.mean((x == 0) | (x == 255)))
    inner = slice(int(nfft * 0.1), int(nfft * 0.9))
    return {"spectrum": spec, "power_db": round(float(10 * np.log10(spec[inner].sum())), 5),
            "adc_std_codes": round(float(np.sqrt((i_.var() + q_.var()) / 2)), 3),
            "adc_mean_i": round(float(i_.mean()), 3), "adc_mean_q": round(float(q_.mean()), 3),
            "clipping_fraction": clip}


def code_commit() -> Optional[str]:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short=10", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def busy_reason() -> Optional[str]:
    """Why the SDR is not free, or None."""
    for unit in BLOCKING_UNITS:
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
        if r.stdout.strip() in ("active", "activating"):
            return f"{unit} is running"
    try:
        import transit_logger
        return transit_logger.sdr_busy()
    except Exception as exc:  # noqa: BLE001
        return f"cannot check other SDR users: {exc}"


class AllanRun:
    def __init__(self, root: Path, started: datetime, label: str, meta: Dict[str, Any]):
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:40] or "run"
        self.dir = Path(root) / f"{started.strftime('%Y%m%dT%H%M%SZ')}_{safe}"
        self.dir.mkdir(parents=True, exist_ok=False)
        self.meta = {"schema": "almita.allan_run.v1", **meta,
                     "files": {"rows.csv": "one row per block; 'index' = row of spectra.f32 + 1",
                               "spectra.f32": "float32 LE, spectrum_nfft per row, mean |FFT|^2 (Hann), fftshifted; bin k "
                                              "is center_frequency_hz + (k - nfft/2) * sample_rate_hz / nfft; NaN = failed"}}
        self.index = 0
        self.write_meta()

    def write_meta(self) -> None:
        tmp = self.dir / "run.json.tmp"
        tmp.write_text(json.dumps(self.meta, indent=2, default=str))
        tmp.replace(self.dir / "run.json")

    def add(self, row: Dict[str, Any], spectrum: Optional[np.ndarray], nfft: int) -> None:
        self.index += 1
        p = self.dir / "rows.csv"
        new = not p.is_file()
        with open(p, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=ROW_FIELDS)
            if new:
                w.writeheader()
            w.writerow({k: ({**row, "index": self.index}).get(k) for k in ROW_FIELDS})
        sp = np.full(nfft, np.nan, np.float32) if spectrum is None else np.asarray(spectrum, np.float32)
        with open(self.dir / "spectra.f32", "ab") as fh:
            fh.write(sp.astype("<f4").tobytes())


async def run(args: argparse.Namespace) -> Path:
    import sdr_tuning
    import sdr_device
    from sdr_capture import SDRCapture
    if sdr_device.is_sim() and not args.allow_sim:
        raise SystemExit("the web's SDR switch is on SIM: this would measure the simulator, not the receiver. "
                         "Switch it to REAL, or pass --allow-sim for a code test")
    reason = busy_reason()
    if reason:
        raise SystemExit(f"SDR not free: {reason}")
    operating = sdr_tuning.operating_config()
    fs = int(operating["sample_rate_hz"])
    gain = float(args.gain if args.gain is not None else operating["gain_db"])
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGINT, stop.set)
    started = utcnow()
    sdr = SDRCapture("network", args.host, args.port, verbose=False)
    sdr.compact_console = True
    await sdr.connect()
    try:
        tuning = await sdr_tuning.tune_explicitly(sdr, operating["center_frequency_hz"], fs, gain, operating=operating)
        if not str(tuning.get("rtl_agc", "")).startswith("off"):
            raise RuntimeError(f"RTL AGC not confirmed off: {tuning.get('rtl_agc')}")
        await sdr.flush_buffer()
        try:
            observer = json.loads((ROOT / "observer_config.json").read_text()).get("observer")
        except Exception:  # noqa: BLE001
            observer = None
        rec = AllanRun(RUNS_DIR if args.output_dir is None else args.output_dir, started, args.label, {
            "label": args.label, "notes": args.notes, "started_utc": iso(started), "host": socket.gethostname(),
            "code_commit": code_commit(), "sdr_device": sdr_device.current(), "rtl_tcp": f"{args.host}:{args.port}",
            "center_frequency_hz": tuning["applied"]["center_frequency_hz"], "sample_rate_hz": fs,
            "gain_db": tuning["applied"]["gain_db"], "block_seconds": args.block_seconds, "spectrum_nfft": args.nfft,
            "requested_minutes": args.minutes, "observer": observer, "tuning": tuning})
        print(f"Allan run -> {rec.dir}  ({args.block_seconds:g} s blocks, {args.minutes:g} min, Ctrl-C to stop)", flush=True)
        deadline = time.monotonic() + args.minutes * 60.0
        pending = None   # (row, future) of the block whose FFT is running

        async def finish(item) -> None:
            row, fut = item
            try:
                res = await fut
                rec.add({**row, "status": "OK", **{k: v for k, v in res.items() if k != "spectrum"}}, res["spectrum"], args.nfft)
            except Exception as exc:  # noqa: BLE001
                rec.add({**row, "status": "FAILED", "error": f"fft: {exc}"}, None, args.nfft)

        while not stop.is_set() and time.monotonic() < deadline:
            disc0 = sdr.get_network_telemetry().get("bytes_discarded", 0)
            t_start = time.time()
            cap = asyncio.ensure_future(sdr.capture_iq(args.block_seconds, fs))
            if pending is not None:
                await finish(pending)
                pending = None
            try:
                raw = await cap
            except Exception as exc:  # noqa: BLE001 - one failed block is recorded, then the run stops honestly
                rec.add({"utc": iso(datetime.fromtimestamp(t_start, timezone.utc)), "t_start_unix": f"{t_start:.4f}",
                         "status": "FAILED", "error": f"capture: {exc}"}, None, args.nfft)
                print(f"capture failed, run stopped: {exc}", flush=True)
                break
            disc1 = sdr.get_network_telemetry().get("bytes_discarded", 0)
            row = {"utc": iso(datetime.fromtimestamp(t_start, timezone.utc)), "t_start_unix": f"{t_start:.4f}",
                   "duration_s": round(time.time() - t_start, 4), "dropped_s": round((disc1 - disc0) / (2.0 * fs), 5)}
            pending = (row, loop.run_in_executor(None, block_spectrum, raw, args.nfft))
            if rec.index and rec.index % 60 == 0:
                print(f"  {rec.index} blocks", flush=True)
        if pending is not None:
            await finish(pending)
        rec.meta.update(stopped_utc=iso(utcnow()), blocks=rec.index,
                        stopped_by="SIGINT" if stop.is_set() else "duration or capture failure")
        rec.write_meta()
        return rec.dir
    finally:
        await sdr.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ALMITA Allan logger (BL-113)", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, default=120.0)
    ap.add_argument("--label", required=True, help="where the receiver is, e.g. load_indoor, sky_cold, sky_plane")
    ap.add_argument("--notes", default="", help="free text: setup, what is connected, weather...")
    ap.add_argument("--block-seconds", type=float, default=DEFAULT_BLOCK_S)
    ap.add_argument("--nfft", type=int, default=DEFAULT_NFFT)
    ap.add_argument("--gain", type=float, default=None, help="default: the operating gain in observer_config.json")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1234)
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--no-analyze", action="store_true")
    ap.add_argument("--allow-sim", action="store_true", help="run against the SDR simulator (code tests only)")
    a = ap.parse_args(argv)
    if a.nfft < 64 or a.nfft & (a.nfft - 1):
        ap.error("--nfft must be a power of two >= 64")
    run_dir = asyncio.run(run(a))
    print(f"run closed: {run_dir}", flush=True)
    if not a.no_analyze:
        import allan
        rep = allan.analyse(run_dir, ROOT / "data" / "runtime" / "temperature")
        print(json.dumps({k: rep.get(k) for k in ("rows_used", "timing", "summary", "warnings", "error")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""ALMITA TRANSIENT watch: point at a target, track it, and listen for millisecond pulses and slow bursts live.

One batch = GOTO + tracking (SOLAR for the Sun, SIDEREAL otherwise), then `--minutes` of raw IQ from rtl_tcp in
chunks of `--chunk-seconds`, each searched by transient_search.py WHILE the next one is being recorded (the search
of a 4 s chunk takes ~0.3 s on the notebook, 2026-12-20). The chunks are NOT contiguous: rtl_tcp bytes that arrive
between two capture_iq() requests are discarded, so every gap is measured and logged, and the duty cycle is in the
summary. Chunks are never stitched: a phase jump at a junction would look like a broadband (UNDISPERSED) spike.

Same rules as LOBE (lobe_transit.py): fixed gain, the RTL2832's own AGC switched off on this connection and
CONFIRMED by rtl_tcp's acknowledgement (refuses to run otherwise); one mover at a time (indi_telescope_control
claims mount_lock on GOTO); on STOP (SIGINT) or failure the mount is stopped and the stop confirmed (mount_stop).
At the end of a COMPLETE batch the mount is stopped too: the next batch re-points from scratch.

Outputs in --output-dir:
  candidates.jsonl   one line per candidate (UTC, S/N, DM, width, class, in_dm_window, snippet file)
  snippets/          cand_NNNN.npz: waterfall (+-0.1 s, normalised, float16) and ~1 s of raw IQ (uint8); capped
  lightcurve.npy     band power in ~10 ms bins over the whole batch, NaN in gaps; lightcurve.json its time axis
  summary.json       live progress + final: duty cycle, gaps, clipping, counts by class, injection tests,
                     slow events (slow_search over the light curve), status

Modes: live (default) | --no-mount (bench: SDR only, the mount is never touched) | --iq-file F.h5 ... (offline
replay of HDF5 IQ captures: no SDR, no mount).

  python3 transient_watch.py --sun --minutes 20 --output-dir data/transient/SUN-test
  python3 transient_watch.py --ra-hours 19.5821 --dec-deg 21.8967 --target-dm 332.7 --minutes 20 --output-dir ...
  python3 transient_watch.py --no-mount --minutes 60 --output-dir data/transient/BENCH-load   # bench with the load
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np

import transient_search as T

ROOT = Path(__file__).resolve().parent
SNIPPET_HALF_S = 0.1          # waterfall half-window
RAW_HALF_S = 0.5              # raw IQ half-window
GAP_LOG_S = 0.05              # gaps longer than this are listed individually (all are summed)
MAX_GAPS_LISTED = 500


def utc_iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, default=float))
    os.replace(tmp, path)


def sun_radec(t: Optional[float] = None) -> tuple:
    from astropy_offline import configure_astropy_offline
    configure_astropy_offline()
    from astropy.coordinates import get_sun
    from astropy.time import Time
    s = get_sun(Time(t if t is not None else time.time(), format="unix"))
    return float(s.ra.hour) % 24.0, float(s.dec.deg)


class Batch:
    """The search state of one batch: candidates, light curve, gaps, summary. No I/O to devices - testable."""

    def __init__(self, out: Path, *, center_hz: float, sample_rate_hz: float, threshold: float, dm_max: float,
                 target: Dict[str, Any], target_dm: Optional[float], dm_window: float, max_snippets: int,
                 injection_every: int, injection_dm: float, mode: str, log: Callable[[str], None] = print):
        self.out = out
        (out / "snippets").mkdir(parents=True, exist_ok=True)
        self.fc, self.fs, self.threshold, self.dm_max = center_hz, sample_rate_hz, threshold, dm_max
        self.target_dm, self.dm_window = target_dm, dm_window
        self.max_snippets, self.injection_every, self.injection_dm = max_snippets, injection_every, injection_dm
        self.log = log
        self.cand_path = out / "candidates.jsonl"
        self.cand_path.write_text("")
        self.n_cand = 0
        self.n_snip = 0
        self.counts: Dict[str, int] = {"DISPERSED": 0, "UNDISPERSED": 0, "NARROWBAND": 0, "IN_DM_WINDOW": 0}
        self.top: List[Dict[str, Any]] = []
        self.lc: List[float] = []
        self.lc_t0: Optional[float] = None
        self.lc_bin: Optional[float] = None
        self.gaps: List[Dict[str, Any]] = []
        self.gap_total = 0.0
        self.recorded_s = 0.0
        self.searched_s = 0.0
        self.chunks = 0
        self.clip_max = 0.0
        self.clip_sum = 0.0
        self.injections: List[Dict[str, Any]] = []
        self.last_end: Optional[float] = None
        self.first_start: Optional[float] = None
        self.process_s: List[float] = []
        self.summary: Dict[str, Any] = {"schema": 1, "status": "RUNNING", "mode": mode, "target": target,
                                        "center_frequency_hz": center_hz, "sample_rate_hz": sample_rate_hz,
                                        "threshold": threshold, "dm_max": dm_max, "target_dm": target_dm,
                                        "dm_window": dm_window, "fluence_note": T.fluence_limit_note(),
                                        "started_utc": None}

    # ---------------------------------------------------------------------------------------------- per chunk
    def add_chunk(self, raw: np.ndarray, t_start: float) -> Dict[str, Any]:
        """Search one chunk recorded from t_start (unix s). Returns the search result (without arrays)."""
        t0 = time.perf_counter()
        dur = (len(raw) // 2) / self.fs
        if self.first_start is None:
            self.first_start = t_start
            self.summary["started_utc"] = utc_iso(t_start)
        if self.last_end is not None:
            gap = t_start - self.last_end
            if gap > 0:
                self.gap_total += gap
                if gap > GAP_LOG_S and len(self.gaps) < MAX_GAPS_LISTED:
                    self.gaps.append({"after_utc": utc_iso(self.last_end), "gap_s": round(gap, 4)})
        self.last_end = t_start + dur
        res = T.search_chunk(raw, self.fc, self.fs, threshold=self.threshold, dm_max=self.dm_max, keep_data=True)
        zc, good, power = res.pop("_zc", None), res.pop("_good", None), res.pop("_power", None)   # absent if too short
        self.chunks += 1
        self.recorded_s += dur
        self.searched_s += max(0, res["n_spectra"] - res.get("max_shift", 0)) * res["dt_s"]
        clip = res.get("clipping") or 0.0
        self.clip_max = max(self.clip_max, clip)
        self.clip_sum += clip
        self._add_lightcurve(res["lightcurve"], res["lightcurve_bin_s"], t_start)
        for c in res["candidates"]:
            self._add_candidate(c, t_start, raw, zc, good, res["dt_s"])
        if self.injection_every and (self.chunks - 1) % self.injection_every == 0 and power is not None:
            inj = T.injection_test(raw, self.fc, self.fs, dm=self.injection_dm, dm_max=self.dm_max,
                                   threshold=self.threshold, power=power)
            inj["chunk"] = self.chunks - 1
            inj["utc"] = utc_iso(t_start)
            self.injections.append(inj)
            if not inj["ok"]:
                self.log(f"INJECTION TEST FAILED at chunk {self.chunks - 1}: {inj.get('reason') or inj.get('found')}")
        self.process_s.append(time.perf_counter() - t0)
        res.pop("lightcurve", None)
        return res

    def _add_lightcurve(self, values: List[float], bin_s: Optional[float], t_start: float) -> None:
        if not values or not bin_s:
            return
        if self.lc_t0 is None:
            self.lc_t0, self.lc_bin = t_start, bin_s
        idx = int(round((t_start - self.lc_t0) / self.lc_bin))
        if idx > len(self.lc):
            self.lc.extend([float("nan")] * (idx - len(self.lc)))
        elif idx < len(self.lc):                 # clock jitter: never overwrite, append
            idx = len(self.lc)
        self.lc.extend(values)

    def _add_candidate(self, c: Dict[str, Any], t_start: float, raw: np.ndarray, zc: np.ndarray, good: np.ndarray,
                       dt: float) -> None:
        c = dict(c)
        c["utc"] = utc_iso(t_start + c["t_s"])
        c["chunk"] = self.chunks - 1
        c["in_dm_window"] = bool(self.target_dm is not None and c["class"] == "DISPERSED"
                                 and abs(c["dm"] - self.target_dm) <= self.dm_window)
        self.counts[c["class"]] = self.counts.get(c["class"], 0) + 1
        if c["in_dm_window"]:
            self.counts["IN_DM_WINDOW"] += 1
        if self.n_snip < self.max_snippets:
            name = f"cand_{self.n_cand:04d}.npz"
            s = c["sample"]
            h = int(round(SNIPPET_HALF_S / dt))
            a, b = max(0, s - h), min(zc.shape[1], s + h)
            wf = T.expand_channels(np.ascontiguousarray(zc[:, a:b]), good).astype(np.float16)
            spc = int(round(dt * self.fs))                       # complex samples per spectrum
            ra, rb = max(0, (s * spc - int(RAW_HALF_S * self.fs)) * 2), min(len(raw), (s * spc + int(RAW_HALF_S * self.fs)) * 2)
            np.savez_compressed(self.out / "snippets" / name, waterfall=wf, waterfall_first_sample=a, dt_s=dt,
                                raw_iq_u8=np.asarray(raw[ra:rb], dtype=np.uint8), raw_first_byte=ra,
                                center_hz=self.fc, sample_rate_hz=self.fs, candidate=json.dumps(c))
            c["snippet"] = f"snippets/{name}"
            self.n_snip += 1
        self.n_cand += 1
        with open(self.cand_path, "a") as fh:
            fh.write(json.dumps(c) + "\n")
        self.top.append(c)
        self.top.sort(key=lambda x: -x["snr"])
        del self.top[10:]

    # ---------------------------------------------------------------------------------------------- outputs
    def write(self, status: Optional[str] = None, final: bool = False) -> Dict[str, Any]:
        if status:
            self.summary["status"] = status
        wall = (self.last_end - self.first_start) if (self.first_start is not None and self.last_end is not None) else 0.0
        inj_ok = sum(1 for i in self.injections if i.get("ok"))
        self.summary.update({
            "updated_utc": utc_iso(time.time()), "chunks": self.chunks, "recorded_s": round(self.recorded_s, 2),
            "searched_s": round(self.searched_s, 2), "wall_s": round(wall, 2),
            "duty_cycle": round(self.recorded_s / wall, 4) if wall > 0 else None,
            "search_duty_cycle": round(self.searched_s / wall, 4) if wall > 0 else None,
            "gap_total_s": round(self.gap_total, 3), "gaps": self.gaps[:50], "gaps_listed": len(self.gaps),
            "clipping_max": round(self.clip_max, 6), "clipping_mean": round(self.clip_sum / self.chunks, 6) if self.chunks else None,
            "candidates": self.n_cand, "counts": self.counts, "top": self.top,
            "injection_tests": len(self.injections), "injection_ok": inj_ok,
            "injections": self.injections[-20:],
            "process_s_mean": round(float(np.mean(self.process_s)), 3) if self.process_s else None,
            "process_s_max": round(float(np.max(self.process_s)), 3) if self.process_s else None,
        })
        if self.lc:
            arr = np.asarray(self.lc, dtype=np.float32)
            np.save(self.out / "lightcurve.npy", arr)
            _write_json(self.out / "lightcurve.json", {"t0_utc": utc_iso(self.lc_t0), "t0_unix": self.lc_t0,
                                                       "bin_s": self.lc_bin, "n": int(arr.size),
                                                       "unit": "band power, linear, arbitrary (fixed gain)"})
        if final:
            ev = T.slow_search(self.lc, self.lc_bin or T.LIGHTCURVE_DT_S) if self.lc else []
            for e in ev:
                e["utc"] = utc_iso(self.lc_t0 + e["t_s"])
            self.summary["slow_events"] = ev
            self.summary["ended_utc"] = utc_iso(time.time())
        _write_json(self.out / "summary.json", self.summary)
        return self.summary


class TransientWatch:
    """Devices + timing around a Batch. sdr / telescope / tune / mount_stop are injectable (tests use fakes)."""

    def __init__(self, args, *, sdr=None, telescope=None, tune=None, stop_mount=None, clock=time.time,
                 log: Optional[Callable[[str], None]] = None):
        self.a = args
        self.out = Path(args.output_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.sdr, self.telescope, self._tune, self._stop_mount = sdr, telescope, tune, stop_mount
        self.clock = clock
        self.log = log or (lambda m: print(f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} UTC  {m}", flush=True))
        self.tuning: Optional[Dict[str, Any]] = None
        self.moved = False
        if args.sun:
            target = {"id": "sun", "sun": True}
        elif args.ra_hours is not None:
            target = {"id": args.target_id or "target", "ra_hours": args.ra_hours, "dec_deg": args.dec_deg}
        else:
            target = {"id": "none (no mount)"}
        self.target = target
        mode = "iq-file" if args.iq_file else ("no-mount" if args.no_mount else "live")
        self.batch = Batch(self.out, center_hz=args.center_freq, sample_rate_hz=args.sample_rate,
                           threshold=args.threshold, dm_max=args.dm_max, target=target, target_dm=args.target_dm,
                           dm_window=args.dm_window, max_snippets=args.max_snippets,
                           injection_every=args.injection_every, injection_dm=args.injection_dm or (args.target_dm or 333.0),
                           mode=mode, log=self.log)

    # ---------------------------------------------------------------------------------------------- devices
    async def connect(self) -> None:
        a = self.a
        if self.telescope is None and not a.no_mount:
            from indi_telescope_control import INDITelescopeControl
            self.telescope = INDITelescopeControl(a.host, a.port, a.device, a.verbose)
            self.telescope.compact_console = True
            if not await self.telescope.connect():
                raise RuntimeError("INDI connection failed")
        if self.sdr is None:
            from sdr_capture import SDRCapture
            self.sdr = SDRCapture("network", a.sdr_host, a.sdr_port, verbose=a.verbose)
            await self.sdr.connect()
        tune = self._tune
        if tune is None:
            import sdr_tuning
            tune = lambda sdr, fc, fs, g: sdr_tuning.tune_explicitly(sdr, fc, fs, g, operating=sdr_tuning.operating_config())  # noqa: E731
        self.tuning = await tune(self.sdr, a.center_freq, a.sample_rate, a.gain)
        if not str((self.tuning or {}).get("rtl_agc", "")).startswith("off"):
            raise RuntimeError(f"RTL AGC not confirmed off: {(self.tuning or {}).get('rtl_agc')}")
        self.batch.summary["tuning"] = {k: self.tuning.get(k) for k in ("rtl_agc", "applied", "requested") if k in self.tuning}
        self.batch.summary["gain_db"] = a.gain
        self.log(f"tuned {a.center_freq / 1e6:.6f} MHz, {a.sample_rate / 1e6:g} MS/s, gain {a.gain:.1f} dB, RTL AGC {self.tuning['rtl_agc']}")

    async def point(self) -> None:
        if self.a.no_mount or self.telescope is None:
            return
        tel = self.telescope
        if self.target.get("sun"):
            ra, dec = sun_radec(self.clock())
            mode = "solar"
        else:
            ra, dec = float(self.target["ra_hours"]), float(self.target["dec_deg"])
            mode = "sidereal"
        self.moved = True
        await tel.set_track_mode(mode)
        if not await tel.wait_track_mode(mode, timeout=5.0):
            raise RuntimeError(f"track mode {mode} not confirmed")
        if not await tel.goto(ra, dec):
            raise RuntimeError(f"GOTO {ra:.4f} h {dec:+.3f} deg failed")
        await tel.set_tracking(True)
        if not await tel.wait_tracking_state(True, timeout=5.0):
            raise RuntimeError("tracking did not confirm ON")
        self.batch.summary["pointing"] = {"ra_hours": round(ra, 5), "dec_deg": round(dec, 4), "track_mode": mode,
                                          "utc": utc_iso(self.clock())}
        self.log(f"pointed at {self.target['id']}: RA {ra:.4f} h Dec {dec:+.3f} deg, tracking {mode} ON")

    async def stop_mount(self) -> Optional[Dict[str, Any]]:
        if not self.moved or self.telescope is None:
            return None
        stop = self._stop_mount
        if stop is None:
            import mount_stop
            stop = lambda tel: mount_stop.stop_mount_and_confirm(tel, log=self.log)  # noqa: E731
        try:
            rep = await stop(self.telescope)
            self.batch.summary["mount_stop"] = {"confirmed": (rep or {}).get("confirmed")}
            return rep
        except Exception as exc:  # noqa: BLE001
            self.log(f"mount stop failed: {exc}")
            self.batch.summary["mount_stop"] = {"confirmed": False, "error": str(exc)[:300]}
            return None

    async def close(self) -> None:
        for dev, names in ((self.sdr, ("close", "disconnect")), (self.telescope, ("disconnect", "close"))):
            if dev is None:
                continue
            for n in names:
                if hasattr(dev, n):
                    try:
                        await getattr(dev, n)()
                    except Exception:  # noqa: BLE001
                        pass
                    break

    # ---------------------------------------------------------------------------------------------- listening
    async def listen(self) -> None:
        """Record chunk k+1 while chunk k is searched in a worker thread."""
        a = self.a
        deadline = self.clock() + a.minutes * 60.0
        nxt = asyncio.ensure_future(self.sdr.capture_iq(a.chunk_seconds, a.sample_rate))
        pending: Optional[asyncio.Future] = None
        last_write = 0.0
        try:
            while True:
                raw = await nxt
                t_end = self.clock()
                t_start = t_end - (len(raw) // 2) / a.sample_rate
                more = t_end < deadline
                if more:
                    nxt = asyncio.ensure_future(self.sdr.capture_iq(a.chunk_seconds, a.sample_rate))
                if pending is not None:
                    await pending                                  # never two searches at once (bounded memory)
                pending = asyncio.ensure_future(asyncio.to_thread(self.batch.add_chunk, raw, t_start))
                if self.clock() - last_write > 10.0:
                    self.batch.write()
                    last_write = self.clock()
                if not more:
                    break
        finally:
            if pending is not None:
                try:
                    await pending
                except Exception as exc:  # noqa: BLE001
                    self.log(f"last chunk search failed: {exc}")
            if not nxt.done():
                nxt.cancel()
                try:
                    await nxt
                except BaseException:  # noqa: BLE001
                    pass

    async def run(self) -> int:
        status = "INCOMPLETE"
        try:
            await self.connect()
            await self.point()
            self.batch.write("RUNNING")
            await self.listen()
            status = "COMPLETE"
        except (KeyboardInterrupt, asyncio.CancelledError):
            status = "STOPPED"
            self.log("STOP received")
        except Exception as exc:  # noqa: BLE001 - mount stopped and data saved whatever happened
            status = f"FAILED: {type(exc).__name__}: {exc}"[:400]
            self.log(status)
        finally:
            await self.stop_mount()
            await self.close()
            s = self.batch.write(status, final=True)
        self.log(f"{status}: {s['chunks']} chunks, {s['recorded_s']:.0f} s recorded, duty {s['duty_cycle']}, "
                 f"{s['candidates']} candidates {s['counts']}, injection {s['injection_ok']}/{s['injection_tests']}, "
                 f"{len(s.get('slow_events') or [])} slow events")
        return 0 if status == "COMPLETE" else (2 if status == "STOPPED" else 1)


# ================================================================================================== offline replay

def replay_files(args, log=print) -> int:
    """--iq-file: search HDF5 captures chunk by chunk (no SDR, no mount). Times from the file's start attribute
    when it has one, else back to back from 0."""
    import h5py
    from sdr_capture import read_hdf5_iq_components
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    w = TransientWatch(args, sdr=object(), log=log)
    t_next = 0.0
    for f in args.iq_file:
        fs = args.sample_rate
        with h5py.File(f, "r") as h:
            i, q = read_hdf5_iq_components(h)
            attrs = dict(h.attrs)
        i, q = np.asarray(i), np.asarray(q)
        start = None
        for k in ("start_time_unix", "capture_start_unix", "timestamp_unix"):
            if k in attrs:
                start = float(attrs[k])
                break
        if start is None and "hdf5_completed_at" in attrs:
            try:
                done = datetime.fromisoformat(str(attrs["hdf5_completed_at"]).replace("Z", "+00:00")).timestamp()
                start = done - len(i) / fs            # approximate: written right after the capture
            except ValueError:
                pass
        raw = np.empty(2 * len(i), dtype=np.uint8)
        for dst, comp in ((slice(0, None, 2), i), (slice(1, None, 2), q)):
            raw[dst] = comp if comp.dtype == np.uint8 else np.clip(np.round(comp.astype(np.float32) * 128.0 + 127.4), 0, 255)
        t0 = start if start is not None else t_next
        step = int(args.chunk_seconds * fs) * 2
        for k in range(0, len(raw), step):
            w.batch.add_chunk(raw[k: k + step], t0 + (k // 2) / fs)
        t_next = t0 + len(i) / fs + 1.0
    s = w.batch.write("COMPLETE", final=True)
    log(f"replay: {s['chunks']} chunks, {s['candidates']} candidates {s['counts']}, injection {s['injection_ok']}/{s['injection_tests']}")
    return 0


# ================================================================================================== CLI

def parse_args(argv=None):
    cfg = {}
    try:
        cfg = json.loads((ROOT / "observer_config.json").read_text())
    except (OSError, ValueError):
        pass
    try:
        import sdr_tuning
        op = sdr_tuning.operating_config()
        fc_default, gain_default = sdr_tuning.operating_center_frequency_hz(), float(op.get("gain_db", 40.2))
    except Exception:  # noqa: BLE001 - offline/test environments: the frequency must then be given (single source)
        fc_default, gain_default = None, 40.2
    p = argparse.ArgumentParser(description="ALMITA TRANSIENT watch: ms pulses + slow bursts, live")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--sun", action="store_true", help="track the Sun (solar rate)")
    g.add_argument("--ra-hours", type=float)
    p.add_argument("--dec-deg", type=float)
    p.add_argument("--target-id", default=None)
    p.add_argument("--no-mount", action="store_true", help="bench: SDR only, the mount is never touched")
    p.add_argument("--iq-file", nargs="+", help="offline replay of HDF5 IQ captures (no SDR, no mount)")
    p.add_argument("--minutes", type=float, default=20.0)
    p.add_argument("--chunk-seconds", type=float, default=4.0)
    p.add_argument("--threshold", type=float, default=8.0)
    p.add_argument("--dm-max", type=float, default=1000.0)
    p.add_argument("--target-dm", type=float, default=None)
    p.add_argument("--dm-window", type=float, default=60.0)
    p.add_argument("--injection-every", type=int, default=75, help="chunks between injection self-tests (0 = never; first chunk always)")
    p.add_argument("--injection-dm", type=float, default=None)
    p.add_argument("--max-snippets", type=int, default=100)
    p.add_argument("--gain", type=float, default=gain_default)
    p.add_argument("--center-freq", type=int, default=fc_default)
    p.add_argument("--sample-rate", type=int, default=2_400_000)
    p.add_argument("--output-dir", default=f"data/transient/TR-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    p.add_argument("--host", default="localhost")
    p.add_argument("--port", type=int, default=7624)
    p.add_argument("--device", default=None, help="INDI device (default: the header's mount selector)")
    p.add_argument("--sdr-host", default="localhost")
    p.add_argument("--sdr-port", type=int, default=1234)
    p.add_argument("--verbose", action="store_true")
    a = p.parse_args(argv)
    if a.ra_hours is not None and a.dec_deg is None:
        p.error("--ra-hours needs --dec-deg")
    if not (a.sun or a.ra_hours is not None or a.no_mount or a.iq_file):
        p.error("give a target (--sun or --ra-hours/--dec-deg), or --no-mount, or --iq-file")
    if not (0.5 <= a.chunk_seconds <= 10):
        p.error("--chunk-seconds 0.5..10")
    if not (0.1 <= a.minutes <= 240):
        p.error("--minutes 0.1..240")
    if not (5 <= a.threshold <= 50):
        p.error("--threshold 5..50")
    if not (0 <= a.gain <= 50):
        p.error("--gain 0..50 dB")
    if a.center_freq is None:
        p.error("--center-freq: no operating frequency from sdr_tuning (observer_config.json) - give it explicitly")
    if a.device is None:
        try:
            import mount_device
            a.device = mount_device.current()
        except Exception:  # noqa: BLE001
            a.device = "LX200 OnStep"
    a._cfg_site = bool(cfg)
    return a


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.iq_file:
        return replay_files(args)
    signal.signal(signal.SIGTERM, signal.default_int_handler)   # a SIGTERM still saves and stops the mount
    try:
        return asyncio.run(TransientWatch(args).run())
    except KeyboardInterrupt:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

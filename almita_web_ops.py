"""REAL operations for the single-port web app.

This module launches the EXISTING ALMITA command lines as detached subprocesses and reports what they really did. It reimplements nothing:

    ALIGN      alignment.py                      (real INDI + real MAIN SDR; SYNC only on RUN with the operator's sync=true, under
                                                  alignment.py's confidence + max-offset guards; --dry-run = the plan preview)
    CALIBRATE  calibration_operational_realtest.py (real MAIN captures, read-only receiver config, no mount movement)
    REDUCE     almita_reduce.py  plan | run       (REDUCE V1, frozen)
    SCIENCE    almita_science.py plan | run       (SCIENCE V1, frozen)
    OBSERVE    stays in observation_orchestrator (its own routes in almita_orchestrator_server.py)

A job = one directory data/runtime/web_ops/<job_id>/ (job.json + job.log). The subprocess is started through a tiny detached runner
(this same file, `--runner`) so it survives a restart of the web service and its exit code is recorded on disk. Verdicts (PASS / PARTIAL / FAIL)
come ONLY from the real exit code and the real result artifacts the command wrote - never from the browser. Stop = SIGINT (never SIGTERM/SIGKILL).
Physical stages need the operator's typed confirmation and a fresh real preflight. Nothing here ever sends SYNC, PARK or a tracking change.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
OPS_DIR = ROOT / "data" / "runtime" / "web_ops"
PY = sys.executable
DATA = ROOT / "data"
SERVE_ROOTS = {"mosaic": DATA / "mosaic", "reduced": DATA / "reduced", "science": DATA / "science", "alignment": DATA / "alignment",
               "calibration": DATA / "calibration", "web_ops": OPS_DIR, "lobe": DATA / "lobe",
               "fswitch": DATA / "fswitch"}
SERVE_SUFFIXES = {".png": "image/png", ".json": "application/json", ".csv": "text/csv", ".txt": "text/plain", ".log": "text/plain", ".md": "text/plain",
                  ".svg": "image/svg+xml", ".pdf": "application/pdf"}
MAX_SERVE_BYTES = 25 * 1024 * 1024
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
import mount_device       # which INDI mount the web drives (LX200 OnStep by default, or the Telescope Simulator)
# How long a real ALIGN PLAN (align_plan) stays approved for RUN, counted from when that PLAN's own job
# finished with a real PASS (job.json's server-recorded ended_utc - never the browser's clock or anything it
# reports). The web UI shows a countdown from the same number (served via align_defaults()) and disables RUN
# once it passes; start()/build_command() independently re-derives and enforces the same deadline from the
# server's own job record before ever launching the real alignment.py RUN, so a stale tab, a paused laptop, or
# a tampered request can never start a slew against an approved-but-expired PLAN. Sky refreshes never touch
# this (they only redraw candidate coordinates; see console/align.js's planApprovedFor/comparisonParams()), and
# a RUN that started within the window is left to finish even if the window elapses during the real run.
PLAN_VALIDITY_SECONDS = 180
# Solar PLAN: RUN recomputes the Sun from the real clock and re-checks its altitude and OnStep's meridian limit
# before moving, so the approval can last longer (operator 2026-10-15: 180 s kept expiring on the roof).
SUN_PLAN_VALIDITY_SECONDS = 600


def plan_validity_seconds(reference: Optional[str]) -> int:
    return SUN_PLAN_VALIDITY_SECONDS if reference == "sun" else PLAN_VALIDITY_SECONDS


class OpsBlocked(Exception):
    """A real precondition failed (conflict, preflight BLOCK, missing confirmation): HTTP 409, nothing was started."""


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def observation_defaults() -> Dict[str, Any]:
    """The ONE place that reads observer_config.json's observation_defaults - every page/endpoint that needs to
    suggest or validate the real operating frequency/rate/gain (OBSERVE's own /api/observe/defaults,
    calibrate_wizard_defaults() below, and build_command()'s calibrate_wizard "start" fallback) reads it from
    here, so they can never quietly diverge from each other or from observer_config.json again. Real incident
    this exists to prevent: a CALIBRATE wizard session run with console/calibrate.html's own hardcoded
    value="1420405000" (never synced to this file) built a calibration profile at 1420405000 Hz while
    observer_config.json's real center_frequency_hz was 1420405752 Hz - a real 625-point observation completed
    at the real 1420405752 Hz, and every single point was silently INCOMPATIBLE with that profile; Quicklook
    only discovered it after the fact (see observation_preflight.py's _quicklook_calibration_match_check for the
    new pre-RUN guard against the SAME class of mismatch)."""
    import sdr_tuning
    try:   # the same file sdr_tuning.operating_config() validates - one path, one reader of record
        return json.loads(sdr_tuning.CONFIG_PATH.read_text()).get("observation_defaults", {})
    except (OSError, ValueError):
        return {}


def calibrate_wizard_defaults() -> Dict[str, Any]:
    """Suggested (never blank) defaults for the CALIBRATE reference wizard's own start form - from the SAME
    observation_defaults() OBSERVE's own /api/observe/defaults reads, so a wizard session run without editing
    the form always targets the frequency/rate a real OBSERVE session would actually use. gain_db is the
    wizard's OWN reference gain (its 50 ohm/HI captures), not OBSERVE's operational gain - operator-editable,
    matches the wizard form's own prior static default."""
    import sdr_tuning
    op = sdr_tuning.operating_config()   # raises if observer_config.json lacks it: never a literal fallback
    return {"center_frequency_hz": op["center_frequency_hz"], "sample_rate_hz": op["sample_rate_hz"], "gain_db": op["gain_db"]}


def _within(path: Path, root: Path) -> bool:
    try:
        path = path.resolve()
        return path == root.resolve() or root.resolve() in path.parents
    except (OSError, RuntimeError):
        return False


# ------------------------------------------------------------------ real read-only mount read (getProperties only)
def read_mount(host: str = "localhost", port: int = 7624, timeout: float = 3.0, device: Optional[str] = None) -> Dict[str, Any]:
    """Real, read-only: sends ONLY <getProperties> to the INDI server and parses the mount's answers. Never writes a property.
    `device` defaults to the mount selected in the web (mount_device.current())."""
    device = device or mount_device.current()
    simulated = mount_device.is_simulator(device)
    out: Dict[str, Any] = {"read_utc": _utc(), "device": device, "simulator": simulated}
    # the simulator never publishes OnStep's own "OnStep Status": do not wait the whole timeout for it
    wanted = {"EQUATORIAL_EOD_COORD", "TELESCOPE_TRACK_STATE", "TELESCOPE_PARK"} | (set() if simulated else {"OnStep Status"})
    try:
        s = socket.create_connection((host, port), 2.0)
    except OSError as exc:
        return {**out, "error": f"INDI not reachable: {exc}"}
    props: Dict[str, Dict[str, Any]] = {}
    try:
        s.settimeout(0.4)
        for name in ("CONNECTION", "EQUATORIAL_EOD_COORD", "TELESCOPE_TRACK_STATE", "TELESCOPE_TRACK_MODE", "TELESCOPE_PARK", "TELESCOPE_PIER_SIDE", "OnStep Status", "TIME_UTC"):
            s.sendall(f'<getProperties version="1.7" device="{device}" name="{name}"/>'.encode())
        buf, end = "", time.monotonic() + timeout
        while time.monotonic() < end and not wanted <= set(props):
            try:
                d = s.recv(65536)
            except socket.timeout:
                continue
            if not d:
                break
            buf += d.decode("utf8", "replace")
            for m in re.finditer(r"<(def|set)(Number|Switch|Text)Vector\b.*?</\1\2Vector>", buf, re.S):
                try:
                    r = ET.fromstring(m.group(0))
                except ET.ParseError:
                    continue
                if r.attrib.get("device") == device:
                    props[r.attrib.get("name")] = {"state": r.attrib.get("state"), "el": {c.attrib.get("name"): (c.text or "").strip() for c in r}}
            buf = buf[-2000:] if len(buf) > 2000 else buf
    finally:
        s.close()
    if "EQUATORIAL_EOD_COORD" not in props:
        return {**out, "error": "no EQUATORIAL_EOD_COORD from the mount (driver not connected?)"}
    eod, st = props["EQUATORIAL_EOD_COORD"], props.get("OnStep Status", {}).get("el", {})
    track_mode_el = props.get("TELESCOPE_TRACK_MODE", {}).get("el", {})
    track_mode_on = [name for name, switch in (("sidereal", "TRACK_SIDEREAL"), ("solar", "TRACK_SOLAR"), ("lunar", "TRACK_LUNAR"), ("custom", "TRACK_CUSTOM")) if track_mode_el.get(switch) == "On"]
    return {**out, "connected": props.get("CONNECTION", {}).get("el", {}).get("CONNECT") == "On" if "CONNECTION" in props else None,
            "ra_h": float(eod["el"]["RA"]), "dec_deg": float(eod["el"]["DEC"]), "eod_state": eod["state"],
            "tracking": ("on" if props.get("TELESCOPE_TRACK_STATE", {}).get("el", {}).get("TRACK_ON") == "On" else "off") if "TELESCOPE_TRACK_STATE" in props else None,
            "track_mode": (track_mode_on[0] if len(track_mode_on) == 1 else "unknown") if "TELESCOPE_TRACK_MODE" in props else None,   # read-only; the operator cannot set this from the web
            "parked": (props.get("TELESCOPE_PARK", {}).get("el", {}).get("PARK") == "On") if "TELESCOPE_PARK" in props else None,
            "pier": [k for k, v in props.get("TELESCOPE_PIER_SIDE", {}).get("el", {}).items() if v == "On"],
            "mount_state": st.get("Tracking"), "onstep_error": st.get("Error"), "onstep_time_utc": props.get("TIME_UTC", {}).get("el", {}).get("UTC")}


# The only two OnStep "OnStep Status" > "Tracking" text values this repo has ever seen documented or exercised
# (see tests/test_indi_onstep_status.py's ELEMENTS and hw_solar_goto_selftest.py's fixture) that are real,
# at-rest states safe to start a NEW GOTO from - tracking motor off ("Idle") or on and following the sky
# ("Tracking"), the mount's ordinary state after any previous alignment/observation. This is a WHITELIST, not a
# blocklist: the third-party OnStep driver's full vocabulary for this field is not enumerated anywhere in this
# repo, so a keyword blocklist can only ever catch movement words it already knows about ("Slewing" but not
# some other real-but-unlisted spelling) - it silently PASSES anything unrecognised. A whitelist fails the
# other, safer way: it blocks real movement whatever it happens to be called, an unrecognised/new OnStep status
# string, AND a genuinely absent one (None) - never assuming "not a known movement word" means "safe to GOTO".
_MOUNT_REST_STATES = ("Idle", "Tracking")


def _align_offset(res: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The offset alignment.py estimated (None when it estimated none), for the web: always shown at the end."""
    o = res.get("offsets")
    if not o:
        return None
    keys = ("offset_ra_deg", "offset_dec_deg", "separation_deg", "confidence", "residual", "samples")
    return {k: o.get(k) for k in keys}


def _offset_text(o: Dict[str, Any]) -> str:
    return (f"offset dRA(east) {o['offset_ra_deg']:+.3f} deg, dDec {o['offset_dec_deg']:+.3f} deg, "
            f"total {o['separation_deg']:.3f} deg, confidence {o['confidence']:.3f}")


def mount_idle_problems(m: Dict[str, Any]) -> List[str]:
    """Real preconditions for safely sending the mount a NEW GOTO: connected, unparked, no reported OnStep
    error, and in a KNOWN, at-rest OnStep status - never that its tracking motor happens to be off.

    mount_state (OnStep's "Tracking" status text) is an ACTIVITY string, not an on/off switch: "Idle"
    (tracking off, stationary) and "Tracking" (tracking on, following the sky, stationary) are BOTH real, safe
    states to GOTO from - the mount's ordinary resting state after any previous alignment/observation IS
    "Tracking", not "Idle". This used to require mount_state == "Idle" exactly, which blocked ALIGN from
    starting whenever the mount was simply tracking normally - a real, reproducible block found testing REAL
    ALIGN from the web. Tracking ON/OFF (this field, and the separate TELESCOPE_TRACK_STATE switch already
    read into m["tracking"]) is NOT the tracking RATE/MODE (sidereal vs solar - see
    alignment_engine.tracking.TrackingMode): this function never touches either, and never blocks on tracking
    being ON or OFF by itself - only on mount_state not being one of _MOUNT_REST_STATES. Any OTHER mount_state -
    real movement ("Slewing", "GOTO in progress", ...), an unrecognised OnStep status this repo has never seen,
    or none reported at all - is blocked, fail-closed, with the received value named in the message. ALIGN's
    own real engine already owns establishing/verifying/restoring the correct tracking RATE for both reference
    types - HI targets are fixed sky positions and need SIDEREAL, the Sun needs its own SOLAR rate - via
    `async with TrackingSession(backend, TrackingMode.SIDEREAL | SOLAR, ...)` in
    alignment_engine/engine.py (both the HI and the solar code paths), which restores whatever rate was
    active beforehand on exit; this preflight gate runs before that session ever starts and is deliberately
    silent on rate for exactly that reason - nothing here should pre-empt or duplicate it, and it must never
    "fix" a block by turning tracking off."""
    if m.get("error"):
        return [m["error"]]
    p = []
    if m.get("connected") is False: p.append("mount not connected")
    if m.get("eod_state") not in ("Idle", "Ok"): p.append(f"mount coordinates state {m.get('eod_state')}")
    if m.get("simulator"):
        # INDI's Telescope Simulator has no "OnStep Status" (activity text, latched error): the rest/movement signal
        # left is EQUATORIAL_EOD_COORD's state above (Busy while it slews) and the park switch.
        if m.get("parked"): p.append("mount is parked")
        return p
    state = m.get("mount_state")
    if state not in _MOUNT_REST_STATES:
        p.append(f"mount state {state!r} is not a known rest state (expected Idle or Tracking) - real movement, "
                 "an unrecognised OnStep status, or none reported at all")
    if m.get("parked"): p.append("mount is parked")
    if m.get("onstep_error") not in (None, "None", "Goto No Error"):
        err = str(m.get("onstep_error"))
        hint = (" - OnStep keeps this error latched: switch tracking OFF and then ON in Ekos to clear it (home, a GOTO "
                "from Ekos and restarting Ekos do not clear it; seen 2026-10-13/14, BL-060)") if "meridian" in err.lower() else ""
        p.append(f"OnStep error {err}{hint}")
    return p


ONSTEP_CLOCK_LOG = ROOT / "data" / "mount" / "onstep_clock_log.jsonl"
ONSTEP_CLOCK_MAX_AGE_H = 24.0
ONSTEP_CLOCK_TOLERANCE_S = 2.0


def onstep_clock_check(log: Path = ONSTEP_CLOCK_LOG, now: Optional[datetime] = None) -> Dict[str, str]:
    """The mount clock offset from the last REAL measurement (scripts/mount/onstep_clock.py: driver reconnect,
    fresh :GL#/:GC# read compared with the host clock at that instant).

    The live TIME_UTC property is NOT used: it is a snapshot the driver took when it connected and never ticks,
    so "now - TIME_UTC" is the snapshot's age. Reporting that as an offset produced the false "OnStep is ~9.6 min
    behind" of 2026-10-01 (measured for real right after: -1.7 s)."""
    name = "OnStep clock (measured)"
    now = now or datetime.now(timezone.utc)
    try:
        last = json.loads(log.read_text().strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return _check(name, "WARNING", "never measured - run scripts/mount/onstep_clock.py measure (no movement)", "clock")
    final = last.get("after") or last.get("before") or {}
    age_h = (now - datetime.fromisoformat(last["utc"])).total_seconds() / 3600
    offset = final.get("offset_seconds")
    detail = f"offset {offset:+.1f} s measured {age_h:.1f} h ago (resolution about 2 s)"
    if offset is None or abs(offset) > ONSTEP_CLOCK_TOLERANCE_S:
        return _check(name, "WARNING", detail + " - correct with scripts/mount/onstep_clock.py set", "clock")
    if age_h > ONSTEP_CLOCK_MAX_AGE_H:
        return _check(name, "WARNING", detail + " - measurement older than 24 h, measure again", "clock")
    return _check(name, "PASS", detail, "clock")


def main_sdr_device_handle_check() -> Dict[str, str]:
    """BLOCK when the MAIN dongle was re-attached by the kernel after rtl_tcp started (it then holds a dead
    handle: every command fails with -4 and every stream dies - the 2026-10-07 wizard incident)."""
    import sdr_tuning
    name = "MAIN SDR device handle (rtl_tcp vs USB)"
    reason = sdr_tuning.main_device_reenumerated_since_rtl_tcp_start()
    if reason:
        return _check(name, "BLOCK", reason, "hardware")
    return _check(name, "PASS", "no re-attachment of the MAIN dongle since rtl_tcp.service started (kernel journal)", "hardware")


def main_rtl_tcp_tuning_check(pid: Optional[int] = None, proc: Path = Path("/proc")) -> Dict[str, str]:
    """MAIN rtl_tcp must run line-buffered (stdbuf -oL): its "set freq N" acknowledgements are the tuning
    evidence every acquisition waits for (sdr_tuning) - without them every capture is blocked, so BLOCK here.
    Its startup argv differing from the operating configuration is only a WARNING: acquisitions retune
    explicitly and never trust the argv as the current tuning."""
    import instrument_host
    import sdr_tuning
    name = "MAIN rtl_tcp tuning evidence"
    try:
        if pid is None:
            pid = int(instrument_host.run(["systemctl", "show", "-p", "MainPID", "--value", sdr_tuning.MAIN_RTL_TCP_UNIT],
                                     capture_output=True, text=True, timeout=10).stdout.strip() or 0)
        if not pid:
            return _check(name, "BLOCK", f"{sdr_tuning.MAIN_RTL_TCP_UNIT} has no running process", "hardware")
        argv = instrument_host.read_bytes(proc / str(pid) / "cmdline").split(b"\0")
        env = instrument_host.read_bytes(proc / str(pid) / "environ").split(b"\0")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _check(name, "BLOCK", f"cannot inspect MAIN rtl_tcp: {exc}", "hardware")
    if b"_STDBUF_O=L" not in env:
        return _check(name, "BLOCK", "rtl_tcp is not line-buffered (no stdbuf -oL): tuning acknowledgements reach "
                      "the journal late and every acquisition is blocked - install systemd/rtl_tcp.service", "hardware")
    args = [a.decode(errors="replace") for a in argv if a]
    startup = int(args[args.index("-f") + 1]) if "-f" in args[:-1] else None
    op = sdr_tuning.operating_center_frequency_hz()
    if startup != op:
        return _check(name, "WARNING", f"line-buffered; startup argv -f {startup} differs from the operating {op} Hz "
                      "(acquisitions retune explicitly; fix systemd/rtl_tcp.service)", "hardware")
    return _check(name, "PASS", f"line-buffered (stdbuf -oL); startup argv -f {startup} = operating {op} Hz "
                  "(startup state only - every acquisition retunes explicitly)", "hardware")


_HI_PLAN_SKY_CACHE: Dict[Any, Dict[str, Any]] = {}


_SKY_NOW_CACHE: Dict[Any, Dict[str, Any]] = {}


def sky_layer_now(beam_fwhm_deg: Optional[float] = None) -> Dict[str, Any]:
    """ALIGN's HI4PI Alt/Az layer for "now", for OBSERVE's sky map. The live estimate asks on every form change:
    cached per minute (the sky moves 0.25 deg/min, far below the map's resolution). Never raises."""
    if beam_fwhm_deg is None:
        beam_fwhm_deg = float(json.loads((ROOT / "observer_config.json").read_text()).get("observation_defaults", {}).get("beam_fwhm_deg") or 20.0)
    minute = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:00")
    key = (minute, round(float(beam_fwhm_deg), 3))
    if key not in _SKY_NOW_CACHE:
        _SKY_NOW_CACHE.clear()
        _SKY_NOW_CACHE[key] = _hi_plan_sky({"generated_utc": minute, "beam_fwhm_deg": beam_fwhm_deg})
    return _SKY_NOW_CACHE[key]


_SKY_PROJECTION_CACHE: Dict[Any, Dict[str, Any]] = {}
SKY_PROJECTION_MAX_HOURS = 25.0


def sky_projection(at_utc: str, beam_fwhm_deg: Optional[float] = None) -> Dict[str, Any]:
    """The sky ALIGN/OBSERVE draw (HI4PI Alt/Az layer + the Sun) at another instant, for the maps' time slider
    (operator 2026-10-27: now .. +24 h in 2 h steps, ◀ ▶ arrows). Display only - nothing is planned from it. `at_utc` is rounded
    to the minute and must lie within [now - 1 h, now + 25 h]. The layer takes ~0.03 s once hi4pi_map has the map
    loaded; cached per (minute, beam). Raises ValueError for a bad instant; an unavailable map is reported."""
    if beam_fwhm_deg is None:
        beam_fwhm_deg = float(json.loads((ROOT / "observer_config.json").read_text()).get("observation_defaults", {}).get("beam_fwhm_deg") or 20.0)
    try:
        at = datetime.fromisoformat(str(at_utc).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"at must be an ISO UTC instant: {exc}") from exc
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    hours_ahead = (at - datetime.now(timezone.utc)).total_seconds() / 3600.0
    if not -1.0 <= hours_ahead <= SKY_PROJECTION_MAX_HOURS:
        raise ValueError(f"at must lie between 1 h ago and {SKY_PROJECTION_MAX_HOURS:g} h ahead (got {hours_ahead:+.1f} h)")
    minute = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:00")
    key = (minute, round(float(beam_fwhm_deg), 3))
    if key in _SKY_PROJECTION_CACHE:
        return _SKY_PROJECTION_CACHE[key]
    import alignment
    from astropy.coordinates import AltAz, EarthLocation
    from astropy.time import Time
    import astropy.units as u
    obs = json.loads((ROOT / "observer_config.json").read_text())["observer"]
    location = EarthLocation(lat=obs["latitude_deg"] * u.deg, lon=obs["longitude_deg"] * u.deg, height=obs["elevation_m"] * u.m)
    t = Time(minute, scale="utc")
    sun = alignment.sun_eod(t).transform_to(AltAz(obstime=t, location=location))
    out = {"projected_utc": minute + "Z", "beam_fwhm_deg": float(beam_fwhm_deg),
           "observer": {"latitude_deg": float(obs["latitude_deg"]), "longitude_deg": float(obs["longitude_deg"])},
           "sun": {"az_deg": float(sun.az.deg), "alt_deg": float(sun.alt.deg), "above_horizon": bool(sun.alt.deg > 0)}}
    layer = _hi_plan_sky({"generated_utc": minute, "beam_fwhm_deg": beam_fwhm_deg})
    out.update({k: v for k, v in layer.items() if k in ("hi4pi_grid", "hi4pi_error")})
    if len(_SKY_PROJECTION_CACHE) > 16:
        _SKY_PROJECTION_CACHE.clear()
    _SKY_PROJECTION_CACHE[key] = out
    return out


def _hi_plan_sky(hi_plan: Dict[str, Any]) -> Dict[str, Any]:
    """ALIGN's HI4PI Alt/Az layer (hi4pi_map.sky_grid, same smoothing as the plan: its own beam_fwhm_deg) at the
    plan's OWN instant, so the colour under each zone is what the plan saw. Cached per plan (job facts are polled
    every few seconds; the sky at a fixed instant never changes). Never raises: an unavailable map is reported."""
    key = (hi_plan.get("generated_utc"), hi_plan.get("beam_fwhm_deg"))
    if key in _HI_PLAN_SKY_CACHE:
        return _HI_PLAN_SKY_CACHE[key]
    try:
        import hi4pi_map
        from astropy.coordinates import EarthLocation
        from astropy.time import Time
        import astropy.units as u
        obs = json.loads((ROOT / "observer_config.json").read_text())["observer"]
        location = EarthLocation(lat=obs["latitude_deg"] * u.deg, lon=obs["longitude_deg"] * u.deg, height=obs["elevation_m"] * u.m)
        grid = hi4pi_map.sky_grid(location, Time(str(key[0]).rstrip("Z"), scale="utc"), float(key[1]))
        out = {"hi4pi_grid": {"n": grid["grid_n"], "values_1e20cm2": grid["grid"], "value_range_1e20cm2": grid["value_range_1e20cm2"]},
               "obstime_utc": grid["obstime_utc"], "beam_fwhm_deg": grid["beam_fwhm_deg"]}
    except Exception as exc:   # noqa: BLE001 - the preview must still show the zones without the layer
        out = {"hi4pi_error": f"{type(exc).__name__}: {exc}"}
    if len(_HI_PLAN_SKY_CACHE) > 8:
        _HI_PLAN_SKY_CACHE.clear()
    _HI_PLAN_SKY_CACHE[key] = out
    return out


_LIVE_LABELS = ("READY", "RUNNING", "STOPPING")
_END_STATES = ("COMPLETED", "ABORTED", "FAILED")


def reconcile_observation_status(status: Dict[str, Any]) -> Dict[str, Any]:
    """Adds orchestrator.effective_state / effective_note for the web (read-only, nothing written). The orchestrator
    closes its own RUNNING label only on STOP: a session that finishes on its own (2026-10-07: 676/676 at 05:44 UTC)
    kept showing RUNNING forever. When the label is live but the recorded capture process is gone, the effective
    state is the end state the SAME session reported (COMPLETED / ABORTED / FAILED); with no such report it is
    DEGRADED. observation_orchestrator (frozen) is not changed; its own gates already use the real process."""
    orch = dict(status.get("orchestrator") or {})
    raw = orch.get("orchestrator_state")
    effective, note = raw, None
    if raw in _LIVE_LABELS and orch.get("capture_pid") is not None and orch.get("capture_process_alive") is False:
        cs = status.get("current_session") or {}
        same = bool(cs) and cs.get("session_id") == orch.get("session_id")
        end = cs.get("state") if same else None
        if end in _END_STATES:
            effective = end
            note = (f"the capture ended on its own ({end} at {cs.get('updated_utc')}); the orchestrator label {raw} is "
                    f"only closed by STOP, so it was never updated - nothing is running")
        else:
            effective = "DEGRADED"
            note = (f"orchestrator label {raw} but the recorded capture process (pid {orch.get('capture_pid')}) is not "
                    f"alive and the session reported no end state - check the session before starting another")
    # What capture.py itself published about stopping the mount (mount_stop.py: abort, tracking OFF, INDI readback).
    # A stop that could not be PROVED is never shown as a finished stop: the page says PARADA NO CONFIRMADA and the
    # state asks for the operator, whatever the process exit looked like.
    cs = status.get("current_session") or {}
    ms = cs.get("mount_stop") if (cs and cs.get("session_id") == orch.get("session_id")) else None
    if isinstance(ms, dict):
        orch["mount_stop"] = ms
        summary = ms.get("summary") or ("mount stop confirmed" if ms.get("confirmed") else "PARADA NO CONFIRMADA")
        if not ms.get("confirmed"):
            effective = "DEGRADED"
            note = f"{summary} - check the mount NOW (Ekos / hand controller); the software could not prove it stopped"
        else:
            note = f"{note}; {summary}" if note else summary
    orch["effective_state"], orch["effective_note"] = effective, note
    return {**status, "orchestrator": orch}


def _hi_plan_preview(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    from calibration_engine.hi_plan_preview import build_preview
    step = state.get("step") or ""
    current = "HI_ALTO" if step == "READY_HI_ALTO" else ("HI_BAJO" if step == "READY_HI_BAJO" else None)
    preview = build_preview(state.get("hi_plan"), current_label=current, measured=list((state.get("hi_references") or {}).keys()))
    if preview is not None:
        preview["sky"] = _hi_plan_sky(state["hi_plan"])
    return preview


# ------------------------------------------------------------------ real preflight (read-only)
def _check(name: str, status: str, detail: str, category: str) -> Dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "category": category}


def preflight() -> Dict[str, Any]:
    """PASS / WARNING / BLOCK from the REAL system: services, INDI, mount, MAIN SDR, storage, clock, configuration, frozen-module integrity."""
    import almita_web_system
    checks: List[Dict[str, str]] = []
    h = almita_web_system.collect_health()
    for name, svc in h["services"].items():
        checks.append(_check(f"service {name}", "PASS" if svc["state"] == "UP" else "WARNING", f"{svc['state']}: {svc['detail']}", "services"))
    deps = h["dependencies"]
    checks.append(_check("INDI server", "PASS" if deps["indi"]["state"] == "UP" else "BLOCK", deps["indi"]["detail"], "hardware"))
    device = mount_device.current()
    mount = read_mount(device=device) if deps["indi"]["state"] == "UP" else {"error": "INDI server not listening", "device": device,
                                                                             "simulator": mount_device.is_simulator(device)}
    if mount_device.is_simulator(device):
        checks.append(_check("mount device", "WARNING", f"{device} selected - nothing real moves; captures are NOT sky data "
                             "(switch back to LX200 OnStep in the page header)", "hardware"))
    if mount.get("error"):
        checks.append(_check(f"mount ({device})", "BLOCK", mount["error"], "hardware"))
    else:
        probs = mount_idle_problems(mount)
        checks.append(_check(f"mount ({device})", "BLOCK" if probs else "PASS",
                             (f"RA {mount['ra_h']:.5f} h  Dec {mount['dec_deg']:.4f} deg  tracking={mount['tracking']}  park={'PARKED' if mount['parked'] else 'unparked'}  "
                              f"state={mount['mount_state']}  error={mount['onstep_error']}") + (f"  PROBLEMS: {probs}" if probs else ""), "hardware"))
    sdr = deps["main_sdr"]
    checks.append(_check("MAIN SDR (rtl_tcp)", {"AVAILABLE": "PASS", "BUSY": "WARNING"}.get(sdr["state"], "BLOCK"),
                         f"{sdr['state']}: {sdr['detail']}; USB 00000001 {'present' if sdr.get('usb_serial_00000001_present') else 'NOT seen'}", "hardware"))
    rfi = deps["rfi_sdr"]
    checks.append(_check("RFI_REF SDR (optional)", "PASS" if rfi["state"] == "AVAILABLE" else "WARNING", f"{rfi['state']}: {rfi['detail']}", "hardware"))
    du = shutil.disk_usage(DATA)
    free_gb = du.free / 1e9
    checks.append(_check("storage (data/)", "BLOCK" if free_gb < 5 else ("WARNING" if free_gb < 20 else "PASS"), f"{free_gb:.1f} GB free of {du.total / 1e9:.0f} GB", "storage"))
    try:
        mem = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in open("/proc/meminfo"))}
        checks.append(_check("memory", "WARNING" if mem["MemAvailable"] < 800_000 else "PASS", f"MemAvailable {mem['MemAvailable'] // 1024} MB, SwapFree {mem['SwapFree'] // 1024} MB", "storage"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("memory", "WARNING", f"unreadable: {exc}", "storage"))
    try:
        td = dict(l.split("=", 1) for l in subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "-p", "Timezone"], capture_output=True, text=True, timeout=5).stdout.split() if "=" in l)
        synced = td.get("NTPSynchronized") == "yes"
        checks.append(_check("system clock", "PASS" if synced else "WARNING", f"NTPSynchronized={td.get('NTPSynchronized', 'unknown')} (timezone {td.get('Timezone', '?')})", "clock"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("system clock", "WARNING", f"timedatectl unavailable: {exc}", "clock"))
    checks.append(onstep_clock_check() if not mount_device.is_simulator(device) else
                  _check("OnStep clock (measured)", "PASS", f"not applicable: {device} selected (it follows the host clock)", "clock"))
    checks.append(main_rtl_tcp_tuning_check())
    try:
        lna = lna_power_state()
        if lna["state"] == "off":
            checks.append(_check("MAIN LNA (Bias-T)", "WARNING", f"OFF since {lna['since_utc']} - the acquisition switches it on, "
                                 "but the LNA will not be thermally settled: switch it on from STATUS and wait for STABLE", "hardware"))
        else:
            checks.append(_check("MAIN LNA (Bias-T)", "PASS", f"{lna['state']} since {lna['since_utc']} ({lna['source']})", "hardware"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("MAIN LNA (Bias-T)", "WARNING", f"state unreadable: {exc}", "hardware"))
    checks.append(main_sdr_device_handle_check())
    try:
        cfg = json.loads((ROOT / "observer_config.json").read_text())
        obs = cfg.get("observer", {})
        checks.append(_check("observer_config.json", "PASS", f"{obs.get('name')} lat {obs.get('latitude_deg')} lon {obs.get('longitude_deg')}", "config"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("observer_config.json", "BLOCK", f"unreadable: {exc}", "config"))
    try:
        from alignment_engine.deployment_state import DEFAULT_STATE_PATH, read_current_deployment_state
        dep = read_current_deployment_state(DEFAULT_STATE_PATH)
        checks.append(_check("deployment state", "PASS", f"{dep.state.value if dep else 'UNKNOWN/not recorded'} (informational)", "config"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("deployment state", "WARNING", f"unreadable: {exc}", "config"))
    try:
        frozen = ["reduce_engine", "science_engine", "almita_reduce.py", "almita_science.py", "capture.py", "sdr_capture.py", "indi_telescope_control.py"]
        dirty = subprocess.run(["git", "status", "--porcelain", "--", *frozen], cwd=str(ROOT), capture_output=True, text=True, timeout=10).stdout.strip()
        checks.append(_check("frozen modules unchanged", "WARNING" if dirty else "PASS", ("modified: " + dirty.replace("\n", "; ")) if dirty else "REDUCE/SCIENCE/capture/SDR/INDI files match HEAD", "config"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("frozen modules unchanged", "WARNING", f"git unavailable: {exc}", "config"))
    active = [j for j in list_jobs(limit=50) if j["state"] == "RUNNING"]
    checks.append(_check("web-launched jobs", "PASS" if not active else "WARNING", "none running" if not active else "running: " + ", ".join(f"{j['stage']}:{j['job_id']}" for j in active), "services"))
    overall = "BLOCK" if any(c["status"] == "BLOCK" for c in checks) else ("WARNING" if any(c["status"] == "WARNING" for c in checks) else "PASS")
    return {"generated_utc": _utc(), "overall": overall, "checks": checks, "mount": mount, "operational": h["operational"]}


# ------------------------------------------------------------------ stages -> the real command lines
STAGES: Dict[str, Dict[str, Any]] = {
    "align_plan": {"physical": False, "resources": ()},                      # alignment.py --dry-run: resolves the region and the pattern, moves nothing
    "align": {"physical": True, "resources": ("mount", "sdr")},
    "calibrate": {"physical": False, "resources": ("sdr",)},
    # calibrate_wizard: the NON-MOVING actions that touch MAIN (start probes rtl_tcp, capture_50r captures): they
    # claim "sdr" so they never overlap a real align/calibrate/observe run on MAIN. Every web click is one short
    # calibrate_reference_wizard.py invocation against a session dir it persists to disk between clicks.
    "calibrate_wizard": {"physical": False, "resources": ("sdr",)},
    # calibrate_wizard_state: the actions that only read/write the session's own wizard_state.json
    # (set/skip_reference, next, confirm_antenna, plan_hi, approve_hi_plan, abort, finish, status). They claim
    # nothing, so ABORT / a status read work even while MAIN is busy; start() routes them here and refuses them
    # (except status) while another wizard step of the SAME session is running - STOP that one first.
    "calibrate_wizard_state": {"physical": False, "resources": ()},
    # calibrate_wizard_move: the ONE action (capture_hi) that does a real GOTO for the HI ALTO/HI BAJO step -
    # physical=True gives it the SAME real-preflight + typed-MOVE-confirmation gate as ALIGN's real RUN and
    # OBSERVE's gain-pilot capture (reused unmodified below in start()); never reachable while the 50 ohm
    # terminator could still be connected (calibrate_reference_wizard.py's own state machine enforces that
    # structurally, not just by convention here).
    "calibrate_wizard_move": {"physical": True, "resources": ("mount", "sdr")},
    # OBSERVE's optional gain-pilot stage: PLAN never moves anything; the actual pilot captures need a real
    # GOTO (physical=True, same real-preflight + typed MOVE confirmation gate as ALIGN's real RUN); the small
    # admin actions (approve a gain value, abort, poll status) touch neither the mount nor the SDR.
    "observe_gain_pilot_plan": {"physical": False, "resources": ()},
    "observe_gain_pilot_capture": {"physical": True, "resources": ("mount", "sdr")},
    "observe_gain_pilot_admin": {"physical": False, "resources": ()},
    "reduce_plan": {"physical": False, "resources": ("cpu",)},
    "reduce": {"physical": False, "resources": ("cpu",)},
    # reduce_single_capture.py bridges the ONE gap almita_reduce.py itself has (it only reads whole OBSERVE
    # campaigns via mosaic.csv): reducing one standalone HDF5 capture that isn't part of a grid campaign. Same
    # frozen reduce_engine functions underneath (see reduce_single_capture.py's own docstring) - never a second
    # reduction algorithm.
    "reduce_capture_plan": {"physical": False, "resources": ("cpu",)},
    "reduce_capture": {"physical": False, "resources": ("cpu",)},
    "science_plan": {"physical": False, "resources": ("cpu",)},
    "science": {"physical": False, "resources": ("cpu",)},
    # SCIENCE web console: three comparable heatmaps (A/B/C) from one REDUCE session + one chosen
    # calibration level - science_web_bridge.py (not frozen; reuses science_engine, frozen, for every real
    # scientific computation). A separate stage from science_plan/science above (almita_science.py's own
    # native LEVEL2 pipeline, unmodified) - this one adds the calibration-level split and the dual-cutoff
    # A/B/C rendering the native CLI does not offer.
    "science_heatmaps_plan": {"physical": False, "resources": ()},
    "science_heatmaps": {"physical": False, "resources": ("cpu",)},
    # LOBE: the beam from a solar transit (lobe_transit.py). Real GOTO + real MAIN captures: the same real-preflight
    # and typed-MOVE gate as ALIGN's RUN, plus a valid real solar ALIGN (lobe_alignment()), checked in build_command.
    "lobe": {"physical": True, "resources": ("mount", "sdr")},
    # STATUS · HYDROGEN LINE (frequency switching, fswitch.py, BL-100): MAIN only, the antenna stays where it is.
    "fswitch": {"physical": False, "resources": ("sdr",)},
}
FSWITCH_CYCLES = (6, 12, 24, 48)          # ~25 s, ~50 s, ~100 s, ~200 s (95 % of the time recording)


def _float(p: Dict[str, Any], key: str, lo: float, hi: float, default: Optional[float] = None) -> Optional[float]:
    v = p.get(key, default)
    if v is None or v == "":
        return default
    v = float(v)
    if not (lo <= v <= hi) or v != v:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return v


def _path_in(p: Dict[str, Any], key: str, root: Path) -> Path:
    raw = p.get(key)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError(f"{key} (string) is required")
    cand = Path(raw)
    cand = cand if cand.is_absolute() else ROOT / cand
    if not _within(cand, root) or not cand.is_dir():
        raise ValueError(f"{key} must be an existing directory inside {root.relative_to(ROOT)}")
    return cand.resolve()


def _file_in(p: Dict[str, Any], key: str, roots: Tuple[Path, ...]) -> Path:
    """Like _path_in but for a FILE (e.g. one HDF5 capture) allowed under any of several roots - a standalone
    capture worth reducing on its own can live under a grid campaign (data/mosaic) or a CALIBRATE session
    (data/calibration), never assumed to be in only one of them."""
    raw = p.get(key)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError(f"{key} (string) is required")
    cand = Path(raw)
    cand = cand if cand.is_absolute() else ROOT / cand
    if not any(_within(cand, r) for r in roots) or not cand.is_file():
        names = ", ".join(str(r.relative_to(ROOT)) for r in roots)
        raise ValueError(f"{key} must be an existing file inside one of: {names}")
    return cand.resolve()


def _ring_pattern(p: Dict[str, Any]) -> Optional[Tuple[List[float], int]]:
    """Ring pattern override for ALIGN (center + N rings of the SAME point count each), as alignment.py's own
    multiscale_pattern() shapes it. None -> the caller passes no flags and alignment.py keeps its own default
    (12.0, 8.0, 4.0 deg / 16 points; operator 2026-11-17 - was 5.0, 2.0, 0.6). alignment.py re-validates independently; this
    only catches obviously bad input before a real process is spawned, and bounds it to a sane exploration range."""
    radii, points = p.get("ring_radii"), p.get("ring_points")
    if radii is None and points is None:
        return None
    if not isinstance(radii, list) or not (1 <= len(radii) <= 8):
        raise ValueError("ring_radii must be a list of 1 to 8 degree values")
    try:
        radii = [float(r) for r in radii]
    except (TypeError, ValueError):
        raise ValueError("ring_radii must all be numbers")
    if any(not math.isfinite(r) or r <= 0 or r > 45 for r in radii):
        raise ValueError("each ring_radii value must be a finite degree > 0 and <= 45")
    if len(set(round(r, 9) for r in radii)) != len(radii):
        raise ValueError("ring_radii must not repeat the same radius twice")
    points = int(points if points is not None else 16)
    if not (3 <= points <= 64):
        raise ValueError("ring_points must be between 3 and 64")
    return radii, points


def _file_signature(path: Path) -> Dict[str, Any]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _reduce_input_signatures(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Cheap (size, mtime_ns) signatures for exactly the real files a REDUCE PLAN/RUN identity (meta: the
    same dict build_command() returns and job.json persists) points at right now - a capture (or every
    accepted point's capture, for a campaign) and the calibration profile's .json+.npz, if any. Used to
    detect a file being replaced or edited between PLAN and RUN, without hashing every raw IQ capture's full
    content (a 10+ MB file each, for a large campaign - see reduce_calibration_record.py's own docstring for
    the same tradeoff). Never a partial/best-effort result: a missing campaign/capture/profile file raises,
    same as it would when almita_reduce.py/reduce_single_capture.py themselves try to read it."""
    sigs: Dict[str, Any] = {"points": {}, "profile": None}
    if meta.get("campaign_dir"):
        from reduce_engine.ingest import discover_campaign
        camp = (ROOT / meta["campaign_dir"]).resolve()
        manifest = discover_campaign(camp)
        for pt in manifest.accepted_points():
            sigs["points"][str(pt.point_index)] = _file_signature(pt.resolved_path) if pt.resolved_path else None
    elif meta.get("capture"):
        cap = (ROOT / meta["capture"]).resolve()
        sigs["points"]["0"] = _file_signature(cap)
    if meta.get("calibration_profile"):
        pp = (ROOT / meta["calibration_profile"]).resolve()
        sigs["profile"] = {"json": _file_signature(pp.with_suffix(".json")), "npz": _file_signature(pp.with_suffix(".npz"))}
    if meta.get("reduce_session_dir"):
        # A REDUCE session is immutable once written (reduce_engine.storage.ReduceSession never overwrites) -
        # its manifest.json's own (size, mtime_ns) is enough to catch "this points somewhere different now"
        # (a session deleted and recreated, or the operator pointing at a different session) without hashing
        # every point's master_spectrum.h5.
        rp = (ROOT / meta["reduce_session_dir"]).resolve() / "manifest.json"
        sigs["reduce_manifest"] = _file_signature(rp)
    return sigs


def _require_fresh_plan(run_stage: str, run_meta: Dict[str, Any], p: Dict[str, Any]) -> None:
    """Server-side PLAN-before-RUN gate for REDUCE. almita_reduce.py/reduce_single_capture.py have no
    ALIGN-style --approved-plan flag to re-validate (PLAN writes nothing to disk - see their own docstrings),
    so the check lives entirely here: RUN must name a real PLAN job (plan_job_id, the job_id a prior PLAN
    call returned), that job must have EXITED with blocked=False, its recorded input identity/parameters
    (meta) must match this RUN's byte for byte, AND the real files that identity points at (every accepted
    point's capture, plus the calibration profile) must not have changed since PLAN computed their
    signatures - a path staying the same says nothing about its content staying the same. Without this, only
    the browser's own JS staleness check (paramsEqual in reduce.js) enforced replanning - real, but
    bypassable by any direct HTTP call, and blind to a file being edited/replaced in place - which is exactly
    what this closes."""
    plan_stage = {"reduce": "reduce_plan", "reduce_capture": "reduce_capture_plan",
                 "science_heatmaps": "science_heatmaps_plan"}[run_stage]
    job_id = p.get("plan_job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("plan_job_id (string) is required: RUN must reference a PLAN job with these exact "
                         "same inputs and parameters - PLAN first, then RUN")
    try:
        j = _load(job_id)
    except (OSError, ValueError):
        raise ValueError(f"plan_job_id {job_id!r} does not refer to a known job - PLAN again")
    if j.get("stage") != plan_stage:
        raise ValueError(f"plan_job_id {job_id!r} is a {j.get('stage')!r} job, not {plan_stage!r} - PLAN again")
    if _state(j) != "EXITED":
        raise ValueError(f"plan_job_id {job_id!r} has not finished (state={_state(j)}) - wait for PLAN to "
                         "finish, or PLAN again")
    facts = classify(j).get("facts") or {}
    if facts.get("blocked", True):
        raise ValueError(f"plan_job_id {job_id!r} was BLOCKED - resolve the blocking checks and PLAN again")
    plan_meta = j.get("meta") or {}
    if plan_meta != run_meta:
        raise ValueError("inputs or parameters changed since that PLAN "
                         f"(planned: {plan_meta}, now: {run_meta}) - PLAN again")
    plan_sigs = facts.get("file_signatures")
    try:
        current_sigs = _reduce_input_signatures(run_meta)
    except (OSError, FileNotFoundError, ValueError) as exc:
        raise ValueError(f"could not re-check the campaign/capture files that PLAN reviewed: {exc} - PLAN again")
    if plan_sigs is None or plan_sigs != current_sigs:
        raise ValueError(
            "the capture file(s) and/or calibration profile reviewed by that PLAN have changed on disk since "
            "(a file was added, removed, replaced, or its content edited) - a preview and PLAN reflect what "
            "was on disk when they ran, not necessarily what is there now: request a fresh preview and PLAN "
            "before RUN."
        )


def _require_uncalibrated_confirmation(campaign_rel: str, profile_rel: str, p: Dict[str, Any]) -> None:
    """Server-side gate for RUNning a campaign whose profile is not COMPATIBLE with every accepted point.
    The campaign is still allowed to run (this is a real, existing, supported mode: incompatible/unverifiable
    points are reduced UNCALIBRATED by reduce_engine.calibration.apply_calibration() itself, never partially
    corrected) - but only after the operator has explicitly, and typedly, acknowledged it. Computed fresh
    here (not trusted from an earlier PLAN or from the browser's own count) via the SAME per-point preview the
    UI shows before RUN (reduce_campaign_calibration_preview) - so what gates RUN and what the operator saw are
    always the same real check, never a stale or client-reported one."""
    preview = reduce_campaign_calibration_preview(campaign_rel, profile_rel)
    if preview["requires_confirmation"]:
        token = p.get("confirm_uncalibrated")
        if token != "RUN UNCALIBRATED":
            c = preview["counts"]
            raise ValueError(
                f"this campaign's calibration profile is COMPATIBLE with only {c.get('COMPATIBLE', 0)} of "
                f"{preview['total_accepted_points']} accepted points ({c.get('INCOMPATIBLE', 0)} incompatible, "
                f"{c.get('UNKNOWN', 0)} unverifiable) - those points will be reduced UNCALIBRATED, the profile "
                "will NOT be partially applied to them. To proceed anyway, resend with confirm_uncalibrated = "
                "\"RUN UNCALIBRATED\" (exact text) - the operator's explicit, typed acknowledgement."
            )


def build_command(stage: str, p: Dict[str, Any], job_id: str) -> Tuple[List[str], Dict[str, Any]]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if stage in ("align_plan", "align"):
        ref = str(p.get("reference", "auto"))
        if ref not in ("auto", "sun", "hi"):
            raise ValueError("reference must be auto, sun or hi")
        if stage == "align" and p.get("sync") is True and mount_device.is_simulator():
            raise ValueError(f"SYNC is not allowed with the {mount_device.SIMULATOR}: an offset measured on a simulated "
                             "mount says nothing about the real one - RUN without SYNC, or select LX200 OnStep")
        out = f"data/alignment/WEB{'PLAN' if stage == 'align_plan' else ''}-{ref.upper()}-{stamp}"
        argv = [PY, "alignment.py", "--reference", ref, "--no-sync", "--output-dir", out, "--device", mount_device.current()]
        if stage == "align_plan":
            argv.append("--dry-run")
        for key, flag, lo, hi in (("gain", "--gain", 0, 50), ("capture_time", "--capture-time", 0.5, 120), ("min_elevation", "--min-elevation", 1, 89),
                                  ("settle", "--settle", 0, 60), ("beam_fwhm", "--beam-fwhm", 1, 60)):
            v = _float(p, key, lo, hi)
            if v is not None:
                argv += [flag, str(v)]
        if ref in ("sun", "auto"):
            # alignment.py's solar default (--sun-gain 20 dB) leaves this receiver's ADC on 5-6 codes (std 0.525 codes,
            # vs 0.577 with 50 ohm on the SDR itself: the real WEB-SUN-20261013T173229Z samples) - the Sun barely
            # rises above the ADC's own noise. Even 40.2 dB uses ~7 of 256 codes (BL-068), and clipped captures are
            # already refused (--max-clipping 1 %). The web runs the Sun at the operating gain unless told otherwise.
            import sdr_tuning
            sun_gain = _float(p, "sun_gain", 0, 50, sdr_tuning.operating_config()["gain_db"])
            argv += ["--sun-gain", str(sun_gain)]
        ring = _ring_pattern(p)
        meta = {"output_dir": out, "reference": ref}
        if ring is not None:
            radii, points = ring
            argv += ["--ring-radii", ",".join(str(r) for r in radii), "--ring-points", str(points)]
            meta["ring_radii_deg"] = radii
            meta["ring_points"] = points
            meta["total_positions"] = 1 + len(radii) * points
        if stage == "align_plan" and ref == "hi" and p.get("center_ra_hours") is not None and p.get("center_dec_deg") is not None:
            # The operator picked this HI area visually (A/B/C from the sky view, or its own coordinates) -
            # PLAN must use it exactly, never let choose_hi_region() pick a different one silently.
            ra = _float(p, "center_ra_hours", 0, 24)
            dec = _float(p, "center_dec_deg", -90, 90)
            argv += ["--center-ra-hours", str(ra), "--center-dec-deg", str(dec)]
            meta["operator_selected_center"] = {"ra_hours": ra, "dec_deg": dec}
        if stage == "align":
            # RUN must always point at an already-approved PLAN (align_plan) output directory - this is the fix for
            # the PLAN-vs-RUN center mismatch: RUN never calls resolve_reference()/choose_hi_region() itself again.
            plan_dir = _path_in(p, "approved_plan_dir", SERVE_ROOTS["alignment"])
            approved = plan_dir / "alignment_result.json"
            if not approved.is_file():
                raise ValueError("approved_plan_dir has no alignment_result.json - PLAN first")
            plan_rel = str(plan_dir.relative_to(ROOT))
            plan_res = _read_json(approved) or {}
            if plan_res.get("result_status") != "PASS":
                raise ValueError(f"approved_plan_dir's PLAN did not PASS (result_status={plan_res.get('result_status')}) - PLAN again before RUN")
            # PLAN_VALIDITY_SECONDS, enforced here independently of the browser: found purely from the server's
            # own job record for this output_dir (never a job id or timestamp taken from the request), and timed
            # against the server's own clock, not anything the client reports. A RUN request is refused once this
            # PLAN's own job finished more than PLAN_VALIDITY_SECONDS ago - matching (never trusting) the same
            # countdown the web UI shows from ended_utc + PLAN_VALIDITY_SECONDS. A RUN that starts inside the
            # window is not re-checked once launched, so it is left to finish even if the window elapses meanwhile.
            plan_job = _find_job_by_output_dir("align_plan", plan_rel)
            ended = (plan_job or {}).get("ended_utc")
            if not ended:
                raise ValueError("no server record of when that PLAN finished (its job record is missing) - PLAN again before RUN")
            age_s = (datetime.now(timezone.utc) - datetime.fromisoformat(ended)).total_seconds()
            validity_s = plan_validity_seconds(plan_res.get("reference"))
            if age_s > validity_s:
                raise ValueError(f"the approved PLAN passed {age_s:.0f}s ago, past its {validity_s}s validity window "
                                  "(timed on the server from when that PLAN's own job finished, not the browser's clock) - PLAN again before RUN")
            argv += ["--approved-plan", str(approved.relative_to(ROOT))]
            meta["approved_plan_dir"] = plan_rel
            # SYNC (operator decision 2026-10-08: Sun and HI): only when RUN explicitly asks for it. alignment.py
            # still refuses it unless confidence >= its threshold and the offset <= max_sync_offset_deg.
            if p.get("sync") is True:
                max_off = _float(p, "max_sync_offset_deg", 0.1, 20, 20.0)
                argv[argv.index("--no-sync")] = "--apply-sync"
                argv += ["--max-sync-offset-deg", str(max_off)]
                meta["sync_requested"] = True
                meta["max_sync_offset_deg"] = max_off
        return argv, meta
    if stage == "calibrate":
        n, secs = int(_float(p, "n_captures", 1, 20, 5)), _float(p, "capture_seconds", 0.5, 30, 2.0)
        return [PY, "calibration_operational_realtest.py", "--n-captures", str(n), "--capture-seconds", str(secs)], {"n_captures": n, "capture_seconds": secs}
    if stage in ("calibrate_wizard", "calibrate_wizard_state"):
        action = str(p.get("action", ""))
        valid_actions = {"start", "set_reference", "skip_reference", "capture_50r", "next", "confirm_antenna",
                         "plan_hi", "approve_hi_plan", "abort", "finish", "status", "set_load_temperature"}
        if action not in valid_actions:
            raise ValueError(f"action must be one of {sorted(valid_actions)}")
        if stage == "calibrate_wizard_state" and action in WIZARD_SDR_ACTIONS:
            raise ValueError(f"{action} uses MAIN: it runs on the calibrate_wizard stage (with its SDR claim), not here")
        if action == "start":
            n = int(_float(p, "n_captures", 2, 20, 5))
            cs = _float(p, "capture_seconds", 0.5, 30, 2.0)
            ss = _float(p, "stabilize_seconds", 0, 600, 20.0)
            hss = _float(p, "hi_settle_seconds", 0, 120, 2.0)
            # Fallback only fires if the request omits the field entirely (the frontend now always sends the
            # value it loaded from calibrate_wizard_defaults(), which is this SAME observation_defaults()) -
            # this used to be the hardcoded literal 1_420_405_000.0, independent of observer_config.json; see
            # observation_defaults()'s docstring for the real incident that caused.
            op = calibrate_wizard_defaults()
            cf = _float(p, "center_frequency_hz", 1e6, 2e9, float(op["center_frequency_hz"]))
            sr = _float(p, "sample_rate_hz", 200_000, 4e6, float(op["sample_rate_hz"]))
            gain = _float(p, "gain_db", 0, 60, float(op["gain_db"]))
            ct = _float(p, "clipping_threshold", 1e-6, 0.1, 1e-4)
            st = _float(p, "stability_threshold", 0.001, 1.0, 0.10)
            rt = _float(p, "rfi_threshold", 0.0, 1.0, 0.5)
            me = _float(p, "min_elevation_deg", 5, 89, 20.0)
            bf = _float(p, "beam_fwhm_deg", 1, 90, 20.0)
            sig = _float(p, "significance_threshold", 1.0, 10.0, 3.0)
            argv = [PY, "calibrate_reference_wizard.py", "start", "--session-root", "data/calibration",
                   "--n-captures", str(n), "--capture-seconds", str(cs), "--stabilize-seconds", str(ss),
                   "--hi-settle-seconds", str(hss), "--center-freq", str(cf), "--sample-rate", str(sr),
                   "--gain", str(gain), "--clipping-threshold", str(ct), "--stability-threshold", str(st),
                   "--rfi-threshold", str(rt), "--min-elevation", str(me), "--beam-fwhm", str(bf),
                   "--significance-threshold", str(sig)]
            return argv, {"action": action, "mount_device": mount_device.current()}
        session_dir = _path_in(p, "session_dir", SERVE_ROOTS["calibration"])
        meta = {"action": action, "output_dir": str(session_dir.relative_to(ROOT))}
        rel = str(session_dir.relative_to(ROOT))
        if action == "set_reference":
            cp = str(p.get("connection_point", ""))
            if cp not in ("LNA_INPUT", "LNA_OUTPUT", "SDR_INPUT"):
                raise ValueError("connection_point must be LNA_INPUT, LNA_OUTPUT or SDR_INPUT")
            argv = [PY, "calibrate_reference_wizard.py", "set-reference", "--session-dir", rel, "--connection-point", cp]
            if p.get("dc_block_confirmed") is True:
                argv.append("--dc-block-confirmed")
        elif action == "skip_reference":
            argv = [PY, "calibrate_reference_wizard.py", "skip-reference", "--session-dir", rel]
            if p.get("reason"):
                argv += ["--reason", str(p["reason"])[:200]]
        elif action == "capture_50r":
            argv = [PY, "calibrate_reference_wizard.py", "capture-50r", "--session-dir", rel]
            sim = p.get("simulate")
            if sim:
                if sim not in ("HEALTHY", "CLIPPED", "THERMAL_DRIFT", "RFI_CONTAMINATED"):
                    raise ValueError("simulate must be one of HEALTHY, CLIPPED, THERMAL_DRIFT, RFI_CONTAMINATED")
                argv += ["--simulate", str(sim)]
        elif action == "next":
            argv = [PY, "calibrate_reference_wizard.py", "next", "--session-dir", rel]
        elif action == "confirm_antenna":
            argv = [PY, "calibrate_reference_wizard.py", "confirm-antenna", "--session-dir", rel]
        elif action == "plan_hi":
            argv = [PY, "calibrate_reference_wizard.py", "plan-hi", "--session-dir", rel]
        elif action == "approve_hi_plan":
            argv = [PY, "calibrate_reference_wizard.py", "approve-hi-plan", "--session-dir", rel]
        elif action == "abort":
            argv = [PY, "calibrate_reference_wizard.py", "abort", "--session-dir", rel]
        elif action == "finish":
            argv = [PY, "calibrate_reference_wizard.py", "finish", "--session-dir", rel]
        elif action == "set_load_temperature":
            celsius = _float(p, "celsius", -30, 80, None)
            if celsius is None:
                raise ValueError("celsius is required (the 50 ohm load temperature in C)")
            argv = [PY, "calibrate_reference_wizard.py", "set-load-temperature", "--session-dir", rel, "--celsius", str(celsius)]
        else:  # status
            argv = [PY, "calibrate_reference_wizard.py", "status", "--session-dir", rel]
        return argv, meta
    if stage == "calibrate_wizard_move":
        # The ONLY action: a real GOTO + capture at the (already operator-approved) HI ALTO or HI BAJO
        # candidate. --simulate is never forwarded here - a physical stage's own start() gate (typed MOVE +
        # real preflight) must never be bypassable from a web param; offline testing calls the CLI directly,
        # the same convention observe_gain_pilot_capture already established.
        label = str(p.get("label", ""))
        if label not in ("HI_ALTO", "HI_BAJO"):
            raise ValueError("label must be HI_ALTO or HI_BAJO")
        session_dir = _path_in(p, "session_dir", SERVE_ROOTS["calibration"])
        rel = str(session_dir.relative_to(ROOT))
        return [PY, "calibrate_reference_wizard.py", "capture-hi", "--session-dir", rel, "--label", label,
                "--device", mount_device.current()], \
              {"action": "capture_hi", "label": label, "output_dir": rel, "mount_device": mount_device.current()}
    if stage == "observe_gain_pilot_plan":
        raw = p.get("resolved_plan_path")
        if not isinstance(raw, str) or not raw:
            raise ValueError("resolved_plan_path (string) is required")
        rp = (ROOT / raw).resolve()
        if not _within(rp, SERVE_ROOTS["mosaic"]) or not rp.is_file():
            raise ValueError("resolved_plan_path must be an existing file inside data/mosaic")
        max_pilots = int(_float(p, "max_pilots", 1, 2, 2))
        cs = _float(p, "capture_seconds", 0.5, 30, 2.0)
        ss = _float(p, "settle_seconds", 0, 60, 1.0)
        hm = _float(p, "headroom_multiplier", 1.0, 5.0, 1.5)
        ct = _float(p, "clipping_threshold", 1e-6, 0.1, 1e-4)
        rt = _float(p, "rfi_threshold", 0.0, 1.0, 0.5)
        gain = _float(p, "gain_db", 0, 60, 40.2)
        final_check = bool(p.get("final_check", True))
        argv = [PY, "observation_gain_pilot.py", "plan", "--resolved-plan-path", str(rp.relative_to(ROOT)),
               "--max-pilots", str(max_pilots), "--capture-seconds", str(cs), "--settle-seconds", str(ss),
               "--headroom-multiplier", str(hm), "--clipping-threshold", str(ct), "--rfi-threshold", str(rt),
               "--gain-db", str(gain), "--final-check", "true" if final_check else "false"]
        beam_fwhm = p.get("beam_fwhm")
        if beam_fwhm not in (None, ""):
            argv += ["--beam-fwhm", str(_float(p, "beam_fwhm", 1, 90))]
        return argv, {"resolved_plan_path": str(rp.relative_to(ROOT)), "mount_device": mount_device.current()}
    if stage == "observe_gain_pilot_capture":
        action = str(p.get("action", ""))
        cmd_map = {"capture_high": "capture-high", "capture_low": "capture-low", "verify_gain": "verify-gain", "final_check": "final-check"}
        if action not in cmd_map:
            raise ValueError(f"action must be one of {sorted(cmd_map)}")
        session_dir = _path_in(p, "session_dir", SERVE_ROOTS["mosaic"])
        rel = str(session_dir.relative_to(ROOT))
        return [PY, "observation_gain_pilot.py", cmd_map[action], "--session-dir", rel, "--device", mount_device.current()], \
            {"action": action, "output_dir": rel, "mount_device": mount_device.current()}
    if stage == "observe_gain_pilot_admin":
        action = str(p.get("action", ""))
        session_dir = _path_in(p, "session_dir", SERVE_ROOTS["mosaic"])
        rel = str(session_dir.relative_to(ROOT))
        if action == "set_gain":
            gain = _float(p, "gain_db", 0, 60)
            return [PY, "observation_gain_pilot.py", "set-gain", "--session-dir", rel, "--gain-db", str(gain)], {"action": action, "output_dir": rel}
        if action == "abort":
            return [PY, "observation_gain_pilot.py", "abort", "--session-dir", rel], {"action": action, "output_dir": rel}
        if action == "status":
            return [PY, "observation_gain_pilot.py", "status", "--session-dir", rel], {"action": action, "output_dir": rel}
        raise ValueError("action must be one of set_gain, abort, status")
    if stage in ("reduce_plan", "reduce"):
        camp = _path_in(p, "campaign_dir", SERVE_ROOTS["mosaic"])
        # PLAN still goes straight through the frozen almita_reduce.py CLI (unchanged). RUN goes through
        # reduce_campaign_run.py instead - a thin bridge (same frozen reduce_engine calls underneath) that
        # additionally records a verifiable, RUN-time calibration-compatibility result per point - see its
        # own docstring and reduce_calibration_record.py's.
        script = "almita_reduce.py" if stage == "reduce_plan" else "reduce_campaign_run.py"
        argv = [PY, script, "plan" if stage == "reduce_plan" else "run", str(camp.relative_to(ROOT)), "--json"]
        vf = str(p.get("velocity_frame") or "lsrk")
        if vf not in ("topocentric", "heliocentric", "barycentric", "lsrk"):
            raise ValueError("velocity_frame must be one of topocentric, heliocentric, barycentric, lsrk")
        argv += ["--velocity-frame", vf]
        prof = p.get("calibration_profile")
        if prof:
            pp = (ROOT / str(prof)).resolve()
            if not _within(pp, SERVE_ROOTS["calibration"]) or not pp.is_file():
                raise ValueError("calibration_profile must be an existing file inside data/calibration")
            argv += ["--calibration-profile", str(pp.relative_to(ROOT))]
        meta = {"campaign_dir": str(camp.relative_to(ROOT)), "calibration_profile": str(prof) if prof else None, "velocity_frame": vf}
        if p.get("rfi_mask") is True:              # opt-in RFI masks (reduce_rfi_mask.py); PLAN records the choice, RUN applies it
            meta["rfi_mask"] = True
            if stage == "reduce":
                argv += ["--rfi-mask"]
        if p.get("estimator_v2") is True:          # opt-in ESTIMATOR v2 (reduce_estimator_v2.py); PLAN records it, RUN applies it
            meta["estimator_v2"] = True
            if stage == "reduce":
                argv += ["--estimator-v2"]
        if stage == "reduce":
            _require_fresh_plan("reduce", meta, p)
            if prof:
                _require_uncalibrated_confirmation(str(camp.relative_to(ROOT)), str(prof), p)
        return argv, meta
    if stage in ("reduce_capture_plan", "reduce_capture"):
        cap = _file_in(p, "capture", (SERVE_ROOTS["mosaic"], SERVE_ROOTS["calibration"]))
        argv = [PY, "reduce_single_capture.py", "plan" if stage == "reduce_capture_plan" else "run",
               str(cap.relative_to(ROOT)), "--json"]
        vf = str(p.get("velocity_frame") or "topocentric")
        if vf not in ("topocentric", "heliocentric", "barycentric", "lsrk"):
            raise ValueError("velocity_frame must be one of topocentric, heliocentric, barycentric, lsrk")
        argv += ["--velocity-frame", vf]
        prof = p.get("calibration_profile")
        if prof:
            pp = (ROOT / str(prof)).resolve()
            if not _within(pp, SERVE_ROOTS["calibration"]) or not pp.is_file():
                raise ValueError("calibration_profile must be an existing file inside data/calibration")
            argv += ["--calibration-profile", str(pp.relative_to(ROOT))]
        obs_cfg = ROOT / "observer_config.json"
        if obs_cfg.is_file():
            argv += ["--observer-config", str(obs_cfg.relative_to(ROOT))]
        ra = p.get("ra_hours")
        dec = p.get("dec_deg")
        if ra not in (None, "") and dec not in (None, ""):
            argv += ["--ra-hours", str(_float(p, "ra_hours", 0, 24)), "--dec-deg", str(_float(p, "dec_deg", -90, 90))]
        meta = {"capture": str(cap.relative_to(ROOT)), "calibration_profile": str(prof) if prof else None, "velocity_frame": vf}
        if stage == "reduce_capture":
            _require_fresh_plan("reduce_capture", meta, p)
        return argv, meta
    if stage in ("science_plan", "science"):
        red = _path_in(p, "reduce_session_dir", SERVE_ROOTS["reduced"])
        argv = [PY, "almita_science.py", "plan" if stage == "science_plan" else "run", str(red.relative_to(ROOT))]
        beam = str(p.get("beam", "observer_config"))              # SCIENCE has no silent default beam: the operator's choice is passed through, never invented here
        if beam == "observer_config":
            argv.append("--beam-from-observer-config")
        elif beam == "fwhm":
            v = _float(p, "beam_fwhm_deg", 0.1, 90)
            if v is None:
                raise ValueError("beam_fwhm_deg is required when beam = fwhm")
            argv += ["--beam-fwhm-deg", str(v)]
        else:
            raise ValueError("beam must be observer_config or fwhm")
        if p.get("quality_policy"):
            if p["quality_policy"] not in ("STRICT", "STANDARD", "PERMISSIVE"):
                raise ValueError("quality_policy must be STRICT, STANDARD or PERMISSIVE")
            argv += ["--quality-policy", p["quality_policy"]]
        return argv, {"reduce_session_dir": str(red.relative_to(ROOT)), "beam": beam}
    if stage in ("science_heatmaps_plan", "science_heatmaps"):
        red = _path_in(p, "reduce_session_dir", SERVE_ROOTS["reduced"])
        calib = str(p.get("calibration_level_filter") or "")
        if calib not in ("RELATIVE", "UNCALIBRATED"):
            raise ValueError("calibration_level_filter must be RELATIVE or UNCALIBRATED - a map is never built "
                             "from a mix of the two (pick one explicitly)")
        argv = [PY, "science_web_bridge.py", "plan" if stage == "science_heatmaps_plan" else "run",
               str(red.relative_to(ROOT)), "--calibration-level-filter", calib, "--json"]
        beam = str(p.get("beam") or "observer_config")
        if beam == "observer_config":
            argv.append("--beam-from-observer-config")
        elif beam == "fwhm":
            v = _float(p, "beam_fwhm_deg", 0.1, 90)
            if v is None:
                raise ValueError("beam_fwhm_deg is required when beam = fwhm")
            argv += ["--beam-fwhm-deg", str(v)]
        else:
            raise ValueError("beam must be observer_config or fwhm")
        # Matches science_web_bridge.MapConfig's own corrected default (+/-100 km/s, same as the frozen
        # science_engine.config.ScienceConfig default) - a +/-300 km/s default here was this web-ops layer's
        # OWN unjustified widening (found during the magnitude investigation: it triples the integrated value
        # for no declared reason), corrected together with the bridge's default.
        vmin = _float(p, "velocity_window_min_m_s", -2_000_000, 2_000_000, -100_000.0)
        vmax = _float(p, "velocity_window_max_m_s", -2_000_000, 2_000_000, 100_000.0)
        argv += ["--velocity-window-min-m-s", str(vmin), "--velocity-window-max-m-s", str(vmax)]
        # Spatial SUPPORT (shared, hard radius) and presentation SMOOTHING (ONE kernel, shared by B and C) are
        # separate, operator-declarable controls - see science_web_bridge.MapConfig/auto_spatial_params for
        # why (beam_cutoff_{b,c}_n_fwhm on the real, possibly mis-scaled instrument beam used to control both
        # at once). B and C used to take two DIFFERENT smoothing widths (light/heavier); leave-one-out
        # cross-validation on a real flagged session (REDUCE-20260919-234712-712870) found that made no
        # measurable difference to predictive skill, so this endpoint now exposes ONE shared kernel too - see
        # MapConfig.smoothing_fwhm_deg's own docstring. None/blank on either control leaves it on the
        # bridge's own real-data-derived auto default (median nearest-neighbour point spacing).
        support_radius = _float(p, "support_radius_deg", 0.001, 200, None)
        smoothing = _float(p, "smoothing_fwhm_deg", 0.001, 200, None)
        if support_radius is not None:
            argv += ["--support-radius-deg", str(support_radius)]
        if smoothing is not None:
            argv += ["--smoothing-fwhm-deg", str(smoothing)]
        # Raster DENSITY for the interpolated panels (independent of smoothing amount) - see
        # science_web_bridge.build_fine_grid: each real board cell becomes this many x this many new pixels.
        # C must be denser than B so the resolution increase A -> B -> C stays visible on screen.
        interp_b = _float(p, "interp_factor_b", 2, 50, None)
        interp_c = _float(p, "interp_factor_c", 2, 50, None)
        if interp_b is not None and interp_c is not None and interp_c <= interp_b:
            raise ValueError("interp_factor_c must be > interp_factor_b (C must be visually denser than B)")
        if interp_b is not None:
            argv += ["--interp-factor-b", str(int(interp_b))]
        if interp_c is not None:
            argv += ["--interp-factor-c", str(int(interp_c))]
        if p.get("quality_policy"):
            if p["quality_policy"] not in ("STRICT", "STANDARD", "PERMISSIVE"):
                raise ValueError("quality_policy must be STRICT, STANDARD or PERMISSIVE")
            argv += ["--quality-policy", p["quality_policy"]]
        min_cov = _float(p, "min_spectral_coverage_fraction", 0.0, 1.0, None)
        if min_cov is not None:
            argv += ["--min-spectral-coverage-fraction", str(min_cov)]
        cvmin = p.get("color_vmin")
        cvmax = p.get("color_vmax")
        if (cvmin in (None, "")) != (cvmax in (None, "")):
            raise ValueError("color_vmin and color_vmax must both be set or both left auto")
        if cvmin not in (None, ""):
            argv += ["--color-vmin", str(_float(p, "color_vmin", -1e30, 1e30)), "--color-vmax", str(_float(p, "color_vmax", -1e30, 1e30))]
        meta = {"reduce_session_dir": str(red.relative_to(ROOT)), "calibration_level_filter": calib, "beam": beam,
               "beam_fwhm_deg": p.get("beam_fwhm_deg") if beam == "fwhm" else None,
               "velocity_window_min_m_s": vmin, "velocity_window_max_m_s": vmax,
               "support_radius_deg": support_radius, "smoothing_fwhm_deg": smoothing,
               "interp_factor_b": int(interp_b) if interp_b is not None else None,
               "interp_factor_c": int(interp_c) if interp_c is not None else None,
               "quality_policy": p.get("quality_policy"), "min_spectral_coverage_fraction": min_cov,
               "color_vmin": None if cvmin in (None, "") else float(cvmin),
               "color_vmax": None if cvmax in (None, "") else float(cvmax)}
        if stage == "science_heatmaps":
            argv += ["--output-root", str(SERVE_ROOTS["science"].relative_to(ROOT))]
            _require_fresh_plan("science_heatmaps", meta, p)
        return argv, meta
    if stage == "fswitch":
        cycles = int(p.get("cycles", 24))
        if cycles not in FSWITCH_CYCLES:
            raise ValueError(f"cycles must be one of {FSWITCH_CYCLES}")
        import transit_logger
        held = transit_logger.sdr_process_busy()                  # processes started outside the web (capture.py, a manual fswitch...)
        if held:
            raise OpsBlocked(f"MAIN is in use by {held}")
        out = f"data/fswitch/WEB-{stamp}"
        argv = [PY, "fswitch.py", "--cycles", str(cycles), "--out-dir", out, "--web-job", job_id]
        meta = {"output_dir": out, "cycles": cycles}
        centre = p.get("center_velocity_km_s")              # BL-105: optional topocentric centre of the window
        if centre not in (None, ""):
            centre = float(centre)
            if not (math.isfinite(centre) and abs(centre) <= 600):
                raise ValueError("center_velocity_km_s must be within +/-600 km/s")
            argv += ["--center-velocity", repr(centre)]
            meta["center_velocity_km_s"] = centre
        return argv, meta
    if stage == "lobe":
        import lobe_transit
        mode = str(p.get("mode", "drift"))
        if mode not in lobe_transit.MODES:
            raise ValueError(f"mode must be one of {', '.join(lobe_transit.MODES)}")
        al = lobe_alignment()
        if not al["ok"]:
            raise ValueError(f"LOBE needs a valid real solar ALIGN first: {al['detail']}")
        out = f"data/lobe/WEB-LOBE-{mode.upper()}-{stamp}"
        argv = [PY, "lobe_transit.py", "--mode", mode, "--output-dir", out, "--device", mount_device.current()]
        for key, flag, lo, hi in (("expected_fwhm", "--expected-fwhm", 1, 90), ("half_range_fwhm", "--half-range-fwhm", 0.5, 4),
                                  ("every", "--every", 1, 60), ("capture_seconds", "--capture-seconds", 0.2, 10),
                                  ("scan_step", "--scan-step", 0.2, 10), ("gain", "--gain", 0, 50), ("min_elevation", "--min-elevation", 5, 80)):
            v = _float(p, key, lo, hi)
            if v is not None:
                argv += [flag, str(v)]
        return argv, {"output_dir": out, "mode": mode, "alignment": al, "mount_device": mount_device.current()}
    raise ValueError(f"unknown stage {stage!r}")


# ------------------------------------------------------------------ jobs
def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id or ""):
        raise ValueError("invalid job id")
    return OPS_DIR / job_id


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    os.replace(tmp, path)


def _alive(pid: Optional[int], needle: bytes) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return needle in Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ProcessLookupError):
        return False


def _load(job_id: str) -> Dict[str, Any]:
    return json.loads((_job_dir(job_id) / "job.json").read_text())


def list_jobs(limit: int = 30) -> List[Dict[str, Any]]:
    if not OPS_DIR.is_dir():
        return []
    # Newest first BY START TIME. Sorting by job id (STAGE-YYYYmmdd-...) is only chronological within one stage:
    # "CALIBRATE_WIZARD_STATE-..." sorts after every "CALIBRATE_WIZARD-..." ('_' > '-'), so the page took an older
    # state-only job for "the latest" and showed a stale wizard step (2026-10-07: RESULT_50R shown as STABILIZE_50R).
    loaded = []
    for d in OPS_DIR.iterdir():
        if not (d.is_dir() and (d / "job.json").exists()):
            continue
        try:
            loaded.append((d.name, _load(d.name)))
        except (OSError, ValueError):
            continue
    loaded.sort(key=lambda item: (float(item[1].get("started_epoch") or 0.0), item[0]), reverse=True)
    rows = []
    for n, j in loaded[:limit]:
        rows.append({"job_id": n, "stage": j["stage"], "state": _state(j), "started_utc": j.get("started_utc"), "ended_utc": j.get("ended_utc"), "exit_code": j.get("exit_code"),
                     "verdict": classify(j)["verdict"]})
    return rows


def running_jobs() -> List[Dict[str, Any]]:
    """Every RUNNING job, from job.json and the runner's pid only - no classify(), no log parsing, no limit.
    STOP MOUNT uses it before the abort: list_jobs() took ~5 s on the Pi (classify parses each job's log), and the
    mount kept slewing all that time (2026-10-18, real LX200: ~16 deg more at the max rate before the abort went out)."""
    if not OPS_DIR.is_dir():
        return []
    rows = []
    for d in OPS_DIR.iterdir():
        try:
            j = _load(d.name)
        except (OSError, ValueError):
            continue
        if _state(j) == "RUNNING":
            rows.append({"job_id": d.name, "stage": j.get("stage"), "state": "RUNNING"})
    return rows


def _find_job_by_output_dir(stage: str, output_dir_rel: str) -> Optional[Dict[str, Any]]:
    """The job.json (if any) of the given stage whose OWN recorded output_dir matches - used to recover an
    align_plan job's real, server-recorded ended_utc from nothing but the directory RUN was told to use.
    Deliberately never takes a job id or a timestamp from the request: the server derives both purely from its
    own prior records, so nothing the browser reports (a stale tab, a clock, a hand-crafted request) can move
    the PLAN_VALIDITY_SECONDS deadline. Newest first (job dir names are timestamp-sortable), so a re-PLAN of
    the same output_dir - which cannot normally happen since build_command() stamps a fresh one each time -
    would still resolve to the most recent record rather than a stale one."""
    if not OPS_DIR.is_dir():
        return None
    for d in sorted(OPS_DIR.iterdir(), reverse=True):
        jf = d / "job.json"
        if not jf.is_file():
            continue
        try:
            j = json.loads(jf.read_text())
        except (OSError, ValueError):
            continue
        if j.get("stage") == stage and (j.get("meta") or {}).get("output_dir") == output_dir_rel:
            return j
    return None


def _state(j: Dict[str, Any]) -> str:
    if j.get("exit_code") is not None:
        return "EXITED"
    if j.get("runner_pid") is None and time.time() - float(j.get("started_epoch", 0)) < 15:
        return "RUNNING"                                        # the detached runner has not written its pid yet
    return "RUNNING" if _alive(j.get("runner_pid"), b"almita_web_ops.py") else "LOST"


def _busy_resources() -> Dict[str, str]:
    busy: Dict[str, str] = {}
    if OPS_DIR.is_dir():
        for d in OPS_DIR.iterdir():
            try:
                j = json.loads((d / "job.json").read_text())
            except (OSError, ValueError):
                continue
            if _state(j) == "RUNNING":
                for r in STAGES.get(j["stage"], {}).get("resources", ()):
                    busy[r] = f"{j['stage']} {j['job_id']}"
    return busy


def busy_reason(resources: Tuple[str, ...] = ("mount", "sdr")) -> Optional[str]:
    """For other routes (OBSERVE START): is a web-launched job currently holding the mount or MAIN?"""
    busy = _busy_resources()
    for r in resources:
        if r in busy:
            return f"{r} is in use by {busy[r]}"
    return None


WIZARD_STAGES = ("calibrate_wizard", "calibrate_wizard_state", "calibrate_wizard_move")
WIZARD_SDR_ACTIONS = ("start", "capture_50r")


def _running_wizard_job_on(session_rel: str) -> Optional[str]:
    """job_id of a RUNNING wizard step on this session dir (any wizard stage; a read-only "status" never counts),
    else None."""
    if not OPS_DIR.is_dir():
        return None
    for d in OPS_DIR.iterdir():
        try:
            j = json.loads((d / "job.json").read_text())
        except (OSError, ValueError):
            continue
        meta = j.get("meta") or {}
        if (j.get("stage") in WIZARD_STAGES and meta.get("output_dir") == session_rel and meta.get("action") != "status"
                and _state(j) == "RUNNING"):
            return j["job_id"]
    return None


def start(stage: str, params: Dict[str, Any], confirm: Optional[str] = None) -> Dict[str, Any]:
    """Checks + launch of one job, inside SESSIONS' deletion lock (session_deletion.job_start_gate): a deletion never
    runs between these checks and the job's record, and a start is refused while a deletion runs (BL-093)."""
    import session_deletion
    try:
        with session_deletion.job_start_gate():
            return _start_unlocked(stage, params, confirm)
    except session_deletion.DeletionBlocked as exc:
        raise OpsBlocked(str(exc)) from None


def _start_unlocked(stage: str, params: Dict[str, Any], confirm: Optional[str] = None) -> Dict[str, Any]:
    if stage == "calibrate_wizard" and str((params or {}).get("action", "")) not in WIZARD_SDR_ACTIONS:
        stage = "calibrate_wizard_state"          # state-only wizard action: needs no SDR (see STAGES)
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    spec = STAGES[stage]
    job_id = f"{stage.upper()}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    argv, meta = build_command(stage, params, job_id)
    if spec["physical"] or "mount" in spec["resources"]:
        meta.setdefault("mount_device", mount_device.current())     # every job that can touch the mount says which one
    if stage in WIZARD_STAGES and meta.get("output_dir") and meta.get("action") != "status":
        running = _running_wizard_job_on(meta["output_dir"])
        if running:
            raise OpsBlocked(f"wizard step {running} is still running on this session - STOP it first, then retry "
                             f"(its captured files are kept)")
    busy = _busy_resources()
    for r in spec["resources"]:
        if r in busy and r != "cpu":
            raise OpsBlocked(f"{r} is in use by {busy[r]}")
        if r == "cpu" and "cpu" in busy:
            raise OpsBlocked(f"another REDUCE/SCIENCE job is running ({busy['cpu']}): one at a time on this Pi")
    if "sdr" in spec["resources"]:
        from almita_web_common import get_sdr_resource_status
        res = get_sdr_resource_status()
        if res.status.value != "FREE":
            raise OpsBlocked(f"MAIN SDR is not free: {res.status.value}: {res.detail}")
        import sdr_tuning
        stale = sdr_tuning.main_device_reenumerated_since_rtl_tcp_start()
        if stale:
            raise OpsBlocked(f"MAIN SDR cannot be driven: {stale}")
    pf = None
    if spec["physical"]:
        if confirm != "MOVE":
            raise OpsBlocked("physical movement needs the operator's typed confirmation: send confirm = \"MOVE\" (uppercase, exactly)")
        held = mount_lock_problem()
        if held:
            raise OpsBlocked(held)
        pf = preflight()
        if pf["overall"] == "BLOCK":
            raise OpsBlocked("real preflight is BLOCK: " + "; ".join(f"{c['name']}: {c['detail']}" for c in pf["checks"] if c["status"] == "BLOCK"))
        probs = mount_idle_problems(pf["mount"])
        if probs:
            raise OpsBlocked("mount is not ready for movement: " + "; ".join(probs))
        import observation_orchestrator
        # The label alone is not proof (a session that ended without STOP leaves RUNNING behind): same real-activity
        # rule as the operational calibration test's precheck.
        held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
        if held:
            raise OpsBlocked(f"an observation is active: the mount belongs to it - {held}")
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=False)
    job = {"job_id": job_id, "stage": stage, "argv": argv, "cwd": str(ROOT), "params": params, "meta": meta, "physical": spec["physical"], "started_utc": _utc(),
           "started_epoch": time.time(), "log": str(d / "job.log"), "preflight_overall": pf["overall"] if pf else None, "exit_code": None}
    _write_json(d / "job.json", job)
    subprocess.Popen([PY, str(Path(__file__).resolve()), "--runner", str(d / "job.json")], cwd=str(ROOT), start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)       # the runner records its own pid / exit code in job.json
    return get_job(job_id, tail=20)


def mount_lock_problem() -> Optional[str]:
    """Another process already moves the mount (mount_lock, BL-050): the job would fail at its first GOTO - say so first."""
    import mount_lock
    h = mount_lock.holder()
    if h and not h.get("this_process"):
        return (f"the mount is held by {h.get('owner', 'another process')} (pid {h.get('pid', '?')}, since "
                f"{h.get('since_utc', '?')}): stop that process first (STOP MOUNT stops every web job and the observation)")
    return None


def stop(job_id: str) -> Dict[str, Any]:
    j = _load(job_id)
    if _state(j) != "RUNNING" or not j.get("runner_pid"):
        raise OpsBlocked(f"job {job_id} is not running (or is still starting)")
    os.kill(int(j["runner_pid"]), signal.SIGINT)              # SIGINT only; the runner forwards it to the real command
    return {"job_id": job_id, "requested": "SIGINT sent to the runner; the command decides when it stops (a real slew may finish its current step)", "utc": _utc()}


# ------------------------------------------------------------------ MAIN LNA POWER (Bias-T) from STATUS (operator 2026-10-17)
def lna_power_state() -> Dict[str, Any]:
    import sdr_tuning
    st = sdr_tuning.main_bias_tee_state()
    return {**st, "service_has_T": sdr_tuning.main_service_has_bias_tee_flag(),
            "auto_on": "every MAIN acquisition switches it on before capturing (when rtl_tcp runs with -T)"}


def set_lna_power(on: bool) -> Dict[str, Any]:
    """Switch MAIN's LNA (Bias-T) by hand. Refused while anything holds MAIN: rtl_tcp serves one client, and switching
    the LNA under a running acquisition would change its data."""
    import observation_orchestrator
    import sdr_tuning
    from almita_web_common import get_sdr_resource_status
    held = busy_reason(("sdr",))
    if held:
        raise OpsBlocked(f"cannot switch the LNA now: {held}")
    held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
    if held:
        raise OpsBlocked(f"cannot switch the LNA now: an observation is active - {held}")
    res = get_sdr_resource_status()
    if res.status.value != "FREE":
        raise OpsBlocked(f"cannot switch the LNA now: MAIN SDR is {res.status.value}: {res.detail}")
    try:
        sdr_tuning.set_main_bias_tee(bool(on))
    except sdr_tuning.TuningIncoherent as exc:
        raise OpsBlocked(str(exc)) from exc
    except OSError as exc:
        raise OpsBlocked(f"rtl_tcp not reachable: {exc}") from exc
    return lna_power_state()


# ------------------------------------------------------------------ HYDROGEN LINE from STATUS (frequency switching, BL-100)
def _r2(v: Any, nd: int = 2) -> Any:
    return round(float(v), nd) if isinstance(v, (int, float)) else None


def fswitch_state() -> Dict[str, Any]:
    """The newest frequency-switching result (web or manual; the settling measurements are not results) and the
    cycle choices. Read-only."""
    root = SERVE_ROOTS["fswitch"]
    runs = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith("settle_") and (d / "folded.json").is_file()),
                  key=lambda d: (d / "folded.json").stat().st_mtime) if root.is_dir() else []
    last = None
    if runs:
        d = runs[-1]
        last = _read_json(d / "folded.json")
        if last is not None:
            last["dir"] = str(d.relative_to(ROOT))
            last["png"] = str((d / "fswitch.png").relative_to(ROOT)) if (d / "fswitch.png").is_file() else None
    return {"last": last, "cycles": list(FSWITCH_CYCLES), "default_cycles": 24, "seconds_per_cycle": 4.2}


# ------------------------------------------------------------------ LOCAL RFI CHECK from STATUS (operator 2026-10-29)
def rfi_check_state() -> Dict[str, Any]:
    import local_rfi_check
    return {"last": local_rfi_check.last_check(), "nanovna": local_rfi_check.nanovna_present(),
            "default_gain_db": local_rfi_check.default_gain_db(), "hunt_gain_db": local_rfi_check.HUNT_GAIN_DB, "default_seconds": local_rfi_check.DEFAULT_SECONDS}


def run_rfi_check(gain_db: float) -> Dict[str, Any]:
    """A few seconds of MAIN for the comb/line check. Same refusals as the LNA switch: rtl_tcp serves one client."""
    import local_rfi_check
    import observation_orchestrator
    import sdr_tuning
    from almita_web_common import get_sdr_resource_status
    from calibration_engine.gain_sweep import CANDIDATE_GAIN_TABLE_DB
    if not any(abs(g - gain_db) < 0.05 for g in CANDIDATE_GAIN_TABLE_DB):
        raise OpsBlocked(f"{gain_db} dB is not an admitted R820T2 gain")
    held = busy_reason(("sdr",))
    if held:
        raise OpsBlocked(f"cannot check now: {held}")
    import transit_logger
    held = transit_logger.sdr_process_busy()
    if held:
        raise OpsBlocked(f"cannot check now: MAIN is in use by {held}")
    held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
    if held:
        raise OpsBlocked(f"cannot check now: an observation is active - {held}")
    res = get_sdr_resource_status()
    if res.status.value != "FREE":
        raise OpsBlocked(f"cannot check now: MAIN SDR is {res.status.value}: {res.detail}")
    try:
        local_rfi_check.run_check(gain_db)
    except sdr_tuning.TuningIncoherent as exc:
        raise OpsBlocked(str(exc)) from exc
    except OSError as exc:
        raise OpsBlocked(f"rtl_tcp not reachable: {exc}") from exc
    return rfi_check_state()


# ------------------------------------------------------------------ CAPTURE PI (where rtl_tcp / INDI / sensors run)
def _tcp_open(host: str, port: int, timeout: float = 2.0) -> Dict[str, Any]:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {"open": True, "detail": f"{host}:{port} accepts connections"}
    except OSError as exc:
        return {"open": False, "detail": f"{host}:{port}: {exc}"}


def instrument_state(probe: bool = False) -> Dict[str, Any]:
    """Which machine serves rtl_tcp, INDI and the sensors (instrument_host), what its agent reports and - only on
    probe (the page's TEST button) - whether its INDI port answers. rtl_tcp's port is never opened here: it serves one
    client and a capture may be using it; its state comes from the agent (rtl_tcp.service, SDR on USB)."""
    import instrument_host
    out = instrument_host.describe()
    out["agent"] = instrument_host.agent_health()
    if probe and out["remote"]:
        out["indi_port"] = _tcp_open(out["host"], instrument_host.INDI_PORT)
    return out


def set_instrument_host(host: str) -> Dict[str, Any]:
    """Point every page and service at another capture Pi ("" = this machine). Refused while anything uses the SDR or
    the mount, or an observation is live: those keep their open connection to the previous Pi."""
    import instrument_host
    host = (host or "").strip()
    if host and not instrument_host.valid_host(host):
        raise ValueError(f"not an IP address or hostname: {host!r}")
    if (host or None) == instrument_host.remote_host():
        return instrument_state()
    held = busy_reason(("sdr", "mount"))
    if held:
        raise OpsBlocked(f"cannot change the capture Pi now: {held} - wait for it to end or STOP it first")
    import observation_orchestrator
    held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
    if held:
        raise OpsBlocked(f"cannot change the capture Pi now: an observation is active - {held}")
    instrument_host.set_host(host)
    return instrument_state(probe=True)


# ------------------------------------------------------------------ MOUNT DEVICE (LX200 OnStep / Telescope Simulator)
def set_mount_device(name: str) -> Dict[str, Any]:
    """Switch the mount every page drives. Refused while anything holds or could move the mount (a web job on the mount,
    or a live observation): switching then would leave that process on one mount while STOP MOUNT aims at the other."""
    if name not in mount_device.CHOICES:
        raise ValueError(f"device must be one of {list(mount_device.CHOICES)}")
    if name == mount_device.current():
        return mount_device.describe()
    import sdr_device
    if sdr_device.is_sim() and not mount_device.is_simulator(name):
        raise OpsBlocked("the SDR is on SIM, and the simulated SDR reads the Telescope Simulator: switch the SDR back to "
                         "REAL first")
    held = busy_reason(("mount",))
    if held:
        raise OpsBlocked(f"cannot switch the mount now: {held} - wait for it to end or STOP it first")
    import observation_orchestrator
    held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
    if held:
        raise OpsBlocked(f"cannot switch the mount now: an observation is active - {held}")
    return mount_device.set_device(name)


# ------------------------------------------------------------------ SDR DEVICE (REAL / SIM - the notebook's simulator)
def _sdr_sim_systemctl(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


def _ports_up(ports, host: str = "127.0.0.1", wait_s: float = 20.0) -> List[int]:
    """The ports still closed after waiting up to wait_s (empty = all listening)."""
    import socket
    deadline = time.time() + wait_s
    down = list(ports)
    while down and time.time() < deadline:
        still = []
        for p in down:
            try:
                with socket.create_connection((host, p), timeout=1.0):
                    pass
            except OSError:
                still.append(p)
        down = still
        if down:
            time.sleep(0.5)
    return down


def sdr_device_state() -> Dict[str, Any]:
    import sdr_device
    d = sdr_device.describe()
    try:
        r = _sdr_sim_systemctl("is-active", sdr_device.UNIT, timeout=10)
        d["sim_service"] = (r.stdout or "").strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired) as exc:
        d["sim_service"] = f"unknown ({exc})"
    d["mount_device"] = mount_device.current()
    return d


def set_sdr_device(value: str) -> Dict[str, Any]:
    """SDR REAL | SIM (operator 2026-12-15, ALMA demo with the Pi 4 off). SIM: start almita-sdr-sim (INDI Telescope
    Simulator + simulated SDR/agent, sky = Parkes GASS), wait for its ports, put the mount on the Telescope Simulator,
    then route new connections there (sdr_device). REAL: route back to the capture Pi first, then stop the unit; the
    mount stays on the simulator until the operator switches it. Refused while anything uses the SDR or the mount."""
    import sdr_device
    import sdr_audio
    if value not in sdr_device.CHOICES:
        raise ValueError(f"device must be one of {list(sdr_device.CHOICES)}")
    if value == sdr_device.current():
        return sdr_device_state()
    held = busy_reason(("sdr", "mount"))
    if held:
        raise OpsBlocked(f"cannot switch the SDR now: {held} - wait for it to end or STOP it first")
    import observation_orchestrator
    held = observation_orchestrator.active_campaign_reason(observation_orchestrator.get_status().get("orchestrator") or {})
    if held:
        raise OpsBlocked(f"cannot switch the SDR now: an observation is active - {held}")
    if sdr_audio.service_state().get("active"):
        raise OpsBlocked("cannot switch the SDR now: AUDIO is listening to it - turn AUDIO off first")
    if value == sdr_device.SIM:
        r = _sdr_sim_systemctl("start", sdr_device.UNIT)
        if r.returncode != 0:
            raise RuntimeError(f"systemctl --user start {sdr_device.UNIT} failed: {(r.stderr or r.stdout).strip()[:300]} "
                               "(installed by scripts/install_notebook.sh)")
        down = _ports_up((sdr_device.SIM_INDI_PORT, sdr_device.SIM_RTL_TCP_PORT, sdr_device.SIM_AGENT_PORT))
        if down:
            _sdr_sim_systemctl("stop", sdr_device.UNIT)
            raise RuntimeError(f"the SDR simulator did not open port(s) {down} in 20 s - stopped it; "
                               f"see journalctl --user -u {sdr_device.UNIT}")
        if not mount_device.is_simulator():
            mount_device.set_device(mount_device.SIMULATOR)
        sdr_device.set_device(sdr_device.SIM)
    else:
        sdr_device.set_device(sdr_device.REAL)
        _sdr_sim_systemctl("stop", sdr_device.UNIT)
    return sdr_device_state()


# ------------------------------------------------------------------ STOP MOUNT (independent of any job's own closing)
def stop_mount(*, runtime_dir: Optional[str] = None, host: str = "localhost", port: int = 7624,
               device: Optional[str] = None) -> Dict[str, Any]:
    """The web's PARAR MONTURA: (1) send the clean stop (SIGINT) to everything that could move the mount again -
    the running observation and every running physical job - WITHOUT waiting for them, then (2) stop the mount
    itself over this server's own INDI connection and read it back (mount_stop.py).

    It reports what INDI showed, never "done because the commands were sent". It is a software stop over INDI,
    not a physical brake: with INDI or the controller unreachable the answer is PARADA NO CONFIRMADA. It never
    parks, homes or starts a movement."""
    import asyncio as _asyncio
    import observation_orchestrator as _orch
    import mount_stop
    from indi_telescope_control import INDITelescopeControl

    device = device or mount_device.current()
    signalled: List[str] = []
    notes: List[str] = []
    try:                                                   # 1a. the observation (exact PID the orchestrator launched)
        runtime = _orch._read_runtime(runtime_dir or _orch.DEFAULT_RUNTIME_DIR) or {}
        pid = runtime.get("capture_pid")
        if pid and _orch._pid_alive(int(pid)) and _orch._capture_ownership_matches(runtime):
            os.kill(int(pid), signal.SIGINT)
            signalled.append(f"observation capture.py (pid {pid})")
    except Exception as exc:  # noqa: BLE001 - never let this keep the mount from being stopped
        notes.append(f"observation not signalled: {type(exc).__name__}: {exc}")
    try:                                                   # 1b. physical web jobs (ALIGN, wizard move, gain pilot)
        for job in running_jobs():
            if job.get("state") == "RUNNING" and STAGES.get(job.get("stage"), {}).get("physical"):
                try:
                    stop(job["job_id"])
                    signalled.append(f"job {job['job_id']}")
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"job {job['job_id']} not signalled: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"jobs not listed: {type(exc).__name__}: {exc}")

    async def _run() -> Dict[str, Any]:                    # 2. the mount itself
        telescope = INDITelescopeControl(host, port, device, False)
        telescope.compact_console = True
        try:
            if not await _asyncio.wait_for(telescope.connect(), 10.0):
                return {"confirmed": False, "reason": "could not connect to INDI", "steps": []}
            return await mount_stop.stop_mount_and_confirm(telescope)
        except Exception as exc:  # noqa: BLE001
            return {"confirmed": False, "reason": f"{type(exc).__name__}: {exc}", "steps": []}
        finally:
            try:
                await telescope.disconnect()
            except Exception:  # noqa: BLE001
                pass
    report = _asyncio.run(_run())
    return {"utc": _utc(), "device": device, "signalled": signalled, "notes": notes, "mount_stop": report,
            "confirmed": bool(report.get("confirmed")), "summary": mount_stop.summary_line(report),
            "limits": "software stop over INDI - not a physical brake. If the mount is still moving use Ekos, the hand "
                      "controller or its power."}


def _tail(path: Path, n: int) -> str:
    try:
        data = path.read_bytes()[-200_000:].decode("utf8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-n:])


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _artifacts(out_dir: Optional[Path], limit: int = 120) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not out_dir or not out_dir.is_dir():
        return rows
    base = out_dir.resolve()
    for p in sorted(base.rglob("*")):
        if len(rows) >= limit:
            break
        if p.is_file() and len(p.relative_to(base).parts) <= 4 and (p.suffix.lower() in SERVE_SUFFIXES or p.suffix.lower() in (".h5", ".hdf5", ".npy", ".u8")):
            rows.append({"path": str(p.relative_to(ROOT)), "size": p.stat().st_size, "viewable": p.suffix.lower() in SERVE_SUFFIXES})
    return rows


def classify(j: Dict[str, Any]) -> Dict[str, Any]:
    """PASS / PARTIAL / FAIL / RUNNING from the REAL exit code + the REAL result artifacts. Never PASS unless the command itself confirmed it."""
    stage, state = j["stage"], _state(j)
    log = _tail(Path(j["log"]), 100000) if j.get("log") else ""       # parse the whole (bounded) log, not only its display tail
    rc = j.get("exit_code")
    out: Dict[str, Any] = {"verdict": "RUNNING" if state == "RUNNING" else "FAIL", "detail": "", "output_dir": None, "facts": {}}
    if state == "RUNNING":
        out["detail"] = "running"
    elif state == "LOST":
        out["detail"] = "the runner disappeared without recording an exit code"
    def grab(rx: str) -> Optional[str]:
        m = re.search(rx, log, re.M)
        return m.group(1).strip() if m else None
    if stage in ("align", "align_plan"):
        od = ROOT / j["meta"]["output_dir"]
        res = _read_json(od / "alignment_result.json")
        out["output_dir"] = str(od.relative_to(ROOT))
        if res:
            recs = res.get("measured_positions") or []
            valid = sum(1 for r in recs if r.get("status") == "VALID")
            pc = res.get("pattern_config") or {}
            planned = res.get("planned_positions") or []
            sel = (res.get("expected_template_metric") or {}).get("selection") or {}
            out["facts"] = {"reference": res.get("reference"), "result_status": res.get("result_status"), "center": res.get("center_coordinates"), "positions": len(recs), "valid_positions": valid,
                            "sync_applied": res.get("sync_applied"), "sync_decision": res.get("sync_decision"),
                            "offset": _align_offset(res), "pattern_config": pc or None, "run_config": res.get("run_config"),
                            "approved_plan_path": (res.get("run_config") or {}).get("approved_plan_path"),
                            "solar_track_mode_previous": sel.get("solar_track_mode_previous"), "solar_track_mode_confirmed": sel.get("solar_track_mode_confirmed"),
                            "solar_track_mode_readback": sel.get("solar_track_mode_readback"),
                            # temporal_check: PLAN's real evaluation of every pattern point's altitude at the wall-clock
                            # time it would actually be captured over the WHOLE run (not just the instant PLAN ran) -
                            # RUN re-checks this fresh before its first movement using the same function.
                            "temporal_check": res.get("temporal_check"), "meridian_check": res.get("meridian_check")}
            if planned:                                                   # PLAN (dry-run) only: the real computed preview, before any RUN
                out["facts"]["planned_positions"] = planned
                out["facts"]["max_separation_from_center_deg"] = max((row["separation_from_center_deg"] for row in planned), default=None)
        if state == "EXITED":
            if not res:
                # alignment.py's own exit code is not an error signal: real, honest non-PASS conclusions (no defendible structure,
                # confidence too low, SYNC blocked) return 2 by design (see its run()). An --approved-plan refusal (stale/conflicting
                # plan) is exit 3 with a clear one-line reason on stdout, not a crash; only a truly missing result file is FAIL-worthy.
                blocked = grab(r"^Result\s+BLOCKED:\s*(.+)$")
                out["detail"] = blocked or f"exit {rc}; no alignment_result.json"
            elif stage == "align_plan":
                out["verdict"] = "PASS" if res.get("result_status") == "PASS" else "FAIL"
                tc = res.get("temporal_check") or {}
                if res.get("result_status") == "TEMPORAL ALTITUDE CHECK FAILED":
                    out["detail"] = (f"plan only, nothing moved; the pattern would reach {tc.get('min_altitude_deg'):.2f} deg altitude at "
                                     f"point {tc.get('min_altitude_point_index')} (~{tc.get('min_altitude_utc')}), below MIN ELEVATION "
                                     f"{tc.get('min_elevation_deg')} deg, before this ~{(tc.get('run_duration_s') or 0)/60:.1f} min run "
                                     "would finish - pick a different candidate or shrink the pattern")
                elif res.get("result_status") == "MERIDIAN LIMIT CHECK FAILED":
                    mc = res.get("meridian_check") or {}
                    out["detail"] = (f"plan only, nothing moved; OnStep's meridian limit (+{mc.get('limit_min')} min) would be reached during the run "
                                     f"(centre {mc.get('centre_minutes_to_limit') and round(mc['centre_minutes_to_limit'])} min from it) - OnStep would stop "
                                     "tracking and latch the error. Run when the target is >~15 min past the meridian, or earlier so the run ends first")
                else:
                    out["detail"] = f"plan only, nothing moved; status {res.get('result_status')}"
            else:
                st = str(res.get("result_status"))
                v = out["facts"]["valid_positions"]
                if st == "SOLAR TRACK MODE NOT CONFIRMED":
                    out["verdict"], out["detail"] = "FAIL", "blocked before any GOTO: OnStep did not confirm TRACK_SOLAR (see solar_track_mode_readback)"
                elif v == 0 or st.startswith("INSUFFICIENT"):
                    out["verdict"], out["detail"] = "FAIL", f"real run finished but {st} ({v} valid positions)"
                else:
                    off, sd = out["facts"]["offset"], res.get("sync_decision") or {}
                    sync_ok = res.get("sync_applied") or not sd.get("requested")
                    out["verdict"] = "PASS" if st == "PASS" and sync_ok else "PARTIAL"
                    out["detail"] = (f"{st} ({v} valid positions) - " + (_offset_text(off) if off else "no offset estimated")
                                     + f" - SYNC {'APPLIED' if res.get('sync_applied') else 'NOT SENT'}"
                                     + (f": {sd['reason']}" if sd.get("reason") and not res.get("sync_applied") else ""))
    elif stage == "calibrate":
        sd = grab(r"^Session evidence:\s+(.+)$")
        cdir = Path(sd) if sd else None
        cdir = (cdir if cdir.is_absolute() else ROOT / cdir) if cdir else None
        out["output_dir"] = str(cdir.resolve().relative_to(ROOT)) if cdir and cdir.exists() and _within(cdir, ROOT) else None
        res = _read_json(cdir / "calibration_result.json") if cdir else None
        if res:
            q = (res.get("quality") or {})
            out["facts"] = {"quality_verdict": q.get("verdict"), "quality_reasons": q.get("reasons"), "calibration_level": res.get("calibration_level"), "absolute_calibration": res.get("absolute_calibration"),
                            "captures": len(res.get("per_capture") or []), "error": res.get("error")}
        if state == "EXITED":
            if rc != 0 or not res or res.get("error"):
                out["detail"] = f"exit {rc}; {(res or {}).get('error') or 'no calibration_result.json'}"
            else:
                qv = out["facts"]["quality_verdict"]
                out["verdict"] = "PASS" if qv == "GOOD" else "PARTIAL"
                out["detail"] = (f"real MAIN captures; quality {qv}; level {res.get('calibration_level')} (absolute_calibration={res.get('absolute_calibration')}: "
                                 "engineering/non-science, NO physical units claimed)")
    elif stage in WIZARD_STAGES:
        # Every calibrate_reference_wizard.py subcommand prints exactly one JSON blob (session_dir + state) and
        # nothing else to stdout - extract it from the combined stdout+stderr log rather than needing a second
        # result file, the same "one script invocation, one real artifact" contract as every other stage.
        blob = None
        m = re.search(r"\{.*\}", log, re.S)
        if m:
            try:
                blob = json.loads(m.group(0))
            except ValueError:
                blob = None
        meta = j.get("meta") or {}
        action = meta.get("action")
        if blob and blob.get("state"):
            st = blob["state"]
            out["output_dir"] = str((ROOT / blob["session_dir"]).resolve().relative_to(ROOT)) if blob.get("session_dir") else out["output_dir"]
            out["facts"] = {"session_id": st.get("session_id"), "session_dir": blob.get("session_dir"), "action": action,
                            "step": st.get("step"), "config": st.get("config"),
                            "fifty_ohm": st.get("fifty_ohm"), "fifty_ohm_result": st.get("fifty_ohm_result"),
                            "reconnect_antenna_confirmed_utc": st.get("reconnect_antenna_confirmed_utc"),
                            "hi_plan": st.get("hi_plan"), "hi_plan_approved_utc": st.get("hi_plan_approved_utc"),
                            # Alt/Az sky preview: re-shaped from this SAME saved hi_plan, never recomputed
                            "hi_plan_preview": _hi_plan_preview(st),
                            # hi_references: every HI kind's full result (not just the one just captured) - the
                            # web UI's RESULT step needs this on every render, including after a page reload/
                            # recovery where the LAST job might be "next"/"status", not "capture-hi" itself.
                            "hi_references": st.get("hi_references"),
                            "bias_t_facts": st.get("bias_t_facts"), "receiver_snapshot": st.get("receiver_snapshot"),
                            "spectral_contrast": st.get("spectral_contrast"), "profile_path": st.get("profile_path"),
                            # observe_profile: the OBSERVE/REDUCE-consumable .json+.npz pair FINISH built
                            # automatically from this session's real 50R captures (or why it could not) -
                            # deliberately a separate field from profile_path (the operational DRAFT above),
                            # so the web UI can never present one as if it were the other.
                            "observe_profile": st.get("observe_profile"),
                            # what went wrong last (STOP / FAILED / TIMEOUT, reason, job, files kept) - the page
                            # shows it in the step itself; without these the failure was invisible on the web
                            "last_interruption": st.get("last_interruption"),
                            "interrupted_attempts": st.get("interrupted_attempts"),
                            "aborted_from_step": st.get("aborted_from_step")}
            if action == "capture_50r" and st.get("fifty_ohm_result"):
                out["facts"]["last_reference_result"] = st["fifty_ohm_result"]
            elif action == "capture_hi" and meta.get("label") and st.get("hi_references", {}).get(meta["label"]):
                out["facts"]["last_reference_result"] = st["hi_references"][meta["label"]]["quality_result"]
        if state == "EXITED":
            if rc != 0 or not blob:
                out["detail"] = f"exit {rc}; {_tail(Path(j['log']), 5) if not blob else 'no JSON result from calibrate_reference_wizard.py'}"
            elif action == "capture_50r" and out["facts"].get("last_reference_result"):
                r = out["facts"]["last_reference_result"]
                out["verdict"] = r["verdict"]
                out["detail"] = f"50 ohm reference: {r['verdict']} ({'; '.join(r['verdict_reasons'])})"
            elif action == "capture_hi" and out["facts"].get("last_reference_result"):
                r = out["facts"]["last_reference_result"]
                out["verdict"] = r["verdict"]
                out["detail"] = f"{meta.get('label')}: quality {r['verdict']} ({'; '.join(r['verdict_reasons'])}) - see spectral_result for the real HI-line measurement"
            elif action == "finish" and st.get("spectral_contrast"):
                sc = st["spectral_contrast"]
                op = st.get("observe_profile") or {}
                out["verdict"] = "PASS" if sc["verdict"] == "DEFENSIBLE_CONTRAST" else "PARTIAL"
                profile_note = (f"OBSERVE profile READY: {op.get('profile_path_for_observe')}" if op.get("status") == "READY"
                               else f"NO USABLE OBSERVE PROFILE - {op.get('reason', 'unknown reason')}")
                out["detail"] = f"spectral contrast: {sc['verdict']} - {sc['reason']} | {profile_note}"
            else:
                out["verdict"] = "PASS"
                out["detail"] = f"wizard step '{action}' OK - now at {out['facts'].get('step')}"
    elif stage in ("observe_gain_pilot_plan", "observe_gain_pilot_capture", "observe_gain_pilot_admin"):
        # Same "one JSON blob on stdout" contract as calibrate_wizard - real state read back from
        # gain_pilot_state.json (via observation_gain_pilot.py's own emit), never re-derived here.
        blob = None
        m = re.search(r"\{.*\}", log, re.S)
        if m:
            try:
                blob = json.loads(m.group(0))
            except ValueError:
                blob = None
        action = (j.get("meta") or {}).get("action")
        if blob and blob.get("state"):
            st = blob["state"]
            out["output_dir"] = str((ROOT / blob["session_dir"]).resolve().relative_to(ROOT)) if blob.get("session_dir") else out["output_dir"]
            out["facts"] = {"session_dir": blob.get("session_dir"), "action": action, "step": st.get("step"),
                            "observation_name": st.get("observation_name"), "candidates": st.get("candidates"),
                            "candidate_note": st.get("candidate_note"), "catalog_source": st.get("catalog_source"),
                            "grid_points_considered": st.get("grid_points_considered"), "config": st.get("config"),
                            "evaluations": st.get("evaluations"), "need_low": st.get("need_low"),
                            "gain_recommendation": st.get("gain_recommendation"), "initial_gain_db": st.get("initial_gain_db"),
                            "approved_gain_db": st.get("approved_gain_db"), "verified_gain_db": st.get("verified_gain_db"),
                            "final_check": st.get("final_check"), "estimated_duration_s": st.get("estimated_duration_s"),
                            "estimated_extra_points": st.get("estimated_extra_points"), "duration_source": st.get("duration_source"),
                            "grid_config_hash": st.get("grid_config_hash"), "min_elevation_deg": st.get("min_elevation_deg")}
        if state == "EXITED":
            # A real, honest non-PASS conclusion (e.g. final-check's "no same-gain baseline on record") returns a
            # non-zero exit by design, same convention as ALIGN's own non-crash exit codes - only a MISSING JSON
            # blob means the script itself failed to produce a real result at all.
            if not blob:
                out["detail"] = f"exit {rc}; no JSON result from observation_gain_pilot.py: {_tail(Path(j['log']), 5)}"
            elif action in ("status", "abort") and not blob.get("state"):
                out["verdict"] = "PASS"       # status/abort with no pilot planned: an answer, not a failure (BL-048, BL-058)
                out["detail"] = "no gain pilot planned for this session" + (": nothing to abort" if action == "abort" else "")
            elif stage == "observe_gain_pilot_plan":
                out["verdict"] = "PASS"
                out["detail"] = (f"plan only, nothing moved; {out['facts'].get('estimated_extra_points')} pilot point(s), "
                                 f"~{(out['facts'].get('estimated_duration_s') or 0):.0f}s estimated")
            elif stage == "observe_gain_pilot_capture":
                ev_key = {"capture_high": "HIGH", "capture_low": "LOW", "verify_gain": "VERIFY", "final_check": None}.get(action)
                ev = (out["facts"].get("evaluations") or {}).get(ev_key) if ev_key else None
                fc = out["facts"].get("final_check")
                if action == "final_check" and fc:
                    if fc.get("evaluation") is not None:
                        out["verdict"] = "PASS"
                        out["detail"] = (f"stability check: relative power delta {fc['relative_power_delta_fraction']:.3f} at "
                                         f"{fc.get('compared_gain_db')} dB vs a same-gain baseline ({fc['label']})")
                    else:
                        out["verdict"] = "PARTIAL"
                        out["detail"] = f"{fc.get('label')}: {fc.get('reason')}"
                elif ev:
                    cs = ev["clipping"]["status"]
                    out["verdict"] = "PASS" if cs == "OK" else ("PARTIAL" if cs == "WARNING" else "FAIL")
                    margin = ev["clipping"].get("percentile_margin_codes")
                    out["detail"] = f"{action}: clipping={cs}, headroom margin {margin if margin is None else round(margin, 1)} codes"
                else:
                    out["verdict"] = "PASS"
                    out["detail"] = f"{action} completed"
            else:
                out["verdict"] = "PASS"
                out["detail"] = f"{action} OK - now at {out['facts'].get('step')}"
    elif stage in ("reduce", "reduce_plan", "reduce_capture_plan", "reduce_capture"):
        # almita_reduce.py / reduce_single_capture.py are both always invoked with --json now - one real JSON
        # blob on stdout, same "one script invocation, one real artifact" contract as every other stage.
        # reduce_single_capture.py's plan/run payload shapes are DELIBERATELY IDENTICAL to almita_reduce.py's
        # own (run's is the literal same CampaignReduceReport) - this block never needs to know which one ran.
        blob = None
        m = re.search(r"\{.*\}", log, re.S)
        if m:
            try:
                blob = json.loads(m.group(0))
            except ValueError:
                blob = None
        is_plan = stage.endswith("_plan")
        if blob is not None:
            out["facts"] = blob
            if is_plan:
                # Persisted once by the runner right when this PLAN subprocess actually finished (see
                # _runner()) - a real snapshot of what was on disk at PLAN time, NOT recomputed here: classify()
                # runs fresh on every poll, so computing it here would silently reflect the CURRENT disk
                # instead of PLAN's own moment, defeating the whole point of a staleness check.
                out["facts"]["file_signatures"] = j.get("file_signatures")
            if not is_plan and blob.get("output_dir"):
                odp = ROOT / blob["output_dir"]
                out["output_dir"] = str(odp.resolve().relative_to(ROOT)) if odp.exists() and _within(odp, ROOT) else None
        if state == "EXITED":
            script = ("reduce_campaign_run.py" if stage == "reduce" else
                     "reduce_single_capture.py" if "capture" in stage else "almita_reduce.py")
            if not blob:
                out["detail"] = f"exit {rc}; no JSON result from {script}: {_tail(Path(j['log']), 5)}"
            elif is_plan:
                checks = blob.get("checks") or []
                failing = [c["name"] for c in checks if not c.get("ok", True)]
                out["verdict"] = "FAIL" if blob.get("blocked") else "PASS"
                out["detail"] = (f"BLOCKED: {'; '.join(failing)}" if blob.get("blocked") else
                                 f"PLAN OK - config_hash {blob.get('config_hash', '')[:12]} - real engine "
                                 f"preflight passed ({len(checks)} checks)")
            else:
                status = blob.get("status")
                qc = blob.get("quality_counts") or {}
                bad_or_unknown = qc.get("BAD", 0) + qc.get("UNKNOWN", 0)
                out["verdict"] = ("PASS" if status == "COMPLETED" and not bad_or_unknown else
                                  "PARTIAL" if status in ("COMPLETED", "PARTIAL") else "FAIL")
                out["detail"] = (f"REDUCE {status} - calibration {blob.get('calibration_level_counts')}, "
                                 f"velocity {blob.get('velocity_frame_counts')}, quality {qc}")
    elif stage in ("science", "science_plan"):
        kind = "SCIENCE"
        od = grab(r"^Output:\s+(.+)$")
        odp = (Path(od) if Path(od).is_absolute() else ROOT / od) if od else None
        out["output_dir"] = str(odp.resolve().relative_to(ROOT)) if odp and odp.exists() and _within(odp, ROOT) else None
        status = grab(rf"^{kind} (\w+)")
        blocked = grab(r"^BLOCKED:\s*(.+)$")
        out["facts"] = {"status": status, "blocked": blocked, "campaign": grab(r"^Campaign:\s+(.+)$"), "accepted": grab(r"^Accepted:\s+(.+)$"), "quality": grab(r"^Quality:\s+(.+)$")}
        if state == "EXITED":
            if stage.endswith("_plan"):
                out["verdict"] = "PASS" if rc == 0 else "FAIL"
                out["detail"] = "plan/preflight only (nothing computed)"
            elif blocked or rc != 0 or status not in ("COMPLETED", "PARTIAL", "VALID"):
                out["detail"] = f"exit {rc}; {blocked or status or 'no status line'}"
            else:
                out["verdict"] = "PASS" if status in ("COMPLETED", "VALID") and out["facts"]["quality"] in (None, "GOOD") else "PARTIAL"
                out["detail"] = f"{kind} {status} (real engine result)" + (f"; quality {out['facts']['quality']}" if out["facts"]["quality"] else "")
    elif stage in ("science_heatmaps_plan", "science_heatmaps"):
        # science_web_bridge.py is always invoked with --json - one real JSON blob on stdout, same contract
        # as every other stage's --json output.
        blob = None
        m = re.search(r"\{.*\}", log, re.S)
        if m:
            try:
                blob = json.loads(m.group(0))
            except ValueError:
                blob = None
        is_plan = stage.endswith("_plan")
        if blob is not None:
            out["facts"] = blob
            if is_plan:
                # Persisted once by the runner right when this PLAN's subprocess finished (see _runner()) -
                # a real snapshot, never recomputed on every poll (same reasoning as REDUCE's own PLAN gate).
                out["facts"]["file_signatures"] = j.get("file_signatures")
            if not is_plan and blob.get("output_dir"):
                odp = ROOT / blob["output_dir"]
                out["output_dir"] = str(odp.resolve().relative_to(ROOT)) if odp.exists() and _within(odp, ROOT) else None
        if state == "EXITED":
            if not blob:
                out["detail"] = f"exit {rc}; no JSON result from science_web_bridge.py: {_tail(Path(j['log']), 5)}"
            elif is_plan:
                checks = blob.get("checks") or []
                failing = [c["name"] for c in checks if not c.get("ok", True)]
                out["verdict"] = "FAIL" if blob.get("blocked") else "PASS"
                out["detail"] = (f"BLOCKED: {'; '.join(failing)}" if blob.get("blocked") else
                                 f"PLAN OK - will process {len(blob.get('will_process_points') or [])} point(s) "
                                 f"({blob.get('config', {}).get('calibration_level_filter')})")
            else:
                status = blob.get("status")
                out["verdict"] = "PASS" if status == "COMPLETED" else "FAIL"
                out["detail"] = (f"SCIENCE HEATMAPS {status} - {blob.get('n_points_used')} point(s) used, "
                                 f"calibration_level_filter={blob.get('calibration_level_filter')}")
    if stage == "fswitch":
        out["output_dir"] = (j.get("meta") or {}).get("output_dir")
        run = _read_json(ROOT / out["output_dir"] / "run.json") if out["output_dir"] else None
        if run:
            r, eff, ack = run.get("result") or {}, run.get("efficiency") or {}, run.get("lo_acknowledged") or {}
            out["facts"] = {"band_shape_pct": _r2(r.get("ripple_band_shape_pct")), "off_line_rms_pct": _r2(r.get("off_line_rms_pct"), 3),
                            "line_window_pct": _r2(r.get("line_excess_pct"), 3), "recording_fraction": eff.get("fraction"),
                            "both_LOs_acknowledged": bool(ack.get("f_a") and ack.get("f_b"))}
            if state == "EXITED":
                ok = j.get("exit_code") == 0 and out["facts"]["both_LOs_acknowledged"]
                out["verdict"] = "PASS" if ok else "FAIL"
                out["detail"] = (f"folded spectrum ±{out['facts']['off_line_rms_pct']} % off the line (receiver band shape "
                                 f"±{out['facts']['band_shape_pct']} %)" if ok else "run finished without both LOs acknowledged")
    if stage == "lobe":
        out["output_dir"] = (j.get("meta") or {}).get("output_dir")
        res = _read_json(ROOT / out["output_dir"] / "lobe_result.json") if out["output_dir"] else None
        if res:
            fit = res.get("fit") or {}
            out["facts"] = {"status": res.get("status"), "valid_samples": res.get("valid"), "clipped": res.get("clipped"),
                            "fit": fit.get("status"), "fwhm_deg": fit.get("fwhm_deg"), "peak_offset_deg": fit.get("x0_deg"),
                            "snr": fit.get("snr"), "flags": "; ".join(fit.get("flags") or []) or None}
            if state == "EXITED":
                out["verdict"] = ("PASS" if res.get("status") == "COMPLETE" and fit.get("status") == "FIT" else
                                  "PARTIAL" if fit.get("fwhm_deg") is not None else "FAIL")
                out["detail"] = f"LOBE {res.get('status')} - fit {fit.get('status')}"
        elif state == "EXITED":
            out["detail"] = f"exit {rc}; no lobe_result.json: {_tail(Path(j['log']), 5)}"
    if state == "EXITED" and j.get("stopped_by_operator"):
        if out["verdict"] == "PASS":
            out["verdict"] = "PARTIAL"
        elif out["verdict"] == "FAIL":
            out["verdict"] = "STOPPED"                              # the operator sent SIGINT before the command produced its result
        out["detail"] = "stopped by the operator (SIGINT); " + out["detail"]
        # mount-moving jobs print mount_stop's own verdict; an unproved stop must not read as a clean one
        tail = _tail(Path(j["log"]), 400)
        lines = [line.strip() for line in tail.splitlines() if "PARADA NO CONFIRMADA" in line or "MOUNT STOP CONFIRMED" in line]
        if lines:
            last = lines[-1][lines[-1].find("PARADA NO CONFIRMADA") if "PARADA NO CONFIRMADA" in lines[-1] else lines[-1].find("MOUNT STOP CONFIRMED"):]
            out["facts"] = {**(out.get("facts") or {}), "mount_stop": last}
            out["detail"] = f"{last} | {out['detail']}"
            if last.startswith("PARADA NO CONFIRMADA"):
                out["verdict"] = "FAIL"
    return out


def _sep_deg(ra1_h: float, dec1: float, ra2_h: float, dec2: float) -> float:
    import math
    a1, a2, b1, b2 = math.radians(ra1_h * 15), math.radians(ra2_h * 15), math.radians(dec1), math.radians(dec2)
    y = math.hypot(math.cos(b2) * math.sin(a2 - a1), math.cos(b1) * math.sin(b2) - math.sin(b1) * math.cos(b2) * math.cos(a2 - a1))
    return math.degrees(math.atan2(y, math.sin(b1) * math.sin(b2) + math.cos(b1) * math.cos(b2) * math.cos(a2 - a1)))


def _plan_slew(j: Dict[str, Any], c: Dict[str, Any]) -> None:
    """For a finished alignment PLAN: how far is the planned region centre from where the mount really is (real INDI read, cached once in job.json)."""
    center = (c["facts"] or {}).get("center")
    if not center or j.get("exit_code") != 0:
        return
    pm = j.get("plan_mount")
    if not pm:
        m = read_mount()
        if m.get("error"):
            c["facts"]["mount_now"] = {"error": m["error"]}
            return
        pm = {"ra_h": m["ra_h"], "dec_deg": m["dec_deg"], "read_utc": m["read_utc"], "separation_deg": _sep_deg(m["ra_h"], m["dec_deg"], center["ra_hours"], center["dec_deg"])}
        j["plan_mount"] = pm
        _write_json(_job_dir(j["job_id"]) / "job.json", j)
    c["facts"]["mount_now"] = pm
    c["facts"]["slew_from_mount_deg"] = pm["separation_deg"]


def get_job(job_id: str, tail: int = 80) -> Dict[str, Any]:
    j = _load(job_id)
    c = classify(j)
    if j["stage"] == "align_plan" and _state(j) == "EXITED":
        _plan_slew(j, c)
    od = ROOT / c["output_dir"] if c.get("output_dir") else None
    out = {"job_id": job_id, "stage": j["stage"], "state": _state(j), "argv": j["argv"], "started_utc": j["started_utc"], "ended_utc": j.get("ended_utc"), "exit_code": j.get("exit_code"),
           "physical": j["physical"], "params": j["params"], "verdict": c["verdict"], "detail": c["detail"], "facts": c["facts"], "output_dir": c["output_dir"],
           "artifacts": _artifacts(od), "log_tail": _tail(Path(j["log"]), tail), "stopped_by_operator": bool(j.get("stopped_by_operator")),
           "elapsed_s": ((datetime.fromisoformat(j["ended_utc"]) if j.get("ended_utc") else datetime.now(timezone.utc)) - datetime.fromisoformat(j["started_utc"])).total_seconds()}
    if j["stage"] == "lobe" and od:
        out["progress"] = {"samples_written": max(0, sum(1 for _ in open(od / "lobe_samples.csv")) - 1) if (od / "lobe_samples.csv").is_file() else 0}
    if j["stage"] == "align" and od:                              # live progress: real samples written so far
        out["progress"] = {"samples_written": len(list(od.glob("alignment_sample_*.h5"))) or len(list(od.glob("**/alignment_sample_*.h5")))}
    return out


def resolve_file(rel: str) -> Tuple[Path, str]:
    """A file the UI may show (png/json/csv/txt/log/md) under the known data roots. Never anything else."""
    if not isinstance(rel, str) or "\x00" in rel:
        raise ValueError("invalid path")
    p = (ROOT / rel).resolve()
    if not any(_within(p, r) for r in SERVE_ROOTS.values()) or not p.is_file():
        raise FileNotFoundError(rel)
    ctype = SERVE_SUFFIXES.get(p.suffix.lower())
    if not ctype or p.stat().st_size > MAX_SERVE_BYTES:
        raise ValueError("file type/size not served")
    return p, ctype


def campaigns(limit: int = 40) -> Dict[str, List[Dict[str, Any]]]:
    """What the pipeline can act on right now (real directories): grid campaigns to REDUCE, REDUCE sessions to run SCIENCE on."""
    def newest(root: Path, depth: int, marker: str) -> List[Dict[str, Any]]:
        rows = []
        if not root.is_dir():
            return rows
        for p in root.glob("/".join(["*"] * depth)):
            if p.is_dir() and (p / marker).exists():
                rows.append({"path": str(p.relative_to(ROOT)), "mtime": p.stat().st_mtime, "name": p.name})
        return sorted(rows, key=lambda r: -r["mtime"])[:limit]
    profiles = sorted(SERVE_ROOTS["calibration"].glob("**/calibration_profile*.json"), key=lambda q: -q.stat().st_mtime)[:limit] if SERVE_ROOTS["calibration"].is_dir() else []
    return {"campaigns": newest(SERVE_ROOTS["mosaic"], 1, "observation_resolved.json"), "reduce_sessions": newest(SERVE_ROOTS["reduced"], 2, "manifest.json"),
            "science_sessions": newest(SERVE_ROOTS["science"], 2, "manifest.json"), "profiles": [_profile_listing(q) for q in profiles]}


def _profile_listing(q: Path) -> Dict[str, Any]:
    """A profile row a person can tell apart from another one with the same file name (every wizard session writes
    observe_profile/calibration_profile_v1.json): the session folder it belongs to, when it was created and the
    receiver settings it was built at - read from its own JSON, never guessed."""
    rel = q.relative_to(SERVE_ROOTS["calibration"])
    row: Dict[str, Any] = {"path": str(q.relative_to(ROOT)), "name": q.name, "session": rel.parts[0] if len(rel.parts) > 1 else "",
                           "created_utc": None, "center_frequency_hz": None, "sample_rate_hz": None, "gain_db": None}
    try:
        meta = json.loads(q.read_text()) if q.stat().st_size < 2_000_000 else {}
        row.update({k: meta.get(k) for k in ("created_utc", "center_frequency_hz", "sample_rate_hz", "gain_db")})
    except (OSError, ValueError):
        pass
    return row


# ------------------------------------------------------------------ REDUCE: discovery + metadata preview + compatibility (all read-only, no hardware)
def reduce_list_captures(limit: int = 80) -> List[Dict[str, Any]]:
    """Standalone HDF5 captures worth reducing on their own (real directories, real files) - grid-campaign
    point captures under data/mosaic and CALIBRATE session captures under data/calibration. Never a synthetic
    listing: every row is a file that genuinely exists right now."""
    rows: List[Dict[str, Any]] = []
    # capture.py writes <campaign>/data/iq/<session>/<name>.h5: "*/data/iq/*.h5" matched none of them (2406 real OBSERVE
    # captures invisible, 2026-10-17); ** covers that and any flat layout.
    for root, glob_pat in ((SERVE_ROOTS["mosaic"], "*/data/iq/**/*.h5"), (SERVE_ROOTS["calibration"], "*/captures/**/*.h5")):
        if not root.is_dir():
            continue
        for f in root.glob(glob_pat):
            if f.is_file() and not f.name.endswith(".part"):
                rows.append({"path": str(f.relative_to(ROOT)), "name": f.name, "mtime": f.stat().st_mtime,
                            "size_bytes": f.stat().st_size})
    rows = sorted(rows, key=lambda r: -r["mtime"])[:limit]
    contexts: Dict[Path, Dict[str, Any]] = {}
    for r in rows:
        r.update(_capture_context(ROOT / r["path"], contexts))
    return rows


def _observe_campaign_info(camp: Path) -> Dict[str, Any]:
    """An OBSERVE campaign's name, start and grid size, from its own observation_resolved.json (the date falls back to
    the <name>-<YYYYMMDD>-<HH:MM:SS> directory suffix; anything missing is None)."""
    info: Dict[str, Any] = {"observation_name": camp.name, "started_utc": None, "grid": None}
    try:
        plan = json.loads((camp / "observation_resolved.json").read_text())
        info["observation_name"] = plan.get("observation_name") or camp.name
        info["started_utc"] = plan.get("planning_timestamp_utc")
        res = plan.get("resolved") or {}
        if res.get("rows") and res.get("cols"):
            info["grid"] = {k: res.get(k) for k in ("rows", "cols", "point_count", "footprint_width_deg", "footprint_height_deg", "spacing_deg")}
    except (OSError, ValueError, AttributeError):
        pass
    m = _CAMPAIGN_DIR_TS_RE.search(camp.name)
    if not info["started_utc"] and m:
        info["started_utc"] = datetime.strptime(m.group(1), "%Y%m%d-%H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
    return info


def _capture_context(f: Path, cache: Dict[Path, Dict[str, Any]]) -> Dict[str, Any]:
    """Where a listed capture comes from, for the operator (operator 2026-10-17: a bare path list is easy to get lost
    in): the campaign/session it belongs to, when that started, the OBSERVE grid's size, and which point or reference
    the file is. Read from the campaign's own files (observation_resolved.json), once per campaign; missing -> None."""
    out: Dict[str, Any] = {"captured_utc": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds")}
    if _within(f, SERVE_ROOTS["mosaic"]):
        camp = SERVE_ROOTS["mosaic"] / f.relative_to(SERVE_ROOTS["mosaic"]).parts[0]
        if camp not in cache:
            info = _observe_campaign_info(camp)
            cache[camp] = {"kind": "OBSERVE", "campaign": info["observation_name"], "campaign_dir": str(camp.relative_to(ROOT)),
                           "campaign_started_utc": info["started_utc"], "grid": info["grid"]}
        point = re.search(r"_(\d+)\.h5$", f.name)
        return {**out, **cache[camp], "item": f"point {point.group(1)}" if point else f.stem}
    if _within(f, SERVE_ROOTS["calibration"]):
        rel = f.relative_to(SERVE_ROOTS["calibration"]).parts
        session = SERVE_ROOTS["calibration"] / rel[0]
        if session not in cache:
            m = re.search(r"(\d{8})-(\d{6})", session.name)
            started = (datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat() if m else None)
            cache[session] = {"kind": "CALIBRATION", "campaign": session.name, "campaign_dir": str(session.relative_to(ROOT)),
                              "campaign_started_utc": started, "grid": None}
        inner = rel[2:] if len(rel) > 2 and rel[1] == "captures" else rel[1:]
        return {**out, **cache[session], "item": " / ".join(Path(*inner).with_suffix("").parts)}
    return {**out, "kind": None, "campaign": None, "campaign_dir": None, "campaign_started_utc": None, "grid": None, "item": f.stem}


_CAMPAIGN_DIR_TS_RE = re.compile(r"(\d{8}-\d{2}:\d{2}:\d{2})$")


def _campaign_session_label(camp: Path, session_id: Optional[str]) -> str:
    """A real date/session identifier for the operator to tell campaigns apart - OBSERVE's own session_id
    (from grid_metadata.json) when present, else the timestamp OBSERVE always suffixes onto the directory
    name itself (<name>-<YYYYMMDD>-<HH:MM:SS>), else (only for a directory that somehow has neither) the
    directory's own mtime, clearly labeled as a fallback rather than presented as a real session id."""
    if session_id:
        return str(session_id)
    m = _CAMPAIGN_DIR_TS_RE.search(camp.name)
    if m:
        return m.group(1)
    return datetime.fromtimestamp(camp.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC (mtime - no session id found)")


_REDUCE_CAMPAIGN_CACHE_PATH = ROOT / "data" / "runtime" / "reduce_campaign_readiness_cache.json"


def _campaign_readiness_signature(camp: Path) -> Dict[str, Any]:
    """Cheap (stat-only, no HDF5 opened) proxy for "has this campaign's real data changed since it was last
    classified". A finished OBSERVE campaign's HDF5s are write-once (capture.py never edits a completed
    file), so once a campaign stops changing, re-validating every one of its files on every single page load
    is pure waste - _reduce_campaign_readiness() opens every declared-success point's real HDF5
    (sdr_capture.validate_hdf5_capture()), which is correct but measured at ~50s across this Pi's ~90 real
    campaign directories; this signature lets reduce_list_campaigns() skip that work entirely for any
    campaign whose files have not changed since it was last computed. Never a full content hash (that would
    reintroduce the same cost this exists to avoid) - mosaic.csv's own (size, mtime_ns) plus a count and
    total size of every file under data/iq/ is enough to detect a campaign still being captured, replayed,
    or having files added/removed/replaced."""
    mosaic_csv = camp / "mosaic.csv"
    try:
        cst = mosaic_csv.stat()
    except OSError:
        return {}
    iq_root = camp / "data" / "iq"
    n_files, total_size = 0, 0
    if iq_root.is_dir():
        for f in iq_root.rglob("*"):
            if f.is_file():
                n_files += 1
                try:
                    total_size += f.stat().st_size
                except OSError:
                    pass
    return {"mosaic_size": cst.st_size, "mosaic_mtime_ns": cst.st_mtime_ns, "iq_file_count": n_files, "iq_total_size": total_size}


def _load_campaign_readiness_cache() -> Dict[str, Any]:
    try:
        return json.loads(_REDUCE_CAMPAIGN_CACHE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save_campaign_readiness_cache(cache: Dict[str, Any]) -> None:
    try:
        _REDUCE_CAMPAIGN_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _write_json(_REDUCE_CAMPAIGN_CACHE_PATH, cache)
    except OSError:
        pass  # the cache is purely a speed optimization - never let a write failure break the listing itself


def _reduce_campaign_readiness_cached(camp: Path, cache: Dict[str, Any]) -> Dict[str, Any]:
    """_reduce_campaign_readiness(), but reusing a cached result when the campaign's own signature (see
    _campaign_readiness_signature()) has not changed since it was last computed - mutates `cache` in place
    (the caller persists it once, after the whole listing loop, not per-campaign)."""
    key = str(camp.relative_to(ROOT)) if _within(camp, ROOT) else str(camp)
    sig = _campaign_readiness_signature(camp)
    cached = cache.get(key)
    if cached is not None and cached.get("signature") == sig:
        return cached["readiness"]
    readiness = _reduce_campaign_readiness(camp)
    cache[key] = {"signature": sig, "readiness": readiness}
    return readiness


def _reduce_campaign_readiness(camp: Path) -> Dict[str, Any]:
    """The real per-point classification behind REDUCE's campaign selector and inspector - never just a
    status-column tally. Three real, independent things are cross-checked for every point in mosaic.csv
    (the plan's own manifest), exactly as asked:
      1. manifest: reduce_engine.ingest.discover_campaign()'s own declared-status + accepted/rejected split
         (the SAME thing run_preflight()'s "has_accepted_points" check relies on - never a second,
         diverging definition of "accepted").
      2. paths: a point is only a candidate at all if discover_campaign() resolved a real, non-.part file
         for it (its own by-stem indexer already only looks at .h5/.hdf5 files, so a .part is never even a
         candidate).
      3. valid captures: every candidate is independently re-opened with sdr_capture.validate_hdf5_capture()
         - the SAME frozen validator capture.py's own atomic writer and observation_orchestrator.py's
         generate_final_report() use (metadata/shape only, never reads the full IQ array) - to catch a file
         that mosaic.csv declares "success" and that exists, but is itself truncated/corrupt/incoherent.
    A point mosaic.csv's own visibility_deferred column marks True (observation_orchestrator.py's real,
    existing semantics: the plan itself determined this point was not visible at its scheduled capture time)
    is excluded from the "expected" denominator entirely - a campaign is not INCOMPLETE for a point its own
    plan decided not to capture, so completeness is judged against points_expected = points_total -
    points_deferred, never against the raw row count or a bare status counter.
    """
    import csv as csv_module

    from reduce_engine.ingest import discover_campaign
    from sdr_capture import validate_hdf5_capture

    manifest = discover_campaign(camp)
    deferred_by_point: Dict[int, bool] = {}
    mosaic_csv = camp / "mosaic.csv"
    try:
        with mosaic_csv.open(newline="") as handle:
            for row in csv_module.DictReader(handle):
                try:
                    idx = int(row["point_number"])
                except (KeyError, ValueError, TypeError):
                    continue
                deferred_by_point[idx] = row.get("visibility_deferred") == "True"
    except OSError:
        pass

    points: List[Dict[str, Any]] = []
    for pt in manifest.points:
        deferred = deferred_by_point.get(pt.point_index, False)
        entry: Dict[str, Any] = {
            "point_index": pt.point_index, "deferred": deferred,
            "capture_status_declared": pt.capture_status_declared,
            "resolved_path": str(pt.resolved_path.relative_to(ROOT)) if pt.resolved_path is not None and _within(pt.resolved_path, ROOT) else None,
        }
        if deferred:
            entry["status"] = "DEFERRED"
            entry["reason"] = "not visible at its scheduled capture time - excluded by the plan itself, not missing data"
        elif not pt.accepted:
            entry["status"] = "MISSING"
            entry["reason"] = pt.reject_reason
        elif pt.resolved_path is None or pt.resolved_path.name.endswith(".part"):
            entry["status"] = "MISSING"
            entry["reason"] = "no complete (non-.part) HDF5 file resolved"
        else:
            try:
                validate_hdf5_capture(pt.resolved_path)
                entry["status"] = "USABLE"
                entry["reason"] = None
            except Exception as exc:  # noqa: BLE001 - any h5py/validation failure means genuinely not usable
                entry["status"] = "INVALID"
                entry["reason"] = f"HDF5 failed validation: {exc}"
        points.append(entry)

    total = len(points)
    deferred_n = sum(1 for p in points if p["status"] == "DEFERRED")
    usable_n = sum(1 for p in points if p["status"] == "USABLE")
    expected_n = total - deferred_n
    missing_or_invalid_n = sum(1 for p in points if p["status"] in ("MISSING", "INVALID"))
    if usable_n == 0:
        completeness = "SIN_DATOS"
    elif expected_n > 0 and usable_n >= expected_n:
        completeness = "COMPLETA"
    else:
        completeness = "PARCIAL"

    return {
        "campaign_dir": str(camp.relative_to(ROOT)) if _within(camp, ROOT) else str(camp),
        "campaign_id": manifest.campaign_id, "session_id": manifest.session_id,
        "session_label": _campaign_session_label(camp, manifest.session_id),
        "points_total": total, "points_expected": expected_n, "points_deferred": deferred_n,
        "points_usable": usable_n, "points_missing_or_invalid": missing_or_invalid_n,
        "completeness": completeness, "points": points,
    }


def reduce_list_campaigns(limit: int = 60, scan_budget: int = 200) -> Dict[str, Any]:
    """CAMPAIGN/SESSION selector for REDUCE: only campaigns with at least one USABLE capture (the same real
    classification _reduce_campaign_readiness() computes - see its own docstring) appear in the main list.
    A plan that never captured anything usable (0 accepted, or every declared-success file turning out
    invalid) would otherwise let an operator PLAN/RUN REDUCE against zero real data - exactly the
    400-points/0-accepted confusion this was built to fix. Nothing is deleted, moved, or modified: a
    zero-usable campaign is still discovered and returned under "no_data", for diagnosis, never silently
    dropped from the filesystem or from this function's own result - only kept out of the MAIN list."""
    root = SERVE_ROOTS["mosaic"]
    if not root.is_dir():
        return {"campaigns": [], "no_data": []}
    candidates = sorted(
        (p for p in root.iterdir() if p.is_dir() and (p / "mosaic.csv").is_file()),
        key=lambda p: -p.stat().st_mtime,
    )
    usable_rows: List[Dict[str, Any]] = []
    no_data_rows: List[Dict[str, Any]] = []
    cache = _load_campaign_readiness_cache()
    for p in candidates[:scan_budget]:
        if len(usable_rows) >= limit and len(no_data_rows) >= limit:
            break
        try:
            r = _reduce_campaign_readiness_cached(p, cache)
            row = {
                "campaign_dir": r["campaign_dir"], "name": p.name, "session_label": r["session_label"],
                "points_usable": r["points_usable"], "points_expected": r["points_expected"],
                "points_total": r["points_total"], "points_deferred": r["points_deferred"],
                "completeness": r["completeness"], "mtime": p.stat().st_mtime,
            }
        except (OSError, ValueError, KeyError) as exc:
            row = {"campaign_dir": str(p.relative_to(ROOT)), "name": p.name, "session_label": _campaign_session_label(p, None),
                  "points_usable": 0, "points_expected": None, "points_total": None, "points_deferred": None,
                  "completeness": "ERROR", "error": str(exc), "mtime": p.stat().st_mtime}
        row.update(_observe_campaign_info(p))          # name, start, grid size: one line per session (operator 2026-10-17)
        (usable_rows if row["points_usable"] else no_data_rows).append(row)
    _save_campaign_readiness_cache(cache)
    return {"campaigns": usable_rows[:limit], "no_data": no_data_rows[:limit],
           "scanned": min(len(candidates), scan_budget), "discovered": len(candidates)}


def reduce_inspect_capture(rel_path: str) -> Dict[str, Any]:
    """Real, read-only metadata preview of ONE HDF5 capture - reuses reduce_single_capture.py's own function,
    never a second implementation of the attrs read."""
    cap = _file_in({"capture": rel_path}, "capture", (SERVE_ROOTS["mosaic"], SERVE_ROOTS["calibration"]))
    import reduce_single_capture
    return reduce_single_capture.inspect_capture_metadata(cap)


def reduce_inspect_campaign(rel_path: str) -> Dict[str, Any]:
    """Real, read-only campaign discovery - reuses reduce_engine.ingest.discover_campaign() (the SAME function
    almita_reduce.py's own `inspect` subcommand calls) AND _reduce_campaign_readiness() (the same real,
    cross-checked usable/deferred/invalid classification the campaign selector itself uses), never a second,
    diverging definition of "has data" between the list and this per-campaign detail view."""
    camp = _path_in({"campaign_dir": rel_path}, "campaign_dir", SERVE_ROOTS["mosaic"])
    from reduce_engine.ingest import discover_campaign
    manifest = discover_campaign(camp)
    cache = _load_campaign_readiness_cache()
    readiness = _reduce_campaign_readiness_cached(camp, cache)
    _save_campaign_readiness_cache(cache)
    usable_points = [p for p in readiness["points"] if p["status"] == "USABLE"]
    sample = usable_points[0] if usable_points else None
    sample_metadata = None
    if sample is not None and sample["resolved_path"]:
        import reduce_single_capture
        try:
            sample_metadata = reduce_single_capture.inspect_capture_metadata(ROOT / sample["resolved_path"])
        except (OSError, ValueError) as exc:
            sample_metadata = {"error": str(exc)}
    accepted = manifest.accepted_points()  # kept for compatibility with existing callers/tests
    return {
        "campaign_id": manifest.campaign_id, "root": str(manifest.root.relative_to(ROOT)) if _within(manifest.root, ROOT) else str(manifest.root),
        "session_id": manifest.session_id, "session_label": readiness["session_label"],
        "grid": manifest.grid, "observer": manifest.observer.get("observer", {}),
        "points_discovered": len(manifest.points), "points_accepted": len(accepted),
        "points_rejected": [{"point_index": pt.point_index, "reason": pt.reject_reason} for pt in manifest.points if not pt.accepted],
        # The real, cross-checked classification (manifest + paths + independently-validated HDF5 content):
        "points_total": readiness["points_total"], "points_expected": readiness["points_expected"],
        "points_usable": readiness["points_usable"], "points_deferred": readiness["points_deferred"],
        "points_missing_or_invalid": readiness["points_missing_or_invalid"],
        "completeness": readiness["completeness"], "points_detail": readiness["points"],
        "sample_point_index": sample["point_index"] if sample else None,
        "sample_point_metadata": sample_metadata,
    }


def reduce_point_result(rel_session_dir: str, point_index: int) -> Dict[str, Any]:
    """Real, read-only Level-1 result for one REDUCE point - reuses reduce_engine.storage.load_master_spectrum()
    (the same accessor compare/replay use), never re-reads the HDF5 by hand. Arrays are downsampled for the web
    view only when large; the full-resolution master_spectrum.h5/.json remain the real, unmodified artifacts."""
    session_dir = _path_in({"session_dir": rel_session_dir}, "session_dir", SERVE_ROOTS["reduced"])
    point_dir = session_dir / "points" / str(int(point_index))
    if not point_dir.is_dir():
        raise FileNotFoundError(f"no point {point_index} under {rel_session_dir}")
    from reduce_engine.storage import load_master_spectrum
    metadata, arrays = load_master_spectrum(point_dir)
    n = arrays["frequency_hz"].shape[0]
    step = max(1, n // 1600)          # web-view decimation only - the real files keep every bin
    out_arrays = {}
    for key in ("frequency_hz", "relative_intensity", "uncertainty", "mask", "n_contributing", "velocity_lsrk_m_s"):
        if key in arrays:
            out_arrays[key] = [(v.item() if hasattr(v, "item") else v) for v in arrays[key][::step]]
    return {"metadata": metadata, "arrays": out_arrays, "decimation_step": step, "n_bins_full": int(n),
           "master_spectrum_json": str((point_dir / "master_spectrum.json").relative_to(ROOT)),
           "master_spectrum_h5": str((point_dir / "master_spectrum.h5").relative_to(ROOT))}


def reduce_check_compatibility(*, capture_rel: Optional[str], campaign_rel: Optional[str], profile_rel: str) -> Dict[str, Any]:
    """Real compatibility check via calibration_foundation.check_calibration_compatibility() - the SAME
    function REDUCE's own calibration stage and OBSERVE's quicklook use, never reimplemented. For a campaign,
    checks its first accepted point as a representative sample - disclosed as such, never presented as a
    guarantee for every point in the campaign."""
    from calibration_foundation import check_calibration_compatibility, load_calibration_profile
    pp = (ROOT / profile_rel).resolve()
    if not _within(pp, SERVE_ROOTS["calibration"]) or not pp.with_suffix(".json").is_file() or not pp.with_suffix(".npz").is_file():
        raise ValueError("calibration_profile must be an existing .json+.npz pair inside data/calibration")
    profile = load_calibration_profile(pp)
    if capture_rel:
        cap = _file_in({"capture": capture_rel}, "capture", (SERVE_ROOTS["mosaic"], SERVE_ROOTS["calibration"]))
        result = check_calibration_compatibility(profile, cap)
        return {"basis": "single_capture", "capture": str(cap.relative_to(ROOT)), "profile": str(pp.relative_to(ROOT)), **result}
    if campaign_rel:
        camp = _path_in({"campaign_dir": campaign_rel}, "campaign_dir", SERVE_ROOTS["mosaic"])
        from reduce_engine.ingest import discover_campaign
        manifest = discover_campaign(camp)
        accepted = manifest.accepted_points()
        if not accepted or accepted[0].resolved_path is None:
            return {"basis": "campaign_representative_point", "campaign_dir": str(camp.relative_to(ROOT)),
                   "profile": str(pp.relative_to(ROOT)), "status": "UNKNOWN", "reason": "no accepted point with a resolved capture file to check"}
        sample = accepted[0]
        result = check_calibration_compatibility(profile, sample.resolved_path)
        return {"basis": "campaign_representative_point", "campaign_dir": str(camp.relative_to(ROOT)),
               "profile": str(pp.relative_to(ROOT)), "sample_point_index": sample.point_index, **result}
    raise ValueError("either capture or campaign_dir is required")


def reduce_campaign_calibration_preview(campaign_rel: str, profile_rel: str) -> Dict[str, Any]:
    """Per-point compatibility of a CALIBRATE-produced relative profile against EVERY accepted point in a
    campaign - not the single representative sample reduce_check_compatibility() uses for its early, cheap
    banner. Same calibration_foundation.check_calibration_compatibility() the real calibration stage itself
    calls at RUN time (reduce_engine/calibration.py, frozen) - called once per accepted point's real HDF5
    attrs here, read-only, before anything is reduced. This is also the SAME function build_command() calls,
    server-side, to decide whether RUN needs the operator's explicit confirm_uncalibrated - so what this
    preview shows before RUN and what actually gates RUN are never two different computations."""
    from calibration_foundation import check_calibration_compatibility, load_calibration_profile
    from reduce_engine.ingest import discover_campaign
    pp = (ROOT / profile_rel).resolve()
    if not _within(pp, SERVE_ROOTS["calibration"]) or not pp.with_suffix(".json").is_file() or not pp.with_suffix(".npz").is_file():
        raise ValueError("calibration_profile must be an existing .json+.npz pair inside data/calibration")
    profile = load_calibration_profile(pp)
    camp = _path_in({"campaign_dir": campaign_rel}, "campaign_dir", SERVE_ROOTS["mosaic"])
    manifest = discover_campaign(camp)
    accepted = manifest.accepted_points()
    counts = {"COMPATIBLE": 0, "INCOMPATIBLE": 0, "UNKNOWN": 0}
    points: List[Dict[str, Any]] = []
    for pt in accepted:
        if pt.resolved_path is None:
            status, reason = "UNKNOWN", "no resolved capture file for this point"
        else:
            try:
                result = check_calibration_compatibility(profile, pt.resolved_path)
                status, reason = result["status"], result["reason"]
            except (OSError, ValueError, KeyError) as exc:
                status, reason = "UNKNOWN", str(exc)
        counts[status] = counts.get(status, 0) + 1
        points.append({"point_index": pt.point_index, "status": status, "reason": reason})
    all_compatible = counts.get("INCOMPATIBLE", 0) == 0 and counts.get("UNKNOWN", 0) == 0
    return {
        "campaign_dir": str(camp.relative_to(ROOT)), "profile": str(pp.relative_to(ROOT)),
        "total_accepted_points": len(accepted), "counts": counts, "points": points,
        "all_compatible": all_compatible,
        # Whenever any point would NOT get the real relative correction, RUN needs the operator's explicit,
        # typed acknowledgement (confirm_uncalibrated="RUN UNCALIBRATED") - never a silent partial apply.
        "requires_confirmation": not all_compatible,
    }


# ------------------------------------------------------------------ ALIGN: suggested defaults + real sky view (both read-only, no hardware)
def align_defaults() -> Dict[str, Any]:
    """Suggested (never blank) web defaults, from real sources: alignment.py's own argparse defaults for
    everything except beam FWHM and ring_points, which this task deliberately overrides for the web UI:
      - ring_points suggests 8 (25 positions total) - the density already validated by the two most recent real
        ALIGN runs - rather than alignment.py's own historical CLI default of 16.
      - beam FWHM: alignment.py's own PROVISIONAL_BEAM_FWHM_DEG (14.0) and observer_config.json's
        observation_defaults.beam_fwhm_deg (20.0) are a KNOWN, DOCUMENTED disagreement - see
        alignment_engine/config.py's own comment and docs/SCIENCE_SCOPE.md's "Beam FWHM: a documented gap, not a
        guess". SCIENCE V1 refuses to guess between them; alignment_engine/config.py's own resolved_beam_fwhm_deg()
        already prefers observer_config.json over alignment.py's placeholder, so this suggests the same source."""
    import alignment
    a = alignment.parse_args([])
    beam_fwhm, beam_source = a.beam_fwhm, "alignment.py PROVISIONAL_BEAM_FWHM_DEG (placeholder, no documented physical basis)"
    try:
        obs_defaults = json.loads((ROOT / "observer_config.json").read_text()).get("observation_defaults", {})
        if obs_defaults.get("beam_fwhm_deg") is not None:
            beam_fwhm, beam_source = float(obs_defaults["beam_fwhm_deg"]), "observer_config.json: observation_defaults.beam_fwhm_deg"
    except (OSError, ValueError, KeyError):
        pass
    # rings 12/8/4 deg (operator 2026-11-17): the 2026-11-12 Sun ALIGN found 6.7 deg with rings of 5/2/0.6 - for a 20 deg
    # beam those rings sat almost on the peak and the offset was outside the pattern; ~0.2-0.6 FWHM pins it down
    return {"ring_radii_deg": [12.0, 8.0, 4.0], "ring_points": 8, "min_elevation_deg": a.min_elevation, "settle_s": a.settle,
            "capture_time_s": a.integration_seconds, "gain_db": a.gain, "sun_gain_db": a.sun_gain,
            # Single source of truth for the web's PLAN countdown (console/align.js reads this, never a
            # hardcoded number of its own) - the SAME PLAN_VALIDITY_SECONDS start()/build_command() enforces
            # server-side for the "align" stage, so the displayed countdown and the real deadline can never drift.
            "plan_validity_seconds": PLAN_VALIDITY_SECONDS,
            "sun_plan_validity_seconds": SUN_PLAN_VALIDITY_SECONDS,
            "beam_fwhm_deg": beam_fwhm, "beam_fwhm_source": beam_source,
            "confidence_threshold": alignment.DEFAULT_CONFIDENCE_THRESHOLD,
            "max_sync_offset_deg": alignment.DEFAULT_MAX_SYNC_OFFSET_DEG,
            "beam_fwhm_note": "alignment.py's own PROVISIONAL_BEAM_FWHM_DEG=14.0 and observer_config.json's beam_fwhm_deg=20.0 disagree "
                             "(documented in alignment_engine/config.py and docs/SCIENCE_SCOPE.md); neither is a measured physical beam. "
                             "This suggests observer_config.json's value, the same preference alignment_engine/config.py's own resolver uses.",
            "duration_model": {
                # overhead_per_point_s: single source of truth is alignment.MEASURED_ACQUIRE_OVERHEAD_PER_POINT_S -
                # the SAME constant alignment.py's own pattern_temporal_altitudes() uses to schedule each real
                # point's capture time, so the web's duration estimate and the real per-point altitude check it
                # feeds (via hi4pi_map.sky_grid_and_ranking()) can never silently disagree.
                "overhead_per_point_s": alignment.MEASURED_ACQUIRE_OVERHEAD_PER_POINT_S,
                "psd_per_20s_capture_s": 16.6, "metric_per_20s_capture_s": 21.0,
                "solar_metric_per_20s_capture_s": 5.8, "ensemble_fixed_s": 0.1,
                "source": f"overhead_per_point_s: {alignment.MEASURED_OVERHEAD_SOURCE}. psd/metric/ensemble: the SAME run's Pass 2 "
                         "analysis: 813.4 s PSD sub-pass / 49 = 16.6 s/point, 1031.3 s metric sub-pass / 49 = 21.0 s/point, "
                         "ensemble+spur detection 0.07 s fixed) and a real timing-only benchmark of compute_sun_metric() on an "
                         "existing capture (SOLAR analysis is one simple pass, no ensemble/spur detection, so much cheaper than "
                         "HI's two full re-reads of every capture). PSD/metric/solar costs are assumed to scale linearly with "
                         "capture time - not independently re-measured at other durations."}}


_ALIGN_SKY_CACHE: Dict[Any, Tuple[float, Dict[str, Any]]] = {}
_ALIGN_SKY_LOCK = threading.Lock()
ALIGN_SKY_CACHE_SECONDS = 60.0


def align_sky(mode: str, ring_radii_deg: List[float], ring_points: int, min_elevation_deg: float, beam_fwhm_deg: float,
              capture_time_s: float, top_n: int = 3) -> Dict[str, Any]:
    """_align_sky_compute(), reused for ALIGN_SKY_CACHE_SECONDS per parameter set and computed one at a time: the HI
    ranking takes ~20 s on the Pi, and repeated page refreshes each started another one in parallel until the web
    server stalled (2026-10-15, 30 requests in 4 min, load 6.4)."""
    key = (mode, tuple(float(r) for r in ring_radii_deg), int(ring_points), float(min_elevation_deg),
           float(beam_fwhm_deg), float(capture_time_s), int(top_n))
    with _ALIGN_SKY_LOCK:
        hit = _ALIGN_SKY_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < ALIGN_SKY_CACHE_SECONDS:
            return hit[1]
        result = _align_sky_compute(mode, ring_radii_deg, ring_points, min_elevation_deg, beam_fwhm_deg,
                                    capture_time_s, top_n)
        if len(_ALIGN_SKY_CACHE) > 16:
            _ALIGN_SKY_CACHE.clear()
        _ALIGN_SKY_CACHE[key] = (time.monotonic(), result)
        return result


def _align_sky_compute(mode: str, ring_radii_deg: List[float], ring_points: int, min_elevation_deg: float,
                       beam_fwhm_deg: float, capture_time_s: float, top_n: int = 3) -> Dict[str, Any]:
    """Real-time (system clock, NTP-checked elsewhere), read-only Alt/Az sky computation - no hardware, no mount
    read. mode='solar': the Sun's current real position and ONE scan area centred on it (never A/B/C, never uses
    the HI map to decide). mode='hi': a continuous Alt/Az raster of the REAL HI4PI column-density map (hi4pi_map.py;
    HI4PI Collaboration 2016, CDS J/A+A/594/A116 - NOT the synthetic model in data/hi_sky_catalog_2000pts.csv) plus
    up to `top_n` candidates ranked from THAT SAME smoothed map/grid (contrast x log1p(mean) within the exterior
    area, centres >= one exterior diameter apart). Both modes' area(s) carry a TEMPORAL check, not just an
    instantaneous one: alignment.pattern_temporal_altitudes() (the SAME function RUN itself calls before its first
    movement) walks every real pattern point (ring_radii_deg/ring_points) forward to the actual wall-clock time it
    would be captured during a run of this length starting now - a ~30-minute, 25-point run visits its last points
    long after PLAN/RUN was clicked, and a centre that clears the limit right now can still have a later point
    fall below it before the run finishes. A HI candidate whose pattern dips below min_elevation_deg at ANY point
    in the run is discarded outright; the SOLAR area is always offered (there is no A/B/C alternative to fall back
    to) but carries the same honest margin/point/time so the operator sees it before RUN's own pre-movement check
    would block it. If the real HI4PI map is missing/unreadable this returns an honest empty ranking with the
    reason - it never falls back to the synthetic model silently; manual HI ALIGN (no suggested area) remains
    available regardless."""
    import alignment
    from astropy.time import Time
    now = Time.now()
    obs = json.loads((ROOT / "observer_config.json").read_text())["observer"]
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord
    import astropy.units as u
    location = EarthLocation(lat=obs["latitude_deg"] * u.deg, lon=obs["longitude_deg"] * u.deg, height=obs["elevation_m"] * u.m)
    exterior_radius = max(ring_radii_deg) if ring_radii_deg else 5.0
    sun = alignment.sun_eod(now)
    sun_altaz = sun.transform_to(AltAz(obstime=now, location=location))
    out: Dict[str, Any] = {"computed_utc": _utc(), "mode": mode, "exterior_radius_deg": exterior_radius,
                           # the map's own observer: the time slider re-places the areas (RA/Dec) at other instants
                           "observer": {"latitude_deg": float(obs["latitude_deg"]), "longitude_deg": float(obs["longitude_deg"])},
                           "sun": {"ra_hours": float(sun.ra.hour), "dec_deg": float(sun.dec.deg), "az_deg": float(sun_altaz.az.deg),
                                   "alt_deg": float(sun_altaz.alt.deg), "above_horizon": bool(sun_altaz.alt.deg > 0)}}
    if mode == "solar":
        area = {"label": "SUN", "ra_hours": out["sun"]["ra_hours"], "dec_deg": out["sun"]["dec_deg"],
                "az_deg": out["sun"]["az_deg"], "alt_deg": out["sun"]["alt_deg"], "radius_deg": exterior_radius}
        temporal_ok = True
        if out["sun"]["above_horizon"]:
            temporal = alignment.pattern_temporal_altitudes(sun, ring_radii_deg, ring_points, location, now, capture_time_s,
                                                            alignment.MEASURED_ACQUIRE_OVERHEAD_PER_POINT_S)
            margin = temporal["min_altitude_deg"] - min_elevation_deg
            temporal_ok = margin >= 0
            area.update(pattern_min_altitude_deg=temporal["min_altitude_deg"], pattern_margin_deg=margin,
                        pattern_min_altitude_point_index=temporal["min_altitude_point_index"],
                        pattern_min_altitude_utc=temporal["min_altitude_utc"], run_duration_s=temporal["run_duration_s"])
            note = (f"Sun's pattern clears {min_elevation_deg:g} deg altitude for the whole "
                    f"~{temporal['run_duration_s']/60:.0f} min run (worst margin {margin:+.2f} deg, at point "
                    f"{temporal['min_altitude_point_index']}, ~{temporal['min_altitude_utc']})" if temporal_ok else
                    f"WARNING: the Sun's pattern would fall to {temporal['min_altitude_deg']:.2f} deg altitude "
                    f"(below {min_elevation_deg:g} deg) at point {temporal['min_altitude_point_index']} "
                    f"(~{temporal['min_altitude_utc']}) before this ~{temporal['run_duration_s']/60:.0f} min run "
                    f"finishes - RUN will refuse to move once it reaches that point; PLAN again closer to RUN "
                    f"time or shrink the pattern/reduce MIN ELEVATION")
        else:
            note = "Sun is below the horizon right now - no temporal check performed"
        out["areas"] = [area]
        out["ranking_defendible"] = True
        out["ranking_note"] = f"solar: always one area centred on the Sun's real current position; the HI map/ranking never chooses solar's area. {note}"
        return out
    if mode != "hi":
        raise ValueError("mode must be hi or solar")
    import hi4pi_map
    try:
        real = hi4pi_map.sky_grid_and_ranking(location, now, min_elevation_deg, beam_fwhm_deg, exterior_radius,
                                              ring_radii_deg, ring_points, capture_time_s, grid_n=90, top_n=top_n)
    except hi4pi_map.HI4PIUnavailable as exc:
        out["areas"], out["ranking_defendible"] = [], False
        out["hi4pi_error"] = str(exc)
        out["ranking_note"] = f"real HI4PI map unavailable ({exc}) - use manual HI ALIGN (no suggested area); the synthetic model is NOT used as a substitute"
        return out
    out["catalog_source"] = real["source"]
    out["hi4pi_grid"] = {"n": real["grid_n"], "values_1e20cm2": real["grid"], "value_range_1e20cm2": real["value_range_1e20cm2"]}
    out["areas"] = real["areas"]
    for a_ in out["areas"]:
        a_["radius_deg"] = exterior_radius
    out["ranking_defendible"] = bool(real["areas"])
    n_found, n_wanted = len(real["areas"]), top_n
    run_min = (real["areas"][0]["run_duration_s"] / 60) if real["areas"] else None
    pattern_bit = (f"each candidate's WHOLE ring pattern ({len(ring_radii_deg)} ring(s) x {ring_points} pts, max radius "
                   f"{exterior_radius:g} deg) clears {min_elevation_deg:g} deg altitude not just now but AT THE REAL TIME "
                   f"each point would be captured throughout the ~{run_min:.0f} min run" if run_min is not None else
                   f"each candidate's WHOLE ring pattern ({len(ring_radii_deg)} ring(s) x {ring_points} pts, max radius "
                   f"{exterior_radius:g} deg) - not just its centre - clears {min_elevation_deg:g} deg altitude throughout the run"
                   f" (worst margin shown per candidate)")
    if n_found == n_wanted and n_found > 0:
        out["ranking_note"] = (f"ranked by contrast x log1p(mean N_HI) within the exterior area, from the REAL HI4PI map beam-smoothed by "
                               f"{beam_fwhm_deg:g} deg FWHM ({real['candidates_considered']} candidates above {min_elevation_deg:g} deg altitude); "
                               f"{pattern_bit}; centres >= {2 * exterior_radius:.2f} deg apart (one exterior diameter); "
                               f"the operator picks A, B or C - never chosen automatically")
    elif n_found > 0:
        out["ranking_note"] = (f"only {n_found} of {n_wanted} requested candidates found: {real['candidates_pattern_rejected']} higher-ranked "
                               f"candidate(s) were discarded because part of their ring pattern falls below {min_elevation_deg:g} deg altitude "
                               f"at some point during the ~{run_min:.0f} min run (worst rejected margin "
                               f"{real['worst_rejected_pattern_margin_deg']:+.2f} deg) - showing only the {n_found} valid one(s); {pattern_bit}. "
                               f"Lower MIN ELEVATION, shrink the ring radii/points, or wait, then refresh.")
    else:
        reason = (f"{real['candidates_pattern_rejected']} candidate(s) scored but every one's ring pattern dips below "
                  f"{min_elevation_deg:g} deg altitude at some point during the run (worst rejected margin "
                  f"{real['worst_rejected_pattern_margin_deg']:+.2f} deg)"
                  if real["candidates_pattern_rejected"] else
                  f"no HI4PI region clears {min_elevation_deg:g} deg altitude right now")
        out["ranking_note"] = f"{reason} - no defendible ranking; keep the existing manual HI ALIGN"
    return out


# ------------------------------------------------------------------ detached runner (this file, --runner)
def _runner(job_path: str) -> int:
    p = Path(job_path)
    job = json.loads(p.read_text())
    log = open(job["log"], "ab", buffering=0)
    log.write(f"[{_utc()}] $ {' '.join(job['argv'])}\n".encode())
    state = {"stopped": False}
    child = subprocess.Popen(job["argv"], cwd=job["cwd"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             env={**os.environ, "ALMITA_JOB_ID": job["job_id"]})   # the command can name its own job
    job = json.loads(p.read_text())
    job.update(child_pid=child.pid, runner_pid=os.getpid())
    _write_json(p, job)

    def forward(signum, frame):  # noqa: ARG001
        state["stopped"] = True
        try:
            child.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass
    signal.signal(signal.SIGINT, forward)
    rc = child.wait()
    log.write(f"[{_utc()}] exit code {rc}\n".encode())
    job = json.loads(p.read_text())
    job.update(exit_code=rc, ended_utc=_utc(), stopped_by_operator=state["stopped"])
    if job.get("stage") in ("reduce_plan", "reduce_capture_plan", "science_heatmaps_plan") and rc == 0:
        # Captured ONCE, right here, the moment PLAN's own subprocess actually finished reading these files -
        # a true snapshot, never recomputed later. classify() is a stateless log parser re-run on every poll;
        # computing "PLAN-time" signatures there would silently re-read the CURRENT disk instead (the bug this
        # replaces - caught during this feature's own verification: a file mutated after PLAN was still
        # reported as matching, because the signature was being freshly recomputed on every classify() call
        # rather than pinned to when PLAN actually ran).
        try:
            job["file_signatures"] = _reduce_input_signatures(job.get("meta") or {})
        except (OSError, FileNotFoundError, ValueError):
            job["file_signatures"] = None
    _write_json(p, job)
    return 0


# ------------------------------------------------------------------ SCIENCE: discovery + inspection (read-only)
def science_list_reduce_sessions(limit: int = 60, scan_budget: int = 300) -> Dict[str, Any]:
    """REDUCE sessions with at least one COMPLETED point (real, usable Level-1 data) appear in "sessions" -
    a campaign that was only ever planned, or whose points all BLOCKED/FAILED, has nothing SCIENCE could
    build and is listed under "no_data" instead, never silently hidden from disk or dropped from this
    result. A campaign that was REDUCEd more than once (different profile, velocity frame, or config) gets
    one row per REDUCE session - never collapsed to "the most recent", since a different reduction of the
    same campaign is a materially different input. Cheap: every real REDUCE manifest.json already carries
    its own calibration_level_counts/velocity_frame_counts/points_completed - no per-point file is opened
    here (the heavier science-contract check happens once a specific session is chosen, in
    science_inspect_reduce_session())."""
    root = SERVE_ROOTS["reduced"]
    if not root.is_dir():
        return {"sessions": [], "no_data": []}
    session_dirs: List[Path] = []
    for campaign_dir in root.iterdir():
        if not campaign_dir.is_dir():
            continue
        session_dirs.extend(p for p in campaign_dir.iterdir() if p.is_dir())
    session_dirs.sort(key=lambda p: -p.stat().st_mtime)
    rows_ok: List[Dict[str, Any]] = []
    rows_bad: List[Dict[str, Any]] = []
    for session_dir in session_dirs[:scan_budget]:
        if len(rows_ok) >= limit and len(rows_bad) >= limit:
            break
        manifest_path = session_dir / "manifest.json"
        rel = str(session_dir.relative_to(ROOT))
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError) as exc:
            rows_bad.append({"reduce_session_dir": rel, "campaign_id": session_dir.parent.name,
                             "reduce_session_id": session_dir.name, "status": "ERROR", "error": str(exc),
                             "points_completed": 0, "calibration_level_counts": {}, "mtime": session_dir.stat().st_mtime})
            continue
        completed = int(manifest.get("points_completed") or 0)
        row = {
            "reduce_session_dir": rel, "campaign_id": manifest.get("campaign_id", session_dir.parent.name),
            "reduce_session_id": manifest.get("reduce_session_id", session_dir.name), "status": manifest.get("status"),
            "points_discovered": manifest.get("points_discovered"), "points_completed": completed,
            "calibration_level_counts": manifest.get("calibration_level_counts") or {},
            "velocity_frame_counts": manifest.get("velocity_frame_counts") or {},
            "mtime": session_dir.stat().st_mtime,
        }
        (rows_ok if completed > 0 and manifest.get("status") in ("COMPLETED", "PARTIAL") else rows_bad).append(row)
    return {"sessions": rows_ok[:limit], "no_data": rows_bad[:limit],
           "scanned": min(len(session_dirs), scan_budget), "discovered": len(session_dirs)}


def science_inspect_reduce_session(rel_path: str) -> Dict[str, Any]:
    """Real coverage + calibration-level + LSRK-availability preview for ONE REDUCE session - reuses
    science_web_bridge.inspect_reduce_session(), which itself reuses reduce_engine.science_contract."""
    session_dir = _path_in({"reduce_session_dir": rel_path}, "reduce_session_dir", SERVE_ROOTS["reduced"])
    import science_web_bridge
    return science_web_bridge.inspect_reduce_session(str(session_dir))


def science_map_data(rel_science_web_dir: str, map_name: str) -> Dict[str, Any]:
    """Real, read-only map array (value/valid/uncertainty/metadata) from a completed SCIENCE WEB session -
    for the in-browser canvas view and point picking. The PNG/SVG/PDF exports remain the presentation
    artifact; this is only the same numbers, as JSON, for interactivity."""
    if map_name != "board":
        raise ValueError("map_name must be 'board' (the single per-cell A/B/C payload - see "
                         "science_web_bridge.board_json_payload)")
    session_dir = _path_in({"d": rel_science_web_dir}, "d", SERVE_ROOTS["science"])
    path = session_dir / "maps" / f"{map_name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"no {map_name}.json under {rel_science_web_dir}")
    return json.loads(path.read_text())


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--runner":
        sys.exit(_runner(sys.argv[2]))
    sys.exit("almita_web_ops.py is a library for almita_orchestrator_server.py (and its own --runner)")


# ------------------------------------------------------------------ LOBE (beam from a solar transit)
LOBE_ALIGN_MAX_AGE_H = 12.0


def lobe_alignment(root: Optional[Path] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The newest REAL solar ALIGN (data/alignment/WEB-SUN-*, never a PLAN) and whether LOBE may use it: PASS and
    younger than LOBE_ALIGN_MAX_AGE_H. Reports the measured offset and whether it was SYNCed - an unsynced PASS
    leaves the mount off by that offset, which the transit will show as the peak's position."""
    root = root or SERVE_ROOTS["alignment"]
    now = now or datetime.now(timezone.utc)
    newest = None
    for d in sorted(root.glob("WEB-SUN-*"), reverse=True):
        res = _read_json(d / "alignment_result.json")
        if res:
            newest = (d, res)
            break
    if not newest:
        return {"ok": False, "verdict": "NOT ALIGNED", "detail": "no completed real solar ALIGN on record (ALIGN -> SOLAR, RUN)"}
    d, res = newest
    ts = res.get("timestamp_utc")
    try:
        age_h = (now - datetime.fromisoformat(ts)).total_seconds() / 3600.0
    except (TypeError, ValueError):
        age_h = None
    off = res.get("offsets") or {}
    info = {"dir": str(d.relative_to(ROOT)) if d.is_relative_to(ROOT) else str(d), "result_status": res.get("result_status"),
            "timestamp_utc": ts, "age_h": age_h, "offset_ra_deg": off.get("offset_ra_deg"), "offset_dec_deg": off.get("offset_dec_deg"),
            "separation_deg": off.get("separation_deg"), "confidence": res.get("confidence"), "sync_applied": bool(res.get("sync_applied"))}
    if res.get("result_status") != "PASS":
        return {"ok": False, "verdict": "NOT ALIGNED", "detail": f"newest solar ALIGN is {res.get('result_status')} ({info['dir']})", **info}
    if age_h is None or age_h > LOBE_ALIGN_MAX_AGE_H:
        return {"ok": False, "verdict": "ALIGN TOO OLD", "detail": f"newest solar ALIGN PASS is {age_h if age_h is None else round(age_h, 1)} h old "
                f"(limit {LOBE_ALIGN_MAX_AGE_H:g} h) - ALIGN again", **info}
    verdict = "ALIGNED (SYNCED)" if info["sync_applied"] else "ALIGNED (OFFSET KNOWN, NOT SYNCED)"
    return {"ok": True, "verdict": verdict, "detail": f"solar ALIGN PASS {age_h:.1f} h ago, offset {info['separation_deg']}", **info}


def _lobe_params(p: Dict[str, Any]) -> Dict[str, Any]:
    cfg = json.loads((ROOT / "observer_config.json").read_text())
    import lobe_transit
    return {"mode": str(p.get("mode") or "drift"),
            "expected_fwhm": _float(p, "expected_fwhm", 1, 90, float(cfg.get("observation_defaults", {}).get("beam_fwhm_deg") or 20.0)),
            "half_range_fwhm": _float(p, "half_range_fwhm", 0.5, 4, lobe_transit.DEFAULT_HALF_RANGE_FWHM),
            "every": _float(p, "every", 1, 60, 5.0), "capture_seconds": _float(p, "capture_seconds", 0.2, 10, 1.0),
            "scan_step": _float(p, "scan_step", 0.2, 10, 1.0), "gain": _float(p, "gain", 0, 50, 40.2),
            "min_elevation": _float(p, "min_elevation", 5, 80, 10.0), "settle": 2.0}


def lobe_status(p: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the LOBE page shows before/while running: the Sun now, the mount (alt/az from its readback),
    the solar ALIGN verdict, the plan for these parameters (moves nothing) and the newest LOBE job."""
    import lobe_transit as lt
    from astropy.time import Time
    from astropy.coordinates import AltAz, CIRS, SkyCoord
    import astropy.units as u
    q = _lobe_params(p)
    if q["mode"] not in lt.MODES:
        raise ValueError(f"mode must be one of {', '.join(lt.MODES)}")
    cfg = json.loads((ROOT / "observer_config.json").read_text())
    loc = lt.observer_location(cfg)
    now = Time.now()
    sun = lt.sun_eod(now)
    sun_aa = sun.transform_to(AltAz(obstime=now, location=loc))
    out: Dict[str, Any] = {"computed_utc": _utc(), "params": q,
                           "sun": {"ra_hours": float(sun.ra.hour), "dec_deg": float(sun.dec.deg), "alt_deg": float(sun_aa.alt.deg),
                                   "az_deg": float(sun_aa.az.deg), "above_horizon": bool(sun_aa.alt.deg > 0)},
                           "alignment": lobe_alignment()}
    m = read_mount()
    mount: Dict[str, Any] = {k: m.get(k) for k in ("ra_h", "dec_deg", "tracking", "mount_state", "parked", "error", "read_utc")}
    if m.get("ra_h") is not None and m.get("dec_deg") is not None:
        aa = SkyCoord(ra=m["ra_h"] * u.hourangle, dec=m["dec_deg"] * u.deg, frame=CIRS(obstime=now)).transform_to(AltAz(obstime=now, location=loc))
        mount.update(alt_deg=float(aa.alt.deg), az_deg=float(aa.az.deg),
                     sun_separation_deg=lt.separation_deg(m["ra_h"], m["dec_deg"], out["sun"]["ra_hours"], out["sun"]["dec_deg"]))
    out["mount"] = mount
    pl = lt.plan(q["mode"], now, loc, q["expected_fwhm"], q["half_range_fwhm"], q["every"], q["capture_seconds"], q["scan_step"],
                 q["settle"], q["min_elevation"])
    out["plan"] = pl
    jobs = [j for j in list_jobs(limit=40) if j.get("stage") == "lobe"]
    out["latest_job"] = jobs[0] if jobs else None
    return out


_LOBE_FIT_CACHE: Dict[str, Any] = {}


def lobe_samples(rel_dir: str) -> Dict[str, Any]:
    """The samples written so far by one LOBE run (the page polls this every 5 s) and a fit of what is there.
    The fit is recomputed only when the CSV changed."""
    import lobe_transit as lt
    d = _path_in({"dir": rel_dir}, "dir", SERVE_ROOTS["lobe"])
    csv_path = d / "lobe_samples.csv"
    rows = lt.read_samples(csv_path)
    keep = ("index", "utc", "elapsed_s", "offset_deg", "separation_deg", "power_lin", "power_db", "clipping_fraction",
            "t_sdr_c", "t_lna_c", "tracking", "status", "axis")
    sig = (str(csv_path), csv_path.stat().st_mtime_ns if csv_path.is_file() else 0)
    if _LOBE_FIT_CACHE.get("sig") != sig:
        fit = lt.fit_samples(rows, 0.001) if rows else None
        fit_dec = lt.fit_samples(rows, 0.001, "dec") if fit and fit.get("axis") == "ra" and any(lt.row_axis(r) == "dec" for r in rows) else None
        _LOBE_FIT_CACHE.update(sig=sig, fit=fit, fit_dec=fit_dec, beam=lt.beam_from_cuts(fit, fit_dec) if fit_dec else None)
    plan = _read_json(d / "lobe_plan.json") or {}
    last_spectrum = None
    spath, nfft = d / "lobe_spectra.f32", int(plan.get("spectrum_nfft") or lt.SPECTRUM_NFFT)
    if spath.is_file() and plan.get("center_frequency_hz") and spath.stat().st_size >= nfft * 4:
        import numpy as np
        n_rows = spath.stat().st_size // (nfft * 4)
        with open(spath, "rb") as fh:                       # the newest sample that has a spectrum (failed ones are NaN)
            for k in range(n_rows - 1, max(-1, n_rows - 6), -1):
                fh.seek(k * nfft * 4)
                sp = np.frombuffer(fh.read(nfft * 4), dtype=np.float32).astype(float)
                if np.isfinite(sp).all():
                    last_spectrum = {"sample_index": k + 1, **lt.spectrum_view(sp, plan["center_frequency_hz"], plan["sample_rate_hz"])}
                    row = next((r for r in rows if r.get("index") == k + 1), None)
                    if row:
                        last_spectrum.update(utc=row.get("utc"), offset_deg=row.get("offset_deg"))
                    break
    return {"dir": str(d.relative_to(ROOT)) if d.is_relative_to(ROOT) else str(d), "plan": plan, "last_spectrum": last_spectrum,
            "result": _read_json(d / "lobe_result.json"),
            "samples": [{k: r.get(k) for k in keep} for r in rows], "fit": _LOBE_FIT_CACHE["fit"],
            "fit_dec": _LOBE_FIT_CACHE.get("fit_dec"), "beam": _LOBE_FIT_CACHE.get("beam")}


# ------------------------------------------------------------------ MONITOR: the running campaign on the sky map
_RUN_SKY_CACHE: Dict[str, Any] = {}


def _starting_campaign(runtime_dir: Path, cur: Dict[str, Any]) -> Optional[str]:
    """The campaign the orchestrator has just launched, from its own sidecar - only while that launch is newer than
    what current_session.json describes and the orchestrator still says it is running it."""
    rt = _read_json(runtime_dir / "observation_runtime.json") or {}
    if rt.get("orchestrator_state") not in ("READY", "RUNNING") or not rt.get("resolved_plan_path") or not rt.get("started_utc"):
        return None
    try:
        started = datetime.fromisoformat(rt["started_utc"])
        cur_started = datetime.fromisoformat(cur["started_utc"]) if cur.get("started_utc") else None
    except ValueError:
        return None
    if cur_started is not None and cur_started >= started:
        return None
    plan = _read_json(Path(rt["resolved_plan_path"]) if Path(rt["resolved_plan_path"]).is_absolute()
                      else ROOT / rt["resolved_plan_path"]) or {}
    grid_dir = plan.get("grid_session_dir")
    return Path(grid_dir).name if grid_dir else None


def observe_sky_progress(runtime_dir: Optional[Path] = None, mosaic_root: Optional[Path] = None) -> Dict[str, Any]:
    """The current (or last) OBSERVE campaign on ALIGN's sky map: every point where it is NOW, with its state -
    captured, the one being captured, failed, pending - plus the Sun and the HI4PI layer. Positions are recomputed
    once a minute per campaign (they only move with the sky); the states are re-read from mosaic.csv on every call."""
    import csv as _csv
    import session_identity
    runtime_dir = Path(runtime_dir or DATA / "runtime")
    mosaic_root = Path(mosaic_root or SERVE_ROOTS["mosaic"])
    cur = _read_json(runtime_dir / "current_session.json") or {}
    last = _read_json(runtime_dir / "last_session.json") or {}
    campaign = session_identity.from_session_root(cur.get("session_root")).get("campaign_id") or last.get("campaign_id")
    running = cur.get("state") in ("RUNNING", "STARTING", "PAUSED") and bool(cur.get("session_root"))
    starting = _starting_campaign(runtime_dir, cur)
    if starting and starting != campaign and not running:
        # Launched, but capture.py announces only when its first capture starts (after the first GOTO + settle):
        # until then current_session.json still holds the PREVIOUS run, which the map showed (2026-10-15).
        campaign, running, cur = starting, True, {"state": "STARTING"}
    if not campaign or not (mosaic_root / campaign / "mosaic.csv").is_file():
        return {"available": False, "reason": "no OBSERVE campaign on record"}
    camp = mosaic_root / campaign
    with open(camp / "mosaic.csv", newline="") as fh:
        rows = list(_csv.DictReader(fh))
    current_id = str(cur.get("current_point_id")) if running and cur.get("current_point_id") is not None else None
    minute = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    key = (campaign, minute)
    if _RUN_SKY_CACHE.get("key") != key:
        from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_sun
        from astropy.time import Time
        import astropy.units as u
        obs = json.loads((ROOT / "observer_config.json").read_text())["observer"]
        loc = EarthLocation(lat=obs["latitude_deg"] * u.deg, lon=obs["longitude_deg"] * u.deg, height=obs["elevation_m"] * u.m)
        now = Time.now()
        frame = AltAz(obstime=now, location=loc)
        aa = SkyCoord(ra=[float(r["target_ra_hours"]) * 15 for r in rows] * u.deg,
                      dec=[float(r["target_dec_degrees"]) for r in rows] * u.deg).transform_to(frame)
        sun = get_sun(now).transform_to(frame)
        _RUN_SKY_CACHE.update(key=key, az=aa.az.deg.tolist(), alt=aa.alt.deg.tolist(), computed_utc=_utc(),
                              sun={"az_deg": float(sun.az.deg), "alt_deg": float(sun.alt.deg), "above_horizon": bool(sun.alt.deg > 0)})
    # capture.py's own row states (capture.py: planned -> capturing -> success | failed)
    state_of = {"success": "done", "failed": "failed", "capturing": "current", "planned": "pending", "": "pending"}
    points = []
    for r, az, alt in zip(rows, _RUN_SKY_CACHE["az"], _RUN_SKY_CACHE["alt"]):
        st = state_of.get(str(r.get("capture_status") or "").strip().lower(), "pending")
        if st == "current" and not running:
            st = "pending"                          # a stopped run leaves its last row at "capturing": nothing is being captured
        elif current_id is not None and str(r.get("point_id")) == current_id and st == "pending":
            st = "current"
        points.append({"point_id": r.get("point_id"), "scan_order": int(float(r.get("scan_order") or 0)), "az_deg": az, "alt_deg": alt, "state": st})
    resolved = _read_json(camp / "observation_resolved.json") or {}
    min_alt = ((resolved.get("requested") or {}).get("grid") or {}).get("min_altitude_deg")
    counts = {s: sum(1 for p in points if p["state"] == s) for s in ("done", "current", "failed", "pending")}
    return {"available": True, "campaign_id": campaign, "running": running, "state": cur.get("state") if running else last.get("final_state"),
            "current_point_id": current_id, "counts": counts, "total": len(points), "points": points, "min_altitude_deg": min_alt,
            "sun": _RUN_SKY_CACHE["sun"], "computed_utc": _RUN_SKY_CACHE["computed_utc"], **sky_layer_now()}

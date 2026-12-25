#!/usr/bin/env python3
"""ALMITA Orchestrator Web API: local, offline JSON API for the OBSERVE web view.

Calls the exact same core functions the CLI (almita_observe.py) calls —
observation_spec.validate_spec_dict(), observation_plan.plan_observation(),
observation_orchestrator.run_observation()/get_status()/stop_observation().
No planning/validation/safety/execution logic is duplicated here.

Every POST body is parsed as strict JSON and validated against the
observation schema before it ever reaches the core — no shell execution,
no raw command strings from request data, no eval. Static asset serving
is read-only and path-sanitized (no directory listing, no traversal).

Offline/local instrument UI: no external CDN, no cloud dependency.

Single web server/port (default 8088): this process also serves the field
console (MONITOR index, runtime/ status files, mount-camera MJPEG relay) by
inheriting almita_console_server.ConsoleHandler, so every page, API, result
file and stream shares one origin and one authentication gate
(almita_web_auth: single-user HTTP Basic, fail closed). Captures, quicklook,
REDUCE/SCIENCE jobs keep running as separate detached processes.
"""
from __future__ import annotations

import argparse
import errno
import functools
import json
import math
import re
import signal
import sys
import threading
import traceback
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import observation_orchestrator
import observation_plan
import observation_spec

import almita_console_server
import almita_web_align
import almita_web_auth
import almita_web_calibrate
import almita_web_ops
import almita_web_sessions
import almita_web_system
import mount_device
import vnc_proxy

MAX_BODY_BYTES = 1_000_000
CLIENT_SOCKET_TIMEOUT_SECONDS = 60  # a stalled client must not pin a request thread forever (handler compute time is not affected)
ASSET_ROOT = Path("data/mosaic").resolve()
RESOLVED_PLAN_NAME = "observation_resolved.json"
COMPONENT = "almita_orchestrator_server"
_PLAN_LOCK = threading.Lock()  # planning renders matplotlib figures (heavy on a Pi with ~0 free swap): one at a time
ALLOWED_ASSET_SUFFIXES = {".png", ".json", ".csv"}
_ASSET_PATH_RE = re.compile(r"^/api/observe/plan-assets/(?P<rel>.+)$")

# Session/analysis directory roots the ALIGN/CALIBRATE artifact-serving
# route is allowed to read from - never anything outside these (Fase 57:
# no arbitrary filesystem path).
ALIGN_SESSION_ROOT = Path("data/alignment").resolve()
CALIBRATE_SESSION_ROOT = Path("data/calibration").resolve()

# Static app pages, served read-only from console/ (the existing
# monitoring console's own static server never sees these — see the module
# docstring on why this lives on its own port instead of extending
# almita_console_server.py's read-only, no-POST contract). OBSERVE's own
# three entries are unchanged (Fase 50) - ALIGN/CALIBRATE are additive.
CONSOLE_SOURCE = Path(__file__).resolve().parent / "console"
DEFAULT_PUBLIC_ROOT = Path(__file__).resolve().parent / "data" / "console_web"   # prepared at startup by almita_console_server.prepare_console_web
DEFAULT_RUNTIME_DIR = Path(__file__).resolve().parent / "data" / "runtime"
STATIC_FILES = {
    "/lobe.html": "lobe.html",
    "/lobe.js": "lobe.js",
    "/transit.html": "transit.html",
    "/transit.js": "transit.js",
    "/observe.html": "observe.html",
    "/observe.js": "observe.js",
    "/styles.css": "styles.css",
    "/align.html": "align.html",
    "/align.js": "align.js",
    "/calibrate.html": "calibrate.html",
    "/calibrate.js": "calibrate.js",
    # Web polish: shared helpers + the compact system-status page. Additive; no existing URL changed.
    "/common.js": "common.js",
    "/status.html": "status.html",
    "/status.js": "status.js",
    # RW operations: the real end-to-end pipeline page (preflight -> align -> calibrate -> observe -> reduce -> science)
    "/pipeline.html": "pipeline.html",
    "/pipeline.js": "pipeline.js",
    # REDUCE console: pick a capture/campaign, preview metadata + compatibility, PLAN, RUN, see results -
    # the dedicated, full-featured page (the PIPELINE panel above stays as the quick/linear path).
    "/reduce.html": "reduce.html",
    "/reduce.js": "reduce.js",
    # SCIENCE console: REDUCE session -> three comparable heatmaps (no-interp / smooth / heavier), coverage,
    # per-point spectrum, downloads.
    "/science.html": "science.html",
    "/science.js": "science.js",
    # SESSIONS: catalog + viewer of stored observations (BL-079..BL-090), read-only over the data
    "/sessions.html": "sessions.html",
    "/sessions.js": "sessions.js",
    "/unknown_pleasures.js": "unknown_pleasures.js",
    "/sdr_audio.js": "sdr_audio.js",                     # AUDIO button's sound engine, loaded on the first click
    "/sky_tiles.js": "sky_tiles.js",                     # STATUS "ALMITA'S SKY" tile map (operator 2026-11-18)
    "/survey_panel.js": "survey_panel.js",               # STATUS SURVEY panel + its rings on the sky map (2026-11-19)
    "/experiment.html": "experiment.html",               # EXPERIMENT: ready-made recipes + verdicts (operator 2026-11-21)
    "/experiment.js": "experiment.js",
    "/survey.html": "survey.html",                       # SURVEY: create / choose / start a survey, its own map (2026-12-22)
    "/survey.js": "survey.js",
}
# BL-094 presentation mode: /present/<page>.html (and /present/ for MONITOR) is the SAME page, marked <html data-present>
# so styles.css zooms it for a projector; a <base href="/"> keeps its relative assets and API calls where they are.
PRESENT_PREFIX = "/present"
_PRESENT_NAV_RE = re.compile(r'href="/([a-z]+\.html)"')
_STATIC_CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")  # Fase 57: no path traversal via a session id
_ALIGN_SESSION_RE = re.compile(r"^/api/align/session/(?P<id>[^/]+)$")
_CALIBRATE_SESSION_RE = re.compile(r"^/api/calibrate/session/(?P<id>[^/]+)$")
_ALIGN_MODE_ACTION_RE = re.compile(r"^/api/align/(?P<action>plan|preflight|run)/(?P<mode>solar|hi)$")
_ALIGN_SYNC_RE = re.compile(r"^/api/align/sync/(?P<step>prepare|apply)/(?P<mode>solar|hi)$")
_EXPERIMENT_RUN_RE = re.compile(r"^/api/experiment/run/(?P<id>[A-Za-z0-9_-]{1,80})$")
_OPS_JOB_RE = re.compile(r"^/api/ops/job/(?P<id>[A-Za-z0-9_-]{6,64})$")
# up to 40: "observe_gain_pilot_capture" (26) did not match the former {3,24} and every real pilot capture got a 404
_OPS_START_RE = re.compile(r"^/api/ops/start/(?P<stage>[a-z_]{3,40})$")
_OPS_STOP_RE = re.compile(r"^/api/ops/stop/(?P<id>[A-Za-z0-9_-]{6,64})$")


def _log(level: str, message: str) -> None:
    """One line: UTC timestamp, level, component, message (stdout/journal). Never large payloads."""
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {level:<5} {COMPONENT} {message[:400]}", flush=True)


def _sanitize(value: Any) -> Any:
    """JSON must never carry NaN/Infinity (invalid JSON: the browser's res.json() would throw): non-finite floats become null."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def present_html(html: str) -> str:
    """A console page in presentation mode (BL-094): marked for the zoom, its relative URLs anchored at the root, and its
    links to other pages kept inside /present/. MONITOR's static nav also gets its own MONITOR link and a way out."""
    html = re.sub(r"<html\b", '<html data-present="1"', html, count=1)
    html = html.replace("<head>", '<head><base href="/">', 1)
    html = _PRESENT_NAV_RE.sub(lambda m: f'href="{PRESENT_PREFIX}/{m.group(1)}"', html)
    html = html.replace('class="obs-nav-link active" href="#"', f'class="obs-nav-link active" href="{PRESENT_PREFIX}/"', 1)
    return html.replace("</nav>", '<a class="obs-nav-link" href="/">EXIT PRESENT</a></nav>', 1) if 'id="nav-status"' in html else html


def _common_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "SAMEORIGIN")
    handler.send_header("Referrer-Policy", "same-origin")
    request_id = getattr(handler, "_request_id", None)
    if request_id:
        handler.send_header("X-Request-Id", request_id)


def _write_body(handler: BaseHTTPRequestHandler, data: bytes) -> None:
    if not getattr(handler, "_head_only", False):  # HEAD: same headers, no body
        handler.wfile.write(data)


def _without_quicklook(body: Any) -> Optional[Dict[str, Any]]:
    """The spec with QUICKLOOK switched off, or None when it was not on (then QUICKLOOK is not what was rejected)."""
    ql = body.get("quicklook") if isinstance(body, dict) else None
    if not isinstance(ql, dict) or ql.get("enabled") is not True:
        return None
    return {**body, "quicklook": {**ql, "enabled": False, "calibration_profile_path": None}}


def _duration_from_raw(body: Any) -> Dict[str, Any]:
    """The duration estimate even when another part of the spec is still invalid (it only needs points + timing)."""
    try:
        grid, capture = body["grid"], observation_spec._validate_capture(body["capture"])
        rows, cols = int(grid["rows"]), int(grid["cols"])
    except (KeyError, TypeError, ValueError):
        return {"duration": None}
    if rows < 2 or cols < 2:
        return {"duration": None}
    return {"duration": observation_plan.estimate_duration(rows * cols, capture["seconds"], capture["settle_seconds"]),
            "requested_point_count": rows * cols}


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: Dict[str, Any]) -> None:
    body = json.dumps(_sanitize(payload), indent=2, allow_nan=False, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    _common_headers(handler)
    handler.end_headers()
    _write_body(handler, body)


def _error_response(handler: BaseHTTPRequestHandler, status: int, message: str) -> None:
    """Uniform error body. `error` is the key the existing pages read; the rest is additive (ok/status/message/request_id)."""
    _json_response(handler, status, {"ok": False, "status": "ERROR", "error": message, "message": message,
                                      "http_status": status, "request_id": getattr(handler, "_request_id", None)})


def _read_json_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        raise ValueError("invalid Content-Length header") from None
    if length <= 0 or length > MAX_BODY_BYTES:
        raise ValueError(f"request body must be 1..{MAX_BODY_BYTES} bytes")
    raw = handler.rfile.read(length)
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("request body must be a JSON object")
    return value


def _observe_defaults() -> Dict[str, Any]:
    config = json.loads(Path("observer_config.json").read_text(encoding="utf-8"))
    # single source of truth for the operating frequency/rate: almita_web_ops.observation_defaults() (also used
    # by the CALIBRATE wizard's own defaults and its backend fallback) - not a second independent read here.
    defaults = almita_web_ops.observation_defaults()
    operating = almita_web_ops.calibrate_wizard_defaults()   # sdr_tuning.operating_config(): no literal fallback
    return {
        "main": {
            "center_frequency_hz": operating["center_frequency_hz"],
            "sample_rate": operating["sample_rate_hz"],
            "gain_db": operating["gain_db"],
            "bias_tee": True,
        },
        "grid": {
            "min_altitude_deg": defaults.get("min_altitude_deg", 30.0),
            "traversal": "SERPENTINE",
        },
        # Antenna B has an in-line LNA powered through SDR 00000002's Bias-T (operator confirmation 2026-10-08): the
        # form starts with RFI_REF Bias-T ON - the same default as the spec schema (observation_spec, BL-041). OFF stays
        # available: the form's checkbox, or an explicit `bias_tee: false` in a YAML spec.
        # RFI_REF starts DISABLED (operator, 2026-10-17): the V3 that was RFI_REF is now MAIN (EEPROM serial rewritten to
        # 00000001) and there is no second dongle. Enabling it stays possible from the form, until further notice.
        "rfi_ref": {"enabled": False, "serial": "00000002", "gain_db": 25.0, "bias_tee": True},
        "observer": config.get("observer", {}),
    }


def _validated_resolved_plan_path(raw: Any) -> str:
    """START reads whatever file it is pointed at, so the path must be a plan this app itself produced: data/mosaic/<campaign>/
    observation_resolved.json (absolute, or relative to the server's working directory). Anything else is invalid input (400),
    not an arbitrary file read, and is never interpolated into a command."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("resolved_plan_path (string) is required")
    try:
        candidate = Path(raw).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("resolved_plan_path is not a valid path") from None
    if candidate.name != RESOLVED_PLAN_NAME or ASSET_ROOT not in candidate.parents:
        raise ValueError(f"resolved_plan_path must be {RESOLVED_PLAN_NAME} inside data/mosaic/<campaign>/")
    return raw


class ObserveHandler(almita_console_server.ConsoleHandler):
    """Orchestrator API + operating pages; anything else that is not /api/ falls through to the inherited field-console
    handler (static MONITOR files from the prepared public root, runtime/, /mount_camera/*)."""
    server_version = "AlmitaOrchestratorAPI/1"
    timeout = CLIENT_SOCKET_TIMEOUT_SECONDS

    # ---- logging: UTC timestamp, level, component, request id; never bodies
    _QUIET_POLL_PATHS = ("/healthz", "/api/system/health", "/api/system/version", "/api/observe/status", "/api/align/status", "/api/calibrate/status", "/mount_camera/status",
                         "/api/ops/lobe/status", "/api/ops/lobe/samples", "/api/observe/sky", "/api/audio/state")

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        # Successful polls (every open page asks every few seconds) would fill the journal: log them only when they fail.
        code = str(args[1]) if len(args) > 1 else ""
        path = urlsplit(getattr(self, "path", "") or "").path
        if getattr(self, "command", "") in ("GET", "HEAD") and code[:1] in ("2", "3") and (path in self._QUIET_POLL_PATHS or path.startswith("/api/align/session/") or path.startswith("/api/calibrate/session/") or path.startswith("/runtime/")):
            return
        _log("INFO", f"req={getattr(self, '_request_id', '-')} {self.address_string()} {format % args}")

    def _begin(self) -> str:
        self._request_id = uuid.uuid4().hex[:8]
        self._head_only = False
        self._console_route = False
        return urlsplit(self.path).path            # routing ignores the query string (?v=..., bookmarks)

    def _gate(self, write: bool = False) -> bool:
        """Authentication for every method and path (pages, API, result files, streams), plus a same-origin check for
        state-changing requests (CSRF: a browser attaches cached Basic credentials to cross-site requests too).
        False = already answered. server.authenticator None = open, which only tests ask for explicitly."""
        auth = getattr(self.server, "authenticator", None)
        if auth is not None:
            if not auth.configured():
                _log("WARN", f"req={self._request_id} {self.address_string()} refused: web authentication not configured (access closed)")
                _error_response(self, 503, "web authentication not configured on the server: access closed")
                return False
            if not auth.check(self.headers.get("Authorization")):
                body = json.dumps({"ok": False, "status": "ERROR", "error": "authentication required", "http_status": 401,
                                   "request_id": self._request_id}).encode()
                self.send_response(401)
                self.send_header("WWW-Authenticate", f'Basic realm="{almita_web_auth.REALM}", charset="UTF-8"')
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                _common_headers(self)
                self.end_headers()
                _write_body(self, body)
                return False
        if write and not self._same_origin():
            _log("WARN", f"req={self._request_id} {self.address_string()} refused cross-origin {self.command} {urlsplit(self.path).path}")
            _error_response(self, 403, "cross-origin request refused")
            return False
        return True

    def _handle_vnc(self, path: str) -> None:
        """DESKTOP (noVNC on localhost:6080, or on the capture Pi) through this port and this login - see vnc_proxy.py. Already authenticated
        by _gate(); the websocket handshake must also be same-origin."""
        try:
            if vnc_proxy.is_websocket(self):
                if not self._same_origin():
                    _log("WARN", f"req={self._request_id} {self.address_string()} refused cross-origin DESKTOP websocket")
                    return _error_response(self, 403, "cross-origin request refused")
                _log("INFO", f"req={self._request_id} {self.address_string()} DESKTOP session opened")
                vnc_proxy.proxy_websocket(self)
                _log("INFO", f"req={self._request_id} DESKTOP session closed")
                return None
            if path in (vnc_proxy.PREFIX, vnc_proxy.PREFIX + "/"):
                self.send_response(302)
                self.send_header("Location", vnc_proxy.ENTRY)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            return vnc_proxy.proxy_http(self, head_only=self._head_only)
        except OSError as exc:
            return self._fail(exc, 502, f"DESKTOP unavailable: noVNC not reachable on {vnc_proxy.novnc_address()[0]}:{vnc_proxy.novnc_address()[1]} ({type(exc).__name__})")

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin:
            return origin != "null" and urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()
        return self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")  # no Origin: non-browser client (curl)

    def end_headers(self) -> None:
        if getattr(self, "_console_route", False):  # inherited console routes keep the old :8088 cache/security headers
            return super().end_headers()
        BaseHTTPRequestHandler.end_headers(self)

    def _fail(self, exc: BaseException, status: int, public: str) -> None:
        """Traceback -> backend log only (with the request id); the browser gets a short message + the id."""
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):  # client went away mid-response: nothing to answer
            _log("INFO", f"req={self._request_id} {self.command} {self.path} client disconnected ({type(exc).__name__})")
            return
        _log("ERROR", f"req={self._request_id} {self.command} {self.path} -> {status} {type(exc).__name__}: {exc}")
        traceback.print_exc(file=sys.stdout)
        _error_response(self, status, f"{public} (request id {self._request_id})")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()
        # do_GET set the flag after _begin(); nothing else to do - the body writer honours it

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        path = self._begin()
        self._head_only = self.command == "HEAD"
        if not self._gate():
            return
        if vnc_proxy.handles(path):
            return self._handle_vnc(path)
        try:
            if path == "/healthz":
                return _json_response(self, 200, almita_web_system.liveness())
            if path == "/api/system/health":
                return _json_response(self, 200, {"ok": True, "status": "OK", "message": "read-only; service, dependency and operational layers are separate",
                                                   "data": almita_web_system.cached_health()})
            if path == "/api/system/temperatures":
                import temperature_logger
                hours = float((parse_qs(urlsplit(self.path).query).get("hours") or ["6"])[0])
                if not (0 < hours <= 72):
                    raise ValueError("hours must be > 0 and <= 72")
                return _json_response(self, 200, {"ok": True, "data": temperature_logger.summary(hours)})
            if path == "/api/system/version":
                return _json_response(self, 200, {"ok": True, "status": "OK", "data": almita_web_system.version_info()})
            if path == "/api/observe/defaults":
                return _json_response(self, 200, _observe_defaults())
            if path == "/api/observe/fswitch-suggest":
                # operator 2026-11-18: the WINDOW CENTRE / SWITCH OFFSET suggestion for the region's centre (display
                # only - OBSERVE applies nothing until the operator presses USE). fswitch_suggest.py says how.
                import fswitch_suggest
                q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                try:
                    beam = float((json.loads(Path("observer_config.json").read_text(encoding="utf-8"))
                                  .get("observation_defaults") or {}).get("beam_fwhm_deg") or 20.0)
                except (OSError, TypeError, ValueError):
                    beam = 20.0
                return _json_response(self, 200, {"ok": True, "data": fswitch_suggest.suggest(
                    float(q.get("ra_hours", "nan")), float(q.get("dec_deg", "nan")), beam)})
            if path == "/api/status/sky-map":
                # operator 2026-11-18: "the final status of the project" at the top of STATUS - the sky ALMITA has
                # measured (valid sessions only: real mount + REDUCE + frequency switching), painted over HI4PI.
                # Rebuilt only when the session catalog or a REDUCE run changes (site_sky_export.cached_payload).
                import site_sky_export
                try:
                    return _json_response(self, 200, {"ok": True, "data": site_sky_export.cached_payload()})
                except Exception as exc:   # noqa: BLE001 - STATUS must still load without the map
                    return _json_response(self, 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            if path == "/api/status/sky-ghost.png":
                import site_sky_export
                kind = (parse_qs(urlsplit(self.path).query).get("kind") or ["full"])[0]
                try:
                    data = site_sky_export.ghost_path(kind).read_bytes()
                except ValueError:
                    return _error_response(self, 400, "kind must be full or beam")
                except Exception as exc:   # noqa: BLE001
                    return _error_response(self, 503, f"HI4PI background unavailable: {type(exc).__name__}")
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=86400")
                _common_headers(self)
                self.end_headers()
                return _write_body(self, data)
            if path in ("/api/observe/calibration-profiles", "/api/observe/calibration-profiles/validate",
                        "/api/observe/calibration-profiles/browse"):
                return self._handle_calibration_profiles(path)
            if path == "/api/observe/status":
                status = almita_web_ops.reconcile_observation_status(observation_orchestrator.get_status())
                return _json_response(self, 200, status)
            if path == "/api/align/status":
                return _json_response(self, 200, almita_web_align.get_status())
            if path == "/api/align/sun_sync":
                return _json_response(self, 200, {"ok": True, "data": almita_web_align.sun_sync_check()})
            if path == "/api/calibrate/status":
                return _json_response(self, 200, almita_web_calibrate.get_status())
            if path == "/api/ops/jobs":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.list_jobs()})
            if path == "/api/ops/mount":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.read_mount()})
            if path == "/api/mount/device":
                return _json_response(self, 200, {"ok": True, "data": mount_device.describe()})
            if path == "/api/sdr/device":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.sdr_device_state()})
            if path == "/api/transit/state":
                import transit_logger
                return _json_response(self, 200, {"ok": True, "data": transit_logger.service_state()})
            if path == "/api/survey/recipe":
                import survey
                return _json_response(self, 200, {"ok": True, "data": survey.whole_sky_recipe()})
            if path == "/api/survey/readings":
                # SURVEY readings by the capture criterion (operator 2026-12-24): each tile's area inside its own tuned
                # window, next to GASS/HI4PI through the same 20 deg beam and window (survey_readings.py)
                import survey
                import survey_readings
                sid = (parse_qs(urlsplit(self.path).query).get("id") or [None])[0] or survey.active_id()
                try:
                    if not sid:
                        return _error_response(self, 404, "no survey")
                    survey.survey_dir(sid)
                    return _json_response(self, 200, {"ok": True, "data": survey_readings.build(sid)})
                except survey.SurveyError as exc:
                    return _error_response(self, 400, str(exc))
                except FileNotFoundError:
                    return _error_response(self, 404, f"no survey {sid}")
                except Exception as exc:   # noqa: BLE001 - the map still draws with the pilot's own readings
                    return _json_response(self, 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
            if path == "/api/survey/state":
                # SURVEY (operator 2026-11-19): the active survey, its tiles and passes, the pilot and its unit
                import survey
                # SURVEY page (2026-12-22): ?id=<survey> shows that survey; without it, the active one
                sid = (parse_qs(urlsplit(self.path).query).get("id") or [None])[0]
                try:
                    return _json_response(self, 200, {"ok": True, "data": survey.status_snapshot(survey_id=sid or None)})
                except survey.SurveyError as exc:
                    return _error_response(self, 400, str(exc))
            if path == "/api/experiment/state":
                # EXPERIMENT (operator 2026-11-21): the recipes and when each can run, the runner, the runs and verdicts
                import experiment
                return _json_response(self, 200, {"ok": True, "data": experiment.state_snapshot()})
            exp_run = _EXPERIMENT_RUN_RE.match(path)
            if exp_run:
                import experiment
                try:
                    return _json_response(self, 200, {"ok": True, "data": experiment.run_detail(exp_run.group("id"))})
                except (OSError, experiment.RecipeError) as exc:
                    return _error_response(self, 404, f"no such experiment run ({type(exc).__name__})")
            if path == "/api/audio/state":
                # AUDIO (operator 2026-11-17): a page that is playing says so (?listening=1) - that is the idle reader's
                # heartbeat; with none for a minute it stops by itself and lets go of the SDR
                import sdr_audio
                if (parse_qs(urlsplit(self.path).query).get("listening") or ["0"])[0] == "1":
                    sdr_audio.touch_heartbeat()
                return _json_response(self, 200, {"ok": True, "data": sdr_audio.service_state()})
            if path == "/api/instrument":
                probe = (parse_qs(urlsplit(self.path).query).get("probe") or ["0"])[0] == "1"
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.instrument_state(probe=probe)})
            if path == "/api/sdr/lna":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.lna_power_state()})
            if path == "/api/sdr/rfi_check":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.rfi_check_state()})
            if path == "/api/sdr/fswitch":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.fswitch_state()})
            if path == "/api/ops/campaigns":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.campaigns()})
            if path == "/api/ops/reduce/captures":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_list_captures()})
            if path == "/api/ops/reduce/inspect_capture":
                return self._ops_reduce_inspect_capture()
            if path == "/api/ops/reduce/campaigns":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_list_campaigns()})
            if path == "/api/ops/reduce/inspect_campaign":
                return self._ops_reduce_inspect_campaign()
            if path == "/api/ops/reduce/compatibility":
                return self._ops_reduce_compatibility()
            if path == "/api/ops/reduce/campaign_calibration_preview":
                return self._ops_reduce_campaign_calibration_preview()
            if path == "/api/ops/reduce/point":
                return self._ops_reduce_point()
            if path == "/api/ops/science/reduce_sessions":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.science_list_reduce_sessions()})
            if path == "/api/ops/science/inspect_reduce_session":
                return self._ops_science_inspect_reduce_session()
            if path == "/api/ops/science/map":
                return self._ops_science_map()
            if path == "/api/ops/align/defaults":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.align_defaults()})
            if path == "/api/ops/calibrate/wizard_defaults":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.calibrate_wizard_defaults()})
            if path == "/api/ops/align/sky":
                return self._ops_align_sky()
            if path == "/api/ops/sky/projection":
                q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                try:
                    beam = float(q["beam_fwhm"]) if q.get("beam_fwhm") else None
                    if beam is not None and not 0.1 <= beam <= 90:
                        raise ValueError("beam_fwhm out of range")
                    data = almita_web_ops.sky_projection(q.get("at", ""), beam)
                except ValueError as exc:
                    return _error_response(self, 400, str(exc))
                return _json_response(self, 200, {"ok": True, "data": data})
            if path == "/api/observe/sky":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.observe_sky_progress()})
            if path in ("/api/ops/lobe/status", "/api/ops/lobe/samples"):
                q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                try:
                    data = almita_web_ops.lobe_status(q) if path.endswith("status") else almita_web_ops.lobe_samples(q.get("dir", ""))
                except ValueError as exc:
                    return _error_response(self, 400, str(exc))
                return _json_response(self, 200, {"ok": True, "data": data})
            if path == "/api/ops/file":
                return self._ops_file()
            ops_job = _OPS_JOB_RE.match(path)
            if ops_job:
                try:
                    return _json_response(self, 200, {"ok": True, "data": almita_web_ops.get_job(ops_job.group("id"), tail=int(parse_qs(urlsplit(self.path).query).get("tail", ["80"])[0]))})
                except FileNotFoundError:
                    return _error_response(self, 404, "unknown job")
            align_session = _ALIGN_SESSION_RE.match(path)
            if align_session:
                return self._align_session(align_session.group("id"))
            calibrate_session = _CALIBRATE_SESSION_RE.match(path)
            if calibrate_session:
                return self._calibrate_session(calibrate_session.group("id"))
            if path in almita_web_sessions.GET_ROUTES:
                return self._sessions_get(path)
            if path == almita_web_sessions.EXPORT_FILE_ROUTE:
                return self._sessions_export_file()
            if path == PRESENT_PREFIX or path.startswith(PRESENT_PREFIX + "/"):
                return self._serve_present(path[len(PRESENT_PREFIX):] or "/")
            if path in STATIC_FILES:
                return self._serve_static(path)
            asset_match = _ASSET_PATH_RE.match(path)
            if asset_match:
                return self._serve_asset(asset_match.group("rel"))
            if path.startswith("/api/"):
                return self._not_found()
            self._console_route = True  # MONITOR page, runtime/, vendor/, version.json, /mount_camera/* (read-only)
            console = almita_console_server.ConsoleHandler
            return console.do_HEAD(self) if self._head_only else console.do_GET(self)
        except OSError as exc:  # a file/socket the route depends on is missing or unreadable: dependency problem, not a code bug
            self._fail(exc, 503, f"dependency unavailable ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001 - never crash the server on a bad request
            self._fail(exc, 500, f"unexpected error ({type(exc).__name__})")

    def _not_found(self) -> None:
        if urlsplit(self.path).path.startswith("/api/"):
            return _error_response(self, 404, "not found")
        self.send_error(404, "not found")

    def _align_session(self, session_id: str) -> None:
        if not _SESSION_ID_RE.match(session_id):
            return _error_response(self, 400, "invalid session id")
        return _json_response(self, 200, almita_web_align.get_session(session_id))

    def _calibrate_session(self, session_id: str) -> None:
        if not _SESSION_ID_RE.match(session_id):
            return _error_response(self, 400, "invalid session id")
        return _json_response(self, 200, almita_web_calibrate.get_session(session_id))

    def _serve_static(self, path: str) -> None:
        filename = STATIC_FILES[path]
        candidate = (CONSOLE_SOURCE / filename).resolve()
        if CONSOLE_SOURCE != candidate.parent or not candidate.is_file():
            return self.send_error(404, "not found")
        data = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _STATIC_CONTENT_TYPES[candidate.suffix])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        _common_headers(self)
        self.end_headers()
        _write_body(self, data)

    def _serve_present(self, page: str) -> None:
        if page in ("/", "/index.html"):
            candidate = (Path(self.directory) / "index.html").resolve()     # MONITOR as prepared (cache-busted assets)
        elif page in STATIC_FILES and page.endswith(".html"):
            candidate = (CONSOLE_SOURCE / STATIC_FILES[page]).resolve()
        else:
            return self.send_error(404, "not found")
        if not candidate.is_file():
            return self.send_error(404, "not found")
        data = present_html(candidate.read_text()).encode()
        self.send_response(200)
        self.send_header("Content-Type", _STATIC_CONTENT_TYPES[".html"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        _common_headers(self)
        self.end_headers()
        _write_body(self, data)

    def _handle_calibration_profiles(self, path: str) -> None:
        """Read-only: server-side calibration profiles for OBSERVE's quicklook.calibration_profile_path (list, browse
        one directory, or validate one path). Only files under the calibration root on THIS server - see calibration_profile_catalog."""
        import calibration_profile_catalog as catalog
        query = parse_qs(urlsplit(self.path).query)

        def _num(key):
            raw = (query.get(key) or [None])[0]
            try:
                return float(raw) if raw not in (None, "") else None
            except ValueError:
                raise ValueError(f"{key} must be a number")
        try:
            main = {"center_frequency_hz": _num("center_frequency_hz"), "sample_rate": _num("sample_rate"), "gain_db": _num("gain_db")}
        except ValueError as exc:
            return _json_response(self, 400, {"ok": False, "error": str(exc)})
        root, repo_root = almita_web_ops.SERVE_ROOTS["calibration"], almita_web_ops.ROOT
        if path.endswith("/browse"):
            try:
                data = catalog.browse_directory((query.get("dir") or [""])[0], root, repo_root, main)
            except catalog.ProfilePathError as exc:
                return _json_response(self, 400, {"ok": False, "error": str(exc), "disk": "server"})
            return _json_response(self, 200, {"ok": True, "data": data})
        if path.endswith("/validate"):
            try:
                data = catalog.validate_profile_path((query.get("path") or [""])[0], root, repo_root, main)
            except catalog.ProfilePathError as exc:
                return _json_response(self, 400, {"ok": False, "error": str(exc), "disk": "server"})
            return _json_response(self, 200, {"ok": True, "data": data})
        return _json_response(self, 200, {"ok": True, "data": catalog.list_profiles(root, repo_root, main)})

    def do_POST(self) -> None:  # noqa: N802
        path = self._begin()
        if not self._gate(write=True):
            return
        try:
            if path == "/mount_camera/config":
                self._console_route = True
                return self._mount_camera_set_config()
            if path in almita_web_sessions.POST_ROUTES:
                body = _read_json_body(self) if path != "/api/sessions/reindex" else {}
                _log("INFO", f"req={self._request_id} SESSIONS {path.rsplit('/', 1)[-1]} id={str(body.get('id', ''))[:80]}")
                import session_deletion
                try:
                    return _json_response(self, 200, {"ok": True, "data": almita_web_sessions.handle_post(path, body)})
                except (session_deletion.StalePreview, session_deletion.DeletionBlocked) as exc:
                    _log("WARN", f"req={self._request_id} SESSIONS {path.rsplit('/', 1)[-1]} refused: {exc}")
                    return _error_response(self, 409, str(exc))
            if path == "/api/observe/plan":
                return self._handle_plan()
            if path == "/api/observe/estimate":
                return self._handle_estimate()
            if path == "/api/observe/start":
                return self._handle_start()
            if path == "/api/observe/stop":
                return self._handle_stop()
            if path == "/api/ops/preflight":
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.preflight()})
            ops_start = _OPS_START_RE.match(path)
            if ops_start:
                body = _read_json_body(self)
                _log("INFO", f"req={self._request_id} OPS START {ops_start.group('stage')} params={json.dumps(body.get('params') or {})[:200]}")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.start(ops_start.group("stage"), body.get("params") or {}, confirm=body.get("confirm"))})
            if path == "/api/instrument":
                body = _read_json_body(self)
                if body.get("confirm") is not True or not isinstance(body.get("host"), str):
                    raise ValueError("send {host: \"<ip or hostname>\" (\"\" = this machine), confirm: true}")
                _log("WARNING", f"req={self._request_id} CAPTURE PI -> {body['host'][:80]!r} requested")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.set_instrument_host(body["host"])})
            if path == "/api/mount/device":
                body = _read_json_body(self)
                _log("WARNING", f"req={self._request_id} MOUNT DEVICE -> {str(body.get('device'))[:40]!r} requested")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.set_mount_device(str(body.get("device", "")))})
            if path == "/api/sdr/device":
                body = _read_json_body(self)
                _log("WARNING", f"req={self._request_id} SDR DEVICE -> {str(body.get('device'))[:40]!r} requested")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.set_sdr_device(str(body.get("device", "")))})
            if path == "/api/transit/clear":
                if _read_json_body(self).get("confirm") is not True:
                    raise ValueError("send {confirm: true}")
                import transit_logger
                _log("INFO", f"req={self._request_id} TRANSIT graphs CLEAR requested")
                return _json_response(self, 200, {"ok": True, "data": transit_logger.clear_view()})
            if path in ("/api/audio/start", "/api/audio/stop"):
                if _read_json_body(self).get("confirm") is not True:
                    raise ValueError("send {confirm: true}")
                import sdr_audio
                action = path.rsplit("/", 1)[-1]
                _log("WARNING", f"req={self._request_id} AUDIO idle reader {action.upper()} requested")
                try:
                    return _json_response(self, 200, {"ok": True, "data": sdr_audio.service_action(action)})
                except RuntimeError as exc:
                    return _error_response(self, 409, str(exc))
            if path in ("/api/experiment/start", "/api/experiment/resume", "/api/experiment/stop"):
                # EXPERIMENT (operator 2026-11-21): START a recipe (open sky confirmed by the operator), RESUME a stopped
                # run, STOP the runner (its unit's SIGINT - capture.py ends its point cleanly)
                body = _read_json_body(self)
                if body.get("confirm") is not True:
                    raise ValueError("send {confirm: true}")
                import experiment
                action = path.rsplit("/", 1)[-1]
                _log("WARNING", f"req={self._request_id} EXPERIMENT {action.upper()} requested "
                                f"{body.get('recipe_id') or body.get('run_id') or ''}")
                try:
                    if action == "start":
                        data = experiment.start_run(str(body.get("recipe_id") or ""), open_sky_confirmed=body.get("open_sky") is True,
                                                    note=str(body.get("note") or ""))
                    elif action == "resume":
                        data = experiment.resume_run(str(body.get("run_id") or ""))
                    else:
                        data = experiment.stop_runner()
                    return _json_response(self, 200, {"ok": True, "data": data})
                except (RuntimeError, experiment.RecipeError, OSError) as exc:
                    return _error_response(self, 409, str(exc))
            if path in ("/api/survey/create", "/api/survey/select"):
                # SURVEY page (operator 2026-12-22): CREATE never overwrites; SELECT = make it the active survey
                body = _read_json_body(self)
                import survey
                _log("WARNING", f"req={self._request_id} SURVEY {path.rsplit('/', 1)[-1].upper()} {body.get('survey_id')!r}")
                try:
                    data = survey.web_create(body) if path.endswith("create") else survey.web_select(str(body.get("survey_id") or ""))
                    return _json_response(self, 200, {"ok": True, "data": data})
                except (survey.SurveyError, ValueError, TypeError) as exc:
                    return _error_response(self, 400, str(exc))
                except RuntimeError as exc:
                    return _error_response(self, 409, str(exc))
            if path in ("/api/survey/start", "/api/survey/stop"):
                if _read_json_body(self).get("confirm") is not True:
                    raise ValueError("send {confirm: true}")
                import survey
                action = path.rsplit("/", 1)[-1]
                _log("WARNING", f"req={self._request_id} SURVEY pilot {action.upper()} requested")
                try:
                    return _json_response(self, 200, {"ok": True, "data": survey.service_action(action)})
                except RuntimeError as exc:
                    return _error_response(self, 409, str(exc))
            if path in ("/api/transit/start", "/api/transit/stop"):
                body = _read_json_body(self)
                if body.get("confirm") is not True:
                    raise ValueError("send {confirm: true}")
                import transit_logger
                action = path.rsplit("/", 1)[-1]
                _log("WARNING", f"req={self._request_id} TRANSIT logger {action.upper()} requested")
                try:
                    return _json_response(self, 200, {"ok": True, "data": transit_logger.service_action(action)})
                except RuntimeError as exc:
                    return _error_response(self, 409, str(exc))
            if path == "/api/sdr/lna":
                body = _read_json_body(self)
                if body.get("confirm") is not True or not isinstance(body.get("on"), bool):
                    raise ValueError("send {on: true|false, confirm: true}")
                _log("WARNING", f"req={self._request_id} MAIN LNA (Bias-T) -> {'ON' if body['on'] else 'OFF'} requested")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.set_lna_power(body["on"])})
            if path == "/api/sdr/rfi_check":
                body = _read_json_body(self)
                if body.get("confirm") is not True or not isinstance(body.get("gain_db"), (int, float)):
                    raise ValueError("send {gain_db: <admitted gain>, confirm: true}")
                _log("WARNING", f"req={self._request_id} LOCAL RFI CHECK at {body['gain_db']} dB requested")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.run_rfi_check(float(body["gain_db"]))})
            if path == "/api/align/sun_sync":
                confirm = _read_json_body(self).get("confirm")
                _log("WARNING", f"req={self._request_id} SUN SYNC requested")
                result = almita_web_align.sun_sync_apply(confirm)
                _log("WARNING", f"req={self._request_id} SUN SYNC result: ok={result.get('ok')} refused={result.get('refused')!r} saved={result.get('saved')}")
                return _json_response(self, 200, {"ok": True, "data": result})
            if path == "/api/mount/stop":
                if _read_json_body(self).get("confirm") is not True:
                    raise ValueError("confirm: true is required - STOP MOUNT does not proceed implicitly")
                _log("WARNING", f"req={self._request_id} MOUNT STOP requested")
                result = almita_web_ops.stop_mount()
                _log("WARNING", f"req={self._request_id} MOUNT STOP result: {result['summary']} | signalled={result['signalled']}")
                return _json_response(self, 200, {"ok": True, "data": result})
            ops_stop = _OPS_STOP_RE.match(path)
            if ops_stop:
                if _read_json_body(self).get("confirm") is not True:
                    raise ValueError("confirm: true is required - STOP does not proceed implicitly")
                _log("INFO", f"req={self._request_id} OPS STOP {ops_stop.group('id')}")
                return _json_response(self, 200, {"ok": True, "data": almita_web_ops.stop(ops_stop.group("id"))})

            align_action = _ALIGN_MODE_ACTION_RE.match(path)
            if align_action:
                return self._handle_align_action(align_action.group("action"), align_action.group("mode"))
            align_sync = _ALIGN_SYNC_RE.match(path)
            if align_sync:
                body = _read_json_body(self)
                fn = almita_web_align.sync_prepare if align_sync.group("step") == "prepare" else almita_web_align.sync_apply
                return _json_response(self, 200, fn(align_sync.group("mode"), body))
            if path == "/api/align/replay":
                return _json_response(self, 200, almita_web_align.replay(_read_json_body(self)))
            if path == "/api/align/compare":
                return _json_response(self, 200, almita_web_align.compare(_read_json_body(self)))

            if path == "/api/calibrate/plan":
                return _json_response(self, 200, almita_web_calibrate.plan(_read_json_body(self)))
            if path == "/api/calibrate/preflight":
                return _json_response(self, 200, almita_web_calibrate.preflight(_read_json_body(self)))
            if path == "/api/calibrate/run":
                return _json_response(self, 200, almita_web_calibrate.run_simulation(_read_json_body(self)))
            if path == "/api/calibrate/replay":
                return _json_response(self, 200, almita_web_calibrate.replay(_read_json_body(self)))
            if path == "/api/calibrate/compare":
                return _json_response(self, 200, almita_web_calibrate.compare(_read_json_body(self)))
            if path == "/api/calibrate/profile/build":
                return _json_response(self, 200, almita_web_calibrate.profile_build(_read_json_body(self)))

            return self._not_found()
        except (ValueError, json.JSONDecodeError) as exc:
            _error_response(self, 400, str(exc))
        except observation_spec.ObservationSpecError as exc:
            _error_response(self, 400, f"invalid spec: {exc}")
        except observation_plan.ObservationPlanError as exc:
            _error_response(self, 409, f"blocked: {exc}")
        except observation_orchestrator.OrchestratorError as exc:
            _error_response(self, 409, str(exc))
        except almita_web_ops.OpsBlocked as exc:
            _error_response(self, 409, f"blocked: {exc}")
        except FileNotFoundError as exc:
            _error_response(self, 404, f"not found: {exc}")
        except OSError as exc:
            self._fail(exc, 503, f"dependency unavailable ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001
            self._fail(exc, 500, f"unexpected error ({type(exc).__name__})")

    def do_PUT(self) -> None:  # noqa: N802
        self._begin()
        if not self._gate(write=True):
            return
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD, POST")
        body = json.dumps({"ok": False, "status": "ERROR", "error": "read/JSON-write only", "http_status": 405,
                           "request_id": self._request_id}).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        _common_headers(self)
        self.end_headers()
        self.wfile.write(body)

    do_DELETE = do_PUT
    do_PATCH = do_PUT

    def _handle_plan(self) -> None:
        body = _read_json_body(self)
        spec = observation_spec.validate_spec_dict(body)
        if not _PLAN_LOCK.acquire(blocking=False):
            return _error_response(self, 409, "planning already in progress (one plan at a time); wait for it to finish")
        try:
            plan = observation_plan.plan_observation(spec)
        finally:
            _PLAN_LOCK.release()
        _json_response(self, 200, plan)

    def _handle_estimate(self) -> None:
        """Live duration + feasibility while the operator types: PLAN's own calculation, nothing written to disk.
        A spec PLAN would reject comes back as 200 with spec_error (it is the answer, not a failed request)."""
        body = _read_json_body(self)
        try:
            spec = observation_spec.validate_spec_dict(body)
        except observation_spec.ObservationSpecError as exc:
            # The map and duration do not depend on QUICKLOOK: when only its section is rejected (no calibration
            # profile yet), still show them under the PLAN-would-reject verdict (2026-11-02, sky vanished).
            sky_only = _without_quicklook(body)
            try:
                spec = observation_spec.validate_spec_dict(sky_only) if sky_only is not None else None
            except observation_spec.ObservationSpecError:
                spec = None
            if spec is None:
                return _json_response(self, 200, {"spec_valid": False, "spec_error": str(exc), "feasible": False,
                                                  **_duration_from_raw(body)})
            est = observation_plan.estimate_observation(spec)
            if est.get("sky"):
                est["sky"].update(almita_web_ops.sky_layer_now())
            return _json_response(self, 200, {**est, "spec_valid": False, "spec_error": str(exc), "feasible": False})
        est = observation_plan.estimate_observation(spec)
        if est.get("sky"):
            est["sky"].update(almita_web_ops.sky_layer_now())      # the same HI4PI layer ALIGN draws, for OBSERVE's map
        _json_response(self, 200, {"spec_valid": True, "spec_error": None, **est})

    def _handle_align_action(self, action: str, mode: str) -> None:
        body = _read_json_body(self)
        if action == "plan":
            return _json_response(self, 200, almita_web_align.plan(mode, body))
        if action == "run":
            return _json_response(self, 200, almita_web_align.run_simulation(mode, body))
        # "preflight" is the only async one - each HTTP request already
        # runs in its own thread (ThreadingHTTPServer), so asyncio.run()
        # here starts a fresh event loop local to this thread and never
        # conflicts with another request's loop (this server has no
        # already-running event loop of its own to nest inside).
        import asyncio
        result = asyncio.run(almita_web_align.preflight(mode, body))
        return _json_response(self, 200, result)

    def _handle_start(self) -> None:
        body = _read_json_body(self)
        raw_path, confirm = body.get("resolved_plan_path"), body.get("confirm")
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError("resolved_plan_path (string) is required")
        if confirm is not True:
            raise ValueError("confirm: true is required — START does not proceed implicitly")
        resolved_plan_path = _validated_resolved_plan_path(raw_path)
        held = almita_web_ops.busy_reason()
        if held:
            return _error_response(self, 409, f"blocked: {held}")
        # Optional gain-pilot stage: if it was never used for this grid session, this is a no-op (unchanged
        # OBSERVE behaviour). If it WAS used, it must have reached READY against THIS exact resolved plan
        # (same config hash, same gain) - never let a stale/partial/mismatched pilot silently pass.
        import observation_gain_pilot
        pilot_block = observation_gain_pilot.check_ready_for_grid_start(Path(resolved_plan_path))
        if pilot_block:
            return _error_response(self, 409, f"blocked: gain pilot: {pilot_block}")
        # The browser's explicit START click + confirmation dialog IS the
        # deliberate operator GO; equivalent to the CLI's explicit --yes.
        # Backend is the authority on conflicts: run_observation holds an flock and refuses (409) when a run is already active.
        # SESSIONS deletion lock (BL-093): no deletion between this start's checks and the observation becoming active.
        import session_deletion
        _log("INFO", f"req={self._request_id} START requested plan={resolved_plan_path}")
        try:
            with session_deletion.job_start_gate():
                result = observation_orchestrator.run_observation(resolved_plan_path, yes=True, device_name=mount_device.current())
        except session_deletion.DeletionBlocked as exc:
            return _error_response(self, 409, f"blocked: {exc}")
        except FileNotFoundError:
            return _error_response(self, 404, "resolved plan not found — plan again")
        _json_response(self, 200, result)

    def _handle_stop(self) -> None:
        body = _read_json_body(self)
        if body.get("confirm") is not True:
            raise ValueError("confirm: true is required — STOP does not proceed implicitly")
        _log("INFO", f"req={self._request_id} STOP requested")
        result = observation_orchestrator.stop_observation(confirm=True)
        _json_response(self, 200, result)

    def _ops_align_sky(self) -> None:
        q = parse_qs(urlsplit(self.path).query)
        mode = (q.get("mode") or ["hi"])[0]
        if mode not in ("hi", "solar"):
            return _error_response(self, 400, "mode must be hi or solar")
        try:
            radii = [float(x) for x in (q.get("ring_radii") or ["5.0,2.0,0.6"])[0].split(",") if x.strip()]
            ring_points = int((q.get("ring_points") or ["16"])[0])
            min_elevation = float((q.get("min_elevation") or ["20"])[0])
            beam_fwhm = float((q.get("beam_fwhm") or ["20"])[0])
            capture_time = float((q.get("capture_time") or ["20"])[0])
        except ValueError:
            return _error_response(self, 400, "ring_radii/ring_points/min_elevation/beam_fwhm/capture_time must be numbers")
        if (not radii or any(r <= 0 for r in radii) or not (3 <= ring_points <= 64)
                or not (0 <= min_elevation <= 89) or not (0.1 <= beam_fwhm <= 90) or not (0.5 <= capture_time <= 120)):
            return _error_response(self, 400, "ring_radii/ring_points/min_elevation/beam_fwhm/capture_time out of range")
        return _json_response(self, 200, {"ok": True,
            "data": almita_web_ops.align_sky(mode, radii, ring_points, min_elevation, beam_fwhm, capture_time)})

    def _ops_reduce_inspect_capture(self) -> None:
        rel = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_inspect_capture(rel)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_reduce_inspect_campaign(self) -> None:
        rel = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_inspect_campaign(rel)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_reduce_compatibility(self) -> None:
        q = parse_qs(urlsplit(self.path).query)
        capture = (q.get("capture") or [None])[0]
        campaign_dir = (q.get("campaign_dir") or [None])[0]
        profile = (q.get("profile") or [None])[0]
        if not profile:
            return _error_response(self, 400, "profile is required")
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_check_compatibility(
                capture_rel=capture, campaign_rel=campaign_dir, profile_rel=profile)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_reduce_campaign_calibration_preview(self) -> None:
        q = parse_qs(urlsplit(self.path).query)
        campaign_dir = (q.get("campaign_dir") or [None])[0]
        profile = (q.get("profile") or [None])[0]
        if not campaign_dir or not profile:
            return _error_response(self, 400, "campaign_dir and profile are both required")
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_campaign_calibration_preview(campaign_dir, profile)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_reduce_point(self) -> None:
        q = parse_qs(urlsplit(self.path).query)
        session_dir = (q.get("session_dir") or [""])[0]
        try:
            point_index = int((q.get("point_index") or ["0"])[0])
        except ValueError:
            return _error_response(self, 400, "point_index must be an integer")
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.reduce_point_result(session_dir, point_index)})
        except (ValueError, FileNotFoundError, KeyError, OSError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_science_inspect_reduce_session(self) -> None:
        rel = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.science_inspect_reduce_session(rel)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _ops_science_map(self) -> None:
        q = parse_qs(urlsplit(self.path).query)
        d = (q.get("dir") or [""])[0]
        name = (q.get("name") or [""])[0]
        try:
            return _json_response(self, 200, {"ok": True, "data": almita_web_ops.science_map_data(d, name)})
        except (ValueError, FileNotFoundError) as exc:
            return _error_response(self, 400, str(exc))

    def _sessions_get(self, path: str) -> None:
        """SESSIONS (read-only): ValueError -> 400, unknown session/point -> 404."""
        try:
            data = almita_web_sessions.handle_get(path, parse_qs(urlsplit(self.path).query))
        except FileNotFoundError as exc:
            return _error_response(self, 404, f"not found: {exc}")
        except ValueError as exc:
            return _error_response(self, 400, str(exc))
        return _json_response(self, 200, {"ok": True, "data": data})

    def _sessions_export_file(self) -> None:
        """An exported report file (zip/md/json/figure) from data/sessions/exports only - see session_catalog.resolve_export."""
        import session_catalog
        rel = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
        try:
            path, ctype = session_catalog.resolve_export(rel, almita_web_sessions.ROOTS)
        except FileNotFoundError:
            return _error_response(self, 404, "not found")
        except ValueError as exc:
            return _error_response(self, 400, str(exc))
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if path.suffix == ".zip":
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.send_header("Cache-Control", "no-store")
        _common_headers(self)
        self.end_headers()
        _write_body(self, data)

    def _ops_file(self) -> None:
        rel = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
        try:
            path, ctype = almita_web_ops.resolve_file(rel)
        except FileNotFoundError:
            return _error_response(self, 404, "not found")
        except ValueError as exc:
            return _error_response(self, 400, str(exc))
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        _common_headers(self)
        self.end_headers()
        _write_body(self, data)

    def _serve_asset(self, rel: str) -> None:
        try:
            candidate = (ASSET_ROOT / unquote(rel)).resolve()
        except (ValueError, OSError, RuntimeError):  # NUL byte or unresolvable path
            return _error_response(self, 400, "invalid asset path")
        if ASSET_ROOT not in candidate.parents and candidate != ASSET_ROOT:
            return self.send_error(403, "path outside asset root")
        if candidate.suffix.lower() not in ALLOWED_ASSET_SUFFIXES or not candidate.is_file():
            return self.send_error(404, "not found")
        data = candidate.read_bytes()
        content_type = {"png": "image/png", "json": "application/json", "csv": "text/csv"}[candidate.suffix.lstrip(".").lower()]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        _common_headers(self)
        self.end_headers()
        _write_body(self, data)


class ObserveServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # a closed tab / aborted fetch is normal on a resident server
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            _log("INFO", f"client {client_address} disconnected ({exc.__class__.__name__})")
            return
        super().handle_error(request, client_address)


_AUTH_FROM_FILE = object()


def make_server(host: str = "0.0.0.0", port: int = 8088, authenticator: Any = _AUTH_FROM_FILE,
                public_root: Path = DEFAULT_PUBLIC_ROOT) -> ThreadingHTTPServer:
    """Default: credentials from almita_web_auth's file (fail closed when missing). authenticator=None = OPEN, tests only."""
    server = ObserveServer((host, port), functools.partial(ObserveHandler, directory=str(Path(public_root).resolve())))
    server.authenticator = almita_web_auth.Authenticator() if authenticator is _AUTH_FROM_FILE else authenticator
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="ALMITA Orchestrator Web API (local, offline)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--public-root", default=str(DEFAULT_PUBLIC_ROOT), help="assembled console files (rewritten at startup)")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR))
    args = parser.parse_args()
    public_root = almita_console_server.prepare_console_web(CONSOLE_SOURCE, Path(args.runtime_dir), Path(args.public_root))
    almita_console_server.write_version_json(public_root)
    try:
        server = make_server(args.host, args.port, public_root=public_root)
    except OSError as exc:
        reason = "port already in use (another instance or service holds it; nothing was killed)" if exc.errno == errno.EADDRINUSE else str(exc)
        _log("ERROR", f"cannot bind {args.host}:{args.port}: {reason}")
        return 2

    def request_stop(signum, frame) -> None:
        # serve_forever runs in this (main) thread: shutdown() must be called from another one
        threading.Thread(target=server.shutdown, name="web-shutdown", daemon=True).start()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    print(f"ALMITA ORCHESTRATOR API START  {args.host}:{args.port} (console + API + streams, single port)", flush=True)
    if not server.authenticator.configured():
        _log("WARN", f"web authentication NOT configured ({server.authenticator.path}): every request is refused until "
                     "`almita_web_auth.py set-password --user <name>` writes it")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        print("ALMITA ORCHESTRATOR API STOP", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""NOAA SWPC solar radio bursts at 1415 MHz (RSTN), the external check for the EXPERIMENT recipe SUN-BURST.

What exists (checked 2026-12-20):
  * https://services.swpc.noaa.gov/json/edited_events.json - the last ~30 days of EDITED events (JSON, seconds).
    RBR = fixed-frequency radio burst, `frequency` = MHz as text, `particulars1` = peak flux in sfu.
    Edited events appear with a delay (the day's list is edited the next day or later): a batch observed today may
    have no external list yet -> the verdict says PENDING_EXTERNAL, and `almita_experiment.py analyse RUN` later
    refetches.
  * NCEI archive of the same lists, one text file per day:
    https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/daily_reports/solar_event_reports/YYYY/MM/YYYYMMDDevents.txt
    (begin/max/end as HHMM, minute resolution).
  * RSTN stations in those lists: Sagamore Hill (SAG, bursts seen 09-21 UTC), Palehua (PAL, 16-04 UTC), San Vito
    (SVI, 03-17 UTC), Learmonth (LEA, 21-10 UTC). Chile's daytime (~11-23 UTC) is covered by SAG + PAL (+ SVI in
    the morning).
  * 1415 MHz bursts are not frequent: 37 in three sample months (May 2025 9, Nov 2025 17, Jun 2026 11; 91 to
    53 000 sfu) and NONE in 2026-11-21..12-19 (38 RBR, all at 245-610 MHz). A SUN-BURST batch of 20 min will
    usually have nothing to validate - that is a result, not a failure.
  * 100 sfu = 1 MJy: the weakest listed 1415 MHz bursts are already ~0.5 x ALMITA's assumed SEFD (~1.8 MJy) and
    last seconds - well inside what the light curve sees, if the dish points at the Sun.

No network in tests: parse_* work on text/JSON already fetched (tests/fixtures/swpc/).
"""
from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

JSON_URL = "https://services.swpc.noaa.gov/json/edited_events.json"
ARCHIVE_URL = ("https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/daily_reports/solar_event_reports/"
               "{y:04d}/{m:02d}/{y:04d}{m:02d}{d:02d}events.txt")
USER_AGENT = "almita-client"
FREQ_MHZ = 1415
JSON_DAYS = 28            # edited_events.json reaches back about this far


def _utc(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t: Optional[datetime]) -> Optional[str]:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if t else None


def _flux(x: Any) -> Optional[float]:
    try:
        return float(str(x).strip().split("/")[0])
    except (TypeError, ValueError):
        return None


def parse_edited_events_json(data: Any) -> List[Dict[str, Any]]:
    """edited_events.json -> radio burst records (every type kept, frequency in MHz when it is a number)."""
    out = []
    for e in data if isinstance(data, list) else []:
        b, mx, en = _utc(e.get("begin_datetime")), _utc(e.get("max_datetime")), _utc(e.get("end_datetime"))
        freq = str(e.get("frequency") or "").strip()
        out.append({"type": e.get("type"), "observatory": e.get("observatory"),
                    "frequency_mhz": int(freq) if freq.isdigit() else None, "frequency": freq or None,
                    "begin_utc": _iso(b), "max_utc": _iso(mx), "end_utc": _iso(en or mx or b),
                    "flux_sfu": _flux(e.get("particulars1")) if e.get("type") == "RBR" else None,
                    "quality": e.get("quality"), "source": "swpc-json"})
    return out


_DATE_RE = re.compile(r"^:Date:\s+(\d{4})\s+(\d{2})\s+(\d{2})", re.M)
_LINE_RE = re.compile(r"^\s*(\d+)\s+\+?\s*(\S{4,5})\s+(\S{4,5})\s+(\S{4,5})\s+(\S{3})\s+(\S)\s+(\S{3})\s+(\S+)\s*(\S*)")


def parse_events_txt(text: str) -> List[Dict[str, Any]]:
    """One daily YYYYMMDDevents.txt -> the same records (minute resolution; an end before the begin = next day)."""
    m = _DATE_RE.search(text or "")
    if not m:
        return []
    day = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    out = []
    for line in text.splitlines():
        if not line or line.startswith((":", "#")):
            continue
        g = _LINE_RE.match(line)
        if not g:
            continue
        _, b, mx, en, obs, q, typ, frq, part = g.groups()

        def at(hhmm: str, ref: Optional[datetime] = None) -> Optional[datetime]:
            hhmm = re.sub(r"\D", "", hhmm)          # "B0815" / "A0815" (before/after) -> 0815
            if len(hhmm) != 4:
                return None
            t = day + timedelta(hours=int(hhmm[:2]), minutes=int(hhmm[2:]))
            if ref is not None and t < ref:
                t += timedelta(days=1)
            return t

        tb = at(b)
        tm = at(mx, tb)
        te = at(en, tm or tb)
        out.append({"type": typ, "observatory": obs, "frequency_mhz": int(frq) if frq.isdigit() else None,
                    "frequency": frq, "begin_utc": _iso(tb), "max_utc": _iso(tm), "end_utc": _iso(te or tm or tb),
                    "flux_sfu": _flux(part) if typ == "RBR" else None, "quality": q, "source": "swpc-txt"})
    return out


def radio_bursts(events: Iterable[Dict[str, Any]], freq_mhz: int = FREQ_MHZ) -> List[Dict[str, Any]]:
    return [e for e in events if e.get("type") == "RBR" and e.get("frequency_mhz") == freq_mhz and e.get("begin_utc")]


def _get(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_bursts(start_utc: str, end_utc: str, *, freq_mhz: int = FREQ_MHZ, timeout: float = 30.0,
                 now: Optional[datetime] = None, get=_get) -> Dict[str, Any]:
    """1415 MHz bursts between start and end (network). Returns {"ok", "events", "sources", "errors",
    "covered_days", "complete"}: `complete` is False when a day in the window has no edited list yet."""
    t0, t1 = _utc(start_utc), _utc(end_utc)
    now = now or datetime.now(timezone.utc)
    res: Dict[str, Any] = {"ok": False, "events": [], "sources": [], "errors": [], "covered_days": [], "complete": False,
                           "fetched_utc": _iso(now), "frequency_mhz": freq_mhz}
    if not t0 or not t1 or t1 < t0:
        res["errors"].append("bad window")
        return res
    days = []
    d = t0.date()
    while d <= t1.date():
        days.append(d)
        d += timedelta(days=1)
    allev: List[Dict[str, Any]] = []
    covered = set()
    if (now.date() - t0.date()).days <= JSON_DAYS:
        try:
            js = parse_edited_events_json(json.loads(get(JSON_URL, timeout)))
            allev += js
            res["sources"].append(JSON_URL)
            for e in js:
                covered.add(_utc(e["begin_utc"]).date())
        except Exception as exc:  # noqa: BLE001 - network/format: reported, the verdict says the list is missing
            res["errors"].append(f"json: {type(exc).__name__}: {exc}"[:200])
    for day in days:
        if day in covered:
            continue
        url = ARCHIVE_URL.format(y=day.year, m=day.month, d=day.day)
        try:
            txt = get(url, timeout).decode("utf-8", "replace")
            ev = parse_events_txt(txt)
            if _DATE_RE.search(txt):
                covered.add(day)
                res["sources"].append(url)
            allev += ev
        except Exception as exc:  # noqa: BLE001
            res["errors"].append(f"{day}: {type(exc).__name__}"[:200])
    seen, out = set(), []
    for e in radio_bursts(allev, freq_mhz):
        tb, te = _utc(e["begin_utc"]), _utc(e["end_utc"])
        if te >= t0 and tb <= t1:
            key = (e["observatory"], e["begin_utc"], e["frequency_mhz"])
            if key not in seen:
                seen.add(key)
                out.append(e)
    res["events"] = sorted(out, key=lambda e: e["begin_utc"])
    res["covered_days"] = sorted(str(x) for x in covered if t0.date() <= x <= t1.date())
    # the day's edited list exists only once it is edited: a window ending in the last ~day is rarely complete
    res["complete"] = all(day in covered for day in days) and (now - t1) > timedelta(hours=30)
    res["ok"] = bool(res["sources"])
    return res


def coincidences(almita: Sequence[Dict[str, Any]], external: Sequence[Dict[str, Any]], slack_s: float = 90.0) -> List[Dict[str, Any]]:
    """ALMITA events ({"utc", "width_s"?}) that fall inside an external burst's [begin - slack, end + slack]."""
    out = []
    for a in almita:
        ta = _utc(a.get("utc"))
        if ta is None:
            continue
        wa = timedelta(seconds=float(a.get("width_s") or 0.0))
        for e in external:
            tb, te = _utc(e["begin_utc"]), _utc(e["end_utc"]) or _utc(e["begin_utc"])
            if tb - timedelta(seconds=slack_s) <= ta + wa and ta <= te + timedelta(seconds=slack_s + 59):  # txt: minute res.
                out.append({"almita": a, "external": e})
    return out

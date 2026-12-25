"""SWPC/RSTN 1415 MHz burst lists (swpc_events.py) on saved real samples - no network."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import swpc_events as S

FIX = Path(__file__).parent / "fixtures" / "swpc"
TXT = (FIX / "20250514events.txt").read_text()                  # NCEI archive, 2025-05-14 (real)
JSN = json.loads((FIX / "edited_events_sample.json").read_text())  # edited_events.json, Dec 2026 (real excerpt)


def test_parse_archive_day_every_line():
    ev = S.parse_events_txt(TXT)
    data_lines = [l for l in TXT.splitlines() if l[:1].isdigit()]
    assert len(ev) == len(data_lines) == 46
    assert {e["type"] for e in ev} >= {"RBR", "XRA", "RSP", "FLA"}


def test_archive_1415_burst():
    b = S.radio_bursts(S.parse_events_txt(TXT))
    assert len(b) == 1
    e = b[0]
    assert e["observatory"] == "SVI" and e["flux_sfu"] == 1100.0
    assert e["begin_utc"] == "2025-05-14T08:15:00Z" and e["max_utc"] == "2025-05-14T08:16:00Z" and e["end_utc"] == "2025-05-14T08:18:00Z"


def test_txt_end_before_begin_rolls_to_next_day():
    txt = ":Date: 2025 05 14\n9999       2358   2359      0003  PAL  G   RBR  1415      300\n"
    e = S.parse_events_txt(txt)[0]
    assert e["begin_utc"] == "2025-05-14T23:58:00Z" and e["end_utc"] == "2025-05-15T00:03:00Z"


def test_txt_before_after_prefixes_and_missing_times():
    txt = ":Date: 2025 05 14\n9999       B0815  ////      A0830  SAG  G   RBR  1415      150\n"
    e = S.parse_events_txt(txt)[0]
    assert e["begin_utc"] == "2025-05-14T08:15:00Z" and e["max_utc"] is None and e["end_utc"] == "2025-05-14T08:30:00Z"


def test_txt_without_date_header_is_empty():
    assert S.parse_events_txt("no header\n3410 + 0815 0816 0818 SVI G RBR 1415 1100") == []


def test_parse_json_sample():
    ev = S.parse_edited_events_json(JSN)
    assert len(ev) == len(JSN) == 6
    rbr = [e for e in ev if e["type"] == "RBR"]
    assert rbr and all(e["frequency_mhz"] == 245 for e in rbr)       # Dec 2026: no 1415 MHz burst listed
    assert S.radio_bursts(ev) == []
    assert rbr[0]["begin_utc"].endswith("Z") and rbr[0]["flux_sfu"] == 180.0
    xra = [e for e in ev if e["type"] == "XRA"][0]
    assert xra["flux_sfu"] is None and xra["frequency_mhz"] is None


def test_parse_json_bad_input():
    assert S.parse_edited_events_json({"not": "a list"}) == []


def _fake_get(json_payload=None, txt_by_day=None, fail_json=False):
    def get(url, timeout):
        if url == S.JSON_URL:
            if fail_json:
                raise OSError("down")
            return json.dumps(json_payload or []).encode()
        for day, txt in (txt_by_day or {}).items():
            if day in url:
                return txt.encode()
        raise OSError("404")
    return get


def test_fetch_old_window_uses_archive_and_is_complete():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    r = S.fetch_bursts("2025-05-14T07:00:00Z", "2025-05-14T09:00:00Z", now=now, get=_fake_get(txt_by_day={"20250514": TXT}))
    assert r["ok"] and r["complete"] and r["covered_days"] == ["2025-05-14"]
    assert len(r["events"]) == 1 and r["events"][0]["flux_sfu"] == 1100.0


def test_fetch_window_outside_burst_has_no_events():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    r = S.fetch_bursts("2025-05-14T10:00:00Z", "2025-05-14T12:00:00Z", now=now, get=_fake_get(txt_by_day={"20250514": TXT}))
    assert r["ok"] and r["events"] == []


def test_fetch_recent_window_uses_json_and_is_not_complete_yet():
    now = datetime(2026, 12, 19, 21, 0, tzinfo=timezone.utc)
    r = S.fetch_bursts("2026-12-18T20:00:00Z", "2026-12-18T22:00:00Z", now=now, get=_fake_get(json_payload=JSN))
    assert r["ok"] and r["events"] == []                 # only 245 MHz that day
    assert r["complete"] is False                         # < 30 h since the window: edits may still come


def test_fetch_network_down_is_reported_not_raised():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    r = S.fetch_bursts("2026-12-18T20:00:00Z", "2026-12-18T22:00:00Z", now=now, get=_fake_get(fail_json=True))
    assert r["ok"] is False and r["errors"] and r["events"] == []


def test_fetch_bad_window():
    assert S.fetch_bursts("x", "y")["errors"] == ["bad window"]


def test_coincidences():
    ext = S.radio_bursts(S.parse_events_txt(TXT))
    hit = {"utc": "2025-05-14T08:16:30Z", "width_s": 2.0}
    near = {"utc": "2025-05-14T08:13:45Z", "width_s": 0.5}     # 75 s before the begin: inside the 90 s slack
    miss = {"utc": "2025-05-14T09:00:00Z", "width_s": 1.0}
    out = S.coincidences([hit, near, miss], ext)
    assert [c["almita"] for c in out] == [hit, near]
    assert S.coincidences([miss], ext) == []
    assert S.coincidences([{"utc": None}], ext) == []

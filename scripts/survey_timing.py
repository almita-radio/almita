#!/usr/bin/env python3
"""Timing record of a survey, rebuilt from its own survey.json (read-only): one CSV row per batch plus a summary.

Per batch: planned -> started (planning/GOTO start), started -> ended (OBSERVE run: slews, settles, captures),
ended -> next planned (REDUCE, credit, prune, and any wait for tiles to rise). Rerun it any time; it never writes
into data/surveys. Output: data/survey_timing/<survey_id>.csv and <survey_id>_summary.txt.

    python scripts/survey_timing.py Survey_SIM
"""
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ") if s else None


def secs(a, b):
    return (b - a).total_seconds() if a and b else None


def main(sid: str) -> None:
    d = json.loads((ROOT / "data" / "surveys" / sid / "survey.json").read_text(encoding="utf-8"))
    batches = d["batches"]
    rows = []
    for i, b in enumerate(batches):
        planned, started, ended = ts(b.get("planned_utc")), ts(b.get("started_utc")), ts(b.get("ended_utc"))
        nxt = ts(batches[i + 1].get("planned_utc")) if i + 1 < len(batches) else None
        tiles = [t["id"] for t in b.get("tiles", [])]
        new = [t for t in tiles if t != "C"]
        rows.append({
            "batch": b["batch_id"], "status": b.get("status"), "planned_utc": b.get("planned_utc"),
            "started_utc": b.get("started_utc"), "ended_utc": b.get("ended_utc"),
            "points": len(tiles), "new_tiles": len(new), "check_C": int("C" in tiles),
            "plan_s": secs(planned, started), "observe_s": secs(started, ended),
            "after_s": secs(ended, nxt), "cycle_s": secs(planned, nxt),
            "observe_per_point_s": round(secs(started, ended) / len(tiles), 1) if ended and tiles else None,
            "reason": b.get("reason"), "tiles": " ".join(tiles),
        })
    out = ROOT / "data" / "survey_timing"
    out.mkdir(parents=True, exist_ok=True)
    with open(out / f"{sid}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    def tot(k, sel=lambda r: True):
        return sum(r[k] or 0 for r in rows if sel(r))

    first, last = ts(batches[0]["planned_utc"]), ts(batches[-1].get("ended_utc") or batches[-1]["planned_utc"])
    wall = secs(first, last) or 0
    new = sum(r["new_tiles"] for r in rows if r["status"] == "DONE")
    c_pts = sum(r["check_C"] for r in rows if r["status"] == "DONE")
    pts = sum(r["points"] for r in rows if r["status"] == "DONE")
    obs = tot("observe_s")
    tiles = d["tiles"]
    owed = sum(1 for t in tiles if t.get("passes_done", 0) < int(d["definition"].get("passes_per_tile", d["definition"].get("passes", 1))))
    h = lambda s: f"{s / 3600:.2f} h"
    lines = [
        f"survey {sid}  ({d.get('name')})  generated {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        f"first batch planned {batches[0]['planned_utc']}  last batch {batches[-1]['batch_id']} {batches[-1].get('status')}",
        f"wall time            {h(wall)}",
        f"batches              {len(rows)}  (DONE {sum(r['status'] == 'DONE' for r in rows)})",
        f"points observed      {pts}  = {new} new tiles + {c_pts} check C",
        f"OBSERVE time         {h(obs)}  ({obs / max(pts, 1):.0f} s per point incl. slew+settle)",
        f"planning time        {h(tot('plan_s'))}",
        f"REDUCE+waits         {h(tot('after_s'))}",
        f"time per new tile    {wall / max(new, 1) / 60:.1f} min (wall)",
        f"C share of OBSERVE   {100 * c_pts / max(pts, 1):.0f} % of points",
        f"tiles still owed     {owed} of {len(tiles)}",
        "",
        "by batch size (new tiles): batches, mean cycle min",
    ]
    for n in sorted({r["new_tiles"] for r in rows}):
        cyc = [r["cycle_s"] for r in rows if r["new_tiles"] == n and r["cycle_s"]]
        lines.append(f"  {n}: {sum(r['new_tiles'] == n for r in rows)} batches, "
                     f"{(sum(cyc) / len(cyc) / 60 if cyc else float('nan')):.1f} min")
    (out / f"{sid}_summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "Survey_SIM")

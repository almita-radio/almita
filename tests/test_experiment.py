"""EXPERIMENT (2026-11-21): recipes, same-altitude OFFs, readiness, the verdicts on synthetic spectra, the runner with
OBSERVE/REDUCE faked, and SURVEY/EXPERIMENT never driving the mount together."""
from __future__ import annotations

import copy
import math
import types

import numpy as np
import pytest
from astropy.coordinates import AltAz, EarthLocation, SkyCoord
from astropy import units as u
from astropy.time import Time

import almita_experiment
import experiment as X

LOC = EarthLocation(lat=-33.45 * u.deg, lon=-70.66 * u.deg, height=600 * u.m)


def recipes():
    return {r["id"]: r for r in X.load_recipes()}


# ------------------------------------------------------------------ recipes

def test_shipped_recipes_validate_and_cover_the_five_experiments():
    rs = recipes()
    assert {"CHAIN-CHECK", "VEL-AB", "SMC-ONOFF", "LMC-ONOFF", "ROTATION"} <= set(rs)
    assert [r["kind"] for r in X.load_recipes()][:2] == ["LINE_CHECK", "AB_VELOCITY"]      # cheap check first
    v = rs["VEL-AB"]
    # the decisive test: 12-11 mode, 19-11 mode, and the one that separates throw from centring
    assert (v["modes"]["A"]["offset_hz"], v["modes"]["A"]["center"]) == (None, None)
    assert (v["modes"]["B"]["offset_hz"], v["modes"]["B"]["center"]) == (300000.0, "auto")
    assert (v["modes"]["C"]["offset_hz"], v["modes"]["C"]["center"]) == (300000.0, 0.0)
    assert [s["mode"] for s in X.expand_steps(v)] == ["A", "B", "C", "A", "B", "C"]
    for cloud in ("SMC-ONOFF", "LMC-ONOFF"):
        r = rs[cloud]
        offs = [t for t in r["targets"] if "same_alt_as" in t]
        assert len(offs) == 2 and {math.copysign(1, t["daz_deg"]) for t in offs} == {1.0, -1.0}   # one each side
        assert r["cycles"] >= 6 and r["analysis"]["min_pairs"] >= 4


@pytest.mark.parametrize("mutate, msg", [
    (lambda r: r["targets"].append({"id": "X", "same_alt_as": "NOPE", "daz_deg": 30}), "same_alt_as"),
    (lambda r: r["sequence"].append({"mode": "Z", "targets": ["SMC"]}), "mode"),
    (lambda r: r["sequence"].append({"mode": "S", "targets": ["GHOST"]}), "targets"),
    (lambda r: r["analysis"].update(window_km_s=[200, 120]), "window_km_s"),
    (lambda r: r["targets"].append({"id": "Y", "l": 1, "b": 2, "ra_hours": 3, "dec_deg": 4}), "exactly one"),
    (lambda r: r["modes"]["S"].update(offset_hz=5), "offset"),
])
def test_bad_recipes_are_refused(mutate, msg):
    raw = copy.deepcopy(recipes()["SMC-ONOFF"])
    mutate(raw)
    with pytest.raises(X.RecipeError, match=msg):
        X.validate_recipe(raw)


# ------------------------------------------------------------------ sky geometry

def test_same_altitude_off_is_at_the_source_altitude_and_clears_the_rules():
    r = recipes()["SMC-ONOFF"]
    when = Time("2026-11-22T02:00:00")
    frame = AltAz(obstime=when, location=LOC)
    ra, dec = X.fixed_position(r["targets"][0])
    src = SkyCoord(ra=ra * u.hourangle, dec=dec * u.deg).transform_to(frame)
    for t in r["targets"][1:]:
        off = X.same_altitude_off(r, t, when, LOC)
        assert off["ok"], off
        o = SkyCoord(ra=off["ra_hours"] * u.hourangle, dec=off["dec_deg"] * u.deg).transform_to(frame)
        assert abs(o.alt.deg - src.alt.deg) < 0.1                         # the whole point: same altitude
        assert math.copysign(1, off["daz_deg"]) == math.copysign(1, t["daz_deg"])
        assert X._sep(off["ra_hours"], off["dec_deg"], ra, dec) >= 25
        assert X._gal_sep(off["l"], off["b"], 280.47, -32.89) >= 25          # not on the LMC
        assert abs(off["b"]) >= 20


def test_resolve_step_drops_what_is_low_and_choose_keeps_the_highest():
    r = recipes()["CHAIN-CHECK"]
    step = X.expand_steps(r)[0]
    res = X.resolve_step(r, step, LOC, now=Time("2026-11-21T16:00:00"))
    assert len(res["targets"]) == 1
    up = res["targets"][0]
    assert all(d["reason"] for d in res["dropped"])
    others = [d for d in res["dropped"] if d["reason"].startswith("not chosen")]
    assert others                                                       # several were up: the highest won
    assert up["alt_now"] >= r["min_altitude_deg"] + X.ALT_MARGIN_DEG


def test_readiness_ready_later_and_coverage():
    r = recipes()["SMC-ONOFF"]
    high = X.readiness(r, LOC, now=Time("2026-11-22T02:00:00"))         # 23:00 Chile: SMC high
    assert high["state"] == "READY" and high["coverage"] == 1.0
    low = X.readiness(r, LOC, now=Time("2026-11-21T16:00:00"))          # 13:00 Chile: SMC low in the south
    assert low["state"] == "LATER" and X._parse_utc(low["start_utc"]) > X._parse_utc("2026-11-21T16:00:00Z")
    assert low["duration_s"] == pytest.approx(X.total_seconds(r), abs=1)


# ------------------------------------------------------------------ verdicts on synthetic spectra

V = np.arange(-200, 300.01, 1.29)


def profile(shift=0.0, amp=1.0):
    """flat-topped, double-humped like HI4PI at l = 5-20 (the shape that fooled the peak comparison)"""
    g = lambda c, w, a: a * np.exp(-0.5 * ((V - c - shift) / w) ** 2)
    return amp * (g(5, 9, 12) + g(28, 12, 10) + g(70, 18, 3))


def spec(y, rng=None, noise=0.15, base=(0.0, 0.0)):
    rng = rng or np.random.default_rng(1)
    return {"v": V.copy(), "y": y + base[0] + base[1] * V / 100 + rng.normal(0, noise, V.size)}


def test_fit_lag_recovers_a_whole_profile_shift_with_baseline_and_scale():
    rng = np.random.default_rng(7)
    ref = X.on_grid(spec(profile(), rng), X.GRID)
    y = X.on_grid(spec(profile(-5.3, 0.8), rng, base=(0.4, -0.2)), X.GRID)
    f = X.fit_lag(X.GRID, ref, y)
    assert f["ok"] and f["lag_km_s"] == pytest.approx(-5.3, abs=0.3) and f["scale"] == pytest.approx(0.8, rel=0.1)


def _run(recipe, **kw):
    return X.new_run(recipe, open_sky_confirmed=True, **kw)


def test_velocity_verdict_names_the_mode_that_shifts():
    rng = np.random.default_rng(3)
    r = recipes()["VEL-AB"]
    pts = []
    for c in range(2):
        pts += [{"mode": "A", "target_id": "l20", "cycle": c, "spec": spec(profile(0.0), rng)},
                {"mode": "B", "target_id": "l20", "cycle": c, "spec": spec(profile(-5.5), rng)},
                {"mode": "C", "target_id": "l20", "cycle": c, "spec": spec(profile(0.2), rng)}]
    a = X.analyse_velocity(_run(r), pts)
    assert a["per_mode"]["B"]["code"] == "SHIFTED" and a["per_mode"]["B"]["lag_km_s"] == pytest.approx(-5.5, abs=0.4)
    assert a["per_mode"]["C"]["code"] == "SAME"
    assert a["verdict"]["code"] == "MODE_SHIFT" and "B" in a["verdict"]["title"]
    assert "warnings" not in a["verdict"]


def test_velocity_verdict_warns_when_one_mode_jumps_between_passes():
    # 19-11: same mode, B1-B3 at -8.3 and B4-B5 at -1 km/s - the shift changes with time
    rng = np.random.default_rng(4)
    r = recipes()["VEL-AB"]
    pts = []
    for c, sb in enumerate((-8.3, -1.0, -8.3)):
        pts += [{"mode": "A", "target_id": "l20", "cycle": c, "spec": spec(profile(0.0), rng)},
                {"mode": "B", "target_id": "l20", "cycle": c, "spec": spec(profile(sb), rng)},
                {"mode": "C", "target_id": "l20", "cycle": c, "spec": spec(profile(0.0), rng)}]
    a = X.analyse_velocity(_run(r), pts)
    assert a["verdict"].get("warnings") and "changes with time" in a["verdict"]["warnings"][0]


def test_velocity_needs_passes_in_every_mode():
    r = recipes()["VEL-AB"]
    a = X.analyse_velocity(_run(r), [{"mode": "A", "target_id": "l20", "cycle": 0, "spec": spec(profile())}])
    assert a["verdict"]["code"] == "INCONCLUSIVE"


def onoff_pts(on_level, off_level=0.0, n=8, noise=0.3, seed=5):
    rng = np.random.default_rng(seed)
    pts = []
    for c in range(n):
        win = (V >= 120) & (V <= 200)
        for tid, lvl in (("SMC", on_level), ("OFF-E", off_level), ("OFF-W", off_level)):
            y = np.where(win, lvl, 0.0) + rng.normal(0, noise, V.size)
            pts.append({"mode": "S", "target_id": tid, "cycle": c, "spec": {"v": V.copy(), "y": y}})
    return pts


@pytest.mark.parametrize("on, code", [(1.0, "DETECTED"), (-4.6, "BASELINE"), (0.0, "NOT_DETECTED")])
def test_onoff_verdicts(on, code):
    r = recipes()["SMC-ONOFF"]
    a = X.analyse_onoff(_run(r), onoff_pts(on, noise=0.3 if on else 0.05))
    assert a["verdict"]["code"] == code, a["verdict"]
    assert len(a["pairs"]) == 8


def test_onoff_inconclusive_says_how_many_pairs_are_missing():
    r = recipes()["SMC-ONOFF"]
    a = X.analyse_onoff(_run(r), onoff_pts(0.7, n=6, noise=6.0))
    assert a["verdict"]["code"] == "INCONCLUSIVE" and "pairs" in a["verdict"]["text"]


def test_onoff_with_too_few_pairs_does_not_opine():
    r = recipes()["SMC-ONOFF"]
    assert X.analyse_onoff(_run(r), onoff_pts(1.0, n=2))["verdict"]["code"] == "INCONCLUSIVE"


def test_line_check():
    r = recipes()["CHAIN-CHECK"]
    ok = X.analyse_line_check(_run(r), [{"mode": "A", "target_id": "l20", "cycle": 0, "spec": spec(profile())}])
    assert ok["verdict"]["code"] == "HI_OK"
    rng = np.random.default_rng(9)
    mute = X.analyse_line_check(_run(r), [{"mode": "A", "target_id": "l20", "cycle": 0, "spec": {"v": V.copy(), "y": rng.normal(0, 0.3, V.size)}}])
    assert mute["verdict"]["code"] == "NO_LINE"


# ------------------------------------------------------------------ the runner, OBSERVE/REDUCE faked

@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(X, "RUNS_BASE", tmp_path)
    for fn in ("save_run", "load_run", "set_active", "active_id"):
        orig = getattr(X, fn)
        monkeypatch.setattr(X, fn, (lambda o: (lambda *a, **k: o(*a, **{**k, "base": tmp_path})))(orig))
    w = types.SimpleNamespace(accept=True, runs=0, plans=[], visible=True, analysed=0)
    monkeypatch.setattr(almita_experiment, "gate_reason", lambda run: None)
    monkeypatch.setattr(almita_experiment, "_observation_active", lambda: False)
    monkeypatch.setattr(almita_experiment, "_sleep", lambda s: None)
    monkeypatch.setattr(almita_experiment, "_stop", False)
    monkeypatch.setattr(X, "site_location", lambda *a: LOC)

    def fake_resolve(recipe, step, location, now=None):
        if not w.visible:
            return {"targets": [], "dropped": [{"id": t, "reason": "below 32 deg"} for t in step["planned_targets"]]}
        return {"targets": [{"id": t, "ra_hours": 1.0 + i, "dec_deg": -70.0} for i, t in enumerate(step["planned_targets"])], "dropped": []}

    import observation_orchestrator
    import observation_plan
    import almita_survey

    def fake_plan(spec, data_dir=None, **k):
        w.plans.append(spec)
        d = tmp_path / f"camp{len(w.plans)}"
        d.mkdir()
        return {"grid_session_dir": str(d), "_resolved_plan_path": str(d / "observation_resolved.json")}

    def fake_run(path, yes, device_name):
        w.runs += 1

    monkeypatch.setattr(X, "resolve_step", fake_resolve)
    monkeypatch.setattr(observation_plan, "plan_target_list", fake_plan)
    monkeypatch.setattr(observation_orchestrator, "run_observation", fake_run)
    monkeypatch.setattr(almita_survey, "run_reduce", lambda d: {"output_dir": d + "/REDUCE-1", "status": "COMPLETED"})
    monkeypatch.setattr(almita_survey, "reduced_points", lambda out: [
        {"point_index": i + 1, "ra_hours": t["ra_hours"], "dec_deg": t["dec_deg"], "accepted": w.accept}
        for i, t in enumerate(w.plans[int(out.split("camp")[1].split("/")[0]) - 1]["grid"]["targets"])])

    def fake_analyse(run):
        w.analysed += 1
        return {"verdict": {"code": "INCONCLUSIVE", "title": "t", "text": ""}}

    monkeypatch.setattr(X, "analyse", fake_analyse)
    import mount_device
    monkeypatch.setattr(mount_device, "current", lambda *a: "LX200 OnStep")
    import sdr_tuning
    monkeypatch.setattr(sdr_tuning, "operating_config", lambda *a: {"gain_db": 40.2, "center_frequency_hz": 1420405752, "sample_rate_hz": 2400000})
    return w


def _start(recipe_id):
    run = X.new_run(recipes()[recipe_id], open_sky_confirmed=True)
    X.save_run(run)
    X.set_active(run["run_id"])
    return run["run_id"]


def test_runner_runs_every_batch_in_its_mode_and_writes_the_verdict(world):
    rid = _start("VEL-AB")
    assert almita_experiment.runner() == 0
    run = X.load_run(rid)
    assert run["status"] == "DONE" and world.runs == 6 and world.analysed == 1
    caps = [p["capture"] for p in world.plans]
    assert [c.get("frequency_switching_offset_hz") for c in caps] == [None, 300000.0, 300000.0] * 2
    assert [c.get("frequency_switching_center") for c in caps] == [None, "auto", 0.0] * 2
    assert all(p["target_id"] == "l20" and p["accepted"] for s in run["steps"] for p in s["points"])
    assert all(p["rfi_ref"] == {"enabled": False} and p["execution"]["unattended"] for p in world.plans)


def test_runner_skips_a_batch_whose_targets_are_down(world):
    rid = _start("CHAIN-CHECK")
    world.visible = False
    assert almita_experiment.runner() == 0
    run = X.load_run(rid)
    assert run["steps"][0]["status"] == "SKIPPED" and "below" in run["steps"][0]["skipped_reason"] and world.runs == 0


def test_runner_halts_after_two_batches_with_nothing_accepted(world):
    rid = _start("SMC-ONOFF")
    world.accept = False
    assert almita_experiment.runner() == 2
    run = X.load_run(rid)
    assert run["status"] == "HALTED" and world.runs == 2 and "no accepted point" in run["pilot"]["note"]
    assert world.analysed == 1                     # a halted run still gets its (partial) verdict


def test_runner_stop_leaves_the_batch_captured_and_resume_reduces_it(world, monkeypatch):
    rid = _start("VEL-AB")

    def run_then_stop(path, yes, device_name):
        world.runs += 1
        monkeypatch.setattr(almita_experiment, "_stop", True)

    import observation_orchestrator
    monkeypatch.setattr(observation_orchestrator, "run_observation", run_then_stop)
    assert almita_experiment.runner() == 0
    run = X.load_run(rid)
    assert run["status"] == "STOPPED" and run["steps"][0]["status"] == "CAPTURED"
    monkeypatch.setattr(almita_experiment, "_stop", False)
    monkeypatch.setattr(observation_orchestrator, "run_observation", lambda *a, **k: None)
    (X.Path(run["steps"][0]["campaign_dir"]) / "p.h5").write_bytes(b"")
    assert almita_experiment.runner() == 0
    run = X.load_run(rid)
    assert run["status"] == "DONE" and all(s["status"] == "DONE" for s in run["steps"])


# ------------------------------------------------------------------ one driver of the mount at a time

def test_experiment_refuses_to_start_while_the_survey_pilot_runs(monkeypatch, tmp_path):
    import survey
    monkeypatch.setattr(X, "service_state", lambda: {"active": False, "state": "inactive"})
    monkeypatch.setattr(survey, "service_state", lambda: {"active": True, "state": "active"})
    with pytest.raises(RuntimeError, match="SURVEY"):
        X.start_run("CHAIN-CHECK", open_sky_confirmed=True, base=tmp_path)


def test_experiment_refuses_to_start_without_open_sky(monkeypatch, tmp_path):
    import survey
    monkeypatch.setattr(X, "service_state", lambda: {"active": False, "state": "inactive"})
    monkeypatch.setattr(survey, "service_state", lambda: {"active": False, "state": "inactive"})
    with pytest.raises(RuntimeError, match="open sky"):
        X.start_run("CHAIN-CHECK", open_sky_confirmed=False, base=tmp_path)


def test_survey_refuses_to_start_and_waits_while_an_experiment_runs(monkeypatch):
    import almita_survey
    import survey
    monkeypatch.setattr(X, "service_state", lambda: {"active": True, "state": "active"})
    monkeypatch.setattr(survey, "active_id", lambda *a, **k: "T")
    with pytest.raises(RuntimeError, match="EXPERIMENT"):
        survey.service_action("start")
    assert "EXPERIMENT" in almita_survey.gate_reason({"definition": {"allow_simulator": True}})


# ================================================================================================== TRANSIENT (2026-12-20)

import json as _json


def test_transient_recipes_validate_as_one_stare_per_cycle():
    rs = recipes()
    sun, mag = rs["SUN-BURST"], rs["MAGNETAR-WATCH"]
    for r in (sun, mag):
        assert r["kind"] == "TRANSIENT" and list(r["modes"]) == ["STARE"] and r["capture_seconds"] == 1200.0
        assert [s["mode"] for s in X.expand_steps(r)] == ["STARE"] * 3
        assert X.total_seconds(r) == pytest.approx(3 * (1200 + X.TRANSIENT_POINT_OVERHEAD_S))
    assert sun["targets"] == [{"id": "sun", "sun": True}] and sun["transient"]["external"] == "swpc"
    assert mag["transient"]["target_dm"] == 332.7 and mag["after"] == ["SUN-BURST"]
    t = mag["targets"][0]
    c = SkyCoord(ra=t["ra_hours"] * u.hourangle, dec=t["dec_deg"] * u.deg)
    assert c.separation(SkyCoord("19h34m55.6s", "+21d53m48s")).arcsec < 1


def _sun_raw():
    return copy.deepcopy(recipes()["SUN-BURST"])


@pytest.mark.parametrize("mutate, msg", [
    (lambda r: r.update(modes={"A": {}}), "no modes"),
    (lambda r: r.update(sequence=[]), "no sequence"),
    (lambda r: r["transient"].update(goal="pulsar"), "goal"),
    (lambda r: r["transient"].update(batch_minutes=500), "batch_minutes"),
    (lambda r: r["targets"].append({"id": "S2", "sun": True, "ra_hours": 1, "dec_deg": 2}), "no coordinates"),
    (lambda r: r["targets"].append({"id": "S3", "sun": "yes"}), "no coordinates"),
    (lambda r: r["transient"].update(external="nasa"), "external"),
    (lambda r: r["transient"].update(goal="magnetar"), "target_dm"),
    (lambda r: r.pop("transient"), "transient"),
])
def test_bad_transient_recipes_are_refused(mutate, msg):
    raw = _sun_raw()
    for k in ("modes", "sequence"):
        raw.pop(k, None)
    mutate(raw)
    with pytest.raises(X.RecipeError, match=msg):
        X.validate_recipe(raw)


def test_sun_target_only_in_transient_recipes():
    raw = copy.deepcopy(recipes()["CHAIN-CHECK"])
    raw["targets"].append({"id": "sun", "sun": True})
    with pytest.raises(X.RecipeError, match="only in TRANSIENT"):
        X.validate_recipe(raw)


def test_resolve_sun_by_day_is_kept_despite_sun_avoid_and_dropped_at_night():
    r = recipes()["SUN-BURST"]
    step = X.expand_steps(r)[0]
    day = X.resolve_step(r, step, LOC, now=Time("2026-12-21T16:00:00"))          # 13:00 Chile
    assert [t["id"] for t in day["targets"]] == ["sun"] and day["targets"][0]["sun"] is True
    assert day["targets"][0]["alt_now"] > 60
    night = X.resolve_step(r, step, LOC, now=Time("2026-12-21T04:00:00"))
    assert night["targets"] == [] and "below" in night["dropped"][0]["reason"]


def test_readiness_sun_burst_and_magnetar():
    rs = recipes()
    rd = X.readiness(rs["SUN-BURST"], LOC, now=Time("2026-12-21T04:00:00"))
    assert rd["state"] == "LATER" and "2026-12-21T11" <= rd["start_utc"] <= "2026-12-21T13"
    assert X.readiness(rs["SUN-BURST"], LOC, now=Time("2026-12-21T15:00:00"))["state"] == "READY"
    md = X.readiness(rs["MAGNETAR-WATCH"], LOC, now=Time("2026-12-21T04:00:00"))
    assert md["state"] == "LATER" and "2026-12-21T15" <= md["start_utc"] <= "2026-12-21T18"     # by day in December


def test_transient_cannot_be_replayed_from_a_survey():
    with pytest.raises(X.RecipeError, match="TRANSIENT"):
        X.replay_from_survey(recipes()["SUN-BURST"], {"survey_id": "S", "tiles": [], "batches": []})


# ---------------------------------------------------------------- verdicts on fake batch directories

def _batch_dir(tmp_path, k, *, chunks=300, inj=(4, 4), counts=None, cands=(), slow=(), clip=0.0, start="2026-12-21T15:00:00.000Z",
               wall=1200.0, lc=True):
    d = tmp_path / f"transient_{k:02d}"
    d.mkdir(parents=True, exist_ok=True)
    summ = {"status": "COMPLETE", "chunks": chunks, "recorded_s": wall * 0.97 if chunks else 0, "wall_s": wall if chunks else 0,
            "duty_cycle": 0.97, "started_utc": start if chunks else None, "injection_tests": inj[0], "injection_ok": inj[1],
            "clipping_max": clip, "counts": counts or {"DISPERSED": 0, "UNDISPERSED": 0, "NARROWBAND": 0, "IN_DM_WINDOW": 0},
            "candidates": len(cands), "slow_events": list(slow), "fluence_note": "limit note"}
    (d / "summary.json").write_text(_json.dumps(summ))
    (d / "candidates.jsonl").write_text("".join(_json.dumps(c) + "\n" for c in cands))
    if lc:
        np.save(d / "lightcurve.npy", (1 + 0.01 * np.random.default_rng(k).standard_normal(5000)).astype(np.float32))
        (d / "lightcurve.json").write_text(_json.dumps({"bin_s": 0.01, "n": 5000, "t0_utc": start}))
    return d


def _trun(recipe_id, dirs, external=None):
    run = X.new_run(recipes()[recipe_id], open_sky_confirmed=True)
    for s, d in zip(run["steps"], dirs):
        s.update(status="DONE", transient_dir=str(d), targets=[{"id": run["recipe"]["targets"][0]["id"]}])
    if external is not None:
        run["external"] = external
    return run


def _cand(utc, cls="UNDISPERSED", dm=0.0, snr=12.0, inwin=False, width_ms=0.85):
    return {"utc": utc, "class": cls, "dm": dm, "snr": snr, "snr_dm0": snr if cls != "DISPERSED" else snr - 4, "width_ms": width_ms,
            "in_dm_window": inwin, "t_s": 1.0, "sample": 10, "width_samples": 4}


EXT_BURST = {"type": "RBR", "observatory": "SAG", "frequency_mhz": 1415, "begin_utc": "2026-12-21T15:10:00Z",
             "max_utc": "2026-12-21T15:11:00Z", "end_utc": "2026-12-21T15:12:00Z", "flux_sfu": 300.0}


def _verdict(run):
    return X.analyse(run)["verdict"]


def test_transient_no_data_and_pipeline_dead(tmp_path):
    assert _verdict(_trun("SUN-BURST", [_batch_dir(tmp_path, 0, chunks=0, lc=False)]))["code"] == "NO_DATA"
    v = _verdict(_trun("SUN-BURST", [_batch_dir(tmp_path, 1, inj=(4, 3))], external={"ok": True, "complete": True, "events": []}))
    assert v["code"] == "PIPELINE_DEAD" and "3/4" in v["title"]
    v = _verdict(_trun("MAGNETAR-WATCH", [_batch_dir(tmp_path, 2, inj=(0, 0))]))
    assert v["code"] == "PIPELINE_DEAD"


def test_sun_validated_when_a_burst_coincides(tmp_path):
    d = _batch_dir(tmp_path, 0, slow=[{"utc": "2026-12-21T15:10:40Z", "t_s": 640, "snr": 40, "width_s": 2.56, "peak_excess": 0.3}])
    run = _trun("SUN-BURST", [d], external={"ok": True, "complete": True, "events": [EXT_BURST]})
    a = X.analyse(run)
    assert a["verdict"]["code"] == "VALIDATED" and "SAG" in a["verdict"]["title"]
    assert a["external_events"] == [EXT_BURST] and a["plots"] and a["plots"][0]["series"][0]["x"]


def test_sun_validated_by_an_undispersed_ms_candidate_too(tmp_path):
    d = _batch_dir(tmp_path, 0, cands=[_cand("2026-12-21T15:11:30Z")], counts={"UNDISPERSED": 1})
    assert _verdict(_trun("SUN-BURST", [d], external={"ok": True, "complete": True, "events": [EXT_BURST]}))["code"] == "VALIDATED"


def test_sun_missed_when_rstn_lists_a_burst_and_almita_saw_nothing(tmp_path):
    v = _verdict(_trun("SUN-BURST", [_batch_dir(tmp_path, 0)], external={"ok": True, "complete": True, "events": [EXT_BURST]}))
    assert v["code"] == "MISSED"


def test_sun_burst_outside_the_recorded_window_does_not_count(tmp_path):
    late = dict(EXT_BURST, begin_utc="2026-12-21T18:00:00Z", end_utc="2026-12-21T18:01:00Z")
    v = _verdict(_trun("SUN-BURST", [_batch_dir(tmp_path, 0)], external={"ok": True, "complete": True, "events": [late]}))
    assert v["code"] == "NOTHING_TO_VALIDATE"


@pytest.mark.parametrize("ext, slow, code", [
    (None, [], "PENDING_EXTERNAL"),
    ({"ok": False, "events": [], "errors": ["down"]}, [], "PENDING_EXTERNAL"),
    ({"ok": True, "complete": False, "events": []}, [], "PENDING_EXTERNAL"),
    ({"ok": True, "complete": True, "events": []}, [{"utc": "2026-12-21T15:05:00Z", "snr": 9, "width_s": 0.16, "peak_excess": 0.05}], "UNCONFIRMED"),
    ({"ok": True, "complete": True, "events": []}, [], "NOTHING_TO_VALIDATE"),
])
def test_sun_other_verdicts(tmp_path, ext, slow, code):
    v = _verdict(_trun("SUN-BURST", [_batch_dir(tmp_path, 0, slow=slow)], external=ext))
    assert v["code"] == code


def test_magnetar_candidate_and_nothing(tmp_path):
    c = _cand("2026-12-21T16:00:00Z", cls="DISPERSED", dm=348.4, snr=11.0, inwin=True)
    v = _verdict(_trun("MAGNETAR-WATCH", [_batch_dir(tmp_path, 0, cands=[c], counts={"DISPERSED": 1, "IN_DM_WINDOW": 1})]))
    assert v["code"] == "CANDIDATE" and "never a detection" in v["text"]
    far = _cand("2026-12-21T16:00:00Z", cls="DISPERSED", dm=890.0, snr=9.0, inwin=False)
    rfi = _cand("2026-12-21T16:01:00Z")
    v = _verdict(_trun("MAGNETAR-WATCH", [_batch_dir(tmp_path, 1, cands=[far, rfi])]))
    assert v["code"] == "NOTHING_ABOVE_LIMIT" and "limit note" in v["text"]


def test_transient_warnings_clipping_duty_and_narrowband(tmp_path):
    d = _batch_dir(tmp_path, 0, clip=0.01, counts={"NARROWBAND": 2})
    s = _json.loads((d / "summary.json").read_text())
    s["recorded_s"] = 600
    (d / "summary.json").write_text(_json.dumps(s))
    w = " ".join(_verdict(_trun("MAGNETAR-WATCH", [d]))["warnings"])
    assert "clipping" in w and "recorded" in w and "narrowband" in w


def test_refresh_external_only_for_swpc_recipes(tmp_path):
    d = _batch_dir(tmp_path, 0)
    run = _trun("SUN-BURST", [d])
    seen = []

    def fake_fetch(a, b):
        seen.append((a, b))
        return {"ok": True, "complete": True, "events": [EXT_BURST]}

    ext = X.refresh_external(run, fetch=fake_fetch)
    assert ext["events"] == [EXT_BURST] and run["external"] is ext
    assert seen == [("2026-12-21T15:00:00.000Z", "2026-12-21T15:20:00Z")]
    assert X.refresh_external(_trun("MAGNETAR-WATCH", [d]), fetch=fake_fetch) is None
    boom = X.refresh_external(_trun("SUN-BURST", [d]), fetch=lambda a, b: 1 / 0)
    assert boom["ok"] is False and "ZeroDivisionError" in boom["errors"][0]


# ---------------------------------------------------------------- the runner with transient_watch faked

def test_transient_command_sun_and_ra_dec():
    rs = recipes()
    run = X.new_run(rs["SUN-BURST"], open_sky_confirmed=True)
    cmd = almita_experiment.transient_command(run, run["steps"][0], {"id": "sun", "sun": True}, X.ROOT / "x", "LX200 OnStep")
    assert "--sun" in cmd and "--ra-hours" not in cmd and cmd[cmd.index("--minutes") + 1] == "20"
    run = X.new_run(rs["MAGNETAR-WATCH"], open_sky_confirmed=True)
    cmd = almita_experiment.transient_command(run, run["steps"][0], {"id": "SGR1935", "ra_hours": 19.582111, "dec_deg": 21.896667}, X.ROOT / "x", "LX200 OnStep")
    assert cmd[cmd.index("--ra-hours") + 1] == "19.582111" and cmd[cmd.index("--target-dm") + 1] == "332.7"
    assert cmd[cmd.index("--device") + 1] == "LX200 OnStep"


def _fake_child(monkeypatch, outcomes):
    """outcomes: list of (returncode, chunks, injection_ok, injection_tests) per call."""
    calls = []

    def child(cmd, log_path, timeout_s):
        k = len(calls)
        calls.append(cmd)
        rc, chunks, ok, n = outcomes[min(k, len(outcomes) - 1)]
        out = Path(cmd[cmd.index("--output-dir") + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / "summary.json").write_text(_json.dumps({"status": "COMPLETE" if rc == 0 else "FAILED: x", "chunks": chunks,
                                                       "injection_tests": n, "injection_ok": ok}))
        return rc
    monkeypatch.setattr(almita_experiment, "_run_child", child)
    return calls


from pathlib import Path  # noqa: E402


def test_runner_transient_batches_done_and_verdict(world, monkeypatch):
    calls = _fake_child(monkeypatch, [(0, 300, 4, 4)])
    rid = _start("SUN-BURST")
    assert almita_experiment.runner(rid) == 0
    run = X.load_run(rid)
    assert run["status"] == "DONE" and len(calls) == 3 and world.plans == [] and world.runs == 0   # no OBSERVE, no REDUCE
    assert all(s["status"] == "DONE" and s["accepted"] == 1 and s["transient_dir"] for s in run["steps"])
    assert world.analysed == 1


def test_runner_transient_halts_after_two_dead_pipelines(world, monkeypatch):
    _fake_child(monkeypatch, [(0, 300, 1, 4)])
    rid = _start("SUN-BURST")
    assert almita_experiment.runner(rid) == 2
    run = X.load_run(rid)
    assert run["status"] == "HALTED" and [s["status"] for s in run["steps"]] == ["DONE", "DONE", "PENDING"]


def test_runner_transient_nothing_recorded_retries_then_halts(world, monkeypatch):
    calls = _fake_child(monkeypatch, [(1, 0, 0, 0)])
    rid = _start("SUN-BURST")
    assert almita_experiment.runner(rid) == 2
    run = X.load_run(rid)
    assert run["status"] == "HALTED" and len(calls) == almita_experiment.MAX_FAILED_STARTS
    assert run["steps"][0]["status"] == "PENDING" and run["steps"][0]["start_failures"] == 3


def test_runner_transient_partial_batch_counts(world, monkeypatch):
    _fake_child(monkeypatch, [(1, 120, 2, 2), (0, 300, 4, 4)])
    rid = _start("SUN-BURST")
    assert almita_experiment.runner(rid) == 0
    s0 = X.load_run(rid)["steps"][0]
    assert s0["status"] == "DONE" and s0["partial"] is True and s0["accepted"] == 1


def test_runner_recovers_a_transient_batch_cut_by_a_crash(world, monkeypatch, tmp_path):
    calls = _fake_child(monkeypatch, [(0, 300, 4, 4)])
    rid = _start("SUN-BURST")
    run = X.load_run(rid)
    d = tmp_path / "cut"
    d.mkdir()
    (d / "summary.json").write_text(_json.dumps({"status": "RUNNING", "chunks": 50, "injection_tests": 1, "injection_ok": 1}))
    run["steps"][0].update(status="PLANNED", transient_dir=str(d))
    X.save_run(run)
    assert almita_experiment.runner(rid) == 0
    run = X.load_run(rid)
    assert run["steps"][0]["status"] == "DONE" and run["steps"][0]["partial"] is True
    assert len(calls) == 2                                      # only the two remaining batches ran


def test_runner_transient_skips_when_the_sun_is_down(world, monkeypatch):
    calls = _fake_child(monkeypatch, [(0, 300, 4, 4)])
    world.visible = False
    rid = _start("SUN-BURST")
    almita_experiment.runner(rid)
    assert calls == [] and all(s["status"] == "SKIPPED" for s in X.load_run(rid)["steps"])


def test_run_child_sends_sigint_on_stop_and_waits(tmp_path, monkeypatch):
    import sys as _sys
    script = tmp_path / "child.py"
    script.write_text("import sys, time\ntry:\n    time.sleep(30)\nexcept KeyboardInterrupt:\n"
                      "    open(sys.argv[1], 'w').write('clean stop')\n    sys.exit(2)\n")
    flag = tmp_path / "flag"
    monkeypatch.setattr(almita_experiment, "_stop", False)
    monkeypatch.setattr(almita_experiment, "STOP_WAIT_S", 10.0)
    import threading
    threading.Timer(1.5, lambda: setattr(almita_experiment, "_stop", True)).start()   # STOP once the child is up
    code = almita_experiment._run_child([_sys.executable, str(script), str(flag)], tmp_path / "log.txt", 60.0)
    assert code == 2 and flag.read_text() == "clean stop"


def test_run_child_overrun_gets_sigint(tmp_path, monkeypatch):
    import sys as _sys
    script = tmp_path / "child.py"
    script.write_text("import sys, time\ntry:\n    time.sleep(30)\nexcept KeyboardInterrupt:\n    sys.exit(2)\n")
    monkeypatch.setattr(almita_experiment, "_stop", False)
    monkeypatch.setattr(almita_experiment, "STOP_WAIT_S", 10.0)
    assert almita_experiment._run_child([_sys.executable, str(script)], tmp_path / "log.txt", 1.5) == 2

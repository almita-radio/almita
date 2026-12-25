"""SURVEY (2026-11-19): tiles, batch choice, pass bookkeeping, TARGET_LIST planning. No hardware, no processes."""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone

import pytest

import almita_survey
import observation_plan
import survey

PETORCA = dict(site_lat_deg=-32.25, site_lon_deg=-70.93)
NIGHT = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)     # 00:00 Chile, Petorca trip


def _sep(a, b):
    return survey._sep_deg(a["ra_hours"], a["dec_deg"], b["ra_hours"], b["dec_deg"])


def test_ring_tiles_around_the_pole_are_evenly_spaced():
    tiles = survey.ring_tiles(0.0, -90.0, 30.0, 7.5)
    assert len(tiles) == 1 + 6 + 12 + 18 + 24          # 2*pi*sin(r)/spacing per ring
    assert sorted({round(90 + t["dec_deg"], 3) for t in tiles}) == [0.0, 7.5, 15.0, 22.5, 30.0]
    nn = [min(_sep(a, b) for b in tiles if b is not a) for a in tiles]
    assert min(nn) > 7.0 and max(nn) <= 7.5 * 1.05
    assert len({t["id"] for t in tiles}) == len(tiles)


def test_ring_tiles_off_the_pole_keep_their_distance_to_the_centre():
    tiles = survey.ring_tiles(5.4, -69.8, 15.0, 5.0)        # around the LMC
    centre = {"ra_hours": 5.4, "dec_deg": -69.8}
    for t in tiles:
        assert abs(_sep(t, centre) - 5.0 * t["ring"]) < 1e-4


def test_new_survey_rejects_bad_parameters():
    with pytest.raises(survey.SurveyError):
        survey.new_survey("bad id!", "x")
    with pytest.raises(survey.SurveyError):
        survey.new_survey("OK", "x", spacing_deg=0.0)
    with pytest.raises(survey.SurveyError):
        survey.new_survey("OK", "x", bogus=1)
    with pytest.raises(survey.SurveyError):
        survey.new_survey("OK", "x", allow_simulator="yes")


def test_choose_batch_respects_floor_sun_and_waves():
    st = survey.new_survey("T", "t", **PETORCA)
    loc = survey.site_location(st)
    b = survey.choose_batch(st, loc, now=NIGHT)
    assert b["tiles"][0]["id"] == "C"                      # the check tile opens the batch
    assert len(b["tiles"]) == st["definition"]["batch_points"] + 1
    assert all(t["alt_now"] >= st["definition"]["min_altitude_deg"] + survey.ALT_MARGIN_DEG for t in b["tiles"])
    # complete wave 1 for every tile but one: that one must come first in the next batch (after the check tile)
    for t in st["tiles"]:
        t["passes_done"] = 1
    lagging = next(t for t in st["tiles"] if t["id"] == "R1-01")
    lagging["passes_done"] = 0
    b2 = survey.choose_batch(st, loc, now=NIGHT)
    assert "R1-01" in [t["id"] for t in b2["tiles"]]


def test_complete_survey_has_nothing_to_do():
    st = survey.new_survey("T", "t", passes=1, **PETORCA)
    for t in st["tiles"]:
        t["passes_done"] = 1
    assert survey.progress(st)["complete"]
    assert survey.choose_batch(st, survey.site_location(st), now=NIGHT)["reason"] == "survey complete"


def test_record_batch_credits_only_accepted_points_near_their_tile():
    st = survey.new_survey("T", "t", **PETORCA)
    a, b = st["tiles"][1], st["tiles"][2]
    batch = {"tiles": [{"id": a["id"]}, {"id": b["id"]}], "campaign_id": "X", "ended_utc": "2026-12-07T03:10:00Z"}
    pts = [{"ra_hours": a["ra_hours"], "dec_deg": a["dec_deg"] + 0.5, "accepted": True, "reading": 12.0, "point_index": 1},
           {"ra_hours": b["ra_hours"], "dec_deg": b["dec_deg"], "accepted": False, "reading": None, "point_index": 2},
           {"ra_hours": 12.0, "dec_deg": 40.0, "accepted": True, "reading": 1.0, "point_index": 3}]
    r = survey.record_batch(st, batch, pts)
    assert r["credited"] == [a["id"]] and r["missed"] == [b["id"]] and r["unmatched"] == 1
    assert a["passes_done"] == 1 and a["attempts"] == 1 and b["passes_done"] == 0 and b["attempts"] == 1
    assert a["readings"][0]["reading"] == 12.0


def test_save_load_and_active(tmp_path):
    st = survey.new_survey("SCP", "polo", **PETORCA)
    survey.save(st, base=tmp_path)
    survey.set_active("SCP", base=tmp_path)
    assert survey.active_id(base=tmp_path) == "SCP"
    assert survey.load("SCP", base=tmp_path)["tiles"] == st["tiles"]
    assert survey.list_surveys(base=tmp_path)[0]["tiles"] == 61


def test_simulated_petorca_survey_completes_in_about_a_day():
    st = survey.new_survey("SIM", "x", **PETORCA)
    r = almita_survey.simulate(st, datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc), 72)
    assert r["progress"]["complete"]
    assert 12 <= r["hours_to_complete"] <= 36


def test_target_list_plan_writes_csv_metadata_and_a_checkable_hash(tmp_path):
    st = survey.new_survey("T", "t")
    tiles = [{"id": t["id"], "ra_hours": t["ra_hours"], "dec_deg": t["dec_deg"]} for t in st["tiles"][:4]]
    spec = survey.batch_spec(st, tiles, gain_db=40.2)
    # plan at a time when the pole cap is above the floor at the configured site (or skip if it never is there)
    try:
        plan = observation_plan.plan_target_list(spec, data_dir=str(tmp_path))
    except observation_plan.ObservationPlanError:
        pytest.skip("pole cap below the floor at observer_config's site")
    assert plan["resolved"]["mode"] == "TARGET_LIST" and plan["resolved"]["point_count"] == 4
    assert observation_plan.recompute_config_hash(plan) == plan["observation_config_sha256"]
    rows = list(csv.DictReader(open(plan["mosaic_csv_path"])))
    assert [round(float(r["target_dec_degrees"]), 4) for r in rows] == [round(t["dec_deg"], 4) for t in tiles]
    meta = json.loads((tmp_path / plan["grid_session_dir"].split("/")[-1] / "grid_metadata.json").read_text())
    assert meta["grid"]["mode"] == "TARGET_LIST" and meta["grid"]["targets"] == [t["id"] for t in tiles]
    tampered = json.loads(json.dumps(plan))
    tampered["resolved"]["targets"][0]["dec_deg"] += 1.0
    assert observation_plan.recompute_config_hash(tampered) != plan["observation_config_sha256"]


def test_target_list_spec_validation_is_strict():
    st = survey.new_survey("T", "t")
    spec = survey.batch_spec(st, [{"id": "C", "ra_hours": 0.0, "dec_deg": -90.0}], gain_db=40.2)
    spec["grid"]["targets"][0]["dec_deg"] = -95.0
    with pytest.raises(Exception):
        observation_plan.validate_target_list_spec(spec)
    spec = survey.batch_spec(st, [{"id": "C", "ra_hours": 0.0, "dec_deg": -90.0}], gain_db=40.2)
    spec["grid"]["extra"] = 1
    with pytest.raises(Exception):
        observation_plan.validate_target_list_spec(spec)


def test_hemisphere_rings_keep_the_spacing_out_to_the_equator():
    tiles = survey.ring_tiles(0.0, -90.0, 90.0, 7.5)
    nn = [min(_sep(a, b) for b in tiles if b is not a) for a in tiles]
    assert min(nn) > 7.0 and max(nn) <= 7.5 * 1.05
    assert max(t["dec_deg"] for t in tiles) <= 1e-6 and len(tiles) < 420     # no overcrowded outer rings


def test_status_flags_tiles_behind_the_sun(tmp_path):
    st = survey.new_survey("H", "h", radius_deg=90.0, **PETORCA)
    survey.save(st, base=tmp_path)
    survey.set_active("H", base=tmp_path)
    snap = survey.status_snapshot(base=tmp_path)
    assert all("behind_sun" in t for t in snap["tiles"])
    assert 0 < snap["progress"]["behind_sun"] < len(snap["tiles"])


def test_target_survey_puts_the_first_target_as_the_check_tile():
    T = [{"id": "GC", "l": 0, "b": 0}, {"id": "l+10", "l": 10, "b": 0}, {"id": "CTRL", "l": 0, "b": -30}]
    st = survey.new_survey("T", "t", targets=T, spacing_deg=10.0, **PETORCA)
    assert [t["id"] for t in st["tiles"]] == ["C", "l+10", "CTRL"] and st["tiles"][0]["label"] == "GC"
    assert abs(st["tiles"][0]["ra_hours"] - 17.761) < 0.01 and abs(st["tiles"][0]["dec_deg"] + 28.94) < 0.05
    assert (st["definition"]["centre_ra_hours"], st["definition"]["centre_dec_deg"]) == (st["tiles"][0]["ra_hours"], st["tiles"][0]["dec_deg"])
    with pytest.raises(survey.SurveyError):
        survey.new_survey("T", "t", targets=[{"l": 0, "b": 0}, {"id": "C", "l": 5, "b": 0}])
    with pytest.raises(survey.SurveyError):
        survey.new_survey("T", "t", targets=[{"l": 0, "b": 95}])


def test_web_create_and_select_never_overwrite(tmp_path, monkeypatch):
    """SURVEY page (operator 2026-12-22): CREATE makes a new survey with hi4pi tuning and 120 s, never overwrites;
    SELECT activates it; the snapshot of a chosen survey carries only its own tiles."""
    monkeypatch.setattr(survey, "service_state", lambda: {"active": False, "state": "inactive"})
    body = {"survey_id": "WEB1", "name": "web", "params": {"centre_dec_deg": -90.0, "radius_deg": 10.0, "spacing_deg": 7.5,
                                                          "passes": 1, "allow_simulator": True}}
    d = survey.web_create(body, base=tmp_path)
    assert d["survey_id"] == "WEB1" and d["tiles"] > 0
    st = survey.load("WEB1", tmp_path)
    assert st["definition"]["capture_seconds"] == 120.0 and st["definition"]["frequency_switching_center"] == "hi4pi"
    with pytest.raises(survey.SurveyError):
        survey.web_create(body, base=tmp_path)
    with pytest.raises(survey.SurveyError):
        survey.web_create({"survey_id": "WEB2", "params": {"nope": 1}}, base=tmp_path)
    with pytest.raises(ValueError):
        survey.web_create({"survey_id": "WEB3", "params": {"frequency_switching_center": "maybe"}}, base=tmp_path)
    assert survey.web_select("WEB1", base=tmp_path) == {"active_id": "WEB1"}
    snap = survey.status_snapshot(base=tmp_path, survey_id="WEB1")
    assert snap["is_active"] and len(snap["tiles"]) == d["tiles"] and snap["definition"]["frequency_switching_center"] == "hi4pi"
    monkeypatch.setattr(survey, "service_state", lambda: {"active": True, "state": "active"})
    survey.web_create({**body, "survey_id": "WEB4"}, base=tmp_path)
    with pytest.raises(RuntimeError):
        survey.web_select("WEB4", base=tmp_path)


def test_web_create_whole_sky_is_one_fixed_recipe(tmp_path, monkeypatch):
    """Operator 2026-12-22: a survey is the whole sky the site reaches, one recipe - the page only names it."""
    body = {"survey_id": "ALL", "name": "all", "whole_sky": True,
            "params": {"allow_simulator": True, "radius_deg": 5.0}}
    d = survey.web_create(body, base=tmp_path)
    st = survey.load("ALL", tmp_path)["definition"]
    assert st["radius_deg"] == survey.whole_sky_radius_deg(-33.4489, 25.0) and st["radius_deg"] > 119
    assert st["capture_seconds"] == 120.0 and st["frequency_switching_center"] == "hi4pi" and st["allow_simulator"] is True
    assert d["tiles"] > 500


def test_whole_sky_min_altitude_is_the_operators_and_sets_the_north_limit(tmp_path):
    survey.web_create({"survey_id": "LOW", "whole_sky": True, "params": {"min_altitude_deg": 20}}, base=tmp_path)
    d = survey.load("LOW", tmp_path)["definition"]
    assert d["min_altitude_deg"] == 20.0 and d["radius_deg"] == survey.whole_sky_radius_deg(-33.4489, 20.0)
    with pytest.raises(survey.SurveyError):
        survey.web_create({"survey_id": "BAD", "whole_sky": True, "params": {"min_altitude_deg": 2}}, base=tmp_path)


def test_whole_sky_tiles_all_culminate_above_the_pilot_floor():
    """Every tile of the whole-sky recipe must be reachable: its culmination altitude clears min_alt + margin."""
    for alt in (5.0, 25.0, 31.0):
        r = survey.whole_sky_recipe(alt)
        floor = alt + survey.ALT_MARGIN_DEG
        st = survey.new_survey("WS", "ws", **{k: v for k, v in r.items() if k in survey.DEFAULTS})
        lat = r["site_lat_deg"]
        worst = min(90.0 - abs(t["dec_deg"] - lat) for t in st["tiles"])
        assert worst >= floor, (alt, worst, floor)


def test_whole_sky_refuses_a_floor_above_the_pole():
    with pytest.raises(survey.SurveyError):
        survey.whole_sky_recipe(40.0)

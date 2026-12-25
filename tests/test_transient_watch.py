"""TRANSIENT watch (transient_watch.py) with FAKE devices only: no rtl_tcp, no INDI, no mount."""
import asyncio
import json
from pathlib import Path

import numpy as np
import pytest

import transient_search as T
import transient_watch as W

FS = 2_400_000
FC = 1420405752


class FakeClock:
    def __init__(self, t0=1_766_000_000.0):
        self.t = t0

    def __call__(self):
        return self.t


class FakeSDR:
    """capture_iq returns Gaussian-ish uint8 noise and advances the fake clock by the chunk + a small gap.
    burst_chunk: that chunk carries a broadband 2 ms burst (a 'microwave oven')."""

    def __init__(self, clock, gap_s=0.02, burst_chunk=None, seed=0, clip_chunk=None, fail_at=None):
        self.clock, self.gap, self.burst_chunk, self.clip_chunk, self.fail_at = clock, gap_s, burst_chunk, clip_chunk, fail_at
        self.rng = np.random.default_rng(seed)
        self.calls = 0
        self.closed = False

    async def capture_iq(self, duration, sample_rate):
        k = self.calls
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail_at is not None and k == self.fail_at:
            raise ConnectionError("rtl_tcp closed the stream")
        n = int(duration * sample_rate)
        x = self.rng.normal(0, 12, size=2 * n)
        if self.burst_chunk == k:
            a = n // 2
            x[2 * a: 2 * (a + int(0.002 * sample_rate))] *= 4.0
        raw = np.clip(np.round(x + 127.4), 0, 255).astype(np.uint8)
        if self.clip_chunk == k:
            raw[:5000] = 255
        self.clock.t += self.gap + duration
        return raw

    async def close(self):
        self.closed = True


class FakeTelescope:
    def __init__(self, goto_ok=True, track_ok=True):
        self.calls = []
        self.goto_ok, self.track_ok = goto_ok, track_ok

    async def set_track_mode(self, mode):
        self.calls.append(("mode", mode)); return True

    async def wait_track_mode(self, mode, timeout=5.0):
        return True

    async def goto(self, ra, dec):
        self.calls.append(("goto", round(ra, 3), round(dec, 3))); return self.goto_ok

    async def set_tracking(self, on):
        self.calls.append(("tracking", on)); return True

    async def wait_tracking_state(self, on, timeout=5.0):
        return self.track_ok

    async def disconnect(self):
        self.calls.append(("disconnect",))


def tune_ok(agc="off (confirmed by ack)"):
    async def tune(sdr, fc, fs, gain):
        return {"rtl_agc": agc, "requested": {"center_frequency_hz": fc}, "applied": {"center_frequency_hz": fc}}
    return tune


def stopper(log):
    async def stop(tel):
        log.append("STOP")
        return {"confirmed": True}
    return stop


def args(tmp_path, *extra):
    base = ["--output-dir", str(tmp_path / "out"), "--chunk-seconds", "0.5", "--minutes", "0.1",
            "--device", "Fake", "--center-freq", str(FC), "--gain", "30", "--injection-every", "3"]
    return W.parse_args(base + list(extra))


def run(watch):
    return asyncio.run(watch.run())


def summary(tmp_path):
    return json.loads((tmp_path / "out" / "summary.json").read_text())


# ================================================================================================== live with fakes

def test_ra_dec_target_points_sidereal_listens_and_stops(tmp_path):
    clock, log = FakeClock(), []
    tel = FakeTelescope()
    sdr = FakeSDR(clock)
    a = args(tmp_path, "--ra-hours", "19.5821", "--dec-deg", "21.8967", "--target-dm", "332.7")
    rc = run(W.TransientWatch(a, sdr=sdr, telescope=tel, tune=tune_ok(), stop_mount=stopper(log), clock=clock, log=lambda m: None))
    assert rc == 0
    assert ("mode", "sidereal") in tel.calls and ("goto", 19.582, 21.897) in tel.calls and ("tracking", True) in tel.calls
    assert log == ["STOP"]                                   # mount stopped at the end of a COMPLETE batch
    s = summary(tmp_path)
    assert s["status"] == "COMPLETE" and s["chunks"] >= 6
    assert s["target_dm"] == 332.7 and s["pointing"]["track_mode"] == "sidereal"
    assert 0.9 < s["duty_cycle"] < 1.0                       # 20 ms gaps between 0.5 s chunks
    assert s["gap_total_s"] == pytest.approx(0.02 * (s["chunks"] - 1), abs=1e-3)
    assert s["injection_tests"] >= 2 and s["injection_ok"] == s["injection_tests"]
    assert s["candidates"] == 0 and s["mount_stop"]["confirmed"] is True
    assert sdr.closed and ("disconnect",) in tel.calls
    lc = np.load(tmp_path / "out" / "lightcurve.npy")
    meta = json.loads((tmp_path / "out" / "lightcurve.json").read_text())
    assert meta["n"] == lc.size and meta["bin_s"] == pytest.approx(0.01, rel=0.05)
    assert np.isnan(lc).sum() > 0                            # the 20 ms gaps show up as NaN bins
    assert "slow_events" in s


def test_sun_target_uses_solar_rate(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "sun_radec", lambda t=None: (17.9, -23.4))
    clock, log = FakeClock(), []
    tel = FakeTelescope()
    a = args(tmp_path, "--sun")
    rc = run(W.TransientWatch(a, sdr=FakeSDR(clock), telescope=tel, tune=tune_ok(), stop_mount=stopper(log), clock=clock, log=lambda m: None))
    assert rc == 0
    assert ("mode", "solar") in tel.calls and ("goto", 17.9, -23.4) in tel.calls


def test_refuses_when_agc_not_confirmed_off_and_never_moves(tmp_path):
    clock, log = FakeClock(), []
    tel = FakeTelescope()
    sdr = FakeSDR(clock)
    a = args(tmp_path, "--ra-hours", "1", "--dec-deg", "-30")
    rc = run(W.TransientWatch(a, sdr=sdr, telescope=tel, tune=tune_ok("on"), stop_mount=stopper(log), clock=clock, log=lambda m: None))
    assert rc == 1
    assert not any(c[0] == "goto" for c in tel.calls) and log == []
    assert sdr.calls == 0
    assert summary(tmp_path)["status"].startswith("FAILED") and "AGC" in summary(tmp_path)["status"]


def test_goto_failure_stops_mount(tmp_path):
    clock, log = FakeClock(), []
    a = args(tmp_path, "--ra-hours", "1", "--dec-deg", "-30")
    rc = run(W.TransientWatch(a, sdr=FakeSDR(clock), telescope=FakeTelescope(goto_ok=False), tune=tune_ok(),
                              stop_mount=stopper(log), clock=clock, log=lambda m: None))
    assert rc == 1 and log == ["STOP"]
    assert "GOTO" in summary(tmp_path)["status"]


def test_sdr_failure_mid_batch_keeps_data_and_stops_mount(tmp_path):
    clock, log = FakeClock(), []
    a = args(tmp_path, "--ra-hours", "1", "--dec-deg", "-30")
    rc = run(W.TransientWatch(a, sdr=FakeSDR(clock, fail_at=3), telescope=FakeTelescope(), tune=tune_ok(),
                              stop_mount=stopper(log), clock=clock, log=lambda m: None))
    s = summary(tmp_path)
    assert rc == 1 and log == ["STOP"] and s["status"].startswith("FAILED")
    assert s["chunks"] == 3                                  # what was recorded before the failure is kept


def test_cancel_is_a_clean_stop(tmp_path):
    clock, log = FakeClock(), []
    a = args(tmp_path, "--ra-hours", "1", "--dec-deg", "-30", "--minutes", "5")

    class SlowSDR(FakeSDR):
        async def capture_iq(self, duration, sample_rate):
            await asyncio.sleep(0.01)
            return await super().capture_iq(duration, sample_rate)

    async def go():
        w = W.TransientWatch(a, sdr=SlowSDR(clock), telescope=FakeTelescope(), tune=tune_ok(), stop_mount=stopper(log),
                             clock=clock, log=lambda m: None)
        task = asyncio.ensure_future(w.run())
        await asyncio.sleep(0.3)
        task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            return "cancelled"

    rc = asyncio.run(go())
    assert rc in (2, "cancelled")
    assert log == ["STOP"]
    assert summary(tmp_path)["status"] == "STOPPED"


def test_no_mount_bench_never_touches_a_telescope(tmp_path):
    clock = FakeClock()
    a = args(tmp_path, "--no-mount")
    w = W.TransientWatch(a, sdr=FakeSDR(clock), tune=tune_ok(), clock=clock, log=lambda m: None)
    assert run(w) == 0
    assert w.telescope is None and w.moved is False
    assert summary(tmp_path)["mode"] == "no-mount"


def test_microwave_oven_burst_becomes_an_undispersed_candidate_with_snippet(tmp_path):
    clock = FakeClock()
    a = args(tmp_path, "--no-mount", "--target-dm", "332.7")
    w = W.TransientWatch(a, sdr=FakeSDR(clock, burst_chunk=2), tune=tune_ok(), clock=clock, log=lambda m: None)
    assert run(w) == 0
    s = summary(tmp_path)
    assert s["candidates"] >= 1 and s["counts"]["UNDISPERSED"] >= 1
    assert s["counts"]["IN_DM_WINDOW"] == 0
    lines = [json.loads(x) for x in (tmp_path / "out" / "candidates.jsonl").read_text().splitlines()]
    best = max(lines, key=lambda c: c["snr"])
    assert best["class"] == "UNDISPERSED" and best["chunk"] == 2 and best["utc"].endswith("Z")
    snip = np.load(tmp_path / "out" / best["snippet"])
    assert snip["waterfall"].shape[1] == T.DEFAULT_NFFT and snip["waterfall"].dtype == np.float16
    assert 0 < snip["raw_iq_u8"].size <= int(2 * W.RAW_HALF_S * FS) * 2 + 2
    assert json.loads(str(snip["candidate"]))["class"] == "UNDISPERSED"


def test_clipping_is_reported(tmp_path):
    clock = FakeClock()
    a = args(tmp_path, "--no-mount")
    run(W.TransientWatch(a, sdr=FakeSDR(clock, clip_chunk=1), tune=tune_ok(), clock=clock, log=lambda m: None))
    s = summary(tmp_path)
    assert s["clipping_max"] > 0 and s["clipping_mean"] > 0


# ================================================================================================== Batch bookkeeping

def _batch(tmp_path, **kw):
    base = dict(center_hz=FC, sample_rate_hz=FS, threshold=8.0, dm_max=1000.0, target={"id": "x"}, target_dm=332.7,
                dm_window=60.0, max_snippets=2, injection_every=0, injection_dm=333.0, mode="test", log=lambda m: None)
    base.update(kw)
    return W.Batch(tmp_path / "b", **base)


def _noise(seconds, seed):
    return np.clip(np.round(np.random.default_rng(seed).normal(127.4, 12, int(seconds * FS) * 2)), 0, 255).astype(np.uint8)


def test_lightcurve_gaps_become_nan(tmp_path):
    b = _batch(tmp_path)
    b.add_chunk(_noise(0.5, 1), 1000.0)
    b.add_chunk(_noise(0.5, 2), 1001.5)                     # 1 s gap
    lc = np.asarray(b.lc)
    nan = np.isnan(lc)
    assert 95 <= nan.sum() <= 105
    assert not nan[:40].any() and not nan[-40:].any()
    assert b.gap_total == pytest.approx(1.0) and b.gaps[0]["gap_s"] == pytest.approx(1.0)


def test_overlapping_clock_never_overwrites(tmp_path):
    b = _batch(tmp_path)
    b.add_chunk(_noise(0.5, 1), 1000.0)
    n1 = len(b.lc)
    b.add_chunk(_noise(0.5, 2), 1000.3)                     # clock jitter backwards
    assert len(b.lc) == 2 * n1


def test_snippets_are_capped_but_candidates_are_all_written(tmp_path):
    b = _batch(tmp_path, max_snippets=2)
    for k in range(4):
        raw = _noise(0.5, 10 + k).astype(np.float32)
        n = len(raw) // 2
        a = n // 2
        raw[2 * a: 2 * (a + 4800)] = np.clip((raw[2 * a: 2 * (a + 4800)] - 127.4) * 4 + 127.4, 0, 255)
        b.add_chunk(raw.astype(np.uint8), 1000.0 + k)
    lines = (tmp_path / "b" / "candidates.jsonl").read_text().splitlines()
    assert len(lines) == b.n_cand >= 4
    assert len(list((tmp_path / "b" / "snippets").glob("*.npz"))) == 2


def test_tiny_tail_chunk_does_not_crash(tmp_path):
    b = _batch(tmp_path, injection_every=1)
    b.add_chunk(_noise(0.5, 1), 1000.0)
    b.add_chunk(_noise(0.5, 2)[:200], 1000.5)                # 100 samples: less than one spectrum
    assert b.chunks == 2 and len(b.injections) == 1
    b.write("COMPLETE", final=True)


def test_injection_every_n_chunks(tmp_path):
    b = _batch(tmp_path, injection_every=2)
    for k in range(5):
        b.add_chunk(_noise(0.5, 20 + k), 1000.0 + k)
    assert [i["chunk"] for i in b.injections] == [0, 2, 4]
    assert all(i["ok"] for i in b.injections)


def test_summary_write_is_json_and_final_has_slow_events(tmp_path):
    b = _batch(tmp_path)
    b.add_chunk(_noise(1.0, 5), 1000.0)
    s = b.write("COMPLETE", final=True)
    on_disk = json.loads((tmp_path / "b" / "summary.json").read_text())
    assert on_disk["status"] == "COMPLETE" and on_disk["slow_events"] == [] and on_disk["chunks"] == 1
    assert s["duty_cycle"] == pytest.approx(1.0)


# ================================================================================================== replay + CLI

def test_replay_hdf5(tmp_path):
    import h5py
    f = tmp_path / "cap.h5"
    with h5py.File(f, "w") as h:
        h.create_dataset("iq_data", data=_noise(1.2, 3)[:-2 * 1000])      # ends with a short tail
        h.attrs["hdf5_completed_at"] = "2026-12-20T12:00:01.200000+00:00"
    a = W.parse_args(["--iq-file", str(f), "--output-dir", str(tmp_path / "out"), "--chunk-seconds", "0.5",
                      "--device", "Fake", "--center-freq", str(FC)])
    assert W.replay_files(a, log=lambda m: None) == 0
    s = summary(tmp_path)
    assert s["mode"] == "iq-file" and s["chunks"] == 3 and s["started_utc"].startswith("2026-12-20T12:00:00")


@pytest.mark.parametrize("bad", [
    [],                                                       # no target, no bench, no replay
    ["--ra-hours", "1"],                                      # no dec
    ["--sun", "--chunk-seconds", "20"],
    ["--sun", "--threshold", "2"],
    ["--sun", "--ra-hours", "1", "--dec-deg", "2"],           # both targets
])
def test_cli_rejects_bad_arguments(bad, tmp_path):
    with pytest.raises(SystemExit):
        W.parse_args(bad + ["--device", "Fake", "--output-dir", str(tmp_path)])


# ================================================================================================== end to end with EXPERIMENT

def test_watch_output_feeds_the_experiment_verdict(tmp_path):
    import experiment as X
    clock = FakeClock()
    a = args(tmp_path, "--ra-hours", "19.582111", "--dec-deg", "21.896667", "--target-dm", "332.7", "--minutes", "0.2")
    assert run(W.TransientWatch(a, sdr=FakeSDR(clock, burst_chunk=3), telescope=FakeTelescope(), tune=tune_ok(),
                                stop_mount=stopper([]), clock=clock, log=lambda m: None)) == 0
    recipe = {r["id"]: r for r in X.load_recipes()}["MAGNETAR-WATCH"]
    r = X.new_run(recipe, open_sky_confirmed=True)
    r["steps"][0].update(status="DONE", transient_dir=str(tmp_path / "out"), targets=[{"id": "SGR1935"}])
    res = X.analyse(r)
    assert res["verdict"]["code"] == "NOTHING_ABOVE_LIMIT"           # the 'oven' burst is UNDISPERSED, not near DM 333
    assert res["counts"]["UNDISPERSED"] >= 1 and res["injection_ok"] == res["injection_tests"] >= 1
    assert res["plots"] and res["batches"][0]["status"] == "COMPLETE"
    json.dumps(res)

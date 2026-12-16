"""SDR REAL | SIM (operator 2026-12-15, ALMA demo with the capture Pi off). SIM routes NEW instrument connections
(forwarder 1234/7624, agent calls) to the simulator on this machine; REAL goes back to the configured Pi without ever
touching instrument.json. No hardware and no real systemctl: everything is on loopback or monkeypatched."""
import asyncio
import json
import socket
import subprocess
import threading

import pytest

import almita_web_ops as ops
import instrument_agent as agent
import instrument_forwarder as fwd
import instrument_host as ih
import mount_device
import observation_orchestrator as orch
import sdr_device


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "almita" / "instrument.json"
    monkeypatch.setenv(ih.INSTRUMENT_FILE_ENV, str(path))
    return path


# ------------------------------------------------------------------ the stored choice
def test_default_is_real_and_unknown_values_fall_back_to_real():
    assert sdr_device.current() == sdr_device.REAL and not sdr_device.is_sim()
    sdr_device.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    for content in ("not json", json.dumps({"device": "FAKE"}), json.dumps(["x"])):
        sdr_device.STATE_PATH.write_text(content)
        assert sdr_device.current() == sdr_device.REAL


def test_set_and_read_back():
    assert sdr_device.set_device("SIM")["simulated"] is True and sdr_device.is_sim()
    assert sdr_device.set_device("REAL")["device"] == "REAL"
    with pytest.raises(ValueError):
        sdr_device.set_device("sim")


def test_sim_ports_never_collide_with_the_forwarders_own():
    assert {sdr_device.sim_port(p) for p in (1234, 7624, 8099)} == {11234, 17624, 18099}


# ------------------------------------------------------------------ where connections go
def test_forwarder_target_follows_the_switch_and_keeps_the_configured_pi(config):
    ih.set_host("192.0.2.7")
    assert fwd.target(1234) == ("192.0.2.7", 1234) and fwd.target(7624) == ("192.0.2.7", 7624)
    sdr_device.set_device("SIM")
    assert fwd.target(1234) == ("127.0.0.1", 11234) and fwd.target(7624) == ("127.0.0.1", 17624)
    assert ih.remote_host() == "192.0.2.7"                                 # instrument.json untouched
    sdr_device.set_device("REAL")
    assert fwd.target(1234) == ("192.0.2.7", 1234)


def test_forwarder_on_sim_needs_no_pi_configured(config):
    assert fwd.target(1234) is None                                        # REAL, no host: refuse as before
    sdr_device.set_device("SIM")
    assert fwd.target(1234) == ("127.0.0.1", 11234)


def test_forwarder_carries_bytes_to_the_simulator_port_on_sim(config, monkeypatch):
    async def scenario():
        async def echo(r, w):
            w.write(b"SIM:" + await r.read(5))
            await w.drain()
            w.close()
        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        sim_port = upstream.sockets[0].getsockname()[1]
        monkeypatch.setattr(sdr_device, "sim_port", lambda p: sim_port)
        sdr_device.set_device("SIM")
        local = await asyncio.start_server(fwd._handler(1234), "127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", local.sockets[0].getsockname()[1])
        w.write(b"hello")
        await w.drain()
        data = await asyncio.wait_for(r.read(100), 3)
        w.close()
        upstream.close()
        local.close()
        return data
    assert asyncio.run(scenario()) == b"SIM:hello"


def test_agent_calls_go_to_the_simulators_agent_on_sim(config, monkeypatch):
    server = agent.Server(("127.0.0.1", 0), agent.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(sdr_device, "SIM_AGENT_PORT", server.server_address[1])
        assert ih._agent_target() is None                                  # REAL, no Pi: local
        sdr_device.set_device("SIM")
        assert ih._agent_target() == ("127.0.0.1", server.server_address[1])
        out = ih.run(["systemctl", "is-active", "rtl_tcp.service"], text=True)
        assert isinstance(out, subprocess.CompletedProcess) and out.args[0] == "systemctl"
        assert ih.agent_health()["ok"] is True
    finally:
        server.shutdown()


# ------------------------------------------------------------------ switching from the web
def _quiet(monkeypatch, busy=None, campaign=None, audio=False):
    import sdr_audio
    monkeypatch.setattr(ops, "busy_reason", lambda resources=("mount", "sdr"): busy)
    monkeypatch.setattr(orch, "get_status", lambda *a, **k: {"orchestrator": {}})
    monkeypatch.setattr(orch, "active_campaign_reason", lambda o: campaign)
    monkeypatch.setattr(sdr_audio, "service_state", lambda: {"active": audio})


def _fake_systemctl(monkeypatch, calls, rc=0):
    def run(*args, timeout=30.0):
        calls.append(args)
        out = "active\n" if args[0] == "is-active" else ""
        return subprocess.CompletedProcess(["systemctl", "--user", *args], rc if args[0] != "is-active" else 0, out, "")
    monkeypatch.setattr(ops, "_sdr_sim_systemctl", run)


def test_sim_starts_the_unit_waits_for_its_ports_and_moves_the_mount(monkeypatch):
    _quiet(monkeypatch)
    calls = []
    _fake_systemctl(monkeypatch, calls)
    monkeypatch.setattr(ops, "_ports_up", lambda ports, **k: [])
    out = ops.set_sdr_device("SIM")
    assert ("start", sdr_device.UNIT) in calls
    assert out["device"] == "SIM" and sdr_device.is_sim() and mount_device.is_simulator()


def test_sim_that_does_not_come_up_is_stopped_and_nothing_switches(monkeypatch):
    _quiet(monkeypatch)
    calls = []
    _fake_systemctl(monkeypatch, calls)
    monkeypatch.setattr(ops, "_ports_up", lambda ports, **k: [11234])
    with pytest.raises(RuntimeError, match="11234"):
        ops.set_sdr_device("SIM")
    assert ("stop", sdr_device.UNIT) in calls
    assert not sdr_device.is_sim() and not mount_device.is_simulator()


def test_real_routes_back_first_then_stops_the_unit_and_leaves_the_mount(monkeypatch):
    _quiet(monkeypatch)
    calls = []
    _fake_systemctl(monkeypatch, calls)
    mount_device.set_device(mount_device.SIMULATOR)
    sdr_device.set_device("SIM")
    out = ops.set_sdr_device("REAL")
    assert out["device"] == "REAL" and ("stop", sdr_device.UNIT) in calls
    assert mount_device.is_simulator()                                     # the operator switches the mount back


@pytest.mark.parametrize("kw,match", [({"busy": "sdr is in use by capture_hi X"}, "in use"),
                                      ({"campaign": "capture.py pid 9"}, "observation is active"),
                                      ({"audio": True}, "AUDIO")])
def test_switch_is_refused_while_anything_uses_the_sdr(monkeypatch, kw, match):
    _quiet(monkeypatch, **kw)
    calls = []
    _fake_systemctl(monkeypatch, calls)
    with pytest.raises(ops.OpsBlocked, match=match):
        ops.set_sdr_device("SIM")
    assert not sdr_device.is_sim() and not [c for c in calls if c[0] in ("start", "stop")]


def test_mount_cannot_go_back_to_the_real_one_while_the_sdr_is_simulated(monkeypatch):
    _quiet(monkeypatch)
    mount_device.set_device(mount_device.SIMULATOR)
    sdr_device.set_device("SIM")
    with pytest.raises(ops.OpsBlocked, match="REAL first"):
        ops.set_mount_device(mount_device.LX200)


def test_ports_up_reports_what_is_closed():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))                                         # bound, never listening
    try:
        assert ops._ports_up([s.getsockname()[1], closed.getsockname()[1]], wait_s=1.0) == [closed.getsockname()[1]]
    finally:
        s.close()
        closed.close()

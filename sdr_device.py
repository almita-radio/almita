"""Which SDR the web drives: the REAL one (rtl_tcp on the capture Pi, default) or the SIMULATED instrument.

Operator, 2026-12-15 (ALMA talk demo, Pi 4 switched off): one header button SDR REAL | SIM. SIM runs, on this
machine, INDI's Telescope Simulator and demo/fake_instrument.py (an rtl_tcp + instrument agent whose sky is the
Parkes GASS survey through the 20 deg beam). Nothing else changes: the notebook forwarder still owns 127.0.0.1:1234
and :7624 and, for every NEW connection, carries them to the simulator's own ports instead of the capture Pi; the
instrument agent calls go to the simulator's agent. ~/.config/almita/instrument.json is never touched, so REAL
gives back exactly the Pi that was configured.

SIM always goes with the mount simulator (the simulated SDR reads where INDI's Telescope Simulator points), and
everything captured then is recorded as simulator data (session_catalog: condition SIMULATOR; never on sky maps).

The choice lives in data/runtime/sdr_device.json. A missing or unreadable file, or an unknown value, means REAL:
the default never depends on a file being present."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

REAL = "REAL"
SIM = "SIM"
CHOICES = (REAL, SIM)
DEFAULT = REAL
STATE_PATH = Path(__file__).resolve().parent / "data" / "runtime" / "sdr_device.json"
UNIT = "almita-sdr-sim.service"

# where the simulator listens on this machine (never the real ports: the forwarder keeps those)
SIM_HOST = "127.0.0.1"
SIM_RTL_TCP_PORT = 11234
SIM_INDI_PORT = 17624
SIM_AGENT_PORT = 18099


def current(path: Optional[Path] = None) -> str:
    try:
        value = json.loads(Path(path or STATE_PATH).read_text(encoding="utf-8")).get("device")
    except (OSError, ValueError, AttributeError):
        return DEFAULT
    return value if value in CHOICES else DEFAULT


def is_sim(path: Optional[Path] = None) -> bool:
    return current(path) == SIM


def sim_port(real_port: int) -> int:
    """The simulator's port standing in for a real instrument port (1234 rtl_tcp, 7624 INDI, 8099 agent)."""
    return {1234: SIM_RTL_TCP_PORT, 7624: SIM_INDI_PORT, 8099: SIM_AGENT_PORT}[int(real_port)]


def describe(path: Optional[Path] = None) -> Dict[str, Any]:
    value = current(path)
    return {"device": value, "simulated": value == SIM, "choices": list(CHOICES), "default": DEFAULT,
            "unit": UNIT, "sim_ports": {"rtl_tcp": SIM_RTL_TCP_PORT, "indi": SIM_INDI_PORT, "agent": SIM_AGENT_PORT}}


def set_device(value: str, path: Optional[Path] = None) -> Dict[str, Any]:
    """Stores the choice (atomic replace). The caller checks nothing is using the SDR or the mount first."""
    if value not in CHOICES:
        raise ValueError(f"SDR device must be one of {list(CHOICES)} (got {value!r})")
    target = Path(path or STATE_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps({"device": value, "set_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
                   encoding="utf-8")
    os.replace(tmp, target)
    return describe(target)

#!/bin/sh
# ALMITA SDR SIM (web header SDR: SIM, 2026-12-15): INDI's Telescope Simulator and the simulated SDR + agent, on THIS
# machine and on their own ports (INDI 17624, rtl_tcp 11234, agent 18099). The notebook forwarder carries the usual
# 127.0.0.1:7624 / :1234 here while sdr_device says SIM. Run by almita-sdr-sim.service; stopping the unit stops both.
# Sky: Parkes GASS (demo/build_gass_sky.py output); without it, the demo container's HI4PI tile model.
set -e
cd "$(dirname "$0")/.."
SKY=gass
[ -f data/reference/hi/gass_south_rows/gass_sky.npz ] || { SKY=hi4pi; echo "no gass_sky.npz yet: HI4PI tile model"; }
indiserver -p 17624 -v indi_simulator_telescope &
sleep 2
# The Telescope Simulator starts at LAT 0 / LONG 0, so its meridian (and its pier-side flips) sat in the middle of the
# demo field: every GOTO across it took ~50 s instead of ~3 s and MONITOR froze (2026-12-17 rehearsal). Give it this
# site from observer_config.json (INDI LONG is 0-360 east). Best effort: the demo still runs if this fails.
SITE=$(.venv/bin/python -c 'import json; o=json.load(open("observer_config.json"))["observer"]; print(o["latitude_deg"], o["longitude_deg"] % 360, o.get("elevation_m", 0))' 2>/dev/null) || SITE=""
SETPROP=$(command -v indi_setprop || echo "$HOME/.local/bin/indi_setprop")
if [ -n "$SITE" ]; then
    set -- $SITE
    "$SETPROP" -p 17624 "Telescope Simulator.CONNECTION.CONNECT=On" || true
    sleep 1
    "$SETPROP" -p 17624 "Telescope Simulator.GEOGRAPHIC_COORD.LAT;LONG;ELEV=$1;$2;$3" \
        && echo "Telescope Simulator site: LAT $1 LONG $2 ELEV $3" \
        || echo "could not set the Telescope Simulator site (still LAT 0 / LONG 0)"
fi
ALMITA_DEMO=1 exec .venv/bin/python demo/fake_instrument.py --sky "$SKY" --rtl-port 11234 --agent-port 18099 \
    --agent-bind 127.0.0.1 --indi-port 17624

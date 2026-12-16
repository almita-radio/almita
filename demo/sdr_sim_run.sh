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
ALMITA_DEMO=1 exec .venv/bin/python demo/fake_instrument.py --sky "$SKY" --rtl-port 11234 --agent-port 18099 \
    --agent-bind 127.0.0.1 --indi-port 17624

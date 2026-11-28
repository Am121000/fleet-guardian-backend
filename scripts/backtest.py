"""Offline backtest: run the simulator in fast-forward through the real engine and score the forecasters.

    cd backend && .venv/bin/python scripts/backtest.py --minutes 90 --horizon 600

Reports (a) risk forecast error vs the "assume no change" baseline, measured only after the 30-minute scoring
window has filled (steady state), and (b) how often overheat alerts came true and how far off the ETA was.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import ForecastConfig, RiskConfig
from app.engine import FleetEngine, normalize
from app.geofence import load_zones
from app.roads import load_roads
from app.simulator import build_fleet
from app.store import accuracy, pair_forecasts, temp_eta_accuracy

ap = argparse.ArgumentParser()
ap.add_argument("--minutes", type=float, default=90)
ap.add_argument("--horizon", type=float, default=600)
ap.add_argument("--vehicles", type=int, default=12)
ap.add_argument("--seed", type=int, default=7)
ap.add_argument("--no-roads", action="store_true", help="use the free random-walk simulator")
ap.add_argument("--warmup", type=float, default=1800, help="seconds to skip before scoring (window fill)")
a = ap.parse_args()

rc, fc = RiskConfig(), ForecastConfig(horizon_s=a.horizon)
net = None if a.no_roads else load_roads()
eng = FleetEngine(rc, load_zones(""), fc, roads=net)
fleet = build_fleet(a.vehicles, a.seed, net)
rows, last_log, T0 = [], {}, 1_800_000_000.0
for sec in range(int(a.minutes * 60)):
    for v in fleet:
        raw = v.step(1.0, 3.0)
        raw["timestamp"] = T0 + sec
        snap, _ = eng.process(normalize(raw))
        if sec - last_log.get(v.id, -1e9) >= fc.log_every_s:
            last_log[v.id] = sec
            f = snap["forecast"]
            rows.append({"device": v.id, "ts": T0 + sec, "risk": snap["riskScore"], "risk_pred": f["risk"]["risk_pred"],
                         "quiet": f["risk"]["risk_if_quiet"],
                         "temp": snap["engineTemperature"], "temp_eta": f["temp"].get("etaCritical_s"),
                         "fuel": snap["fuelLevel"], "fuel_min": (f["fuel"] or {}).get("minutes_left")})
rows.sort(key=lambda r: (r["device"], r["ts"]))
paired = [r for r in pair_forecasts(rows, a.horizon) if r["ts"] - T0 >= a.warmup]
acc = accuracy(paired)
print("Risk forecast (%d-min horizon, after %d-min warm-up): n=%d  model MAE=%s  naive MAE=%s"
      % (a.horizon // 60, a.warmup // 60, acc["n"], acc["mae_model"], acc["mae_naive"]))
if acc["n"]:
    print("  improvement over naive: %.0f%%" % (100 * (1 - acc["mae_model"] / acc["mae_naive"])))
import math
import statistics as st
by = {}
for r in paired:
    by.setdefault((r["device"], r["ts"]), r)
quiet_rows = [dict(r, risk_pred=r["quiet"]) for r in rows]
qp = [r for r in pair_forecasts(quiet_rows, a.horizon) if r["ts"] - T0 >= a.warmup]
q = accuracy(qp)
print("  variant 'decay only' (no new incidents expected): MAE=%s" % q["mae_model"])
print("  bias (actual - forecast): full=%.2f  decay-only=%.2f  naive=%.2f" % (
    st.mean(r["risk"] - r["predicted_for_now"] for r in paired if r["predicted_for_now"] is not None),
    st.mean(r["risk"] - r["predicted_for_now"] for r in qp if r["predicted_for_now"] is not None),
    st.mean(r["risk"] - r["naive_for_now"] for r in paired if r["naive_for_now"] is not None)))
def rmse(rs, key):
    return math.sqrt(st.mean((r["risk"] - r[key]) ** 2 for r in rs if r[key] is not None))
print("  RMSE: full=%.2f  decay-only=%.2f  naive=%.2f" % (rmse(paired, "predicted_for_now"), rmse(qp, "predicted_for_now"), rmse(paired, "naive_for_now")))
oh = temp_eta_accuracy(rows, rc.temp_critical_c)
print("Overheat alerts: n=%d  came true=%s  timing error=%s s" % (oh["n"], oh["hit_rate"], oh["mae_s"]))

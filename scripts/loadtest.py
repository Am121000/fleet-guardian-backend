"""Scale test: pipeline throughput as the fleet grows.

    cd backend && .venv/bin/python scripts/loadtest.py --sizes 100,1000,5000,10000 --seconds 30 --workers 1
    .venv/bin/python scripts/loadtest.py --sizes 10000 --workers 4        # partitioned across 4 processes

Each vehicle reports once per simulated second. Prints one row per fleet size; --out appends JSON lines (the dashboard
reads that file). See app/scale.py for exactly what is and is not measured.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app.scale import run_sizes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="100,1000,5000,10000")
    ap.add_argument("--seconds", type=int, default=30, help="simulated seconds per size")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="", help="append each result as a JSON line to this file")
    a = ap.parse_args()
    sizes = [int(x) for x in a.sizes.split(",") if x.strip()]
    print("%8s %7s %10s %12s %9s %9s %9s %10s %9s" % ("vehicles", "workers", "events", "events/s", "us/event", "p50 us", "p99 us", "x realtime", "KB/veh"))

    def show(r):
        print("%8d %7d %10d %12d %9.1f %9s %9s %10.2f %9.1f" % (r["vehicles"], r["workers"], r["events"], r["events_per_s"],
              r["us_per_event"], r["p50_us"], r["p99_us"], r["realtime_factor"], r["kb_per_vehicle"]), flush=True)
        if a.out:
            with open(a.out, "a") as fh:
                fh.write(json.dumps(r) + "\n")

    res = run_sizes(sizes, a.seconds, a.workers, a.seed, show)
    eps = [r["events_per_s"] for r in res]
    if len(eps) > 1:
        print("\nthroughput spread across fleet sizes: min %d, max %d events/s (%.0f%% below the best)"
              % (min(eps), max(eps), 100 * (1 - min(eps) / max(eps))))


if __name__ == "__main__":
    main()

"""Load test for the fleet pipeline: how many events per second can it process as the fleet grows?

What is measured: validate -> road match -> geofence -> detectors -> risk -> forecast state -> batched store writes, per event,
with the vehicle simulator's own cost excluded. What is NOT measured: Kafka transport, HTTP/WebSocket and the browser.

Scaling out: vehicles are partitioned across worker processes by index, the same way Kafka partitions a topic by key
(each worker owns its vehicles' state), so throughput can grow with workers. Per-event cost does not depend on fleet size.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import resource
import sys
import time
from typing import Dict, List

from .config import ForecastConfig, RiskConfig
from .engine import FleetEngine, normalize
from .geofence import load_zones
from .roads import load_roads
from .simulator import build_fleet
from .store import Store

T0 = 1_800_000_000.0


def _rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / (1024 * 1024) if sys.platform == "darwin" else r / 1024


def _worker(args) -> dict:
    part, nparts, n, seconds, seed = args
    net = load_roads()
    engine = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(forecast_refresh_s=10.0), roads=net)
    store = Store(":memory:", telemetry_every_s=5.0, forecast_every_s=10.0)
    fleet = build_fleet(n, seed, net, indices=[i for i in range(n) if i % nparts == part])
    perf = time.perf_counter
    events = incidents = 0
    busy = 0.0
    lat: List[float] = []
    for sec in range(seconds):
        batch = []
        for v in fleet:                                   # simulator cost: not timed
            raw = v.step(1.0, 3.0)
            raw["timestamp"] = T0 + sec
            batch.append(raw)
        t_batch = perf()
        for k, raw in enumerate(batch):
            a = perf()
            ev = normalize(raw)
            veh, inc = engine.process(ev)
            store.buffer_telemetry(ev, veh["riskScore"])
            fc = veh["forecast"]
            if fc:
                store.buffer_forecast(ev["deviceId"], ev["ts"], veh["riskScore"], fc["risk"]["risk_pred"], ev["temp"],
                                      fc["temp"].get("etaCritical_s"), ev["fuel"], (fc["fuel"] or {}).get("minutes_left"))
            for i in inc:
                if i["severity"] != "info":
                    store.add_incident(i)
                    incidents += 1
            b = perf()
            if k % 8 == 0:
                lat.append(b - a)
        store.flush()
        busy += perf() - t_batch
        events += len(batch)
    return {"events": events, "busy_s": busy, "lat": lat, "rss_mb": _rss_mb(), "incidents": incidents,
            "vehicles": len(fleet)}


def run_size(n: int, seconds: int = 30, workers: int = 1, seed: int = 7) -> dict:
    """Run the pipeline for `n` vehicles reporting once per simulated second, for `seconds` simulated seconds."""
    workers = max(1, min(workers, n))
    jobs = [(p, workers, n, seconds, seed) for p in range(workers)]
    wall0 = time.perf_counter()
    if workers == 1:
        outs = [_worker(jobs[0])]
    else:
        with mp.get_context("spawn").Pool(workers) as pool:
            outs = pool.map(_worker, jobs)
    wall = time.perf_counter() - wall0
    events = sum(o["events"] for o in outs)
    busy = max(o["busy_s"] for o in outs)                 # workers run concurrently
    lat = sorted(x for o in outs for x in o["lat"])
    rss = sum(o["rss_mb"] for o in outs)
    eps = events / busy if busy else 0.0
    pct = lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))] * 1e6, 1) if lat else None
    return {
        "vehicles": n, "workers": workers, "sim_seconds": seconds, "events": events,
        "events_per_s": round(eps), "us_per_event": round(busy / events * 1e6 * workers, 1) if events else None,
        "p50_us": pct(0.50), "p99_us": pct(0.99), "incidents": sum(o["incidents"] for o in outs),
        "realtime_factor": round(eps / n, 2),             # >1 means faster than the fleet generates data at 1 Hz
        "rss_mb": round(rss), "kb_per_vehicle": round(rss * 1024 / n, 1), "wall_s": round(wall, 1),
    }


def run_sizes(sizes: List[int], seconds: int, workers: int, seed: int = 7, on_result=None) -> List[dict]:
    out = []
    for n in sizes:
        r = run_size(n, seconds, workers, seed)
        out.append(r)
        if on_result:
            on_result(r)
    return out

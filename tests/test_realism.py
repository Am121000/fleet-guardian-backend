"""Speeding must be sustained and clearly over the limit before it counts, like in real telematics products."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import RiskConfig
from app.engine import FleetEngine, normalize
from app.geofence import load_zones

BASE = 1_800_000_000.0
HOME = (12.930, 77.620)


def run(speeds, tol=4.0, min_s=5.0):
    eng = FleetEngine(RiskConfig(overspeed_tolerance_kmh=tol, overspeed_min_s=min_s, speed_limit_kmh=50), load_zones(""))
    out = []
    for t, sp in enumerate(speeds):
        ev = normalize({"deviceId": "V", "timestamp": BASE + t, "latitude": HOME[0] + t * 1e-5, "longitude": HOME[1],
                        "speed": sp, "fuelLevel": 50, "engineTemperature": 90, "ignition": True})
        out += [i for i in eng.process(ev)[1] if i["type"] == "overspeed"]
    return out


def test_marginal_speeding_is_ignored():
    assert run([52] * 60) == []                       # 2 km/h over for a minute: within tolerance


def test_momentary_speeding_is_ignored():
    assert run([40] * 5 + [70] * 3 + [40] * 10) == []  # 3 s over the limit: too short to count


def test_sustained_speeding_is_one_incident():
    inc = run([40] * 5 + [68] * 12 + [40] * 5)
    assert len(inc) == 1 and inc[0]["detail"]["speed"] >= 68


def test_interrupted_speeding_restarts_the_clock():
    assert run([40] * 3 + [66] * 3 + [45] * 2 + [66] * 3 + [40] * 3) == []

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.config import RiskConfig
from app.engine import FleetEngine, ValidationError, normalize
from app.geofence import load_zones

BASE = 1_800_000_000.0
IN_OPS = (12.930, 77.620)
SCHOOL = (12.9763, 77.5929)
FAR = (13.2, 77.9)


def mk(t, speed=40, temp=90, pos=IN_OPS, dev="V1"):
    return normalize({"deviceId": dev, "timestamp": BASE + t, "latitude": pos[0], "longitude": pos[1],
                      "speed": speed, "engineTemperature": temp, "ignition": True})


def eng():
    return FleetEngine(RiskConfig(), load_zones(""))


def test_normalize_rejects_bad_input():
    with pytest.raises(ValidationError):
        normalize({"deviceId": "x", "latitude": 1})
    with pytest.raises(ValidationError):
        normalize({"deviceId": "x", "latitude": 99, "longitude": 0, "speed": 1})


def test_overspeed_is_one_incident_per_episode():
    e = eng()
    total = []
    for t in range(0, 10):
        _, inc = e.process(mk(t, speed=95))
        total += inc
    assert [i["type"] for i in total if i["type"] == "overspeed"] == ["overspeed"]
    v, _ = e.process(mk(11, speed=60))          # episode ends
    e.process(mk(12, speed=95))                  # new episode
    assert sum(1 for ep in e.vehicles["V1"].episodes if ep["type"] == "overspeed") == 2


def test_overspeed_escalates_once():
    e = eng()
    _, a = e.process(mk(0, speed=85))
    _, b = e.process(mk(1, speed=115))
    _, c = e.process(mk(2, speed=118))
    assert a[0]["severity"] == "warning"
    assert b[0]["severity"] == "critical" and b[0]["detail"].get("escalation")
    assert c == []


def test_engine_temp_levels_and_dedupe():
    e = eng()
    _, a = e.process(mk(0, temp=101))
    _, b = e.process(mk(1, temp=102))
    _, c = e.process(mk(2, temp=112))
    assert [i["severity"] for i in a] == ["warning"] and b == []
    assert [i["severity"] for i in c] == ["critical"]
    assert sum(1 for ep in e.vehicles["V1"].episodes if ep["type"] == "engine_temp") == 1


def test_geofence_restricted_enter_and_exit():
    e = eng()
    e.process(mk(0))
    _, enter = e.process(mk(1, pos=SCHOOL))
    kinds = {(i["type"], i["severity"]) for i in enter}
    assert ("geofence", "critical") in kinds
    _, again = e.process(mk(2, pos=SCHOOL))
    assert again == []                            # no repeat while inside
    _, leave = e.process(mk(3))
    assert all(i["type"] == "geofence_info" for i in leave)


def test_leaving_allowed_area_is_violation():
    e = eng()
    e.process(mk(0))
    _, inc = e.process(mk(1, pos=FAR))
    assert any(i["type"] == "geofence" and i["severity"] == "warning" for i in inc)


def test_harsh_braking_with_cooldown():
    e = eng()
    e.process(mk(0, speed=70))
    _, a = e.process(mk(1, speed=30))             # 40 km/h in 1s
    _, b = e.process(mk(2, speed=70))
    _, c = e.process(mk(3, speed=30))             # inside 10s cooldown
    assert [i["type"] for i in a] == ["harsh_braking"]
    assert c == []


def test_score_is_explainable_capped_and_not_double_counted():
    e = eng()
    for t in range(0, 40):
        v, _ = e.process(mk(t, speed=100))        # one long overspeed episode
    ov = [p for p in v["explanation"] if p["signal"] == "overspeed"]
    assert len(ov) == 1 and ov[0]["points"] <= 20  # single episode cannot exceed per-episode max
    assert v["riskScore"] == sum(p["points"] for p in v["explanation"])
    assert 0 <= v["riskScore"] <= 100


def test_score_decays_after_window():
    e = eng()
    e.process(mk(0, speed=100))
    v, _ = e.process(mk(1, speed=40))
    assert v["riskScore"] > 0
    v, _ = e.process(mk(2 + e.cfg.window_s + 5, speed=40))
    assert v["riskScore"] == 0


def test_repeat_bonus():
    e = eng()
    t = 0
    for _ in range(4):
        e.process(mk(t, speed=95)); t += 1
        e.process(mk(t, speed=50)); t += 1
    v, _ = e.process(mk(t, speed=50))
    assert any(p["signal"] == "repeat_incidents" for p in v["explanation"])


def test_out_of_order_ignored():
    e = eng()
    e.process(mk(10))
    with pytest.raises(ValidationError):
        e.process(mk(5))

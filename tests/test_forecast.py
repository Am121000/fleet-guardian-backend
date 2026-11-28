import math
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import ForecastConfig, RiskConfig, Settings
from app.engine import FleetEngine, normalize
from app.geofence import load_zones
from app.main import create_app
from app.store import accuracy, pair_forecasts

BASE = 1_800_000_000.0
HOME = (12.930, 77.620)


def ev(t, temp=90.0, fuel=60.0, speed=40.0, lat=HOME[0], lon=HOME[1], dev="V1"):
    return normalize({"deviceId": dev, "timestamp": BASE + t, "latitude": lat, "longitude": lon, "speed": speed,
                      "engineTemperature": temp, "fuelLevel": fuel, "ignition": True})


def engine(horizon=600.0):
    return FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(horizon_s=horizon))


def test_overheat_eta_from_rising_trend():
    e, rng = engine(), random.Random(1)
    snap = None
    for t in range(0, 80):
        snap, _ = e.process(ev(t, temp=90 + 0.1 * t + rng.uniform(-0.3, 0.3)))
    tf = snap["forecast"]["temp"]
    assert tf["state"] == "overheating_soon"
    true_eta = (110 - (90 + 0.1 * 79)) / 0.1                       # about 120 s
    assert abs(tf["etaCritical_s"] - true_eta) < 0.25 * true_eta
    assert "Will reach 110" in tf["message"]
    assert snap["forecast"]["risk"]["risk_pred"] > snap["forecast"]["risk"]["risk_now"]   # overheating adds forecast risk


def test_stable_noisy_temperature_is_not_flagged():
    e, rng = engine(), random.Random(2)
    for t in range(0, 120):
        snap, _ = e.process(ev(t, temp=90 + rng.uniform(-2, 2)))
    assert snap["forecast"]["temp"]["state"] == "stable"


def test_already_critical_and_cooling():
    e = engine()
    for t in range(0, 40):
        snap, _ = e.process(ev(t, temp=115))
    assert snap["forecast"]["temp"]["state"] == "critical"
    e = engine()
    for t in range(0, 60):
        snap, _ = e.process(ev(t, temp=100 - 0.1 * t))
    assert snap["forecast"]["temp"]["state"] == "cooling"


def test_fuel_range_minutes_and_refuel_station():
    e = engine()
    lat = 12.9755                                   # near the MG Road station, moving north-east
    for t in range(0, 120):
        snap, _ = e.process(ev(t, fuel=20 - 0.02 * t, speed=50, lat=lat + t * 0.0001, lon=77.6070 + t * 0.0001))
    f = snap["forecast"]["fuel"]
    assert abs(f["burn_pct_per_min"] - 1.2) < 0.1
    assert abs(f["minutes_left"] - (17.6 / 1.2)) < 2
    assert f["range_km"] is not None and f["burn_pct_per_km"] > 0
    assert f["urgency"] in ("soon", "now") and f["station"] and "Refuel at" in f["message"]


def test_healthy_fuel_has_no_alert():
    e = engine()
    for t in range(0, 90):
        snap, _ = e.process(ev(t, fuel=90 - 0.005 * t, lat=HOME[0] + t * 0.0001))
    assert snap["forecast"]["fuel"]["urgency"] == "ok"


def test_risk_forecast_decays_when_incidents_age_out():
    e = engine()                                    # 10 min horizon, 30 min scoring window
    e.process(ev(0, speed=100))
    e.process(ev(1, speed=40))
    for t in range(100, 1700, 100):                 # quiet driving; the old incident is about to leave the window
        snap, _ = e.process(ev(t, speed=40))
    r = snap["forecast"]["risk"]
    assert r["risk_now"] > 10 and r["trend"] == "falling" and r["risk_pred"] < r["risk_now"]
    assert any("age out" in d for d in r["drivers"])


def test_single_fresh_incident_does_not_explode_forecast():
    e = engine()
    e.process(ev(0, speed=40))
    snap, _ = e.process(ev(1, speed=95))            # one overspeed seconds after first sighting
    r = snap["forecast"]["risk"]
    assert r["risk_pred"] - r["risk_now"] < 25


def test_risk_forecast_rises_for_repeat_offender():
    e = engine()
    t = 0
    snap = None
    for _ in range(2):                              # two overspeed episodes: room left under the signal cap
        for _ in range(20):
            snap, _i = e.process(ev(t, speed=95)); t += 1
        for _ in range(40):
            snap, _i = e.process(ev(t, speed=50)); t += 1
    r = snap["forecast"]["risk"]
    assert r["risk_pred"] > r["risk_now"] and r["trend"] == "rising"
    assert any("Speeding" in d for d in r["drivers"])


def _rows(pred_offset):
    rows = []
    for k in range(0, 60):
        t = BASE + k * 10
        risk = 30 + k          # actual risk climbs 1 point per 10 s
        rows.append({"device": "V1", "ts": t, "risk": risk, "risk_pred": risk + 10 + pred_offset})
    return rows


def test_pairing_and_accuracy_beat_naive_baseline():
    paired = pair_forecasts(_rows(pred_offset=0), horizon_s=100)
    acc = accuracy(paired)
    assert acc["n"] == 50
    # prediction made 100 s earlier said "+10", truth rose by 10 -> perfect; naive "no change" is off by 10
    assert acc["mae_model"] == 0 and acc["mae_naive"] == 10
    assert accuracy(pair_forecasts([], 100))["n"] == 0


def test_api_timeline_replay_history_accuracy(tmp_path):
    s = Settings(source="http", db_path=str(tmp_path / "t.db"), forecast=ForecastConfig(horizon_s=20), roads_file="none",
                 telemetry_store_every_s=0.0)
    with TestClient(create_app(s)) as c:
        events = [{"deviceId": "VH-9", "timestamp": "2026-11-28T10:%02d:%02dZ" % (t // 60, t % 60),
                   "latitude": HOME[0] + t * 1e-5, "longitude": HOME[1], "speed": 40 + (t % 7) * 10,
                   "fuelLevel": 50, "engineTemperature": 90, "ignition": True} for t in range(0, 120)]
        assert c.post("/api/ingest", json=events).json()["accepted"] == 120
        tl = c.get("/api/timeline").json()
        assert tl["end"] - tl["start"] == 119 and tl["horizon_s"] == 20
        mid = tl["start"] + 60
        rp = c.get("/api/replay", params={"ts": mid}).json()
        assert len(rp["vehicles"]) == 1 and rp["vehicles"][0]["replay"] is True
        assert abs(rp["vehicles"][0]["ts"] - mid) <= 1 and rp["vehicles"][0]["logged"] is not None
        h = c.get("/api/vehicles/VH-9/history").json()
        assert h["series"] and "predicted_for_now" in h["series"][-1]
        a = c.get("/api/accuracy").json()
        assert a["n"] > 0 and a["mae_model"] is not None
        assert c.get("/api/stations").json()[0]["name"]
        v = c.get("/api/vehicles/VH-9").json()
        assert set(v["forecast"]) == {"risk", "temp", "fuel"}


def test_partial_pooling_tempers_a_noisy_vehicle_rate():
    def run(pool):
        e = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(pool_strength=pool))
        t = 0
        for dev in ("QUIET1", "QUIET2", "QUIET3"):
            for k in range(0, 5):
                e.process(ev(k, speed=40, dev=dev, lat=HOME[0] + k * 1e-4))
        for _ in range(2):                          # one vehicle has two overspeed episodes
            for _k in range(20):
                snap, _i = e.process(ev(t, speed=95, dev="HOT")); t += 1
            for _k in range(40):
                snap, _i = e.process(ev(t, speed=50, dev="HOT")); t += 1
        return snap["forecast"]["risk"]["risk_pred"] - snap["forecast"]["risk"]["risk_now"]
    assert run(pool=6.0) < run(pool=0.0)            # pooling shrinks the extrapolated increase


def test_overheat_accuracy_metric():
    from app.store import temp_eta_accuracy
    rows = [{"device": "V", "ts": BASE + k * 10, "temp": 100 + k, "temp_eta": max(0, (110 - (100 + k)) * 10)} for k in range(0, 12)]
    acc = temp_eta_accuracy(rows)
    assert acc["n"] > 0 and acc["hit_rate"] == 1.0 and acc["mae_s"] < 15

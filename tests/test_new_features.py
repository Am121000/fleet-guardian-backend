"""Condense-schema adapter, city events, maintenance prediction, trip replay, report, CORS and API token."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import Settings
from app.engine import ValidationError, normalize
from app.main import create_app
from app.maintenance import MaintTracker

import pytest

SAMPLE = {  # shape of the Condense fleet-telemetry sample
    "schema_version": "1.0", "event_type": "fleet_telemetry", "asset_id": "TRUCK_004", "asset_type": "heavy_vehicle",
    "device_id": "TCU_004", "make_model": "Tata Signa 4825", "timestamp": "2026-11-28T10:51:24.786Z",
    "speed_kmh": 75.07, "heading_deg": 138.64, "altitude_m": 912.4, "engine_rpm": 1932, "engine_temp_c": 93.27,
    "coolant_temp_c": 88.36, "throttle_position_pct": 34.69, "fuel_level_pct": 41.96, "fuel_consumption_lph": 8.75,
    "odometer_km": 100759.171, "trip_distance_km": 125.669, "ignition_on": True, "battery_voltage": 13.93,
    "ambient_temp_c": 31.5, "tyre_pressure_front_psi": 98.12, "tyre_pressure_rear_psi": 102.17,
    "gps": {"latitude": 18.522154, "longitude": 73.861381, "accuracy_m": 2.99},
}


def client(tmp_path, **kw):
    kw.setdefault("telemetry_store_every_s", 0.0)
    s = Settings(source="http", db_path=str(tmp_path / "t.db"), roads_file="none", **kw)
    return TestClient(create_app(s))


def tel(dev, t, speed, lat=12.93, lon=77.62, base=None, **extra):
    base = time.time() - 600 if base is None else base
    return {"event_type": "fleet_telemetry", "asset_id": dev, "timestamp": base + t, "speed_kmh": speed,
            "engine_temp_c": 90, "fuel_level_pct": 60, "ignition_on": True, "gps": {"latitude": lat, "longitude": lon}, **extra}


# ---- adapter ------------------------------------------------------------------------------------------
def test_condense_schema_is_normalised():
    ev = normalize(SAMPLE)
    assert ev["deviceId"] == "TRUCK_004" and ev["speed"] == 75.07 and ev["temp"] == 93.27 and ev["fuel"] == 41.96
    assert ev["lat"] == 18.522154 and ev["lon"] == 73.861381 and ev["ignition"] is True
    assert ev["battery"] == 13.93 and ev["tyre_f"] == 98.12 and ev["coolant"] == 88.36 and ev["model"] == "Tata Signa 4825"
    assert abs(ev["ts"] - 1795863084.786) < 1.0


def test_condense_schema_rejects_bad_gps():
    with pytest.raises(ValidationError):
        normalize({**SAMPLE, "gps": {"latitude": 99, "longitude": 0}})
    with pytest.raises(ValidationError):
        normalize({**SAMPLE, "gps": {}})


def test_legacy_schema_still_works():
    ev = normalize({"deviceId": "V", "latitude": 1, "longitude": 2, "speed": 3, "fuelLevel": 4, "engineTemperature": 5})
    assert ev["deviceId"] == "V" and ev["temp"] == 5.0 and ev["battery"] is None


# ---- events -------------------------------------------------------------------------------------------
def event(eid, start_in_min, dur_min=180, lat=12.9788, lon=77.5996, radius=600):
    now = time.time()
    return {"event_type": "city_event", "event_id": eid, "name": "Match " + eid, "category": "stadium", "venue": "Stadium",
            "lat": lat, "lon": lon, "radius_m": radius, "start": now + start_in_min * 60, "end": now + (start_in_min + dur_min) * 60,
            "expected_attendance": 30000, "impact": "high", "synthetic": True}


def test_events_ingest_status_and_congestion(tmp_path):
    with client(tmp_path) as c:
        msgs = [event("a", -10), event("b", 8), {"event_type": "city_event", "event_id": "bad"}]
        r = c.post("/api/ingest", json=msgs).json()
        assert r == {"accepted": 2, "rejected": 1}
        # 3 slow vehicles at the venue, 5 fast ones elsewhere
        for i in range(3):
            c.post("/api/ingest", json=tel("NEAR-%d" % i, 0, 8, 12.9790 + i * 1e-4, 77.5998, base=time.time() - 3))
        for i in range(5):
            c.post("/api/ingest", json=tel("FAR-%d" % i, 0, 45, 12.93, 77.62 + i * 1e-3, base=time.time() - 3))
        evs = {e["id"]: e for e in c.get("/api/events").json()}
        assert evs["a"]["status"] == "active" and evs["b"]["status"] == "upcoming"
        assert evs["a"]["vehiclesNear"] == 3 and evs["a"]["congestion"] > 0.6
        assert "slowdown" in evs["a"]["advice"].lower()
        assert 7 < evs["b"]["minutesToStart"] < 9
        v = c.get("/api/vehicles/NEAR-0").json()
        assert v["eventsNear"] == ["Match a"]
        assert c.get("/api/vehicles/FAR-0").json()["eventsNear"] == []
        assert c.get("/api/health").json()["events"] == 2


def test_event_upsert_by_id(tmp_path):
    with client(tmp_path) as c:
        c.post("/api/ingest", json=[event("a", -1), event("a", -1)])
        assert len(c.get("/api/events").json()) == 1


def test_unknown_event_type_rejected(tmp_path):
    with client(tmp_path) as c:
        assert c.post("/api/ingest", json={"event_type": "mystery"}).json()["rejected"] == 1


# ---- maintenance --------------------------------------------------------------------------------------
def feed(tracker, secs, start=0, **fn):
    for t in range(start, start + secs):
        ev = {"ts": 1_000_000.0 + t, "speed": 40.0, "temp": 90.0, "ignition": True,
              "tyre_f": 34.0, "tyre_r": 34.0, "battery": 13.9, "coolant": 86.0}
        for k, f in fn.items():
            ev[k] = f(t)
        tracker.update(ev, 0)


def test_healthy_vehicle_has_no_findings():
    m = MaintTracker()
    feed(m, 600)
    r = m.report()
    assert r["status"] == "ok" and r["findings"] == [] and r["priority"] == 0


def test_tyre_leak_is_flagged_with_eta():
    m = MaintTracker()
    feed(m, 120)                                             # baseline
    feed(m, 120, start=120, tyre_f=lambda t: 34.0 - 0.02 * (t - 120))   # slow leak starts
    r = m.report()
    f = [x for x in r["findings"] if x["component"] == "Front tyre"]
    assert f and r["status"] in ("watch", "service_soon")
    assert f[0]["etaMin"] is not None
    feed(m, 240, start=240, tyre_f=lambda t: 31.6 - 0.02 * (t - 240))   # keeps leaking
    r = m.report()
    assert r["status"] in ("service_soon", "urgent") and "tyre" in r["findings"][0]["component"].lower()
    assert not [x for x in r["findings"] if x["component"] == "Rear tyre"]


def test_battery_decline_and_low_voltage():
    m = MaintTracker()
    feed(m, 400, battery=lambda t: 13.9 - 0.0012 * t)
    r = m.report()
    b = [x for x in r["findings"] if x["component"] == "Battery"]
    assert b and b[0]["severity"] == "watch" and b[0]["etaMin"] is not None
    m2 = MaintTracker()
    feed(m2, 100, battery=lambda t: 11.4)
    assert m2.report()["status"] == "urgent"


def test_engine_temperature_drift():
    m = MaintTracker()
    feed(m, 150)
    feed(m, 1500, start=150, temp=lambda t: 90.0 + 0.01 * (t - 150))
    r = m.report()
    c = [x for x in r["findings"] if x["component"] == "Cooling system"]
    assert c and c[0]["severity"] in ("service_soon", "urgent")


def test_maintenance_endpoint(tmp_path):
    with client(tmp_path) as c:
        evs = [tel("VH-1", t, 40, tyre_pressure_front_psi=34.0 - 0.02 * max(0, t - 70), tyre_pressure_rear_psi=34.0,
                   lat=12.93 + t * 1e-5) for t in range(0, 330)]
        assert c.post("/api/ingest", json=evs).json()["accepted"] == 330
        r = c.get("/api/maintenance").json()
        assert r["count"] == 1 and r["vehicles"][0]["deviceId"] == "VH-1"
        assert c.get("/api/vehicles/VH-1").json()["maintenance"]["status"] != "ok"


# ---- trip replay and report ---------------------------------------------------------------------------
def test_trip_endpoint(tmp_path):
    with client(tmp_path) as c:
        evs = [tel("VH-7", t, 30 if t < 20 else 110, lat=12.93 + t * 1e-4) for t in range(0, 40)]
        c.post("/api/ingest", json=evs)
        r = c.get("/api/drivers/VH-7/trip", params={"minutes": 30}).json()
        assert len(r["points"]) == 40 and r["stats"]["distanceKm"] > 0.3 and r["stats"]["maxSpeed"] == 110
        assert any(i["type"] == "overspeed" for i in r["incidents"]) and r["driver"]
        assert c.get("/api/drivers/NOPE/trip").status_code == 404


def test_report_json_and_html(tmp_path):
    with client(tmp_path) as c:
        c.post("/api/ingest", json=[tel("VH-1", t, 110 if t > 3 else 30) for t in range(10)] + [event("a", -5)])
        j = c.get("/api/report").json()
        assert j["summary"]["totalVehicles"] == 1 and j["events"] and "needMaintenance" in j and "needFuel" in j
        h = c.get("/api/report.html")
        assert h.status_code == 200 and "Fleet Guardian report" in h.text and "Match a" in h.text


# ---- cors and token -----------------------------------------------------------------------------------
def test_cors_allows_configured_origin(tmp_path):
    with client(tmp_path, cors_origins="https://app.example.com") as c:
        r = c.get("/api/health", headers={"Origin": "https://app.example.com"})
        assert r.headers["access-control-allow-origin"] == "https://app.example.com"
        r = c.get("/api/health", headers={"Origin": "https://evil.example.com"})
        assert "access-control-allow-origin" not in r.headers


def test_api_token_protects_writes(tmp_path):
    spec = {"name": "Z", "kind": "restricted", "shape": "circle", "center": [12.9, 77.6], "radius_m": 300}
    with client(tmp_path, api_token="t0k") as c:
        assert c.post("/api/zones", json=spec).status_code == 401
        assert c.post("/api/zones", json=spec, headers={"Authorization": "Bearer t0k"}).status_code == 200
        assert c.get("/api/zones").status_code == 200

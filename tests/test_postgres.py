"""Runs only when TEST_DATABASE_URL points at a disposable Postgres (e.g. a local one or a Neon test branch)."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="set TEST_DATABASE_URL to run the Postgres tests")

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.store import Store


def clean():
    s = Store(URL)
    for t in ("telemetry", "incidents", "forecast_log", "custom_zones"):
        s.db.x("DELETE FROM " + t)
    return s


def test_store_roundtrip_on_postgres():
    s = clean()
    assert s.backend == "postgres"
    now = time.time()
    iid = s.add_incident({"deviceId": "V1", "ts": now, "type": "overspeed", "severity": "critical", "title": "t",
                          "detail": {"speed": 99}, "lat": 12.9, "lon": 77.6, "score_after": 30})
    assert isinstance(iid, int) and iid > 0
    got = s.incidents(device="V1")
    assert len(got) == 1 and got[0]["detail"] == {"speed": 99} and got[0]["severity"] == "critical"
    assert s.critical_devices(now - 10) == 1 and s.count_by_type(now - 10) == {"overspeed": {"critical": 1}}
    for i in range(5):
        s.buffer_telemetry({"deviceId": "V1", "ts": now + i, "lat": 12.9 + i * 1e-4, "lon": 77.6, "speed": 10.0 + i, "temp": 90.0,
                            "fuel": 50.0, "ignition": True}, 5.0)
    s.flush()
    assert len(s.trip("V1", now - 1)) == 5 and len(s.trail("V1")) == 5
    assert s.timeline()["end"] - s.timeline()["start"] == 4
    z = {"id": "zone-1", "name": "Z", "kind": "restricted", "custom": True, "shape": "circle", "center": [1, 2], "radius_m": 100}
    s.add_zone(z); s.add_zone({**z, "name": "Z2"})                      # upsert
    assert [x["name"] for x in s.list_zones()] == ["Z2"]
    assert s.delete_zone("zone-1") and s.list_zones() == []


def test_api_on_postgres():
    clean()
    st = Settings(source="http", database_url=URL, roads_file="none", telemetry_store_every_s=0.0)
    base = time.time() - 30
    evs = [{"event_type": "fleet_telemetry", "asset_id": "VH-1", "timestamp": base + t, "speed_kmh": 30 if t < 10 else 110,
            "engine_temp_c": 90, "fuel_level_pct": 50, "ignition_on": True, "gps": {"latitude": 12.93 + t * 1e-4, "longitude": 77.62}}
           for t in range(25)]
    with TestClient(create_app(st)) as c:
        assert c.post("/api/ingest", json=evs).json()["accepted"] == 25
        assert c.get("/api/health").json()["database"] == "postgres"
        t = c.get("/api/drivers/VH-1/trip").json()
        assert len(t["points"]) == 25 and any(i["type"] == "overspeed" for i in t["incidents"])
        assert c.get("/api/report").status_code == 200

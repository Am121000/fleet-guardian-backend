import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def client(tmp_path):
    s = Settings(source="http", db_path=str(tmp_path / "t.db"), roads_file="none", telemetry_store_every_s=0.0)
    return TestClient(create_app(s))


def ev(i, speed, lat=12.930, lon=77.620, dev="VH-1"):
    return {"deviceId": dev, "timestamp": "2026-11-28T10:00:%02dZ" % i, "latitude": lat, "longitude": lon,
            "speed": speed, "fuelLevel": 50, "engineTemperature": 90, "ignition": True}


def test_ingest_and_query(tmp_path):
    with client(tmp_path) as c:
        r = c.post("/api/ingest", json=[ev(0, 40), ev(1, 100), ev(2, 101)])
        assert r.json() == {"accepted": 3, "rejected": 0}
        assert c.post("/api/ingest", json={"bad": 1}).json()["rejected"] == 1
        inc = c.get("/api/incidents", params={"type": "overspeed"}).json()
        assert len(inc) == 1 and inc[0]["severity"] == "warning"
        v = c.get("/api/vehicles/VH-1").json()
        assert v["riskScore"] > 0 and v["explanation"] and len(v["trail"]) == 3
        s = c.get("/api/summary").json()
        assert s["totalVehicles"] == 1 and s["rejected"] == 1
        assert c.get("/api/vehicles/NOPE").status_code == 404


def test_websocket_stream(tmp_path):
    with client(tmp_path) as c:
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json()["type"] == "zones"
            c.post("/api/ingest", json=ev(0, 120))
            types = {ws.receive_json()["type"], ws.receive_json()["type"]}
            assert types == {"vehicle", "incident"}


def test_ingest_token(tmp_path):
    s = Settings(source="http", db_path=str(tmp_path / "t.db"), ingest_token="secret", roads_file="none")
    with TestClient(create_app(s)) as c:
        assert c.post("/api/ingest", json=ev(0, 40)).status_code == 401
        assert c.post("/api/ingest", json=ev(0, 40), headers={"Authorization": "Bearer secret"}).status_code == 200


def test_works_under_a_url_prefix_and_without_it(tmp_path):
    from app.prefix import StripPrefix
    s = Settings(source="http", db_path=str(tmp_path / "p.db"), roads_file="none", telemetry_store_every_s=0.0)
    with TestClient(StripPrefix(create_app(s), "/condense/abc/")) as c:
        assert c.get("/condense/abc/api/health").json()["status"] == "ok"      # ingress did not strip the prefix
        assert c.get("/api/health").json()["status"] == "ok"                    # ingress did strip it
        assert c.post("/condense/abc/api/ingest", json=ev(0, 40)).json()["accepted"] == 1
        with c.websocket_connect("/condense/abc/ws") as ws:
            assert ws.receive_json()["type"] == "snapshot"

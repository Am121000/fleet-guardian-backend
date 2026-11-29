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


def test_other_assets_are_kept_out_of_the_cab_fleet(tmp_path):
    truck = {"event_type": "fleet_telemetry", "asset_id": "TRUCK_001", "asset_type": "heavy_vehicle",
             "make_model": "Tata Signa", "timestamp": "2026-11-28T10:00:00Z", "speed_kmh": 62, "fleet_segment": "other_asset",
             "gps": {"latitude": 9.95, "longitude": 76.3}, "geo": {"nearest_city": "Kochi", "state": "Kerala",
             "in_service_area": False}, "flags": ["low_fuel"], "driver": "Driver 1"}
    with client(tmp_path) as c:
        r = c.post("/api/ingest", json=[truck, ev(0, 40), {**truck, "asset_id": ""}])
        assert r.json() == {"accepted": 2, "rejected": 1}
        o = c.get("/api/assets/other").json()
        assert o["count"] == 1 and o["items"][0]["nearestCity"] == "Kochi" and o["items"][0]["flags"] == ["low_fuel"]
        assert c.get("/api/summary").json()["totalVehicles"] == 1            # the cab only
        assert c.get("/api/vehicles/TRUCK_001").status_code == 404
        assert c.get("/api/health").json()["otherAssets"] == 1


def test_ingest_rejects_malformed_json_with_400(tmp_path):
    with client(tmp_path) as c:
        r = c.post("/api/ingest", content=b"{not json", headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and "valid JSON" in r.json()["detail"]
        assert c.post("/api/ingest", json=[1, "x", None]).json() == {"accepted": 0, "rejected": 3}
        assert c.get("/api/health").json()["status"] == "ok"


def test_contact_request_flow(tmp_path):
    ok = {"name": "Asha Rao", "email": "asha@example.com", "message": "Can you integrate with my own fleet?", "page": "live"}
    with client(tmp_path) as c:
        r = c.post("/api/contact", json=ok); assert r.status_code == 200 and r.json()["ok"] is True
        assert c.post("/api/contact", json={**ok, "name": "A"}).status_code == 422
        assert c.post("/api/contact", json={**ok, "email": "nope"}).status_code == 422
        assert c.post("/api/contact", json={**ok, "message": ""}).status_code == 422
        assert c.post("/api/contact", json={**ok, "message": "x" * 1001}).status_code == 422
        assert c.post("/api/contact", content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 400
        assert c.post("/api/contact", json=[1]).status_code == 400
        assert c.get("/api/contact").status_code == 403                      # no API_TOKEN set: the inbox is never readable
        for _ in range(4):
            c.post("/api/contact", json=ok)
        assert c.post("/api/contact", json=ok).status_code == 429             # 5 per hour per address


def test_contact_inbox_readable_only_with_token(tmp_path):
    s = Settings(source="http", db_path=str(tmp_path / "t.db"), roads_file="none", telemetry_store_every_s=0.0, api_token="owner")
    with TestClient(create_app(s)) as c:
        c.post("/api/contact", json={"name": "Asha Rao", "email": "asha@example.com", "message": "hello"})
        assert c.get("/api/contact").status_code == 401
        r = c.get("/api/contact", headers={"Authorization": "Bearer owner"})
        assert r.status_code == 200 and r.json()["items"][0]["email"] == "asha@example.com"

import asyncio
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from app.alerts import AlertPublisher
from app.config import ForecastConfig, RiskConfig, Settings
from app.drivers import DriverDirectory, leaderboard, rank_cards, scorecard
from app.engine import FleetEngine, normalize
from app.geofence import load_zones, parse_zone
from app.main import create_app
from app.roads import RoadNetwork
from app.store import Store

BASE = 1_800_000_000.0
LAT0, LON0 = 12.930, 77.620


def ev(t, speed=30.0, lat=LAT0, lon=LON0, dev="V1", temp=90.0):
    return normalize({"deviceId": dev, "timestamp": BASE + t, "latitude": lat, "longitude": lon, "speed": speed,
                      "engineTemperature": temp, "fuelLevel": 60, "ignition": True})


def junction_net():
    """A T-junction at (LAT0, LON0): a 40 km/h street running east-west and a branch going north."""
    horiz = [c for k in range(-10, 11) for c in (LAT0, LON0 + k * 0.0005)]
    vert = [c for k in range(0, 11) for c in (LAT0 + k * 0.0005, LON0)]
    return RoadNetwork({"center": (LAT0, LON0), "classes": ["tertiary"], "source": "test",
                        "ways": [[0, 40, 1, 0, "East West St", horiz], [0, 40, 1, 0, "North Branch", vert]]})


# ------------------------------------------------------------------ geofence drawing
def settings(tmp_path, **kw):
    return Settings(source="http", db_path=str(tmp_path / "t.db"), roads_file="none", **kw)


def test_parse_zone_validation():
    z = parse_zone({"name": "  Depot  ", "kind": "allowed", "shape": "circle", "center": [12.9, 77.6], "radius_m": 500})
    assert z["id"].startswith("zone-") and z["name"] == "Depot" and z["custom"] is True
    for bad in ({"kind": "x", "shape": "circle"}, {"kind": "restricted", "shape": "circle", "center": [12, 77], "radius_m": 5},
                {"kind": "restricted", "shape": "circle", "center": [99, 77], "radius_m": 500},
                {"kind": "restricted", "shape": "polygon", "points": [[12, 77], [12.1, 77]]},
                {"kind": "restricted", "shape": "blob"}, "nope"):
        with pytest.raises(ValueError):
            parse_zone(bad)


def test_drawn_zone_takes_effect_instantly_and_can_be_removed(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        base_inc = len(c.get("/api/incidents").json())
        c.post("/api/ingest", json={"deviceId": "VH-1", "timestamp": "2026-11-28T10:00:00Z", "latitude": LAT0,
                                     "longitude": LON0, "speed": 30, "engineTemperature": 90, "fuelLevel": 50})
        r = c.post("/api/zones", json={"name": "No-go", "kind": "restricted", "shape": "circle",
                                       "center": [LAT0, LON0], "radius_m": 300})
        assert r.status_code == 200 and r.json()["triggered"] == 1            # the parked vehicle is flagged right away
        zid = r.json()["zone"]["id"]
        inc = [i for i in c.get("/api/incidents").json() if i["type"] == "geofence"]
        assert inc and inc[0]["severity"] == "critical" and inc[0]["detail"]["zone"] == "No-go"
        assert any(z["id"] == zid and z["custom"] for z in c.get("/api/zones").json())
        v = c.get("/api/vehicles/VH-1").json()
        assert "No-go" in v["violations"]
        assert c.delete("/api/zones/" + zid).status_code == 200
        assert not any(z["id"] == zid for z in c.get("/api/zones").json())
        assert "No-go" not in c.get("/api/vehicles/VH-1").json()["violations"]
        assert len(c.get("/api/incidents").json()) >= base_inc + 1


def test_zone_api_errors_and_builtin_protection(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        assert c.post("/api/zones", json={"kind": "restricted", "shape": "circle", "center": [1, 1], "radius_m": 1}).status_code == 400
        assert c.delete("/api/zones/does-not-exist").status_code == 404
        assert c.delete("/api/zones/school-zone").status_code == 403           # built-in zones are protected


def test_zones_are_broadcast_over_websocket(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        with c.websocket_connect("/ws") as ws:
            ws.receive_json(); ws.receive_json()                                # snapshot, zones
            c.post("/api/zones", json={"name": "Z", "kind": "restricted", "shape": "polygon",
                                       "points": [[12.9, 77.6], [12.9, 77.61], [12.91, 77.61]]})
            assert ws.receive_json()["type"] == "zones"


# ------------------------------------------------------------------ junction braking and scorecards
def test_roads_detect_junctions():
    n = junction_net()
    assert n.junction_near(LAT0, LON0 + 0.0001)                  # right at the T
    assert not n.junction_near(LAT0, LON0 + 0.003)              # 330 m down the street


def test_braking_at_junction_is_flagged_and_coached():
    e = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(), roads=junction_net())
    t = 0
    for _ in range(2):                                           # two hard stops at the junction, 20 s apart
        e.process(ev(t, 38, LAT0, LON0 + 0.0002)); t += 1
        _, inc = e.process(ev(t, 5, LAT0, LON0 + 0.00015)); t += 20
        assert inc and inc[0]["type"] == "harsh_braking" and inc[0]["detail"]["atJunction"] is True
        e.process(ev(t - 19, 30, LAT0, LON0 + 0.0003))
    vs = e.vehicles["V1"]
    assert vs.st["brake"] == 2 and vs.st["brake_junction"] == 2
    card = scorecard(vs, "Test Driver")
    assert card["tips"][0]["title"] == "Hard braking at junctions" and "2 of 2" in card["tips"][0]["body"]
    assert next(b for b in card["breakdown"] if b["key"] == "brake")["penalty"] > 0 and card["stats"]["brakingAtJunctions"] == 2
    assert card["calibrating"] is True                              # only a few metres driven in this test


def test_speeding_tip_names_the_road_and_good_driver_gets_praise():
    e = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(), roads=junction_net())
    t = 0
    for _ in range(3):                                           # three speeding episodes on East West St
        for k in range(6):
            e.process(ev(t, 62, LAT0, LON0 + 0.003 + k * 1e-5)); t += 1
        for sp in (50, 40, 32, 28):                               # slow down gradually (no hard braking)
            e.process(ev(t, sp, LAT0, LON0 + 0.003)); t += 1
    for k in range(60):                                          # a second, careful driver
        e.process(ev(k, 30, LAT0, LON0 + 0.003 + k * 2e-5, dev="GOOD"))
    bad = scorecard(e.vehicles["V1"], "Bad Driver")
    tip = next(t for t in bad["tips"] if t["title"].startswith("Speeding"))
    assert tip["title"] == "Speeding on East West St" and "limit 40" in tip["body"] and "3 of 3" in tip["body"]
    good = scorecard(e.vehicles["GOOD"], "Good Driver")
    assert good["tips"][0]["title"] == "Great driving" and good["score"] >= 95 and good["grade"] == "A"
    cards = rank_cards(e.vehicles, DriverDirectory())
    assert [c["deviceId"] for c in cards] == ["GOOD", "V1"] and cards[0]["rank"] == 1
    lb = leaderboard(cards, 1)
    assert lb["best"][0]["deviceId"] == "GOOD" and lb["count"] == 2 and lb["fleetAverage"] is not None


def test_drivers_api(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        for i in range(5):
            c.post("/api/ingest", json={"deviceId": "VH-%d" % (i % 2), "timestamp": "2026-11-28T10:00:%02dZ" % i,
                                         "latitude": LAT0 + i * 1e-4, "longitude": LON0, "speed": 40 + i, "fuelLevel": 50, "engineTemperature": 90})
        lb = c.get("/api/drivers").json()
        assert lb["count"] == 2 and lb["best"][0]["rank"] == 1 and lb["best"][0]["driver"]
        card = c.get("/api/drivers/VH-1").json()
        assert card["rank"] in (1, 2) and card["of"] == 2 and card["tips"] and card["breakdown"]
        assert c.get("/api/drivers/NOPE").status_code == 404
    assert DriverDirectory().name("VH-1001") == DriverDirectory().name("VH-1001")      # names are stable
    d = DriverDirectory()
    assert [d.name("VH-1001"), d.name("VH-1012"), d.name("TRUCK_004"), d.name("ABC")] == ["Driver 1", "Driver 12", "Driver 4", "Driver 101"]


# ------------------------------------------------------------------ critical-alert topic
def crit(device="V1", sev="critical", typ="overspeed"):
    return {"deviceId": device, "ts": BASE, "type": typ, "severity": sev, "title": "t", "lat": 1.0, "lon": 2.0,
            "detail": {"speed": 90, "limit": 40, "road": "Hosur Road"}, "score_after": 61}


def test_loopback_mode_filters_severity_and_shows_delivery():
    a = AlertPublisher({}, topic="")
    assert a.mode == "loopback"
    assert a.submit(crit(sev="warning")) is None and a.submit(crit(typ="geofence_info", sev="critical")) is None
    rec = a.submit(crit(), "A. Rao")
    assert rec["state"] == "loopback" and rec["payload"]["schema"] == "fleet.alert.v1"
    assert rec["payload"]["driver"] == "A. Rao" and "Dangerously fast" in rec["payload"]["message"]
    s = a.status()
    assert s["deliveredTotal"] == 1 and s["delivered"][0]["via"] == "local-loopback" and s["published"] == 0


def test_webhook_accepts_batches_and_record_wrappers():
    a = AlertPublisher({}, topic="")
    p = a.build_payload(crit())
    import json
    assert a.receive_webhook([p, {"value": p}, json.dumps(p), {"junk": 1}]) == 3
    assert a.status()["deliveredTotal"] == 3


class FakeProducer:
    def __init__(self, fail_first=0):
        self.sent, self.fail, self.started, self.stopped = [], fail_first, False, False

    async def start(self): self.started = True
    async def stop(self): self.stopped = True

    async def send_and_wait(self, topic, value, key=None):
        if self.fail > 0:
            self.fail -= 1
            raise RuntimeError("broker unavailable")
        self.sent.append((topic, key, value))


def test_kafka_mode_publishes_with_retry():
    import json
    prod = FakeProducer(fail_first=1)

    async def scenario():
        async def factory():
            return prod
        a = AlertPublisher({"bootstrap": "b:9093"}, topic="fleet_alerts", producer_factory=factory)
        assert a.mode == "kafka"
        task = asyncio.create_task(a.run())
        await asyncio.sleep(0.05)
        rec = a.submit(crit("VH-7"), "A. Rao")
        for _ in range(60):
            if rec["state"] != "queued":
                break
            await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return a, rec

    a, rec = asyncio.run(scenario())
    assert rec["state"] == "published" and a.published == 1 and a.failed == 0
    topic, key, value = prod.sent[0]
    assert topic == "fleet_alerts" and key == b"VH-7" and json.loads(value)["deviceId"] == "VH-7"
    assert prod.started and prod.stopped


def test_topic_without_bootstrap_is_reported_as_misconfigured():
    a = AlertPublisher({}, topic="fleet_alerts")
    assert a.mode == "misconfigured"
    rec = a.submit(crit())
    assert rec["state"] == "failed" and "KAFKA_BOOTSTRAP" in a.status()["lastError"]


def test_alerts_api_flow_and_incident_hook(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        assert c.get("/api/alerts/status").json()["mode"] == "loopback"
        assert c.post("/api/alerts/test").json()["submitted"] is True
        c.post("/api/ingest", json={"deviceId": "VH-1", "timestamp": "2026-11-28T10:00:00Z", "latitude": LAT0,
                                     "longitude": LON0, "speed": 150, "fuelLevel": 50, "engineTemperature": 90})   # critical overspeed
        st = c.get("/api/alerts/status").json()
        types = {d["payload"]["deviceId"] for d in st["delivered"]}
        assert "TEST-1" in types and "VH-1" in types and st["published"] == 0
        assert c.post("/api/alerts/webhook", json=[st["delivered"][0]["payload"]]).json()["received"] == 1


# ------------------------------------------------------------------ scale pieces
def test_store_buffers_and_flushes_on_read():
    s = Store(":memory:", telemetry_every_s=5.0, forecast_every_s=10.0)
    for t in range(0, 12):
        s.buffer_telemetry(ev(t), 10.0)                           # 12 s of 1 Hz data, stored every 5 s -> 3 rows
    assert s.timeline() == {"start": BASE, "end": BASE + 10}      # the read flushed the buffer
    assert len(s.trail("V1")) == 3


def test_fleet_level_prior_matches_per_vehicle_sum():
    e = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig())
    rng, t = random.Random(3), 0
    for _ in range(300):
        dev = "D%d" % rng.randrange(8)
        e.process(ev(t, rng.choice([30, 30, 70, 95]), LAT0 + rng.random() * 1e-3, LON0, dev=dev)); t += 1
    now = BASE + t
    for typ in ("overspeed", "harsh_braking", "geofence"):
        exact = sum(vf._decayed(typ, now) for vf in e.fc.v.values())
        assert abs(e.fc._fleet_decayed(typ, now) - exact) < 1e-9


def test_forecast_cache_respects_refresh_interval():
    e = FleetEngine(RiskConfig(), load_zones(""), ForecastConfig(forecast_refresh_s=10.0))
    a, _ = e.process(ev(0))
    b, _ = e.process(ev(5))
    c, _ = e.process(ev(11))
    assert b["forecast"] is a["forecast"] and c["forecast"] is not a["forecast"]


def test_load_test_counts_events_and_partitions():
    from app.scale import run_size
    r = run_size(40, seconds=5, workers=1)
    assert r["events"] == 200 and r["events_per_s"] > 0 and r["p99_us"] >= r["p50_us"]
    r2 = run_size(40, seconds=5, workers=2)
    assert r2["events"] == 200 and r2["workers"] == 2


def test_scale_api_validation_and_run(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as c:
        assert c.post("/api/scale/run", json={"sizes": [5]}).status_code == 400
        assert c.post("/api/scale/run", json={"sizes": [20], "seconds": 1}).status_code == 400
        r = c.post("/api/scale/run", json={"sizes": [20, 40], "seconds": 5, "workers": 1})
        assert r.status_code == 200 and r.json()["running"] is True
        assert c.post("/api/scale/run", json={"sizes": [20], "seconds": 5}).status_code == 409
        for _ in range(100):
            st = c.get("/api/scale/status").json()
            if not st["running"]:
                break
            time.sleep(0.3)
        assert not st["running"] and [x["vehicles"] for x in st["results"]] == [20, 40] and st["error"] is None

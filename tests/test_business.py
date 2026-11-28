"""Cab trips: parsing, platform fees, costs, KPIs, insights and the API."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from app.business import BusinessConfig, TripLedger, analyse, fees_for, insights, parse_trip
from app.config import Settings
from app.engine import ValidationError
from app.main import create_app

CFG = BusinessConfig()


def raw(tid, dev, plat, status="completed", start=0.0, fare=250.0, dist=9.0, empty=3.0, dur=30.0, energy=0.6, fuel="cng", rating=5,
        tip=0.0, surge=1.0, cancel_by=None, pay="upi", zone="Koramangala"):
    d = {"event_type": "cab_trip", "trip_id": tid, "asset_id": dev, "platform": plat, "status": status, "requested_at": start - 300,
         "pickup": {"lat": 12.93, "lon": 77.62, "zone": zone}, "drop": {"lat": 12.97, "lon": 77.59, "zone": "MG Road"}, "backfill": True}
    if status == "completed":
        d.update(started_at=start, ended_at=start + dur * 60, distance_km=dist, empty_km=empty, duration_min=dur, fare_gross=fare, surge_multiplier=surge,
                 tip=tip, payment_mode=pay, rider_rating=rating, fuel_type=fuel, energy_used=energy, timestamp=start + dur * 60)
    elif status == "cancelled":
        d.update(cancelled_at=start, cancel_by=cancel_by or "rider", empty_km=empty, timestamp=start)
    else:
        d.update(started_at=start, est_distance_km=dist, surge_multiplier=surge)
    return d


def ledger(rows):
    L = TripLedger()
    for r in rows:
        L.add(parse_trip(r))
    return L


def midnight(days_ago):
    now = time.time()
    return (now + CFG.tz) // 86400 * 86400 - CFG.tz - days_ago * 86400


# ---- parsing ---------------------------------------------------------------------------------------------------
def test_parse_trip_ok_and_errors():
    t = parse_trip(raw("T1", "VH-1", "uber", start=1_800_000_000))
    assert t["status"] == "completed" and t["fare"] == 250 and t["pickup_zone"] == "Koramangala" and t["ts"] == 1_800_000_000 + 1800
    with pytest.raises(ValidationError):
        parse_trip({"event_type": "cab_trip", "asset_id": "x"})
    with pytest.raises(ValidationError):
        parse_trip(raw("T2", "VH-1", "uber", status="weird"))
    bad = raw("T3", "VH-1", "uber"); bad["fare_gross"] = 0
    with pytest.raises(ValidationError):
        parse_trip(bad)


def test_ledger_active_trip_lifecycle():
    L = TripLedger()
    L.add(parse_trip(raw("T1", "VH-1", "uber", status="started", start=100)))
    assert "VH-1" in L.active and not L.trips
    L.add(parse_trip(raw("T1", "VH-1", "uber", start=100)))
    assert "VH-1" not in L.active and "T1" in L.trips
    L.add(parse_trip(raw("T1", "VH-1", "uber", start=100)))            # replay: same id, no duplicate
    assert len(L.trips) == 1


# ---- fees ------------------------------------------------------------------------------------------------------
def test_fee_models():
    day = midnight(2) + 10 * 3600
    rows = [parse_trip(raw("U1", "VH-1", "uber", start=day, fare=300)),
            parse_trip(raw("R1", "VH-1", "rapido", start=day, fare=200)), parse_trip(raw("R2", "VH-1", "rapido", start=day + 3600, fare=200)),
            parse_trip(raw("R3", "VH-2", "rapido", start=day, fare=200))]
    f = fees_for(rows, CFG)
    assert f["U1"] == pytest.approx(60.0)                              # 20% commission
    assert f["R1"] == f["R2"] == pytest.approx(30.0)                  # 60/day split over VH-1's two trips
    assert f["R3"] == pytest.approx(60.0)                             # VH-2 did one trip that day


# ---- KPIs ------------------------------------------------------------------------------------------------------
def test_vehicle_and_fleet_kpis():
    day = midnight(2)
    rows = [parse_trip(raw("A%d" % i, "VH-1", "uber", start=day + 9 * 3600 + i * 7200, fare=300, dist=10, empty=2, dur=30, energy=0.5, tip=10, rating=5 if i else 4)) for i in range(4)]
    a = analyse(rows, CFG, time.time(), time.time() - 7 * 86400)
    v = a["vehicles"][0]
    assert v["trips"] == 4 and v["gross"] == 1200 and v["fees"] == pytest.approx(240) and v["tips"] == 40
    assert v["net"] == pytest.approx(1000)
    assert v["fuel"] == pytest.approx(4 * 0.5 * 86)                    # CNG at 86/kg
    assert v["maint"] == pytest.approx(48 * 1.3)                    # 12 km per trip at 1.3 per km for CNG
    assert v["profit"] == pytest.approx(1000 - 172 - 48 * 1.3 - 600 - 250)       # one working day
    assert v["emptyShare"] == pytest.approx(8 / 48) and v["avgRating"] == pytest.approx(4.75)
    assert v["kmPerUnit"] == pytest.approx(24.0)
    assert v["utilisation"] == pytest.approx(4 * (30 + 6) / 60 / 10)
    assert a["fleet"]["profit"] == pytest.approx(v["profit"])


# ---- insights --------------------------------------------------------------------------------------------------
def platform_trips():
    rows, n = [], 0
    for d in range(1, 7):
        for dev in ("VH-1", "VH-2", "VH-3", "VH-4"):
            for hour in (9, 13, 15, 18):
                n += 1
                rows.append(raw("U%d" % n, dev, "uber", start=midnight(d) + hour * 3600, fare=300, dist=9, empty=3, dur=30))
                n += 1
                rows.append(raw("R%d" % n, dev, "rapido", start=midnight(d) + (hour + 0.5) * 3600, fare=235, dist=7, empty=2, dur=22))
    return rows


def test_platform_insight_names_the_better_platform_with_evidence():
    L = ledger(platform_trips())
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400)
    ins = [i for i in insights(a, CFG, {}, [], now) if i["kind"] == "platform"]
    assert ins, "rapido nets clearly more per busy hour here"
    i = ins[0]
    assert i["evidence"]["best"] == "rapido" and i["evidence"]["worst"] == "uber"
    assert i["evidence"]["netPerHourBest"] > i["evidence"]["netPerHourWorst"] * 1.12
    assert "trips" in i["body"] and i["impactPerDay"] and i["impactPerDay"] > 0


def test_no_insights_without_enough_data():
    L = ledger(platform_trips()[:20])
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400)
    assert insights(a, CFG, {}, [], now) == []


def test_fuel_economy_insight_links_to_maintenance():
    rows, n = [], 0
    for d in range(1, 7):
        for k in range(5):
            n += 1
            energy = 0.5 if d > 3 else 0.5 * 24 / 20.0                 # km per kg falls from 24 to 20 in the last 3 days
            rows.append(raw("F%d" % n, "VH-7", "uber", start=midnight(d) + (8 + k * 2) * 3600, energy=energy))
    rows += platform_trips()[:40]
    L = ledger(rows)
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400)
    live = {"VH-7": {"maintenance": {"findings": [{"component": "Front tyre"}]}}}
    ins = [i for i in insights(a, CFG, live, [], now) if i["kind"] == "fuel_economy"]
    assert ins and "front tyre" in ins[0]["body"].lower() and ins[0]["devices"] == ["VH-7"] and ins[0]["impactPerDay"] > 0


def test_cancellation_and_concentration_insights():
    rows, n = [], 0
    for d in range(1, 7):
        for k in range(10):
            n += 1
            rows.append(raw("O%d" % n, "VH-%d" % (k % 3 + 1), "ola", start=midnight(d) + (8 + k) * 3600, status="cancelled" if k < 4 else "completed"))
            n += 1
            rows.append(raw("X%d" % n, "VH-%d" % (k % 3 + 1), "uber", start=midnight(d) + (8 + k) * 3600 + 900, fare=900 if k % 2 else 300))
    L = ledger(rows)
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400)
    kinds = {i["kind"] for i in insights(a, CFG, {}, [], now)}
    assert "cancellations" in kinds and "concentration" in kinds


# ---- API -------------------------------------------------------------------------------------------------------
def client(tmp_path):
    return TestClient(create_app(Settings(source="http", db_path=str(tmp_path / "t.db"), roads_file="none", telemetry_store_every_s=0.0)))


def test_api_ingest_summary_and_idempotent_replay(tmp_path):
    now = time.time()
    rows = [raw("T%d" % i, "VH-1", "uber" if i % 2 else "rapido", start=now - 3600 * (i + 1)) for i in range(6)]
    with client(tmp_path) as c:
        assert c.post("/api/ingest", json=rows).json() == {"accepted": 6, "rejected": 0}
        assert c.post("/api/ingest", json=rows).json()["accepted"] == 6          # replay
        s = c.get("/api/business/summary").json()
        assert s["fleet"]["trips"] == 6 and {p["key"] for p in s["platforms"]} == {"uber", "rapido"}
        assert s["vehicles"][0]["deviceId"] == "VH-1" and "assumptions" in s and s["dataNote"]
        t = c.get("/api/trips").json()
        assert len(t["trips"]) == 6 and all("net" in x for x in t["trips"])
        assert c.get("/api/insights").status_code == 200
        bad = c.post("/api/ingest", json={"event_type": "cab_trip", "trip_id": "x"}).json()
        assert bad["rejected"] == 1


def test_trips_survive_restart_and_cab_state_reaches_the_vehicle(tmp_path):
    now = time.time()
    tel = {"event_type": "fleet_telemetry", "asset_id": "VH-1", "timestamp": now, "speed_kmh": 30, "engine_temp_c": 90, "fuel_level_pct": 60,
           "ignition_on": True, "gps": {"latitude": 12.93, "longitude": 77.62}, "cab_state": "on_trip", "platform": "uber", "trip_id": "T0",
           "loaded": True, "fuel_type": "cng"}
    with client(tmp_path) as c:
        c.post("/api/ingest", json=[raw("T1", "VH-1", "uber", start=now - 1800, dur=10), tel])
        v = c.get("/api/vehicles/VH-1").json()
        assert v["cabState"] == "on_trip" and v["platform"] == "uber" and v["loaded"] is True and v["fuelType"] == "cng"
        assert v["todayTrips"] >= 0
    with client(tmp_path) as c2:                                                  # same database file
        assert c2.get("/api/business/summary").json()["fleet"]["trips"] == 1


def test_report_includes_earnings_and_recommendations(tmp_path):
    with client(tmp_path) as c:
        c.post("/api/ingest", json=platform_trips())
        h = c.get("/api/report.html")
        assert h.status_code == 200 and "Earnings and platforms" in h.text and "Recommendations" in h.text
        j = c.get("/api/report").json()
        assert j["business"]["fleet"]["trips"] > 0 and j["business"]["insights"]


# ---- fleet planning: what to buy next ---------------------------------------------------------------------------
from app.business import buy_insights, planning


def planning_rows():
    spec = {"VH-1": ("Maruti Dzire", "cng", 300, 13 / 24.0), "VH-2": ("Maruti Dzire", "cng", 300, 13 / 24.0),
            "VH-3": ("Toyota Etios", "petrol", 300, 13 / 14.0), "VH-4": ("Toyota Etios", "petrol", 300, 13 / 14.0),
            "VH-5": ("Maruti WagonR", "cng", 262, 13 / 26.0), "VH-6": ("Maruti WagonR", "cng", 262, 13 / 26.0)}
    rows, n = [], 0
    for d in range(1, 7):
        for dev, (model, fuel, fare, energy) in spec.items():
            for k in range(10):
                n += 1
                rows.append(raw("P%d" % n, dev, "uber", start=midnight(d) + (7 + k) * 3600, fare=fare, dist=10, empty=3, dur=30, energy=energy, fuel=fuel))
    return rows, {dev: {"model": m[0], "fuel": m[1]} for dev, m in spec.items()}


def test_planning_groups_payback_and_buy_insights():
    rows, models = planning_rows()
    L = ledger(rows)
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400, models)
    plan = planning(a["vehicles"], CFG)
    fuel = {g["key"]: g for g in plan["byFuel"]}
    assert fuel["cng"]["profitPerCabDay"] > fuel["petrol"]["profitPerCabDay"]
    assert fuel["cng"]["fuelPerKm"] < fuel["petrol"]["fuelPerKm"] and fuel["cng"]["cabs"] == 4
    body = {g["key"]: g for g in plan["byBody"]}
    assert set(body) == {"sedan", "hatchback"}
    m = {g["key"]: g for g in plan["byModel"]}
    dz = m["Maruti Dzire"]
    assert dz["body"] == "sedan" and dz["fuel"] == "cng" and dz["price"] == 900000 and dz["cabs"] == 2
    assert dz["paybackMonths"] == pytest.approx(900000 / (dz["profitPerCabDay"] * 26), rel=1e-6)
    ins = buy_insights(plan, CFG)
    kinds = {i["kind"] for i in ins}
    assert "buy_fuel" in kinds and "buy_model" in kinds
    top = next(i for i in ins if i["kind"] == "buy_model")
    assert top["evidence"]["paybackMonths"] == min(g["paybackMonths"] for g in plan["byModel"] if g["paybackMonths"])
    assert "early signal" in top["body"]                           # only 2 cabs per model


def test_no_buy_insights_with_too_little_data():
    rows, models = planning_rows()
    L = ledger(rows[:30])
    now = time.time()
    a = analyse(L.between(now - 7 * 86400), CFG, now, now - 7 * 86400, models)
    assert buy_insights(planning(a["vehicles"], CFG), CFG) == []


def test_planning_endpoint(tmp_path):
    rows, models = planning_rows()
    now = time.time()
    tel = [{"event_type": "fleet_telemetry", "asset_id": dev, "make_model": m["model"], "fuel_type": m["fuel"], "body_type": "sedan", "timestamp": now,
            "speed_kmh": 20, "engine_temp_c": 90, "fuel_level_pct": 50, "ignition_on": True, "gps": {"latitude": 12.93, "longitude": 77.62}} for dev, m in models.items()]
    with client(tmp_path) as c:
        c.post("/api/ingest", json=tel + rows)
        p = c.get("/api/fleet/planning").json()
        assert {g["key"] for g in p["byFuel"]} == {"cng", "petrol"} and p["byModel"] and p["insights"]
        assert p["assumptions"]["catalog"]["Maruti Dzire"]["body"] == "sedan"
        b = c.get("/api/business/summary").json()
        assert b["planning"]["byBody"] and "maint" in b["fleet"]

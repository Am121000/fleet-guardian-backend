import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.config import RiskConfig
from app.engine import FleetEngine, normalize
from app.geofence import load_zones
from app.roads import DEFAULT_ROADS, RoadNetwork, load_roads
from app.simulator import build_fleet

LAT0, LON0 = 12.930, 77.620
BASE = 1_800_000_000.0


def tiny_net():
    """Two roads: a 30 km/h street running north from (LAT0, LON0), and a one-way 50 km/h street east of it."""
    north = [LAT0 + i * 0.0005 for i in range(0, 21)]                     # ~1.1 km
    flat1 = [c for la in north for c in (la, LON0)]
    flat2 = [c for la in north for c in (la, LON0 + 0.002)]               # ~220 m east, one-way
    return RoadNetwork({"center": (LAT0, LON0), "classes": ["tertiary", "primary"], "source": "test",
                        "ways": [[0, 30, 1, 0, "Test Street", flat1], [1, 50, 1, 1, "One Way Ave", flat2]]})


def ev(t, speed, lat, lon=LON0):
    return normalize({"deviceId": "V1", "timestamp": BASE + t, "latitude": lat, "longitude": lon, "speed": speed,
                      "engineTemperature": 90, "fuelLevel": 60, "ignition": True})


def test_match_returns_road_and_limit():
    n = tiny_net()
    m = n.match(LAT0 + 0.002, LON0 + 0.00005)
    assert m["name"] == "Test Street" and m["limit"] == 30 and m["explicit"] and m["distance_m"] < 10
    assert n.match(LAT0 + 0.002, LON0 + 0.0008) is None               # ~85 m from any road
    assert n.match(LAT0 + 0.002, LON0 + 0.0020)["limit"] == 50


def test_oneway_edges_only_go_one_way():
    n = tiny_net()
    a, b = n.nearest_node(LAT0, LON0 + 0.002, drivable=False), n.nearest_node(LAT0 + 0.0005, LON0 + 0.002, drivable=False)
    assert n.edge(a, b) is not None and n.edge(b, a) is None           # north only
    c, d = n.nearest_node(LAT0, LON0, drivable=False), n.nearest_node(LAT0 + 0.0005, LON0, drivable=False)
    assert n.edge(c, d) is not None and n.edge(d, c) is not None       # two-way


def test_engine_uses_per_road_limit():
    n = tiny_net()
    e = FleetEngine(RiskConfig(), load_zones(""), roads=n)
    lat = LAT0 + 0.002
    e.process(ev(0, 25, lat))
    _, a = e.process(ev(1, 40, lat + 1e-5))                            # 10 over a 30 street: warning
    assert a and a[0]["type"] == "overspeed" and a[0]["severity"] == "warning"
    assert a[0]["detail"]["limit"] == 30 and a[0]["detail"]["road"] == "Test Street"
    _, b = e.process(ev(2, 52, lat + 2e-5))                            # 22 over a 30 street: critical (>= 60% over)
    assert b and b[0]["severity"] == "critical" and b[0]["detail"]["escalation"]
    snap, _ = e.process(ev(3, 20, lat + 3e-5))
    assert snap["road"] == "Test Street" and snap["speedLimit"] == 30


def test_same_speed_is_fine_on_a_faster_road_and_off_road_uses_default():
    n = tiny_net()
    e = FleetEngine(RiskConfig(), load_zones(""), roads=n)
    _, inc = e.process(ev(0, 45, LAT0 + 0.002, LON0 + 0.002))          # 45 on the 50 km/h one-way: fine
    assert not [i for i in inc if i["type"] == "overspeed"]
    e2 = FleetEngine(RiskConfig(), load_zones(""), roads=n)
    _, inc = e2.process(ev(0, 70, LAT0 + 0.002, LON0 + 0.01))          # off every road: global 80 limit applies
    assert not [i for i in inc if i["type"] == "overspeed"]


def test_shortest_path_and_drive_nodes():
    n = tiny_net()
    a, b = n.nearest_node(LAT0, LON0), n.nearest_node(LAT0 + 0.01, LON0)
    path = n.shortest_path(a, b)
    assert path[0] == a and path[-1] == b and len(path) == 21


@pytest.mark.skipif(not os.path.exists(DEFAULT_ROADS), reason="bundled road data not present")
def test_simulated_vehicles_stay_on_real_roads_and_respect_limits():
    net = load_roads()
    fleet = build_fleet(8, 3, net)
    total = over = 0
    for _ in range(400):
        for v in fleet:
            e = v.step(1.0, 3.0)
            m = net.match(e["latitude"], e["longitude"], 15)
            assert m is not None, "vehicle left the road network"
            total += 1
            over += e["speed"] > m["limit"] + 3
    assert over / total < 0.10                                          # mostly within limits; bursts are rare

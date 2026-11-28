"""Telemetry generator that mimics the Condense Telematics Data Simulator schema:
{deviceId, timestamp, latitude, longitude, speed, fuelLevel, engineTemperature, ignition}

With a road network (default) vehicles drive along real OpenStreetMap roads, slow for turns and junctions, and
cruise below each road's speed limit unless they are misbehaving. Without one it falls back to a free random walk.
In production the same events arrive from Condense (Kafka consumer or HTTP output connector).
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timezone
from typing import Iterator, List, Optional

from .roads import RoadNetwork

CENTER = (12.9716, 77.5946)
SCENARIO_TARGETS = {0: (12.9763, 77.5929), 1: (12.958, 77.642)}  # school zone, no-go-east
OPS_RADIUS_M = 6900.0                                              # random driving stays inside the 7 km ops area


class BaseVehicle:
    """Engine temperature, fuel and misbehaviour scripting shared by every movement model."""

    def __init__(self, idx: int, rng: random.Random):
        self.rng = rng
        self.idx = idx
        self.id = "VH-%d" % (1001 + idx)
        self.speed = rng.uniform(20, 40)
        self.temp = 90.0 + rng.uniform(-1.0, 1.0)        # start at operating temperature
        self.fuel = rng.uniform(40, 95)
        if idx == 3:
            self.fuel = 15.0                              # low-fuel demo vehicles
        if idx == 4:
            self.fuel = 21.0
        self.burst = 0
        self.heat = 0
        self.age = 0
        # Vehicles 0-2 misbehave early so a demo always has signal.
        self.script = {0: ["overspeed"], 1: ["heat"], 2: ["brake", "overspeed"]}.get(idx, [])

    # -- subclass hooks -------------------------------------------------------------------
    def limit(self) -> float:
        return 50.0

    def cruise_target(self) -> float:
        return self.rng.uniform(30, 60)

    def speeding_target(self) -> float:
        return self.rng.uniform(95, 118)

    def move(self, dist_m: float) -> None:
        raise NotImplementedError

    def position(self):
        raise NotImplementedError

    # -- shared behaviour -----------------------------------------------------------------
    def step(self, dt: float, scale: float) -> dict:
        r = self.rng
        self.age += 1
        brake_now = False
        if self.age == 8 and self.script:
            act = self.script.pop(0)
            if act == "overspeed":
                self.burst = 14
            elif act == "heat":
                self.heat = 260
            elif act == "brake":
                self.speed = max(self.speed, self.limit() * 1.7)
        if self.burst == 0 and r.random() < 0.003:
            self.burst = r.randint(6, 14)
        if self.heat == 0 and r.random() < 0.0012:
            self.heat = r.randint(150, 260)
        if r.random() < 0.0015 and self.speed > 0.7 * self.limit() and self.speed > 25:
            self.speed = max(3.0, self.speed - r.uniform(0.6, 0.9) * self.speed)    # harsh braking event
            brake_now = True
        target = self.speeding_target() if self.burst > 0 else self.cruise_target()
        self.burst = max(0, self.burst - 1)
        if not brake_now:
            delta = (target - self.speed) * 0.35 + r.uniform(-1.5, 1.5)
            self.speed = max(0.0, self.speed + max(-9.0, min(8.0, delta)))   # gentle changes; harsh braking is its own event
        if self.heat > 0:                                  # gradual overheating, a few degrees per minute
            self.temp += r.uniform(0.10, 0.16)
            self.heat -= 1
        else:
            self.temp += (90.0 - self.temp) * 0.03 + r.uniform(-0.4, 0.4)
        self.fuel -= 0.004 + 0.00022 * self.speed          # idle burn + speed-dependent burn
        if self.fuel < 2.0:
            self.fuel = 90.0                               # visited a station
        self.move(self.speed / 3.6 * dt * scale)
        lat, lon = self.position()
        return {
            "deviceId": self.id,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latitude": round(lat, 6), "longitude": round(lon, 6),
            "speed": round(self.speed, 1), "fuelLevel": round(self.fuel, 2),
            "engineTemperature": round(self.temp, 1), "ignition": True,
        }


class FreeVehicle(BaseVehicle):
    """Fallback: random walk around the city centre (no roads)."""

    def __init__(self, idx: int, rng: random.Random):
        super().__init__(idx, rng)
        ang, dist = rng.uniform(0, 2 * math.pi), rng.uniform(500, 5000)
        self.lat = CENTER[0] + (dist * math.cos(ang)) / 111000.0
        self.lon = CENTER[1] + (dist * math.sin(ang)) / (111000.0 * math.cos(math.radians(CENTER[0])))
        self.heading = rng.uniform(0, 360)
        self.target = SCENARIO_TARGETS.get(idx)

    def move(self, dist: float) -> None:
        r = self.rng
        if self.target:
            d_lat, d_lon = self.target[0] - self.lat, self.target[1] - self.lon
            if abs(d_lat) < 0.0015 and abs(d_lon) < 0.0015 and self.age > 30:
                self.target = None
            else:
                self.heading = math.degrees(math.atan2(d_lon * math.cos(math.radians(self.lat)), d_lat)) % 360
        else:
            self.heading += r.uniform(-12, 12)
            off_lat, off_lon = (self.lat - CENTER[0]) * 111000.0, (self.lon - CENTER[1]) * 108000.0
            if math.hypot(off_lat, off_lon) > 6400:
                self.heading = math.degrees(math.atan2(-off_lon, -off_lat)) % 360
        self.lat += dist * math.cos(math.radians(self.heading)) / 111000.0
        self.lon += dist * math.sin(math.radians(self.heading)) / (111000.0 * math.cos(math.radians(self.lat)))

    def position(self):
        return self.lat, self.lon


class RoadVehicle(BaseVehicle):
    """Drives along real roads: follows the road geometry, slows for turns and junctions, respects limits."""

    def __init__(self, idx: int, rng: random.Random, net: RoadNetwork):
        super().__init__(idx, rng)
        self.net = net
        self.cruise = rng.uniform(0.72, 0.92)              # fraction of the limit this driver cruises at
        nodes = net.start_nodes(5500)
        self.a = rng.choice(nodes)
        self.came_from: Optional[int] = None
        self.route: List[int] = []
        self.free_roam = False                             # scripted vehicle allowed outside the ops area
        self.stop_ticks = 0
        self.b, self.way, self.length, self.bearing = net.random_next(self.a, None, rng, OPS_RADIUS_M)
        self.s = rng.uniform(0, self.length)
        self.nxt = self._choose_next()
        target = SCENARIO_TARGETS.get(idx)
        if target:
            self._plan_route(net.nearest_node(*target))

    # -- routing -----------------------------------------------------------------------------
    def _plan_route(self, dst: int) -> None:
        path = self.net.shortest_path(self.b, dst)
        self.route = path[1:] if len(path) > 1 else []

    def _choose_next(self):
        net = self.net
        if self.route:
            nxt = net.edge(self.b, self.route[0])
            if nxt is not None:
                return nxt
            self.route = []
        radius = 1e9 if self.free_roam else OPS_RADIUS_M
        return net.random_next(self.b, self.a, self.rng, radius, heading=self.bearing)

    def _arrive(self) -> None:
        if self.route and self.route[0] == self.nxt[0]:
            self.route.pop(0)
        self.came_from, self.a = self.a, self.b
        self.b, self.way, self.length, self.bearing = self.nxt
        self.s = 0.0
        if self.age > 30 and self.idx == 5 and not self.free_roam and not self.route:
            self._send_out_of_area()
        self.nxt = self._choose_next()
        if self.rng.random() < 0.05:                       # junction / traffic light
            self.stop_ticks = self.rng.randint(2, 5)

    def _send_out_of_area(self) -> None:
        """Scripted vehicle drives outside the 7 km operating area once, to trigger a geofence exit."""
        net = self.net
        far = [n for n in net.drive_nodes() if 7100 < net.center_dist[n] < 7500]
        if far:
            self.free_roam = True
            self._plan_route(self.rng.choice(far))

    # -- speed -------------------------------------------------------------------------------
    def limit(self) -> float:
        return float(self.net.ways[self.way]["limit"])

    def cruise_target(self) -> float:
        if self.stop_ticks > 0:
            self.stop_ticks -= 1
            return 0.0
        target = self.limit() * self.cruise
        remaining = self.length - self.s
        if remaining < 60:                                  # approaching a turn: slow down
            turn = abs(((self.nxt[3] - self.bearing + 540) % 360) - 180)
            if turn > 35:
                target = min(target, 18.0)
            elif turn > 15:
                target = min(target, 30.0)
        return target

    def speeding_target(self) -> float:
        return self.limit() * self.rng.uniform(1.25, 1.55)

    # -- movement ----------------------------------------------------------------------------
    def move(self, dist: float) -> None:
        guard = 0
        while dist > 0 and guard < 60:
            guard += 1
            remain = self.length - self.s
            if dist < remain:
                self.s += dist
                return
            dist -= remain
            self._arrive()

    def position(self):
        la, lo = self.net.node_ll[self.a]
        lb, ob = self.net.node_ll[self.b]
        t = 0.0 if self.length <= 0 else min(1.0, self.s / self.length)
        return la + (lb - la) * t, lo + (ob - lo) * t


def build_fleet(n: int, seed: int, network: Optional[RoadNetwork] = None,
                indices: Optional[List[int]] = None) -> List[BaseVehicle]:
    """Build n vehicles. With `indices`, build only those vehicles (for partitioned load tests); their seeds are
    derived from (seed, index) so every partition is reproducible and independent."""
    if indices is not None:
        mk = (lambda i: RoadVehicle(i, random.Random(seed * 1_000_003 + i), network)) if network is not None \
            else (lambda i: FreeVehicle(i, random.Random(seed * 1_000_003 + i)))
        return [mk(i) for i in indices]
    rng = random.Random(seed)
    if network is not None:
        return [RoadVehicle(i, random.Random(rng.random()), network) for i in range(n)]
    return [FreeVehicle(i, random.Random(rng.random())) for i in range(n)]


def tick(fleet: List[BaseVehicle], dt: float, scale: float = 6.0) -> Iterator[dict]:
    for v in fleet:
        yield v.step(dt, scale)

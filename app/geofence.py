"""Geofence zones (circle or polygon) and per-vehicle enter/exit tracking."""
from __future__ import annotations

import json
import math
import uuid
from typing import Dict, List, Optional, Tuple

DEFAULT_ZONES = [
    {"id": "ops-area", "name": "Bengaluru Operating Area", "kind": "allowed",
     "shape": "circle", "center": [12.9716, 77.5946], "radius_m": 7000},
    {"id": "school-zone", "name": "Cubbon Park School Zone", "kind": "restricted",
     "shape": "circle", "center": [12.9763, 77.5929], "radius_m": 250},
    {"id": "no-go-east", "name": "Old Airport Rd No-Go", "kind": "restricted",
     "shape": "polygon",
     "points": [[12.962, 77.636], [12.962, 77.648], [12.953, 77.648], [12.953, 77.636]]},
]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _in_polygon(lat: float, lon: float, pts: List[List[float]]) -> bool:
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        yi, xi = pts[i]
        yj, xj = pts[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


class Zone:
    def __init__(self, d: dict):
        self.id: str = d["id"]
        self.name: str = d.get("name", d["id"])
        self.kind: str = d.get("kind", "restricted")  # restricted: entering is bad; allowed: leaving is bad
        if self.kind not in ("restricted", "allowed"):
            raise ValueError("zone kind must be 'restricted' or 'allowed': %s" % self.id)
        self.shape: str = d.get("shape", "circle")
        self.center: Optional[Tuple[float, float]] = tuple(d["center"]) if "center" in d else None
        self.radius_m: float = float(d.get("radius_m", 0))
        self.points: List[List[float]] = d.get("points", [])
        self.raw = d

    def contains(self, lat: float, lon: float) -> bool:
        if self.shape == "circle":
            return haversine_m(lat, lon, self.center[0], self.center[1]) <= self.radius_m
        return _in_polygon(lat, lon, self.points)


MIN_RADIUS_M, MAX_RADIUS_M, MAX_POINTS = 30.0, 25000.0, 200


def _coord(p) -> List[float]:
    lat, lon = float(p[0]), float(p[1])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("coordinate out of range")
    return [round(lat, 6), round(lon, 6)]


def parse_zone(payload: dict) -> dict:
    """Validate a user-drawn zone and return the spec to store. Raises ValueError with a readable message."""
    if not isinstance(payload, dict):
        raise ValueError("zone must be an object")
    kind = payload.get("kind")
    if kind not in ("restricted", "allowed"):
        raise ValueError("kind must be 'restricted' or 'allowed'")
    name = str(payload.get("name") or "").strip()[:60] or "Custom zone"
    spec = {"id": "zone-" + uuid.uuid4().hex[:8], "name": name, "kind": kind, "custom": True}
    try:
        if payload.get("shape") == "circle":
            radius = float(payload["radius_m"])
            if not (MIN_RADIUS_M <= radius <= MAX_RADIUS_M):
                raise ValueError("radius must be between %d m and %d km" % (MIN_RADIUS_M, MAX_RADIUS_M // 1000))
            spec.update(shape="circle", center=_coord(payload["center"]), radius_m=round(radius, 1))
        elif payload.get("shape") == "polygon":
            pts = [_coord(p) for p in payload["points"]]
            if not (3 <= len(pts) <= MAX_POINTS):
                raise ValueError("a polygon needs between 3 and %d points" % MAX_POINTS)
            spec.update(shape="polygon", points=pts)
        else:
            raise ValueError("shape must be 'circle' or 'polygon'")
    except (KeyError, TypeError, IndexError) as exc:
        raise ValueError("missing or malformed field: %s" % exc)
    return spec


def load_zones(path: str = "") -> List[Zone]:
    data = DEFAULT_ZONES
    if path:
        with open(path) as fh:
            data = json.load(fh)
    return [Zone(z) for z in data]


class GeofenceTracker:
    """Remembers which zones each vehicle is inside; reports enter/exit transitions."""

    def __init__(self, zones: List[Zone]):
        self.zones = zones
        self._inside: Dict[str, Dict[str, bool]] = {}

    def set_zones(self, zones: List[Zone]) -> None:
        self.zones = zones
        ids = {z.id for z in zones}
        for state in self._inside.values():
            for zid in [k for k in state if k not in ids]:
                del state[zid]

    def update(self, device: str, lat: float, lon: float) -> Tuple[List[dict], List[str]]:
        """Returns (transitions, zone_ids_currently_inside).

        The first sighting of a vehicle only sets state for 'restricted' zones' enter and
        'allowed' zones' exit when the vehicle is already in violation, so a vehicle that
        starts outside the ops area is still flagged once.
        """
        prev = self._inside.get(device)
        state: Dict[str, bool] = {}
        transitions: List[dict] = []
        for z in self.zones:
            now_in = z.contains(lat, lon)
            state[z.id] = now_in
            # a zone unseen by this vehicle (new, or first sighting) assumes: outside restricted zones, inside allowed ones
            was_in = prev.get(z.id, z.kind == "allowed") if prev is not None else (z.kind == "allowed")
            if now_in and not was_in:
                transitions.append({"zone": z, "event": "enter"})
            elif was_in and not now_in:
                transitions.append({"zone": z, "event": "exit"})
        self._inside[device] = state
        return transitions, [zid for zid, v in state.items() if v]

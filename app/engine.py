"""Fleet intelligence engine: validation, incident detection and explainable risk scoring.

Incidents are *episodes*: an overspeed that lasts 40 events is one incident, not 40.
Risk is computed from episodes inside a rolling window, with a cap per signal.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .config import ForecastConfig, RiskConfig
from .forecast import FleetForecaster
from .roads import RoadNetwork
from .geofence import GeofenceTracker, Zone
from .maintenance import MaintTracker


TZ_S = float(os.getenv("TZ_OFFSET_MIN", "330")) * 60.0      # local time for the online-hours counter


class ValidationError(ValueError):
    pass


def parse_ts(value) -> float:
    if value is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValidationError("bad timestamp: %r" % value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _num(raw: dict, *keys):
    for k in keys:
        v = raw.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def normalize(raw: dict) -> dict:
    """Validate and normalise one telemetry event.

    Accepts the Condense fleet-telemetry schema (asset_id, speed_kmh, engine_temp_c, gps{latitude,longitude}, ...)
    and the older flat schema (deviceId, speed, engineTemperature, latitude, longitude). Optional signals used by
    the maintenance predictor (coolant, battery, tyre pressure, rpm, odometer) are carried through when present.
    """
    if not isinstance(raw, dict):
        raise ValidationError("event must be an object")
    gps = raw.get("gps") if isinstance(raw.get("gps"), dict) else {}
    try:
        device = str(raw.get("asset_id") or raw.get("device_id") or raw["deviceId"])
        lat = float(gps["latitude"] if "latitude" in gps else raw["latitude"])
        lon = float(gps["longitude"] if "longitude" in gps else raw["longitude"])
        speed = float(raw["speed_kmh"] if "speed_kmh" in raw else raw["speed"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError("missing/invalid field: %s" % exc)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValidationError("lat/lon out of range")
    if speed < 0 or speed > 400:
        raise ValidationError("speed out of range")
    ign = raw.get("ignition_on", raw.get("ignition", True))
    return {
        "deviceId": device,
        "ts": parse_ts(raw.get("timestamp")),
        "lat": lat,
        "lon": lon,
        "speed": speed,
        "temp": _num(raw, "engine_temp_c", "engineTemperature"),
        "fuel": _num(raw, "fuel_level_pct", "fuelLevel"),
        "ignition": bool(ign),
        "coolant": _num(raw, "coolant_temp_c"),
        "battery": _num(raw, "battery_voltage"),
        "tyre_f": _num(raw, "tyre_pressure_front_psi"),
        "tyre_r": _num(raw, "tyre_pressure_rear_psi"),
        "rpm": _num(raw, "engine_rpm"),
        "odo": _num(raw, "odometer_km"),
        "heading": _num(raw, "heading_deg"),
        "model": raw.get("make_model"),
        "fuel_type": raw.get("fuel_type"), "body_type": raw.get("body_type"), "cab_state": raw.get("cab_state"), "platform": raw.get("platform"),
        "trip_id": raw.get("trip_id"), "loaded": bool(raw["loaded"]) if raw.get("loaded") is not None else None,
    }


def risk_level(score: float) -> str:
    return "low" if score < 30 else "medium" if score < 60 else "high" if score < 80 else "critical"


class VehicleState:
    def __init__(self, device: str):
        self.device = device
        self.last: Optional[dict] = None
        self.episodes: List[dict] = []           # {type, ts, severity, points_hint, ...}
        self.overspeed: Optional[dict] = None    # active overspeed episode
        self.os_since: Optional[float] = None    # when a not-yet-confirmed overspeed started
        self.os_peak = 0.0
        self.temp_level = 0                      # 0 ok, 1 warn, 2 critical
        self.temp_episode: Optional[dict] = None
        self.geo_open: Dict[str, dict] = {}      # zone_id -> open violation episode
        self.last_brake_ts = -1e9
        self.zones_inside: List[str] = []
        self.road: Optional[dict] = None         # road the vehicle is on (name, limit)
        self.limit: float = 0.0
        self.score = 0.0
        self.explanation: List[dict] = []
        # session driving stats for driver scorecards
        self.distance_m = 0.0
        self.active_s = 0.0
        self.over_s = 0.0                        # seconds spent more than 3 km/h over the limit
        self.st: Dict[str, object] = {"overspeed": 0, "closed": 0, "excess_sum": 0.0, "roads": {}, "brake": 0,
                                      "brake_junction": 0, "geofence": 0, "zones": {}, "engine": 0}
        self.fc_cache: Optional[dict] = None
        self.fc_ts = -1e18
        self.maint = MaintTracker()
        self.online_s = 0.0                       # seconds not offline since local midnight
        self.online_day = None
        self.model: Optional[str] = None


class FleetEngine:
    def __init__(self, cfg: RiskConfig, zones: List[Zone], fcfg: Optional[ForecastConfig] = None,
                 stations: Optional[List[dict]] = None, roads: Optional[RoadNetwork] = None):
        self.roads = roads
        self.cfg = cfg
        self.zones = zones
        self.fc = FleetForecaster(fcfg or ForecastConfig(), cfg, stations)
        self.geo = GeofenceTracker(zones)
        self.vehicles: Dict[str, VehicleState] = {}

    # -- scoring ---------------------------------------------------------
    def score(self, vs: VehicleState, now: float) -> Tuple[float, List[dict]]:
        c = self.cfg
        eps = [e for e in vs.episodes if now - e["ts"] <= c.window_s]
        parts: List[dict] = []

        def add(signal: str, raw_points: float, cap: float, detail: str):
            if raw_points <= 0:
                return
            pts = min(raw_points, cap)
            note = detail + (" (capped at %g)" % cap if raw_points > cap else "")
            parts.append({"signal": signal, "points": round(pts, 1), "detail": note})

        over = [e for e in eps if e["type"] == "overspeed"]
        if over:
            raw = sum(min(c.overspeed_max_per_episode,
                          c.overspeed_base + c.overspeed_per_excess_kmh * e["peak_excess"]) for e in over)
            worst_ep = max(over, key=lambda e: e["peak_excess"])
            add("overspeed", raw, c.overspeed_cap,
                "%d overspeed episode(s), worst %.0f km/h over the %g km/h limit"
                % (len(over), worst_ep["peak_excess"], worst_ep.get("limit", c.speed_limit_kmh)))
        geo = [e for e in eps if e["type"] == "geofence"]
        if geo:
            add("geofence", c.geofence_per_episode * len(geo), c.geofence_cap,
                "%d geofence violation(s): %s" % (len(geo), ", ".join(sorted({e["zone_name"] for e in geo}))))
        temp = [e for e in eps if e["type"] == "engine_temp"]
        if temp:
            raw = sum(c.temp_critical_points if e["level"] == 2 else c.temp_warn_points for e in temp)
            add("engine_temp", raw, c.temp_cap,
                "%d engine temperature episode(s), peak %.0f C" % (len(temp), max(e["peak"] for e in temp)))
        brakes = [e for e in eps if e["type"] == "harsh_braking"]
        if brakes:
            add("harsh_braking", c.brake_per_episode * len(brakes), c.brake_cap,
                "%d harsh braking event(s)" % len(brakes))
        if len(eps) >= c.repeat_threshold:
            add("repeat_incidents", c.repeat_points, c.repeat_points,
                "%d incidents in the last %d min" % (len(eps), c.window_s // 60))
        total = min(100.0, sum(p["points"] for p in parts))
        return round(total, 1), parts

    # -- main entry ------------------------------------------------------
    def process(self, ev: dict, forecast: bool = True) -> Tuple[dict, List[dict]]:
        c = self.cfg
        vs = self.vehicles.setdefault(ev["deviceId"], VehicleState(ev["deviceId"]))
        prev = vs.last
        if prev is not None and ev["ts"] < prev["ts"]:
            raise ValidationError("out-of-order event ignored")
        incidents: List[dict] = []
        ts, dev = ev["ts"], ev["deviceId"]

        def emit(type_: str, severity: str, title: str, detail: dict):
            incidents.append({"deviceId": dev, "ts": ts, "type": type_, "severity": severity,
                              "title": title, "detail": detail,
                              "lat": ev["lat"], "lon": ev["lon"]})

        # Overspeed (one incident per episode, escalation to critical emits once more)
        road = self.roads.match(ev["lat"], ev["lon"]) if self.roads else None
        limit = float(road["limit"]) if road else c.speed_limit_kmh      # per-road limit, else the global default
        vs.road, vs.limit = road, limit
        crit_excess = min(c.overspeed_critical_excess, 0.6 * limit)       # 30 km/h over, or 60% over a low limit
        road_name = road["name"] if road and road["name"] else None
        excess = ev["speed"] - limit
        if prev is not None:                                              # distance driven and time over the limit
            dt0 = ts - prev["ts"]
            if 0 < dt0 <= 30:
                d = math.hypot((ev["lat"] - prev["lat"]) * 110540.0,
                               (ev["lon"] - prev["lon"]) * 111320.0 * math.cos(math.radians(ev["lat"])))
                if d < 5000:
                    vs.distance_m += d
                vs.active_s += dt0
                if excess > 3.0:
                    vs.over_s += dt0
        over = excess > c.overspeed_tolerance_kmh
        if over and vs.overspeed is None:                                  # candidate: must be sustained to count
            if vs.os_since is None:
                vs.os_since, vs.os_peak = ts, excess
            vs.os_peak = max(vs.os_peak, excess)
            if ts - vs.os_since >= c.overspeed_min_s:
                crit = vs.os_peak >= crit_excess
                key = road_name or (("%s road" % road["cls"]) if road else "unmapped road")
                vs.overspeed = {"type": "overspeed", "ts": ts, "peak_excess": vs.os_peak, "critical": crit, "limit": limit,
                                "road": key}
                vs.os_since = None
                vs.episodes.append(vs.overspeed)
                vs.st["overspeed"] += 1
                vs.st["roads"].setdefault(key, [0, limit, 0.0])[0] += 1
                emit("overspeed", "critical" if crit else "warning",
                     "Overspeed: %.0f km/h (limit %g)" % (ev["speed"], limit),
                     {"speed": ev["speed"], "limit": limit, "road": road_name, "cls": road["cls"] if road else None})
        elif not over and vs.overspeed is None:
            vs.os_since = None
        if vs.overspeed is not None and excess > 0:
            vs.overspeed["peak_excess"] = max(vs.overspeed["peak_excess"], excess)
            if excess >= crit_excess and not vs.overspeed["critical"]:
                vs.overspeed["critical"] = True
                emit("overspeed", "critical", "Overspeed escalated: %.0f km/h" % ev["speed"],
                     {"speed": ev["speed"], "limit": limit, "road": road_name, "escalation": True})
        elif vs.overspeed is not None and excess <= -c.hysteresis:
            ep = vs.overspeed
            vs.st["closed"] += 1
            vs.st["excess_sum"] += ep["peak_excess"]
            vs.st["roads"].setdefault(ep["road"], [0, ep["limit"], 0.0])[2] += ep["peak_excess"]
            vs.overspeed = None

        # Engine temperature
        t = ev["temp"]
        if t is not None:
            level = 2 if t >= c.temp_critical_c else 1 if t >= c.temp_warn_c else 0
            if level > vs.temp_level:
                if vs.temp_episode is None:
                    vs.temp_episode = {"type": "engine_temp", "ts": ts, "level": level, "peak": t}
                    vs.episodes.append(vs.temp_episode)
                    vs.st["engine"] += 1
                else:
                    vs.temp_episode["level"] = level
                    vs.temp_episode["peak"] = max(vs.temp_episode["peak"], t)
                vs.temp_level = level
                emit("engine_temp", "critical" if level == 2 else "warning",
                     "Engine temperature %s: %.0f C" % ("critical" if level == 2 else "high", t),
                     {"temp": t, "warn": c.temp_warn_c, "critical": c.temp_critical_c})
            elif vs.temp_episode is not None:
                vs.temp_episode["peak"] = max(vs.temp_episode["peak"], t)
            if t < c.temp_warn_c - c.hysteresis:
                vs.temp_level, vs.temp_episode = 0, None
            elif vs.temp_level == 2 and t < c.temp_critical_c - c.hysteresis:
                vs.temp_level = 1

        # Harsh braking (derived from consecutive speeds)
        if prev is not None:
            dt = ev["ts"] - prev["ts"]
            if 0.5 <= dt <= 15:
                decel = (prev["speed"] - ev["speed"]) / dt
                if decel >= c.harsh_brake_kmh_per_s and ts - vs.last_brake_ts >= c.harsh_brake_cooldown_s:
                    vs.last_brake_ts = ts
                    vs.episodes.append({"type": "harsh_braking", "ts": ts})
                    at_j = bool(self.roads and self.roads.junction_near(ev["lat"], ev["lon"]))
                    vs.st["brake"] += 1
                    if at_j:
                        vs.st["brake_junction"] += 1
                    emit("harsh_braking", "critical" if decel >= 2 * c.harsh_brake_kmh_per_s else "warning",
                         "Harsh braking: %.0f to %.0f km/h in %.1fs" % (prev["speed"], ev["speed"], dt),
                         {"from": prev["speed"], "to": ev["speed"], "decel_kmh_s": round(decel, 1), "atJunction": at_j})

        # Geofence
        self._geofence_step(vs, ev, ts, emit)

        vs.episodes = [e for e in vs.episodes if ts - e["ts"] <= c.window_s]
        vs.last = ev
        vs.score, vs.explanation = self.score(vs, ts)
        for inc in incidents:
            inc["score_after"] = vs.score
        self.fc.update(dev, ev, incidents)
        vs.maint.update(ev, vs.st["engine"])
        if ev.get("cab_state") is not None:
            day = int((ts + TZ_S) // 86400)
            if vs.online_day != day:
                vs.online_day, vs.online_s = day, 0.0
            if prev is not None and prev.get("cab_state") not in (None, "offline") and 0 < ts - prev["ts"] <= 30:
                vs.online_s += ts - prev["ts"]
        if ev.get("model"):
            vs.model = ev["model"]
        return self.snapshot(vs, forecast), incidents

    # -- geofences -------------------------------------------------------------
    def _geofence_step(self, vs: VehicleState, ev: dict, ts: float, emit) -> None:
        transitions, inside = self.geo.update(vs.device, ev["lat"], ev["lon"])
        vs.zones_inside = inside
        for tr in transitions:
            z: Zone = tr["zone"]
            violating = (z.kind == "restricted" and tr["event"] == "enter") or \
                        (z.kind == "allowed" and tr["event"] == "exit")
            if violating:
                ep = {"type": "geofence", "ts": ts, "zone_id": z.id, "zone_name": z.name}
                vs.episodes.append(ep)
                vs.geo_open[z.id] = ep
                vs.st["geofence"] += 1
                vs.st["zones"][z.name] = vs.st["zones"].get(z.name, 0) + 1
                emit("geofence", "critical" if z.kind == "restricted" else "warning",
                     ("Entered restricted zone: %s" if z.kind == "restricted" else "Left allowed area: %s") % z.name,
                     {"zone_id": z.id, "zone": z.name, "event": tr["event"], "kind": z.kind})
            else:
                vs.geo_open.pop(z.id, None)
                emit("geofence_info", "info", "%s %s" % ("Entered" if tr["event"] == "enter" else "Left", z.name),
                     {"zone_id": z.id, "zone": z.name, "event": tr["event"], "kind": z.kind})

    def set_zones(self, zones: List[Zone]) -> None:
        """Replace the active geofences (zones drawn or deleted at runtime)."""
        self.zones = zones
        self.geo.set_zones(zones)
        ids = {z.id for z in zones}
        for vs in self.vehicles.values():
            vs.geo_open = {k: v for k, v in vs.geo_open.items() if k in ids}

    def refresh_geofences(self, now: float) -> List[dict]:
        """Re-evaluate every vehicle's last position against the current zones, so a new zone takes effect instantly."""
        out: List[dict] = []
        for vs in self.vehicles.values():
            ev = vs.last
            if not ev:
                continue
            found: List[dict] = []

            def emit(type_: str, severity: str, title: str, detail: dict, _ev=ev, _d=vs.device):
                found.append({"deviceId": _d, "ts": now, "type": type_, "severity": severity, "title": title,
                              "detail": detail, "lat": _ev["lat"], "lon": _ev["lon"]})

            self._geofence_step(vs, ev, now, emit)
            if found:
                vs.score, vs.explanation = self.score(vs, max(now, ev["ts"]))
                for inc in found:
                    inc["score_after"] = vs.score
                out.extend(found)
        return out

    def snapshot(self, vs: VehicleState, forecast: bool = True) -> dict:
        ev = vs.last or {}
        fc = None
        if ev and forecast:
            refresh = self.fc.cfg.forecast_refresh_s
            if vs.fc_cache is not None and refresh > 0 and ev["ts"] - vs.fc_ts < refresh:
                fc = vs.fc_cache                                   # recent enough: reuse
            else:
                fc = self.fc.predict(
                    vs.device, ev["ts"], vs.score, lambda t: self.score(vs, t),
                    lambda t: sum(1 for e in vs.episodes if t - e["ts"] <= self.cfg.window_s))
                vs.fc_cache, vs.fc_ts = fc, ev["ts"]
        return {
            "deviceId": vs.device, "ts": ev.get("ts"), "lat": ev.get("lat"), "lon": ev.get("lon"),
            "speed": ev.get("speed"), "engineTemperature": ev.get("temp"), "fuelLevel": ev.get("fuel"),
            "ignition": ev.get("ignition"), "riskScore": vs.score, "riskLevel": risk_level(vs.score),
            "explanation": vs.explanation, "zonesInside": vs.zones_inside,
            "tempLevel": vs.temp_level, "overspeeding": vs.overspeed is not None,
            "violations": [e["zone_name"] for e in vs.geo_open.values()],
            "road": vs.road["name"] if vs.road and vs.road["name"] else None,
            "speedLimit": vs.limit or self.cfg.speed_limit_kmh,
            "forecast": fc, "maintenance": vs.maint.report(), "model": vs.model, "odometerKm": ev.get("odo"),
            "fuelType": ev.get("fuel_type"), "bodyType": ev.get("body_type"), "cabState": ev.get("cab_state"), "platform": ev.get("platform"), "loaded": ev.get("loaded"),
            "tripId": ev.get("trip_id"), "onlineHours": round(vs.online_s / 3600.0, 2),
        }

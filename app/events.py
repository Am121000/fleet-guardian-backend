"""City events (tech-park shift changes, stadium matches, concerts) and their effect on the fleet.

Events arrive on the same Kafka topic / HTTP endpoint as telemetry (event_type "city_event") and are upserted by
event_id. For each live or upcoming event we measure what the fleet is doing near the venue: how many vehicles are
close and how much slower they drive than the rest of the fleet (a congestion index).
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from .engine import ValidationError, parse_ts
from .geofence import haversine_m

CATEGORIES = {"tech_park", "stadium", "concert", "expo", "other"}
KEEP_ENDED_S = 3600.0


class EventManager:
    def __init__(self):
        self.events: Dict[str, dict] = {}
        self.received = 0

    def upsert(self, raw: dict) -> dict:
        try:
            eid = str(raw["event_id"])
            ev = {
                "id": eid, "name": str(raw.get("name") or eid), "category": raw.get("category") if raw.get("category") in CATEGORIES else "other",
                "venue": str(raw.get("venue") or ""), "lat": float(raw["lat"]), "lon": float(raw["lon"]),
                "radius_m": max(100.0, min(float(raw.get("radius_m") or 600.0), 5000.0)),
                "start": parse_ts(raw["start"]), "end": parse_ts(raw["end"]),
                "attendance": int(raw.get("expected_attendance") or 0), "impact": raw.get("impact") or "medium",
                "synthetic": bool(raw.get("synthetic", False)),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("bad event: %s" % exc)
        if not (-90 <= ev["lat"] <= 90 and -180 <= ev["lon"] <= 180) or ev["end"] <= ev["start"]:
            raise ValidationError("bad event: location or time range")
        self.events[eid] = ev
        self.received += 1
        return ev

    @staticmethod
    def status(ev: dict, now: float) -> str:
        return "upcoming" if now < ev["start"] else "active" if now <= ev["end"] else "ended"

    def visible(self, now: float) -> List[dict]:
        out = [e for e in self.events.values() if now - e["end"] <= KEEP_ENDED_S]
        out.sort(key=lambda e: (self.status(e, now) == "ended", e["start"]))
        return out

    def near(self, lat: float, lon: float, now: float) -> List[str]:
        """Names of live events whose affected area (2x radius) contains this position."""
        if not self.events:
            return []
        return [e["name"] for e in self.events.values()
                if e["start"] <= now <= e["end"] and haversine_m(lat, lon, e["lat"], e["lon"]) <= 2 * e["radius_m"]]

    def analysis(self, vehicles: Dict[str, object], now: float) -> List[dict]:
        pos = [(v.device, v.last["lat"], v.last["lon"], v.last["speed"]) for v in vehicles.values()
               if v.last and now - v.last["ts"] <= 60]
        moving = [p[3] for p in pos if p[3] > 3]
        fleet_avg = sum(moving) / len(moving) if moving else None
        out = []
        for e in self.visible(now):
            st = self.status(e, now)
            area = 2 * e["radius_m"]
            near = [(d, s) for d, la, lo, s in pos if haversine_m(la, lo, e["lat"], e["lon"]) <= area]
            near_moving = [s for _, s in near if s > 3]
            near_avg = sum(near_moving) / len(near_moving) if near_moving else None
            congestion = None
            if st == "active" and near_avg is not None and fleet_avg and len(moving) >= 3:
                congestion = max(0.0, min(1.0, 1.0 - near_avg / fleet_avg))
            if st == "ended":
                advice = "Event ended; traffic around %s should be clearing." % (e["venue"] or e["name"])
            elif st == "upcoming":
                mins = max(1, round((e["start"] - now) / 60))
                advice = "Starts in about %d min. Expect %s traffic near %s; plan routes around it." % (
                    mins, e["impact"], e["venue"] or e["name"])
            elif congestion is None:
                advice = "Live now. No fleet vehicles near the venue right now."
            elif congestion >= 0.35:
                advice = "Heavy slowdown: vehicles near the venue move %.0f%% slower than the fleet. Reroute or delay trips." % (100 * congestion)
            elif congestion >= 0.15:
                advice = "Moderate slowdown near the venue (%.0f%% slower than the fleet). Allow extra time." % (100 * congestion)
            else:
                advice = "Traffic near the venue is flowing normally for now."
            out.append({
                **e, "status": st, "minutesToStart": round((e["start"] - now) / 60, 1) if st == "upcoming" else None,
                "minutesLeft": round((e["end"] - now) / 60, 1) if st == "active" else None,
                "vehiclesNear": len(near), "devicesNear": [d for d, _ in near][:20],
                "avgSpeedNear": round(near_avg, 1) if near_avg is not None else None,
                "fleetAvgSpeed": round(fleet_avg, 1) if fleet_avg is not None else None,
                "congestion": round(congestion, 2) if congestion is not None else None, "advice": advice,
            })
        return out

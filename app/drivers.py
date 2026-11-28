"""Driver safety scorecards, leaderboard and rule-based coaching tips.

The telemetry schema carries no driver identity, so each vehicle is treated as one driver. Names are synthetic
(derived from the device id) unless DRIVERS_FILE maps device ids to real names: {"VH-1001": "A. Rao", ...}.
Scores come from session statistics the engine already tracks: distance driven, time over the limit, speeding
episodes (by road), hard braking (and whether it happened at a junction), zone violations and engine overheating.
"""
from __future__ import annotations

import json
import os
import zlib
from typing import Dict, List, Optional

FIRST = ["Aarav", "Vihaan", "Arjun", "Rohan", "Karan", "Ishaan", "Aditya", "Kabir", "Dev", "Ravi", "Sanjay", "Manoj",
         "Priya", "Ananya", "Diya", "Meera", "Kavya", "Neha", "Pooja", "Isha", "Suresh", "Mahesh", "Naveen", "Vikram",
         "Deepak", "Anil", "Harish", "Kiran", "Lakshmi", "Sunita", "Rekha", "Geeta", "Farhan", "Imran", "Salman", "Zoya"]
LAST = ["Kumar", "Sharma", "Reddy", "Nair", "Iyer", "Gowda", "Patil", "Rao", "Shetty", "Menon", "Joshi", "Naidu",
        "Bhat", "Hegde", "Pillai", "Das", "Singh", "Khan", "Mehta", "Kulkarni"]

# Penalty model: points lost per incident rate (per 100 km), each capped so one habit cannot zero a score.
W = {"overspeed": (1.0, 35.0), "brake": (2.0, 25.0), "geofence": (3.0, 20.0), "engine": (1.5, 10.0)}
OVER_TIME_W, OVER_TIME_CAP = 100.0, 10.0       # 100 pts per 100% of driving time over the limit, capped at 10
MIN_KM = 5.0                                    # rates are computed over at least this distance
CALIBRATING_KM = 3.0


class DriverDirectory:
    def __init__(self, path: str = ""):
        self.names: Dict[str, str] = {}
        if path and os.path.exists(path):
            with open(path) as fh:
                self.names = {str(k): str(v) for k, v in json.load(fh).items()}

    def name(self, device: str) -> str:
        if device in self.names:
            return self.names[device]
        h = zlib.crc32(device.encode())
        return "%s %s" % (FIRST[h % len(FIRST)], LAST[(h // 7) % len(LAST)])


def grade(score: float) -> str:
    return "A" if score >= 90 else "B" if score >= 80 else "C" if score >= 65 else "D"


def scorecard(vs, name: str) -> dict:
    """Safety scorecard for one vehicle/driver from the engine's VehicleState."""
    st = vs.st
    km = vs.distance_m / 1000.0
    per100 = 100.0 / max(km, MIN_KM)
    over_frac = (vs.over_s / vs.active_s) if vs.active_s > 0 else 0.0
    n_over, n_brake, n_geo, n_eng = st["overspeed"], st["brake"], st["geofence"], st["engine"]

    # With little distance driven a single event would look like a huge per-100-km rate, so penalties phase in
    # linearly until the driver has covered CALIBRATING_KM (their score starts near 100 and settles as evidence grows).
    phase = min(1.0, km / CALIBRATING_KM)

    def pen(key: str, count: int) -> float:
        w, cap = W[key]
        return phase * min(cap, w * count * per100)

    parts = [
        ("overspeed", "Speeding", pen("overspeed", n_over),
         "%d episode%s, %.1f per 100 km" % (n_over, "" if n_over == 1 else "s", n_over * per100)),
        ("time_over", "Time over the limit", phase * min(OVER_TIME_CAP, OVER_TIME_W * over_frac),
         "%.1f%% of driving time" % (100 * over_frac)),
        ("brake", "Hard braking", pen("brake", n_brake),
         "%d event%s, %d at junctions" % (n_brake, "" if n_brake == 1 else "s", st["brake_junction"])),
        ("geofence", "Zone violations", pen("geofence", n_geo), "%d violation%s" % (n_geo, "" if n_geo == 1 else "s")),
        ("engine", "Engine overheating", pen("engine", n_eng), "%d episode%s" % (n_eng, "" if n_eng == 1 else "s")),
    ]
    score = max(0.0, 100.0 - sum(p[2] for p in parts))
    return {
        "deviceId": vs.device, "driver": name, "score": round(score), "grade": grade(score),
        "distance_km": round(km, 1), "active_min": round(vs.active_s / 60.0, 1),
        "calibrating": km < CALIBRATING_KM,
        "breakdown": [{"key": k, "label": l, "penalty": round(p, 1), "detail": d} for k, l, p, d in parts],
        "tips": tips(vs, over_frac),
        "stats": {"overspeed": n_over, "hardBraking": n_brake, "brakingAtJunctions": st["brake_junction"],
                  "zoneViolations": n_geo, "engineEpisodes": n_eng, "timeOverLimitPct": round(100 * over_frac, 1)},
    }


def tips(vs, over_frac: float) -> List[dict]:
    """Plain-language coaching derived from the driver's own patterns."""
    st, out = vs.st, []
    b, bj = st["brake"], st["brake_junction"]
    if b >= 2 and bj / b >= 0.5:
        out.append({"level": "high", "title": "Hard braking at junctions",
                    "body": "%d of %d hard stops happened within 45 m of a junction. Start easing off earlier when "
                            "a junction is ahead, and cover the brake as you approach." % (bj, b)})
    elif b >= 2:
        out.append({"level": "medium", "title": "Hard braking",
                    "body": "%d hard stops this session. Keep a longer following distance and look further ahead "
                            "so you can slow down gradually." % b})
    roads = st["roads"]
    if st["overspeed"] >= 2 and roads:
        name, (cnt, limit, excess_sum) = max(roads.items(), key=lambda kv: kv[1][0])
        closed = max(1, int(round(cnt * 0.9)))
        avg = excess_sum / closed if excess_sum else 0.0
        extra = " by about %d km/h" % round(avg) if avg >= 1 else ""
        out.append({"level": "high" if st["overspeed"] >= 4 else "medium", "title": "Speeding on %s" % name,
                    "body": "%d of %d speeding episodes were on %s (limit %d km/h), over the limit%s. Watch the "
                            "speedometer on this road." % (cnt, st["overspeed"], name, limit, extra)})
    if over_frac >= 0.05:
        out.append({"level": "medium", "title": "Above the limit too often",
                    "body": "%.0f%% of driving time was above the speed limit. Using cruise control or a speed "
                            "alert can help." % (100 * over_frac)})
    if st["geofence"] and st["zones"]:
        zone, n = max(st["zones"].items(), key=lambda kv: kv[1])
        out.append({"level": "high", "title": "Restricted area: %s" % zone,
                    "body": "Entered or left the permitted area %d time%s around %s. Review the planned route "
                            "before departure." % (n, "" if n == 1 else "s", zone)})
    if st["engine"]:
        out.append({"level": "medium", "title": "Engine overheating",
                    "body": "Engine overheated %d time%s. Avoid long idling and hard acceleration in traffic, and "
                            "book a cooling system check." % (st["engine"], "" if st["engine"] == 1 else "s")})
    if not out:
        out.append({"level": "good", "title": "Great driving",
                    "body": "No hard braking, speeding patterns or zone violations this session. Keep it up."})
    return out


def rank_cards(vehicles: Dict[str, object], directory: DriverDirectory) -> List[dict]:
    """Scorecards (without tips) for every vehicle that has reported, ranked best first."""
    cards = []
    for vs in vehicles.values():
        if vs.last is None:
            continue
        c = scorecard(vs, directory.name(vs.device))
        c.pop("tips"); c.pop("breakdown")
        cards.append(c)
    # higher score first; ties broken by more distance driven (more evidence), then id
    cards.sort(key=lambda c: (-c["score"], -c["distance_km"], c["deviceId"]))
    for i, c in enumerate(cards, 1):
        c["rank"] = i
    return cards


def leaderboard(cards: List[dict], limit: int = 10) -> dict:
    n = len(cards)
    avg = round(sum(c["score"] for c in cards) / n, 1) if n else None
    return {"count": n, "fleetAverage": avg, "best": cards[:limit],
            "worst": list(reversed(cards[-limit:])) if n > limit else [],
            "distribution": {g: sum(1 for c in cards if c["grade"] == g) for g in "ABCD"}}

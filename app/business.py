"""Cab-fleet business layer: trips from ride-hailing platforms, fees, costs, KPIs and insights.

Everything here is derived from `cab_trip` events (started / completed / cancelled) plus the cab's own telemetry.
Platform fees, fuel prices, driver pay and fixed costs are ASSUMPTIONS held in one config (DEFAULT_PLATFORMS and
DEFAULT_COSTS, optionally overridden by a JSON file named in BUSINESS_CONFIG_FILE). They are not real platform rates.

Insights are rule based and explain themselves: every one carries the numbers it rests on and the sample size, and
rules stay silent when there is too little data.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from typing import Dict, List, Optional

from .engine import ValidationError, parse_ts

DEFAULT_PLATFORMS = {
    "uber": {"name": "Uber", "model": "commission", "rate": 0.20},
    "ola": {"name": "Ola", "model": "commission", "rate": 0.18},
    "rapido": {"name": "Rapido", "model": "subscription", "daily_fee": 60.0},
    "namma_yatri": {"name": "Namma Yatri", "model": "subscription", "daily_fee": 40.0},
}
DEFAULT_COSTS = {
    "fuel_price": {"petrol": 103.0, "diesel": 91.0, "cng": 86.0, "ev": 12.0},   # INR per litre / litre / kg / kWh
    "driver_per_day": 600.0,      # salary for a driver on a day the cab works (about 18,000 a month)
    "fixed_per_day": 250.0,       # insurance, permits, parking and overheads per working day. Loan EMI is NOT included (see payback)
    "maint_per_km": {"petrol": 1.2, "cng": 1.3, "diesel": 1.6, "ev": 0.8},   # servicing, tyres and repairs, INR per km
    "working_days_per_month": 26,
    "shift_hours": 10.0,          # used to turn busy hours into utilisation
    "tz_offset_min": 330,         # local time for "today", hours of day and peaks (India)
    "deadhead_kmh": 20.0,         # speed assumed while driving empty to a pickup
}
# Assumed ex-showroom prices (INR) and upkeep, for the buying comparison. Rough placeholders: edit them to match real quotes.
DEFAULT_CATALOG = {
    "Maruti Dzire": {"body": "sedan", "fuel": "cng", "price": 900000, "seats": 4},
    "Toyota Etios": {"body": "sedan", "fuel": "petrol", "price": 750000, "seats": 4},
    "Hyundai Aura": {"body": "sedan", "fuel": "cng", "price": 880000, "seats": 4},
    "Toyota Innova Crysta": {"body": "suv", "fuel": "diesel", "price": 2200000, "seats": 7, "maint_per_km": 2.0},
    "Tata Tigor EV": {"body": "sedan", "fuel": "ev", "price": 1250000, "seats": 4},
    "Maruti WagonR": {"body": "hatchback", "fuel": "cng", "price": 700000, "seats": 4},
    "Maruti Swift": {"body": "hatchback", "fuel": "petrol", "price": 720000, "seats": 4},
    "Maruti Ertiga": {"body": "suv", "fuel": "cng", "price": 1100000, "seats": 6},
}
BODY_LABEL = {"hatchback": "Hatchback", "sedan": "Sedan", "suv": "SUV / MPV"}
FUEL_LABEL = {"cng": "CNG", "petrol": "Petrol", "diesel": "Diesel", "ev": "Electric"}
PEAK_HOURS = set(range(7, 11)) | set(range(17, 21))
UNIT = {"petrol": "L", "diesel": "L", "cng": "kg", "ev": "kWh"}
MIN_CELL = 12                     # trips needed before a platform/time cell is compared


class BusinessConfig:
    def __init__(self, path: str = ""):
        self.platforms = {k: dict(v) for k, v in DEFAULT_PLATFORMS.items()}
        self.costs = json.loads(json.dumps(DEFAULT_COSTS))
        self.catalog = {k: dict(v) for k, v in DEFAULT_CATALOG.items()}
        path = path or os.getenv("BUSINESS_CONFIG_FILE", "")
        if path and os.path.exists(path):
            with open(path) as fh:
                d = json.load(fh)
            for k, v in (d.get("platforms") or {}).items():
                self.platforms.setdefault(k, {}).update(v)
            for k, v in (d.get("catalog") or {}).items():
                self.catalog.setdefault(k, {}).update(v)
            for k, v in (d.get("costs") or {}).items():
                if isinstance(v, dict):
                    self.costs.setdefault(k, {}).update(v)
                else:
                    self.costs[k] = v
        self.tz = float(self.costs["tz_offset_min"]) * 60.0

    def model_info(self, model: Optional[str], fuel: Optional[str] = None, body: Optional[str] = None) -> dict:
        c = self.catalog.get(model or "") or {}
        return {"body": c.get("body") or body or "unknown", "fuel": c.get("fuel") or fuel or "unknown", "price": float(c.get("price") or 0),
                "seats": c.get("seats")}

    def maint_rate(self, model: Optional[str], fuel: Optional[str]) -> float:
        c = self.catalog.get(model or "") or {}
        if "maint_per_km" in c:
            return float(c["maint_per_km"])
        return float(self.costs["maint_per_km"].get(fuel or "", 1.2))

    def pname(self, key: str) -> str:
        return (self.platforms.get(key) or {}).get("name") or key.replace("_", " ").title()

    def day(self, ts: float) -> int:
        return int((ts + self.tz) // 86400)

    def hour(self, ts: float) -> int:
        return int(((ts + self.tz) % 86400) // 3600)

    def assumptions(self) -> dict:
        return {"platforms": self.platforms, "costs": self.costs, "catalog": self.catalog, "peakHours": "07-11 and 17-21 local"}


def _f(raw, k, default=0.0):
    v = raw.get(k)
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def parse_trip(raw: dict) -> dict:
    """Validate one cab_trip event and normalise it."""
    try:
        tid, dev, status = str(raw["trip_id"]), str(raw["asset_id"]), str(raw["status"])
    except KeyError as exc:
        raise ValidationError("bad trip: missing %s" % exc)
    if status not in ("started", "completed", "cancelled"):
        raise ValidationError("bad trip status: %r" % status)
    plat = str(raw.get("platform") or "unknown")
    pk, dr = raw.get("pickup") or {}, raw.get("drop") or {}
    t = {"id": tid, "device": dev, "platform": plat, "status": status,
         "requested": parse_ts(raw["requested_at"]) if raw.get("requested_at") else None,
         "start": parse_ts(raw["started_at"]) if raw.get("started_at") else None,
         "end": parse_ts(raw["ended_at"]) if raw.get("ended_at") else None,
         "cancelled_at": parse_ts(raw["cancelled_at"]) if raw.get("cancelled_at") else None,
         "pickup_zone": pk.get("zone"), "drop_zone": dr.get("zone"),
         "plat_lat": pk.get("lat"), "plat_lon": pk.get("lon"), "dlat": dr.get("lat"), "dlon": dr.get("lon"),
         "dist": _f(raw, "distance_km", _f(raw, "est_distance_km")), "empty": _f(raw, "empty_km"),
         "dur": _f(raw, "duration_min"), "fare": _f(raw, "fare_gross"), "surge": _f(raw, "surge_multiplier", 1.0),
         "tip": _f(raw, "tip"), "pay": raw.get("payment_mode"),
         "rating": int(raw["rider_rating"]) if raw.get("rider_rating") is not None else None,
         "cancel_by": raw.get("cancel_by"), "fuel_type": raw.get("fuel_type"), "energy": _f(raw, "energy_used"),
         "backfill": bool(raw.get("backfill", False))}
    t["ts"] = t["end"] or t["cancelled_at"] or t["start"] or t["requested"] or parse_ts(raw.get("timestamp"))
    if status == "completed" and not t["fare"] > 0:
        raise ValidationError("bad trip: completed without a fare")
    return t


class TripLedger:
    def __init__(self):
        self.trips: Dict[str, dict] = {}
        self.active: Dict[str, dict] = {}
        self.version = 0

    def add(self, t: dict) -> dict:
        if t["status"] == "started":
            self.active[t["device"]] = t
        else:
            self.trips[t["id"]] = t
            a = self.active.get(t["device"])
            if a and a["id"] == t["id"]:
                del self.active[t["device"]]
        self.version += 1
        return t

    def between(self, since: float, until: float = 1e18) -> List[dict]:
        return [t for t in self.trips.values() if since <= t["ts"] <= until]


# ---------------------------------------------------------------------------------------------------------------
def fees_for(done: List[dict], cfg: BusinessConfig) -> Dict[str, float]:
    """Platform fee per completed trip. Subscription fees are charged once per cab, platform and working day and
    spread evenly over that day's trips on the platform."""
    fee: Dict[str, float] = {}
    groups = defaultdict(list)
    for t in done:
        m = cfg.platforms.get(t["platform"]) or {}
        model = m.get("model")
        if model == "commission":
            fee[t["id"]] = t["fare"] * float(m.get("rate", 0))
        elif model == "per_trip":
            fee[t["id"]] = float(m.get("fee", 0))
        elif model == "subscription":
            groups[(t["device"], t["platform"], cfg.day(t["ts"]))].append(t)
        else:
            fee[t["id"]] = 0.0
    for (dev, plat, day), ts in groups.items():
        per = float(cfg.platforms[plat].get("daily_fee", 0)) / len(ts)
        for t in ts:
            fee[t["id"]] = per
    return fee


def _pct(a, b):
    return a / b if b else 0.0


def analyse(trips: List[dict], cfg: BusinessConfig, now: float, since: float, models: Optional[dict] = None) -> dict:
    models = models or {}
    done = [t for t in trips if t["status"] == "completed" and since <= t["ts"] <= now + 120]
    canc = [t for t in trips if t["status"] == "cancelled" and since <= t["ts"] <= now + 120]
    fee = fees_for(done, cfg)
    price = cfg.costs["fuel_price"]
    shift_h, dh = float(cfg.costs["shift_hours"]), float(cfg.costs["deadhead_kmh"])
    today = cfg.day(now)
    elapsed_h = max(0.0, (now + cfg.tz) % 86400 / 3600.0 - 6.0)            # shift assumed to start 06:00 local
    today_w = min(1.0, max(0.12, elapsed_h / shift_h))
    for t in done:
        t["_fee"] = fee.get(t["id"], 0.0)
        t["_net"] = t["fare"] - t["_fee"] + t["tip"]
        t["_fuel"] = t["energy"] * float(price.get(t["fuel_type"], 0.0))
        t["_busy_h"] = (t["dur"] + (t["empty"] / dh * 60.0 if dh else 0.0)) / 60.0
        t["_km"] = t["dist"] + t["empty"]
        t["_peak"] = cfg.hour(t["start"] or t["ts"]) in PEAK_HOURS

    def block(rows: List[dict], canc_rows: List[dict], weight_days: float) -> dict:
        n = len(rows)
        gross = sum(t["fare"] for t in rows)
        tips = sum(t["tip"] for t in rows)
        fees = sum(t["_fee"] for t in rows)
        net = gross - fees + tips
        fuel = sum(t["_fuel"] for t in rows)
        km_l, km_e = sum(t["dist"] for t in rows), sum(t["empty"] for t in rows)
        busy = sum(t["_busy_h"] for t in rows)
        rated = [t["rating"] for t in rows if t["rating"]]
        req = n + len(canc_rows)
        return {"trips": n, "cancelled": len(canc_rows), "requests": req, "cancelRate": _pct(len(canc_rows), req),
                "gross": gross, "tips": tips, "fees": fees, "net": net, "fuel": fuel, "kmLoaded": km_l, "kmEmpty": km_e,
                "emptyShare": _pct(km_e, km_l + km_e), "busyHours": busy, "avgFare": _pct(gross, n), "avgDist": _pct(km_l, n),
                "avgRating": (sum(rated) / len(rated)) if rated else None, "ratedTrips": len(rated),
                "takeRate": _pct(fees, gross), "netPerTrip": _pct(net, n), "netPerBusyHour": _pct(net, busy),
                "netPerKm": _pct(net, km_l + km_e), "days": weight_days}

    # ---- per vehicle, with per-day costs
    by_dev: Dict[str, List[dict]] = defaultdict(list)
    for t in done:
        by_dev[t["device"]].append(t)
    canc_dev: Dict[str, List[dict]] = defaultdict(list)
    for t in canc:
        canc_dev[t["device"]].append(t)
    vehicles = []
    fleet_driver = fleet_fixed = fleet_maint = 0.0
    for dev in sorted(set(by_dev) | set(canc_dev)):
        rows, crow = by_dev.get(dev, []), canc_dev.get(dev, [])
        days = {cfg.day(t["ts"]) for t in rows}
        wdays = sum(today_w if d == today else 1.0 for d in days)
        b = block(rows, crow, wdays)
        drv, fixed = wdays * float(cfg.costs["driver_per_day"]), wdays * float(cfg.costs["fixed_per_day"])
        mdl = (models.get(dev) or {}).get("model")
        fuel_t = rows[0]["fuel_type"] if rows else None
        km_all = b["kmLoaded"] + b["kmEmpty"]
        maint = km_all * cfg.maint_rate(mdl, fuel_t)
        info = cfg.model_info(mdl, fuel_t, (models.get(dev) or {}).get("body"))
        b.update({"deviceId": dev, "model": mdl, "fuelType": fuel_t, "bodyType": info["body"], "km": km_all, "maint": maint,
                  "driverPay": drv, "fixed": fixed, "profit": b["net"] - b["fuel"] - maint - drv - fixed})
        b["profitPerDay"] = _pct(b["profit"], wdays)
        b["tripsPerDay"] = _pct(b["trips"], wdays)
        b["utilisation"] = min(1.0, _pct(b["busyHours"], shift_h * wdays))
        cut = now - 3 * 86400
        new, old = [t for t in rows if t["ts"] >= cut and t["energy"] > 0], [t for t in rows if t["ts"] < cut and t["energy"] > 0]
        eco = lambda rs: _pct(sum(t["_km"] for t in rs), sum(t["energy"] for t in rs))
        b["kmPerUnit"] = eco(rows)
        b["ecoRecent"], b["ecoBefore"] = (eco(new) if len(new) >= 8 else None), (eco(old) if len(old) >= 8 else None)
        b["unit"] = UNIT.get(b["fuelType"] or "", "")
        b["driverCancelShare"] = _pct(sum(1 for t in crow if t["cancel_by"] == "driver"), len(crow))
        mix = defaultdict(int)
        for t in rows:
            mix[t["platform"]] += 1
        b["platformMix"] = {k: round(v / len(rows), 3) for k, v in mix.items()} if rows else {}
        fleet_driver += drv
        fleet_fixed += fixed
        fleet_maint += maint
        vehicles.append(b)

    f = block(done, canc, sum(v["days"] for v in vehicles))
    f["driverPay"], f["fixed"], f["maint"] = fleet_driver, fleet_fixed, fleet_maint
    f["profit"] = f["net"] - f["fuel"] - fleet_maint - fleet_driver - fleet_fixed
    vdays = f["days"] or 1.0
    f["profitPerCabDay"] = f["profit"] / vdays
    f["tripsPerCabDay"] = f["trips"] / vdays
    f["utilisation"] = min(1.0, _pct(f["busyHours"], shift_h * vdays))
    f["margin"] = _pct(f["profit"], f["gross"])

    # ---- per platform (overall, peak, off-peak)
    platforms = []
    for key in sorted({t["platform"] for t in done} | {t["platform"] for t in canc}):
        rows, crow = [t for t in done if t["platform"] == key], [t for t in canc if t["platform"] == key]
        b = block(rows, crow, 0)
        pk, off = [t for t in rows if t["_peak"]], [t for t in rows if not t["_peak"]]
        bp, bo = block(pk, [], 0), block(off, [], 0)
        pay = defaultdict(int)
        for t in rows:
            pay[t["pay"] or "upi"] += 1
        b.update({"key": key, "name": cfg.pname(key), "model": (cfg.platforms.get(key) or {}).get("model"),
                  "share": _pct(len(rows), len(done)), "grossShare": _pct(b["gross"], f["gross"]),
                  "surgeShare": _pct(sum(1 for t in rows if t["surge"] > 1.01), len(rows)),
                  "cashShare": _pct(pay.get("cash", 0), len(rows)),
                  "peak": {"trips": bp["trips"], "netPerBusyHour": bp["netPerBusyHour"], "netPerTrip": bp["netPerTrip"]},
                  "offPeak": {"trips": bo["trips"], "netPerBusyHour": bo["netPerBusyHour"], "netPerTrip": bo["netPerTrip"]}})
        platforms.append(b)
    platforms.sort(key=lambda p: -p["net"])

    # ---- demand by hour and pickup zones
    ndays = max(1, len({cfg.day(t["ts"]) for t in done}))
    hourly = [0] * 24
    for t in done:
        hourly[cfg.hour(t["start"] or t["ts"])] += 1
    zones = defaultdict(lambda: {"trips": 0, "gross": 0.0, "byHour": defaultdict(int)})
    for t in done:
        z = zones[t["pickup_zone"] or "Unknown"]
        z["trips"] += 1
        z["gross"] += t["fare"]
        z["byHour"][cfg.hour(t["start"] or t["ts"])] += 1
    zlist = [{"zone": k, "trips": v["trips"], "avgFare": _pct(v["gross"], v["trips"]), "byHour": dict(v["byHour"])} for k, v in zones.items()]
    zlist.sort(key=lambda z: -z["trips"])
    return {"fleet": f, "platforms": platforms, "vehicles": sorted(vehicles, key=lambda v: -v["profit"]),
            "hourly": [round(h / ndays, 2) for h in hourly], "zones": zlist[:12], "days": ndays, "since": since, "now": now}


# ---------------------------------------------------------------------------------------------------------------
def _money(x):
    return "₹{:,.0f}".format(x)


def insights(a: dict, cfg: BusinessConfig, live: Dict[str, dict], events: List[dict], now: float) -> List[dict]:
    """Rule-based, explainable recommendations from the analysis, live cab state, maintenance flags and city events."""
    out: List[dict] = []
    fleet, plats, vehs = a["fleet"], a["platforms"], a["vehicles"]
    days = a["days"]
    if fleet["trips"] < 30:
        return out

    def add(kind, sev, title, body, action, impact=None, evidence=None, devices=None):
        out.append({"id": "%s-%d" % (kind, len(out)), "kind": kind, "severity": sev, "title": title, "body": body, "action": action,
                    "impactPerDay": round(impact) if impact else None, "evidence": evidence or {}, "devices": devices or []})

    # 1. which platform pays more per busy hour, peak vs off-peak
    for band, key, label in (("peak", "peak", "at peak hours (7-11, 17-21)"), ("off", "offPeak", "off-peak")):
        cells = [(p, p[key]) for p in plats if p[key]["trips"] >= MIN_CELL and p[key]["netPerBusyHour"] > 0]
        if len(cells) >= 2:
            cells.sort(key=lambda c: -c[1]["netPerBusyHour"])
            (bp, bc), (wp, wc) = cells[0], cells[-1]
            gain = bc["netPerBusyHour"] / wc["netPerBusyHour"] - 1
            if gain >= 0.12:
                hours_w = wp["busyHours"] * (wc["trips"] / max(1, wp["trips"])) / days        # busy hours a day spent on the weaker platform in this band
                impact = (bc["netPerBusyHour"] - wc["netPerBusyHour"]) * hours_w * 0.5
                add("platform", "high" if gain >= 0.25 else "medium", "%s pays more per hour %s" % (bp["name"], label),
                    "%s nets %s per busy hour %s versus %s on %s (%+.0f%%), after platform fees and tips, before fuel and wages. "
                    "Based on %d and %d trips over %d days." % (bp["name"], _money(bc["netPerBusyHour"]), label, _money(wc["netPerBusyHour"]), wp["name"], gain * 100, bc["trips"], wc["trips"], days),
                    "Prefer %s %s and keep %s for when it is busier. Moving half of those hours is worth about %s a day." % (bp["name"], label, wp["name"], _money(impact)),
                    impact, {"best": bp["key"], "worst": wp["key"], "band": band, "netPerHourBest": bc["netPerBusyHour"], "netPerHourWorst": wc["netPerBusyHour"]})
    # 2. dependency on one platform
    if plats and plats[0]["grossShare"] >= 0.55 and len(plats) > 1:
        p = plats[0]
        add("concentration", "info", "%.0f%% of fares come from %s" % (p["grossShare"] * 100, p["name"]),
            "One platform carries most of the revenue. A rule change, outage or deactivation there would hit the whole fleet.",
            "Keep at least two platforms active on every cab.", None, {"platform": p["key"], "grossShare": p["grossShare"]})
    # 3. cancellations by platform
    for p in plats:
        if p["requests"] >= 40 and p["cancelRate"] >= fleet["cancelRate"] + 0.03:
            add("cancellations", "medium", "%s cancels %.0f%% of requests" % (p["name"], p["cancelRate"] * 100),
                "That is %.0f points above the fleet average of %.0f%% (%d of %d requests). Every cancel wastes the empty drive to the pickup." % ((p["cancelRate"] - fleet["cancelRate"]) * 100, fleet["cancelRate"] * 100, p["cancelled"], p["requests"]),
                "Check who cancels (rider or driver) and consider lowering %s priority on long pickups." % p["name"], None, {"platform": p["key"], "rate": p["cancelRate"], "fleet": fleet["cancelRate"]})
    # 4. per cab: fuel economy decline (and the likely maintenance cause)
    fuel_price = cfg.costs["fuel_price"]
    for v in vehs:
        if v["ecoRecent"] and v["ecoBefore"] and v["trips"] >= 20:
            drop = 1 - v["ecoRecent"] / v["ecoBefore"]
            if drop >= 0.04:
                km_day = v["kmLoaded"] / max(1.0, v["days"]) + v["kmEmpty"] / max(1.0, v["days"])
                extra = km_day * (1 / v["ecoRecent"] - 1 / v["ecoBefore"]) * float(fuel_price.get(v["fuelType"], 0))
                m = (live.get(v["deviceId"]) or {}).get("maintenance") or {}
                cause = [f_["component"] for f_ in (m.get("findings") or []) if f_["component"] in ("Front tyre", "Rear tyre", "Cooling system")]
                why = " Likely related to the open %s issue." % " and ".join(sorted(set(cause))).lower() if cause else ""
                more = (v["ecoBefore"] / v["ecoRecent"] - 1) * 100
                add("fuel_economy", "high" if drop >= 0.08 else "medium", "%s is using %.0f%% more energy per km" % (v["deviceId"], more),
                    "Over the last 3 days it covers %.1f km per %s against %.1f before (%.0f%% fewer km for the same energy), costing about %s more a day.%s Based on %d trips." %
                    (v["ecoRecent"], v["unit"], v["ecoBefore"], drop * 100, _money(extra), why, v["trips"]),
                    "Fix the cause first: check tyre pressure and the cooling system." if cause else "Check tyre pressure, air filter and driving style.", extra,
                    {"ecoRecent": v["ecoRecent"], "ecoBefore": v["ecoBefore"], "dropPct": drop * 100}, [v["deviceId"]])
    # 5. per cab: empty km and where to wait
    best_zones = _zones_now(a, cfg, now)
    for v in vehs:
        if v["trips"] >= 25 and v["emptyShare"] >= fleet["emptyShare"] + 0.07:
            tip = (" Between %s the busiest pickup areas are %s." % (best_zones["label"], ", ".join(best_zones["zones"]))) if best_zones["zones"] else ""
            add("empty_km", "medium", "%s drives %.0f%% of its km empty" % (v["deviceId"], v["emptyShare"] * 100),
                "Fleet average is %.0f%%. Empty kilometres cost fuel and earn nothing. Based on %d trips.%s" % (fleet["emptyShare"] * 100, v["trips"], tip),
                "Ask the driver to wait in a high-demand area instead of roaming.", None, {"emptyShare": v["emptyShare"], "fleet": fleet["emptyShare"]}, [v["deviceId"]])
    # 6. per cab: ratings versus safety
    avg_rating = fleet["avgRating"]
    for v in vehs:
        if avg_rating and v["avgRating"] and v["ratedTrips"] >= 20 and v["avgRating"] <= avg_rating - 0.15:
            lv = live.get(v["deviceId"]) or {}
            signals = [e["signal"] for e in (lv.get("explanation") or [])]
            hint = " It also has recent %s alerts." % ", ".join(s.replace("_", " ") for s in signals[:2]) if signals else ""
            add("rating", "medium", "%s rates %.2f against a fleet %.2f" % (v["deviceId"], v["avgRating"], avg_rating),
                "Riders rate this cab %.2f stars over %d rated trips, below the fleet average of %.2f.%s" % (v["avgRating"], v["ratedTrips"], avg_rating, hint),
                "Coach the driver on smooth braking and speed, then recheck in a week.", None, {"rating": v["avgRating"], "fleet": avg_rating}, [v["deviceId"]])
    # 7. profit: thin margin for the fleet, or cabs far below the fleet's middle
    days_w = max(1.0, fleet["days"])
    if fleet["margin"] < 0.08:
        km_day = (fleet["kmLoaded"] + fleet["kmEmpty"]) / days_w
        per_km = fleet["fuel"] / max(1.0, fleet["kmLoaded"] + fleet["kmEmpty"])
        save = km_day * 0.05 * per_km
        parts = sorted([("platform fees", fleet["fees"]), ("fuel and energy", fleet["fuel"]), ("servicing and repairs", fleet["maint"]), ("driver pay", fleet["driverPay"]), ("fixed costs", fleet["fixed"])], key=lambda x: -x[1])
        add("margin", "high" if fleet["margin"] < 0 else "medium", "Profit margin is only %.0f%% of fares" % (fleet["margin"] * 100),
            "Of every ₹100 in fares, %s. Net profit is %s per cab per day. Based on %d trips." %
            (", ".join("₹%.0f goes to %s" % (v / max(1.0, fleet["gross"]) * 100, n) for n, v in parts), _money(fleet["profitPerCabDay"]), fleet["trips"]),
            "Cutting empty km by 5 points saves about %s a day in fuel. Review platform mix and shifts for the cabs below the middle." % _money(save), save,
            {"margin": fleet["margin"], "emptyShare": fleet["emptyShare"]})
    if len(vehs) >= 4:
        med = sorted(v["profitPerDay"] for v in vehs)[len(vehs) // 2]
        if med > 0:
            for v in vehs:
                if v["trips"] >= 25 and (v["profitPerDay"] < 0.5 * med or v["profitPerDay"] < 0):
                    add("profit", "high" if v["profitPerDay"] < 0 else "medium", "%s earns %s a day against a fleet middle of %s" % (v["deviceId"], _money(v["profitPerDay"]), _money(med)),
                        "Utilisation %.0f%%, %.1f trips a day, %.0f%% empty km, %s a day on fuel. Based on %d trips." % (v["utilisation"] * 100, v["tripsPerDay"], v["emptyShare"] * 100, _money(v["fuel"] / max(1.0, v["days"])), v["trips"]),
                        "Review its shifts and platforms, or check whether it is often off the road.", (med - v["profitPerDay"]) * 0.3, {"profitPerDay": v["profitPerDay"], "median": med}, [v["deviceId"]])
    # 8. live: driver fatigue
    for dev, lv in live.items():
        if (lv.get("onlineHours") or 0) >= 10.5:
            add("fatigue", "high", "%s has been online %.1f hours today" % (dev, lv["onlineHours"]),
                "Long shifts raise the risk of mistakes.", "Ask the driver to take a break before the next trip.", None, {"onlineHours": lv["onlineHours"]}, [dev])
    # 9. live: city events (the two nearest in time)
    idle_all = [d for d, lv in live.items() if lv.get("cabState") == "idle"]
    soon = []
    for e in events:
        if e.get("status") == "active" and (e.get("minutesLeft") or 999) <= 45:
            soon.append((e["minutesLeft"], e, "ends in about %d min" % round(e["minutesLeft"])))
        elif e.get("status") == "upcoming" and (e.get("minutesToStart") or 999) <= 30:
            soon.append((e["minutesToStart"], e, "starts in about %d min" % round(e["minutesToStart"])))
    for _, e, when in sorted(soon, key=lambda x: x[0])[:2]:
        near = [d for d in idle_all if d in (e.get("devicesNear") or [])]
        elsewhere = len(idle_all) - len(near)
        if near:
            body, act = ("%d idle cab%s in the %s area and %d idle elsewhere. Pickup demand usually rises around the start and end of big events." % (len(near), "" if len(near) == 1 else "s", e.get("venue") or "venue", elsewhere),
                         "Keep the idle cabs there and avoid sending them on long trips just before the %s." % ("end" if e.get("status") == "active" else "start"))
        else:
            body, act = ("No idle cab is near %s. %d cab%s idle elsewhere. Pickup demand usually rises around the start and end of big events." % (e.get("venue") or "the venue", len(idle_all), "" if len(idle_all) == 1 else "s"),
                         "Send one or two idle cabs early to catch the pickups.")
        add("event", "info", "%s %s" % (e["name"], when), body, act, None, {"event": e["id"], "idleNear": len(near)}, near)
    sev = {"high": 0, "medium": 1, "info": 2}
    out.sort(key=lambda i: (sev[i["severity"]], -(i["impactPerDay"] or 0)))
    return out[:10]


def _zones_now(a: dict, cfg: BusinessConfig, now: float) -> dict:
    h = cfg.hour(now)
    band = {(h + d) % 24 for d in (-1, 0, 1)}
    score = []
    for z in a["zones"]:
        n = sum(z["byHour"].get(k, 0) for k in band)
        if n:
            score.append((n, z["zone"]))
    score.sort(reverse=True)
    return {"label": "%02d:00 and %02d:00" % ((h - 1) % 24, (h + 2) % 24), "zones": [z for _, z in score[:3]]}


# ---------------------------------------------------------------------------------------------------------------
def planning(vehicles: List[dict], cfg: BusinessConfig, issues: Optional[Dict[str, bool]] = None) -> dict:
    """Compare cabs by fuel type, body type and model: earnings, running cost per km, payback. Used to decide what to buy."""
    issues = issues or {}
    wd = float(cfg.costs["working_days_per_month"])

    def agg(vs: List[dict], key: str, label: str, **extra) -> dict:
        days = sum(v["days"] for v in vs) or 1.0
        trips = sum(v["trips"] for v in vs)
        gross, net = sum(v["gross"] for v in vs), sum(v["net"] for v in vs)
        fuel, maint = sum(v["fuel"] for v in vs), sum(v["maint"] for v in vs)
        drv, fixed = sum(v["driverPay"] for v in vs), sum(v["fixed"] for v in vs)
        km = sum(v["km"] for v in vs) or 1.0
        rated = sum(v["ratedTrips"] for v in vs)
        prices = [cfg.model_info(v["model"], v["fuelType"])["price"] for v in vs]
        price = sum(prices) / len(prices) if prices and all(prices) else 0.0
        profit = net - fuel - maint - drv - fixed
        per_day = profit / days
        return {"key": key, "label": label, "cabs": len(vs), "trips": trips, "avgFare": gross / trips if trips else 0.0,
                "tripsPerCabDay": trips / days, "utilisation": sum(v["utilisation"] * v["days"] for v in vs) / days,
                "avgRating": (sum((v["avgRating"] or 0) * v["ratedTrips"] for v in vs) / rated) if rated else None,
                "earnPerKm": net / km, "fuelPerKm": fuel / km, "runningPerKm": (fuel + maint) / km, "allInPerKm": (fuel + maint + drv + fixed) / km,
                "profitPerCabDay": per_day, "monthlyProfitPerCab": per_day * wd, "price": price,
                "paybackMonths": (price / (per_day * wd)) if price and per_day > 0 else None,
                "issueCabs": sum(1 for v in vs if issues.get(v["deviceId"])), "devices": [v["deviceId"] for v in vs], **extra}

    def groups(keyfn, labelfn, **extrafn):
        d: Dict[str, List[dict]] = defaultdict(list)
        for v in vehicles:
            if v["trips"]:
                d[keyfn(v)].append(v)
        out = [agg(vs, k, labelfn(k, vs), **{n: f(k, vs) for n, f in extrafn.items()}) for k, vs in d.items()]
        out.sort(key=lambda g: -g["profitPerCabDay"])
        return out

    by_model = groups(lambda v: v["model"] or "Unknown", lambda k, vs: k,
                      body=lambda k, vs: vs[0]["bodyType"], fuel=lambda k, vs: vs[0]["fuelType"],
                      seats=lambda k, vs: cfg.model_info(k, vs[0]["fuelType"])["seats"])
    return {"byBody": groups(lambda v: v["bodyType"], lambda k, vs: BODY_LABEL.get(k, k.title())),
            "byFuel": groups(lambda v: v["fuelType"] or "unknown", lambda k, vs: FUEL_LABEL.get(k, k.title())),
            "byModel": by_model, "workingDays": wd}


def buy_insights(plan: dict, cfg: BusinessConfig) -> List[dict]:
    """What to buy next, from the comparison. Each insight states its sample size; thin samples are flagged."""
    out: List[dict] = []
    models = [m for m in plan["byModel"] if m["trips"] >= 40]
    if len(models) < 2:
        return out

    def sample(g):
        return "%d cab%s, %d trips" % (g["cabs"], "" if g["cabs"] == 1 else "s", g["trips"])

    def thin(*gs):
        return " Only %d cab%s behind this, so treat it as an early signal." % (min(g["cabs"] for g in gs), "" if min(g["cabs"] for g in gs) == 1 else "s") if min(g["cabs"] for g in gs) < 3 else ""

    def add(kind, sev, title, body, action, ev):
        out.append({"id": "%s-%d" % (kind, len(out)), "kind": kind, "severity": sev, "title": title, "body": body, "action": action, "impactPerDay": None, "evidence": ev, "devices": []})

    lbl = lambda g: g["label"] if "SUV" in g["label"] or g["label"].isupper() else g["label"].lower()

    def compare(groups, what):
        gs = [g for g in groups if g["cabs"] >= 2 and g["trips"] >= 60]
        if len(gs) < 2:
            return
        inf = float("inf")
        pb = lambda g: g["paybackMonths"] if g["paybackMonths"] else inf
        if all(g["price"] for g in gs):
            best, worst = min(gs, key=pb), max(gs, key=pb)
            if best["paybackMonths"] is None or pb(best) > pb(worst) * 0.85:
                return
        else:
            best, worst = gs[0], gs[-1]
            if best["profitPerCabDay"] <= 0 or best["profitPerCabDay"] < worst["profitPerCabDay"] * 1.1:
                return
        pay = lambda g: ("about %.0f months" % g["paybackMonths"]) if g["paybackMonths"] else "never pays back"
        why = []
        if best["runningPerKm"] < worst["runningPerKm"] * 0.9:
            why.append("fuel and upkeep cost ₹%.1f a km against ₹%.1f" % (best["runningPerKm"], worst["runningPerKm"]))
        if best["avgFare"] > worst["avgFare"] * 1.08:
            why.append("fares average ₹%.0f against ₹%.0f" % (best["avgFare"], worst["avgFare"]))
        if best["price"] and worst["price"] and best["price"] > worst["price"] * 1.15:
            why.append("it costs more to buy, but earns it back")
        add("buy_" + what, "medium", "%s cabs pay back faster than %s" % (best["label"], lbl(worst)),
            "%s: %s, ₹%s a day each (%s). %s: %s, ₹%s a day (%s)%s. Before loan payments." % (best["label"], pay(best), "{:,.0f}".format(best["profitPerCabDay"]), sample(best), worst["label"], pay(worst), "{:,.0f}".format(worst["profitPerCabDay"]), sample(worst), (". Why: " + "; ".join(why)) if why else "") + thin(best, worst),
            "When adding cabs, lean towards %s over %s unless riders in your area pay a premium for the other." % (lbl(best), lbl(worst)),
            {"best": best["key"], "worst": worst["key"], "gainPerDay": best["profitPerCabDay"] - worst["profitPerCabDay"]})

    compare(plan["byFuel"], "fuel")
    compare(plan["byBody"], "body")
    ranked = [m for m in models if m["paybackMonths"]]
    if ranked:
        top = min(ranked, key=lambda m: m["paybackMonths"])
        add("buy_model", "high", "%s pays back fastest: about %.0f months" % (top["label"], top["paybackMonths"]),
            "At an assumed ₹%.1f lakh it earns ₹%s a day, ₹%s a month, with running cost of ₹%.1f a km (%s). Payback is price divided by monthly profit before loan payments.%s" %
            (top["price"] / 1e5, "{:,.0f}".format(top["profitPerCabDay"]), "{:,.0f}".format(top["monthlyProfitPerCab"]), top["runningPerKm"], sample(top), thin(top)),
            "Make it the first candidate for your next purchase. Check the real price and the loan terms before deciding.", {"model": top["key"], "paybackMonths": top["paybackMonths"]})
    weak = [m for m in models if (m["paybackMonths"] is None or m["paybackMonths"] > 72) and m["cabs"] >= 1]
    if weak:
        w = min(weak, key=lambda m: m["profitPerCabDay"])
        add("buy_avoid", "medium", "%s earns too little to justify its price" % w["label"],
            "It makes ₹%s a day (%s) with running cost of ₹%.1f a km%s. At an assumed ₹%.1f lakh it %s." %
            ("{:,.0f}".format(w["profitPerCabDay"]), sample(w), w["runningPerKm"], ", and it has had maintenance issues" if w["issueCabs"] else "", w["price"] / 1e5,
             "does not pay back" if w["paybackMonths"] is None else "takes %.0f months to pay back" % w["paybackMonths"]) + thin(w),
            "Do not add more of this model. Consider replacing it when its loan or permit ends.", {"model": w["key"]})
    ev = next((g for g in plan["byFuel"] if g["key"] == "ev" and g["cabs"] >= 1), None)
    cng = next((g for g in plan["byFuel"] if g["key"] == "cng" and g["cabs"] >= 1), None)
    if ev and cng and ev["fuelPerKm"] < cng["fuelPerKm"]:
        add("buy_ev", "info", "Electric cabs spend ₹%.1f a km on energy against ₹%.1f for CNG" % (ev["fuelPerKm"], cng["fuelPerKm"]),
            "That is %.0f%% cheaper per kilometre (%s versus %s). The comparison leaves out charging time and the higher purchase price." % ((1 - ev["fuelPerKm"] / cng["fuelPerKm"]) * 100, sample(ev), sample(cng)),
            "Consider electric only if your drivers can charge near where they work, since waiting to charge costs trips.", {"ev": ev["fuelPerKm"], "cng": cng["fuelPerKm"]})
    return out

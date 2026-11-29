"""Fleet Guardian AI - FastAPI app: ingestion, REST API, WebSocket stream, static dashboard."""
from __future__ import annotations

import asyncio
import heapq
import re
import uuid
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from .alerts import AlertPublisher
from .assets import OtherAssets
from .config import Settings
from . import report as report_mod
from .drivers import DriverDirectory, leaderboard, rank_cards, scorecard
from .engine import FleetEngine, ValidationError, normalize, risk_level
from .business import BusinessConfig, TripLedger, analyse, buy_insights, fees_for, insights, parse_trip, planning
from .events import EventManager
from .forecast import load_stations
from .geofence import Zone, load_zones, parse_zone
from .roads import load_roads
from .simulator import build_fleet, tick
from .store import Store, accuracy, pair_forecasts, temp_eta_accuracy

log = logging.getLogger("fleet")
logging.basicConfig(level=logging.INFO)

LOADTEST = Path(__file__).resolve().parents[1] / "scripts" / "loadtest.py"
LEAN_THRESHOLD = 150          # above this many vehicles the dashboard stream switches to lean, batched updates
MAX_CUSTOM_ZONES = 50


class Hub:
    def __init__(self):
        self.clients: List[WebSocket] = []

    async def broadcast(self, msg: dict):
        if not self.clients:
            return
        text = json.dumps(msg)
        dead = []
        for ws in self.clients:
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            if ws in self.clients:
                self.clients.remove(ws)


def lean(v: dict) -> dict:
    """Small per-vehicle record for large fleets (full detail is fetched on demand)."""
    return {"deviceId": v["deviceId"], "ts": v["ts"], "lat": v["lat"], "lon": v["lon"], "speed": v["speed"],
            "riskScore": v["riskScore"], "riskLevel": v["riskLevel"], "speedLimit": v["speedLimit"],
            "overspeeding": v["overspeeding"], "lean": True}


class App:
    """Holds the shared state so tests can build isolated instances."""

    def __init__(self, settings: Settings):
        self.s = settings
        self.store = Store(settings.database_url or settings.db_path, telemetry_every_s=settings.telemetry_store_every_s,
                           forecast_every_s=settings.forecast.log_every_s, retention_s=settings.retention_h * 3600)
        self.events = EventManager()
        self.biz = BusinessConfig()
        self.ledger = TripLedger()
        self.other_assets = OtherAssets()
        for t in self.store.load_trips(time.time() - 30 * 86400):
            self.ledger.add(t)
        self._bcache: dict = {}
        self.base_zones = load_zones(settings.zones_file)
        self.zones: List[Zone] = list(self.base_zones) + [Zone(z) for z in self.store.list_zones()]
        self.stations = load_stations(settings.stations_file)
        self.roads = None if settings.roads_file == "none" else load_roads(settings.roads_file)
        self.engine = FleetEngine(settings.risk, self.zones, settings.forecast, self.stations, self.roads)
        self.drivers = DriverDirectory(settings.drivers_file)
        self.alerts = AlertPublisher(settings.kafka, settings.alerts_topic, settings.alerts_min_severity)
        self.hub = Hub()
        self.stats = {"received": 0, "rejected": 0, "started": time.time()}
        self.last_error: Optional[str] = None
        self.kafka_status: dict = {"connected": False, "error": None}
        self.pending: dict = {}                       # coalesced vehicle updates for large fleets
        self._lb_cache = (0.0, [])
        self.scale: dict = {"proc": None, "out": None, "plan": None, "started": None, "error": None}

    # -- ingestion ---------------------------------------------------------------------------
    # -- cab business ------------------------------------------------------------------------------
    def _models(self) -> dict:
        return {d: {"model": vs.model, "body": (vs.last or {}).get("body_type"), "fuel": (vs.last or {}).get("fuel_type")} for d, vs in self.engine.vehicles.items()}

    def today_cards(self) -> dict:
        now = time.time()
        key = (self.ledger.version, int(now // 20))
        if self._bcache.get("today_key") != key:
            since = (now + self.biz.tz) // 86400 * 86400 - self.biz.tz
            a = analyse(self.ledger.between(since), self.biz, now, since, self._models())
            self._bcache["today_key"] = key
            self._bcache["today"] = {v["deviceId"]: {"trips": v["trips"], "net": v["net"]} for v in a["vehicles"]}
            self._bcache["today_fleet"] = a["fleet"]
        return self._bcache["today"]

    def business(self, days: int) -> dict:
        now = time.time()
        key = ("biz", days, self.ledger.version, int(now // 5))
        if self._bcache.get("biz_key") != key:
            since = now - days * 86400
            a = analyse(self.ledger.between(since), self.biz, now, since, self._models())
            live = {d: {"maintenance": vs.maint.report(), "explanation": vs.explanation, "cabState": (vs.last or {}).get("cab_state"),
                        "onlineHours": vs.online_s / 3600.0} for d, vs in self.engine.vehicles.items() if vs.last}
            ins = insights(a, self.biz, live, self.events.analysis(self.engine.vehicles, now), now)
            plan = planning(a["vehicles"], self.biz, {d: (lv["maintenance"] or {}).get("status", "ok") != "ok" for d, lv in live.items()})
            plan["insights"] = buy_insights(plan, self.biz)
            self.today_cards()
            self._bcache["biz_key"] = key
            self._bcache["biz"] = {"window": {"days": days, "since": since, "until": now}, "fleet": a["fleet"], "platforms": a["platforms"],
                                   "vehicles": a["vehicles"], "hourly": a["hourly"], "zones": a["zones"], "today": self._bcache["today_fleet"],
                                   "insights": ins, "planning": plan, "assumptions": self.biz.assumptions(), "activeTrips": len(self.ledger.active),
                                   "dataNote": os.getenv("DATA_NOTE", "Trips, fares and ratings are simulated. Fees and costs are assumptions.")}
        return self._bcache["biz"]

    def decorate(self, v: dict) -> dict:
        """Add live-event and today's-earnings context to a vehicle snapshot (cheap when there is nothing to add)."""
        if self.ledger.trips:
            c = self.today_cards().get(v.get("deviceId"))
            v["todayTrips"], v["todayNet"] = (c["trips"], round(c["net"])) if c else (0, 0)
        if self.events.events and v.get("lat") is not None:
            v["eventsNear"] = self.events.near(v["lat"], v["lon"], time.time())
        return v

    async def handle(self, raw: dict) -> Optional[dict]:
        if not isinstance(raw, dict):
            self.stats["rejected"] += 1
            self.last_error = "event must be a JSON object"
            return None
        kind = raw.get("event_type")
        if kind == "cab_trip":
            try:
                t = parse_trip(raw)
            except ValidationError as exc:
                self.stats["rejected"] += 1
                self.last_error = str(exc)
                return None
            self.ledger.add(t)
            if t["status"] != "started":
                self.store.upsert_trip(t)
            self.stats["trips"] = self.stats.get("trips", 0) + 1
            return {"trip": t["id"]}
        if kind == "city_event":
            try:
                return {"event": self.events.upsert(raw)["id"]}
            except ValidationError as exc:
                self.stats["rejected"] += 1
                self.last_error = str(exc)
                return None
        if kind not in (None, "fleet_telemetry"):
            self.stats["rejected"] += 1
            self.last_error = "unknown event_type: %r" % (kind,)
            return None
        if raw.get("fleet_segment") == "other_asset":       # tagged by the enrichment stage: not a cab
            try:
                return {"asset": self.other_assets.record(raw)["assetId"]}
            except ValidationError as exc:
                self.stats["rejected"] += 1
                self.last_error = str(exc)
                return None
        try:
            ev = normalize(raw)
            vehicle, incidents = self.engine.process(ev)
        except ValidationError as exc:
            self.stats["rejected"] += 1
            self.last_error = str(exc)
            return None
        self.stats["received"] += 1
        self.store.buffer_telemetry(ev, vehicle["riskScore"])
        fc = vehicle.get("forecast")
        if fc:
            self.store.buffer_forecast(ev["deviceId"], ev["ts"], vehicle["riskScore"], fc["risk"]["risk_pred"], ev["temp"],
                                       fc["temp"].get("etaCritical_s"), ev["fuel"], (fc["fuel"] or {}).get("minutes_left"))
        if len(self.engine.vehicles) <= LEAN_THRESHOLD:
            await self.hub.broadcast({"type": "vehicle", "data": self.decorate(vehicle)})
        else:
            self.pending[ev["deviceId"]] = lean(vehicle)
        await self.emit_incidents(incidents)
        return vehicle

    async def emit_incidents(self, incidents: List[dict]) -> None:
        for inc in incidents:
            inc["id"] = self.store.add_incident(inc)
            await self.hub.broadcast({"type": "incident", "data": inc})
            self.alerts.submit(inc, self.drivers.name(inc["deviceId"]))

    async def flush_pending(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.pending:
                batch, self.pending = list(self.pending.values()), {}
                await self.hub.broadcast({"type": "vehicles", "data": batch})

    # -- views -------------------------------------------------------------------------------
    def vehicle_list(self, limit: int = 0, lean_only: bool = False) -> List[dict]:
        vs_all = [v for v in self.engine.vehicles.values() if v.last]
        if lean_only:
            return [lean(self.engine.snapshot(v, forecast=False)) for v in vs_all]
        if limit <= 0:
            limit = len(vs_all) if len(vs_all) <= LEAN_THRESHOLD else 60
        top = heapq.nlargest(limit, vs_all, key=lambda v: v.score)
        return [self.decorate(self.engine.snapshot(v)) for v in top]

    def summary(self) -> dict:
        now = time.time()
        vs_all = [v for v in self.engine.vehicles.values() if v.last]
        active = sum(1 for v in vs_all if now - v.last["ts"] <= self.s.active_within_s and v.last["ignition"])
        n = len(vs_all)
        dist = {"low": 0, "medium": 0, "high": 0, "critical": 0}
        for v in vs_all:
            dist[risk_level(v.score)] += 1
        return {
            "totalVehicles": n, "activeVehicles": active,
            "criticalVehicles": self.store.critical_devices(now - self.s.risk.window_s),
            "avgRisk": round(sum(v.score for v in vs_all) / n, 1) if n else 0.0,
            "incidentsLastHour": self.store.count_by_type(now - 3600), "riskDistribution": dist,
            "source": self.s.source, "received": self.stats["received"], "rejected": self.stats["rejected"],
            "now": now, "largeFleet": n > LEAN_THRESHOLD,
            "limits": {"speed": self.s.risk.speed_limit_kmh, "tempWarn": self.s.risk.temp_warn_c,
                       "tempCritical": self.s.risk.temp_critical_c},
        }

    def ranked_cards(self) -> List[dict]:
        t, cards = self._lb_cache
        if time.time() - t > 2.0:
            cards = rank_cards(self.engine.vehicles, self.drivers)
            self._lb_cache = (time.time(), cards)
        return cards

    # -- geofences drawn at runtime ----------------------------------------------------------------
    def zones_payload(self) -> List[dict]:
        return [z.raw for z in self.zones]

    async def add_zone(self, spec: dict) -> dict:
        if sum(1 for z in self.zones if z.raw.get("custom")) >= MAX_CUSTOM_ZONES:
            raise ValueError("limit of %d custom zones reached" % MAX_CUSTOM_ZONES)
        self.zones = self.zones + [Zone(spec)]
        self.store.add_zone(spec)
        self.engine.set_zones(self.zones)
        triggered = self.engine.refresh_geofences(time.time())       # take effect on vehicles right now
        await self.emit_incidents(triggered)
        await self.hub.broadcast({"type": "zones", "data": self.zones_payload()})
        return {"zone": spec, "triggered": sum(1 for i in triggered if i["severity"] != "info")}

    async def remove_zone(self, zone_id: str) -> None:
        z = next((z for z in self.zones if z.id == zone_id), None)
        if z is None:
            raise KeyError(zone_id)
        if not z.raw.get("custom"):
            raise PermissionError("built-in zones cannot be deleted")
        self.zones = [x for x in self.zones if x.id != zone_id]
        self.store.delete_zone(zone_id)
        self.engine.set_zones(self.zones)
        await self.hub.broadcast({"type": "zones", "data": self.zones_payload()})

    # -- scale test (runs in a separate process so the live dashboard is not disturbed) ---------------
    def scale_status(self) -> dict:
        sc = self.scale
        results, running = [], False
        if sc["out"] and os.path.exists(sc["out"]):
            with open(sc["out"]) as fh:
                results = [json.loads(l) for l in fh if l.strip()]
        proc = sc["proc"]
        if proc is not None:
            running = proc.poll() is None
            if not running and proc.returncode not in (0, None) and not sc["error"]:
                sc["error"] = "load test exited with code %s" % proc.returncode
        return {"running": running, "plan": sc["plan"], "started": sc["started"], "error": sc["error"],
                "results": results, "cpus": os.cpu_count()}

    def scale_start(self, sizes: List[int], seconds: int, workers: int) -> dict:
        if self.scale_status()["running"]:
            raise RuntimeError("a scale test is already running")
        cpus = os.cpu_count() or 1
        if not (1 <= len(sizes) <= 6) or any(not (10 <= n <= 20000) for n in sizes):
            raise ValueError("sizes: 1 to 6 values, each between 10 and 20000")
        if not (5 <= seconds <= 60):
            raise ValueError("seconds must be between 5 and 60")
        workers = max(1, min(workers, cpus, 8))
        fd, out = tempfile.mkstemp(prefix="scale-", suffix=".jsonl")
        os.close(fd)
        cmd = [sys.executable, str(LOADTEST), "--sizes", ",".join(str(n) for n in sizes), "--seconds", str(seconds),
               "--workers", str(workers), "--out", out]
        self.scale = {"proc": subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), "out": out,
                      "plan": {"sizes": sizes, "seconds": seconds, "workers": workers}, "started": time.time(), "error": None}
        return self.scale_status()


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or Settings()
    if settings.source == "sim" and "DB_PATH" not in os.environ and not settings.database_url:
        settings.db_path = ":memory:"   # demo data stays fresh on every start
    core = App(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = [asyncio.create_task(core.alerts.run()), asyncio.create_task(core.flush_pending())]
        if settings.source == "sim":
            fleet = build_fleet(settings.sim_vehicles, settings.sim_seed, core.roads)

            async def sim_loop():
                while True:
                    t0 = time.perf_counter()
                    for i, raw in enumerate(tick(fleet, settings.sim_interval_s, settings.sim_scale)):
                        await core.handle(raw)
                        if i % 500 == 499:
                            await asyncio.sleep(0)                  # keep the API responsive with big fleets
                    await asyncio.sleep(max(0.0, settings.sim_interval_s - (time.perf_counter() - t0)))
            tasks.append(asyncio.create_task(sim_loop()))
        elif settings.source == "kafka":
            from .kafka_input import run_consumer
            tasks.append(asyncio.create_task(run_consumer(settings.kafka, core.handle, core.kafka_status)))
        yield
        for t in tasks:
            t.cancel()
        proc = core.scale["proc"]
        if proc is not None and proc.poll() is None:
            proc.terminate()

    app = FastAPI(title="Fleet Guardian AI", lifespan=lifespan)
    app.state.core = core
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()] or ["*"]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"],
                       allow_credentials=False)

    def check_token(authorization: str = Header(default="")):
        if settings.ingest_token and authorization != "Bearer " + settings.ingest_token:
            raise HTTPException(401, "invalid ingest token")

    def check_write(authorization: str = Header(default="")):
        """Optional API_TOKEN protects the endpoints that change state (draw/delete zones, tests, scale runs)."""
        if settings.api_token and authorization != "Bearer " + settings.api_token:
            raise HTTPException(401, "invalid API token")

    @app.get("/")
    def root():
        return {"service": "fleet-guardian-backend", "source": settings.source, "docs": "/docs", "health": "/api/health"}

    @app.post("/api/ingest", dependencies=[Depends(check_token)])
    async def ingest(request: Request):
        """Target for the Condense HTTP output connector (POST, JSON object or array)."""
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "body must be valid JSON")
        items = body if isinstance(body, list) else [body]
        ok = 0
        for item in items:
            if await core.handle(item):
                ok += 1
        return {"accepted": ok, "rejected": len(items) - ok}

    contact_hits: dict = {}
    EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")

    @app.post("/api/contact")
    async def contact(request: Request):
        """Question from the dashboard's assistant: name, email and the question, for a person to answer."""
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "body must be valid JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "body must be a JSON object")
        name = str(body.get("name") or "").strip()
        email = str(body.get("email") or "").strip()
        message = str(body.get("message") or "").strip()
        page = str(body.get("page") or "")[:20]
        if not (2 <= len(name) <= 80):
            raise HTTPException(422, "name must be 2 to 80 characters")
        if len(email) > 120 or not EMAIL_RE.match(email):
            raise HTTPException(422, "a valid email address is required")
        if not (1 <= len(message) <= 1000):
            raise HTTPException(422, "message must be 1 to 1000 characters")
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
        now = time.time()
        hits = [t for t in contact_hits.get(ip, []) if now - t < 3600]
        if len(hits) >= 5:
            raise HTTPException(429, "too many requests, try again later")
        if core.store.count_contacts() >= 2000:
            raise HTTPException(503, "inbox is full")
        contact_hits[ip] = hits + [now]
        rec = {"id": uuid.uuid4().hex[:12], "ts": now, "name": name, "email": email, "message": message, "page": page}
        core.store.add_contact(rec)
        logging.getLogger("contact").info("contact request %s from %s <%s> on page %r: %s", rec["id"], name, email, page, message[:200])
        return {"ok": True, "id": rec["id"]}

    @app.get("/api/contact", dependencies=[Depends(check_write)])
    def contact_list():
        """Owner only: needs API_TOKEN to be set (names and emails are never served from an open deployment)."""
        if not settings.api_token:
            raise HTTPException(403, "set API_TOKEN to read contact requests")
        return {"items": core.store.list_contacts()}

    @app.get("/api/health")
    def health():
        extra = {"kafka": core.kafka_status} if settings.source == "kafka" else {}
        return {"status": "ok", "source": settings.source, "database": core.store.backend, "events": core.events.received, "otherAssets": len(core.other_assets.items),
                **core.stats, "lastError": core.last_error,
                "alerts": {"mode": core.alerts.mode, "published": core.alerts.published}, **extra}

    @app.get("/api/assets/other")
    def other_assets():
        """Non-cab assets on the feed (kept out of every cab figure)."""
        items = core.other_assets.list()
        return {"count": len(items), "items": items}

    @app.get("/api/summary")
    def summary():
        return core.summary()

    @app.get("/api/vehicles")
    def vehicles(limit: int = 0, lean_only: bool = False):
        return core.vehicle_list(limit, lean_only)

    @app.get("/api/vehicles/{device}")
    def vehicle(device: str):
        vs = core.engine.vehicles.get(device)
        if not vs or not vs.last:
            raise HTTPException(404, "unknown vehicle")
        return {**core.decorate(core.engine.snapshot(vs)), "trail": core.store.trail(device),
                "incidents": core.store.incidents(limit=30, device=device)}

    @app.get("/api/incidents")
    def incidents(limit: int = 100, severity: Optional[str] = None, type: Optional[str] = None,
                  device: Optional[str] = None):
        return core.store.incidents(limit=min(limit, 500), severity=severity, type_=type, device=device)

    # -- geofences ---------------------------------------------------------------------------------
    @app.get("/api/zones")
    def zones():
        return core.zones_payload()

    @app.post("/api/zones", dependencies=[Depends(check_write)])
    async def create_zone(request: Request):
        """Draw a geofence: {name, kind: restricted|allowed, shape: circle|polygon, center+radius_m | points}."""
        try:
            return await core.add_zone(parse_zone(await request.json()))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.delete("/api/zones/{zone_id}", dependencies=[Depends(check_write)])
    async def delete_zone(zone_id: str):
        try:
            await core.remove_zone(zone_id)
        except KeyError:
            raise HTTPException(404, "unknown zone")
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        return {"deleted": zone_id}

    @app.get("/api/stations")
    def stations():
        return core.stations

    # -- driver scorecards ---------------------------------------------------------------------------
    @app.get("/api/drivers")
    def drivers(limit: int = 10):
        return leaderboard(core.ranked_cards(), max(1, min(limit, 50)))

    @app.get("/api/drivers/{device}")
    def driver(device: str):
        vs = core.engine.vehicles.get(device)
        if not vs or not vs.last:
            raise HTTPException(404, "unknown vehicle")
        card = scorecard(vs, core.drivers.name(device))
        cards = core.ranked_cards()
        mine = next((c for c in cards if c["deviceId"] == device), None)
        card["rank"], card["of"] = (mine["rank"] if mine else None), len(cards)
        return card

    # -- critical-alert topic ------------------------------------------------------------------------
    @app.get("/api/alerts/status")
    def alerts_status():
        return core.alerts.status()

    @app.post("/api/alerts/webhook", dependencies=[Depends(check_token)])
    async def alerts_webhook(request: Request):
        """Target for a Condense HTTP Output connector reading the alerts topic."""
        n = core.alerts.receive_webhook(await request.json())
        return {"received": n}

    @app.post("/api/alerts/test", dependencies=[Depends(check_write)])
    async def alerts_test():
        """Publish one synthetic critical alert so the topic and connector wiring can be verified."""
        inc = {"deviceId": "TEST-1", "ts": time.time(), "type": "overspeed", "severity": "critical",
               "title": "Test alert", "detail": {"speed": 99, "limit": 40, "road": "Test Road"}, "lat": 12.97, "lon": 77.59,
               "score_after": 50}
        rec = core.alerts.submit(inc, "Test Driver")
        return {"submitted": rec is not None, "mode": core.alerts.mode, "alertId": rec["alertId"] if rec else None}

    # -- time machine and forecasts -------------------------------------------------------------------
    @app.get("/api/timeline")
    def timeline():
        t = core.store.timeline() or {"start": None, "end": None}
        return {**t, "horizon_s": settings.forecast.horizon_s}

    @app.get("/api/replay")
    def replay(ts: float):
        """Fleet as it was at `ts` (time machine), with the forecast we had made at that moment."""
        data = core.store.replay(ts, list(core.engine.vehicles))
        for v in data["vehicles"]:
            v["riskLevel"] = risk_level(v["riskScore"] or 0)
            v["overspeeding"] = v["speed"] > settings.risk.speed_limit_kmh
            v["replay"] = True
        return data

    @app.get("/api/vehicles/{device}/history")
    def history(device: str, minutes: float = 30):
        rows = core.store.forecast_rows(device=device)
        paired = pair_forecasts(rows, settings.forecast.horizon_s)
        if paired:
            cut = paired[-1]["ts"] - minutes * 60
            paired = [r for r in paired if r["ts"] >= cut]
        return {"horizon_s": settings.forecast.horizon_s, "series": paired, **accuracy(paired)}

    @app.get("/api/accuracy")
    def forecast_accuracy():
        rows = core.store.forecast_rows()
        paired = pair_forecasts(rows, settings.forecast.horizon_s)
        return {"horizon_s": settings.forecast.horizon_s, **accuracy(paired),
                "overheat": temp_eta_accuracy(rows, settings.risk.temp_critical_c)}

    # -- cab business ---------------------------------------------------------------------------------------
    @app.get("/api/business/summary")
    def business_summary(days: int = 7):
        return core.business(max(1, min(days, 30)))

    @app.get("/api/insights")
    def business_insights(days: int = 7):
        b = core.business(max(1, min(days, 30)))
        return {"insights": b["insights"], "window": b["window"], "dataNote": b["dataNote"]}

    @app.get("/api/fleet/planning")
    def fleet_planning(days: int = 7):
        b = core.business(max(1, min(days, 30)))
        return {**b["planning"], "window": b["window"], "assumptions": b["assumptions"], "dataNote": b["dataNote"]}

    @app.get("/api/trips")
    def trips_list(limit: int = 60, device: Optional[str] = None, platform: Optional[str] = None):
        now = time.time()
        rows = [t for t in core.ledger.between(now - 3 * 86400) if (not device or t["device"] == device) and (not platform or t["platform"] == platform)]
        fees = fees_for([t for t in rows if t["status"] == "completed"], core.biz)
        rows.sort(key=lambda t: -t["ts"])
        out = []
        for t in rows[:max(1, min(limit, 300))]:
            fee = fees.get(t["id"], 0.0)
            out.append({**{k: v for k, v in t.items() if not k.startswith("_")}, "fee": round(fee, 1),
                        "net": round(t["fare"] - fee + t["tip"], 1) if t["status"] == "completed" else 0})
        return {"trips": out, "active": list(core.ledger.active.values())}

    # -- city events, maintenance, trips and report ----------------------------------------------------
    @app.get("/api/events")
    def events():
        return core.events.analysis(core.engine.vehicles, time.time())

    @app.get("/api/maintenance")
    def maintenance(only_issues: bool = True):
        rows = []
        for v in core.engine.vehicles.values():
            if not v.last:
                continue
            m = v.maint.report()
            if only_issues and m["status"] == "ok":
                continue
            rows.append({"deviceId": v.device, "driver": core.drivers.name(v.device), "model": v.model,
                         "odometerKm": v.last.get("odo"), **m})
        rows.sort(key=lambda r: -r["priority"])
        return {"count": len(rows), "vehicles": rows[:200]}

    @app.get("/api/drivers/{device}/trip")
    def trip(device: str, minutes: float = 60, end_ts: Optional[float] = None):
        """One driver's recent trip: the path, incidents pinned on it and trip statistics."""
        minutes = max(1.0, min(minutes, settings.retention_h * 60))
        until = end_ts if end_ts is not None else time.time()
        since = until - minutes * 60
        pts = core.store.trip(device, since, until)
        if not pts:
            raise HTTPException(404, "no stored telemetry for this vehicle in that period")
        incs = core.store.incidents(limit=300, device=device, since=since, until=until, hide_info=True)
        incs.reverse()
        from .geofence import haversine_m
        dist = sum(haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(pts, pts[1:])
                   if b["ts"] - a["ts"] <= 30) / 1000.0
        by = {}
        for i in incs:
            by[i["type"]] = by.get(i["type"], 0) + 1
        return {"deviceId": device, "driver": core.drivers.name(device), "since": pts[0]["ts"], "until": pts[-1]["ts"],
                "points": pts, "incidents": incs,
                "stats": {"distanceKm": round(dist, 1), "maxSpeed": round(max(p["speed"] for p in pts), 1),
                          "avgSpeed": round(sum(p["speed"] for p in pts) / len(pts), 1), "incidentCount": len(incs),
                          "byType": by, "durationMin": round((pts[-1]["ts"] - pts[0]["ts"]) / 60.0, 1)}}

    @app.get("/api/report")
    def report_json():
        return report_mod.build(core)

    @app.get("/api/report.html", response_class=HTMLResponse)
    def report_html():
        return report_mod.render_html(report_mod.build(core))

    # -- scale test ------------------------------------------------------------------------------------
    @app.get("/api/scale/status")
    def scale_status():
        return core.scale_status()

    @app.post("/api/scale/run", dependencies=[Depends(check_write)])
    async def scale_run(request: Request):
        body = await request.json()
        try:
            return core.scale_start([int(x) for x in body.get("sizes", [100, 1000, 5000, 10000])],
                                    int(body.get("seconds", 20)), int(body.get("workers", 1)))
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        core.hub.clients.append(sock)
        try:
            await sock.send_text(json.dumps({"type": "snapshot", "data": core.vehicle_list(
                lean_only=len(core.engine.vehicles) > LEAN_THRESHOLD)}))
            await sock.send_text(json.dumps({"type": "zones", "data": core.zones_payload()}))
            while True:
                await sock.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            if sock in core.hub.clients:
                core.hub.clients.remove(sock)

    return app


app = create_app()

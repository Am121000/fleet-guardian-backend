"""Persistence for incidents, custom zones, telemetry history and the forecast log.

SQLite by default (zero infrastructure). Set DATABASE_URL=postgresql://... (for example a Neon connection string)
to use Postgres instead; the same code runs on both. Live analysis never reads the database (it works from in-memory
rolling windows); the database is for history: incidents, trip replay, the time machine, forecast accuracy and the
daily report. Telemetry older than `retention_s` is deleted so the free tier is never filled.
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import threading
import time
from typing import List, Optional

SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS telemetry(
  id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts REAL, lat REAL, lon REAL,
  speed REAL, temp REAL, fuel REAL, ignition INTEGER, risk REAL);
CREATE INDEX IF NOT EXISTS ix_tel_dev_ts ON telemetry(device, ts);
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts REAL, type TEXT, severity TEXT,
  title TEXT, detail TEXT, lat REAL, lon REAL, score_after REAL);
CREATE INDEX IF NOT EXISTS ix_inc_ts ON incidents(ts);
CREATE TABLE IF NOT EXISTS forecast_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts REAL, risk REAL, risk_pred REAL,
  temp REAL, temp_eta REAL, fuel REAL, fuel_min REAL);
CREATE INDEX IF NOT EXISTS ix_fc_dev_ts ON forecast_log(device, ts);
CREATE TABLE IF NOT EXISTS custom_zones(id TEXT PRIMARY KEY, name TEXT, kind TEXT, spec TEXT, created REAL);
CREATE TABLE IF NOT EXISTS trips(trip_id TEXT PRIMARY KEY, device TEXT, platform TEXT, status TEXT, ts REAL, data TEXT);
CREATE TABLE IF NOT EXISTS contact_requests(id TEXT PRIMARY KEY, ts REAL, name TEXT, email TEXT, message TEXT, page TEXT);
CREATE INDEX IF NOT EXISTS ix_trips_ts ON trips(ts);
"""
PG_DDL = """
CREATE TABLE IF NOT EXISTS telemetry(
  id BIGSERIAL PRIMARY KEY, device TEXT, ts DOUBLE PRECISION, lat DOUBLE PRECISION, lon DOUBLE PRECISION,
  speed DOUBLE PRECISION, temp DOUBLE PRECISION, fuel DOUBLE PRECISION, ignition INTEGER, risk DOUBLE PRECISION);
CREATE INDEX IF NOT EXISTS ix_tel_dev_ts ON telemetry(device, ts);
CREATE TABLE IF NOT EXISTS incidents(
  id BIGSERIAL PRIMARY KEY, device TEXT, ts DOUBLE PRECISION, type TEXT, severity TEXT,
  title TEXT, detail TEXT, lat DOUBLE PRECISION, lon DOUBLE PRECISION, score_after DOUBLE PRECISION);
CREATE INDEX IF NOT EXISTS ix_inc_ts ON incidents(ts);
CREATE TABLE IF NOT EXISTS forecast_log(
  id BIGSERIAL PRIMARY KEY, device TEXT, ts DOUBLE PRECISION, risk DOUBLE PRECISION, risk_pred DOUBLE PRECISION,
  temp DOUBLE PRECISION, temp_eta DOUBLE PRECISION, fuel DOUBLE PRECISION, fuel_min DOUBLE PRECISION);
CREATE INDEX IF NOT EXISTS ix_fc_dev_ts ON forecast_log(device, ts);
CREATE TABLE IF NOT EXISTS custom_zones(id TEXT PRIMARY KEY, name TEXT, kind TEXT, spec TEXT, created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS trips(trip_id TEXT PRIMARY KEY, device TEXT, platform TEXT, status TEXT, ts DOUBLE PRECISION, data TEXT);
CREATE TABLE IF NOT EXISTS contact_requests(id TEXT PRIMARY KEY, ts DOUBLE PRECISION, name TEXT, email TEXT, message TEXT, page TEXT);
CREATE INDEX IF NOT EXISTS ix_trips_ts ON trips(ts);
"""


class _Db:
    """Tiny adapter so Store runs on SQLite or Postgres with the same `?` placeholder SQL."""

    def __init__(self, target: str):
        self.pg = target.startswith(("postgres://", "postgresql://"))
        self.target = target
        self._connect()

    def _connect(self) -> None:
        if self.pg:
            import psycopg2                               # lazy: only needed when DATABASE_URL is set
            self.conn = psycopg2.connect(self.target, connect_timeout=15)
        else:
            self.conn = sqlite3.connect(self.target, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def _retry(self, fn):
        try:
            return fn()
        except Exception as exc:
            if not self.pg or exc.__class__.__name__ not in ("OperationalError", "InterfaceError"):
                raise
            try:
                self.conn.close()
            except Exception:
                pass
            self._connect()                                # Neon pauses idle databases: reconnect once
            return fn()

    def script(self) -> None:
        def run():
            if self.pg:
                cur = self.conn.cursor()
                for stmt in [x for x in PG_DDL.split(";") if x.strip()]:
                    cur.execute(stmt)
                self.conn.commit()
            else:
                self.conn.executescript(SQLITE_DDL)
        self._retry(run)

    def q(self, sql: str, args=()) -> List[dict]:
        def run():
            if self.pg:
                cur = self.conn.cursor()
                try:
                    cur.execute(self._sql(sql), tuple(args))
                    cols = [c[0] for c in cur.description]
                    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                    self.conn.commit()
                    return rows
                except Exception:
                    self.conn.rollback()
                    raise
            return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]
        return self._retry(run)

    def x(self, sql: str, args=()) -> int:
        def run():
            if self.pg:
                cur = self.conn.cursor()
                try:
                    cur.execute(self._sql(sql), tuple(args))
                    self.conn.commit()
                    return cur.rowcount
                except Exception:
                    self.conn.rollback()
                    raise
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur.rowcount
        return self._retry(run)

    def many(self, sql: str, rows: list) -> None:
        def run():
            if self.pg:
                import psycopg2.extras
                cur = self.conn.cursor()
                try:
                    psycopg2.extras.execute_batch(cur, self._sql(sql), rows, page_size=500)
                    self.conn.commit()
                except Exception:
                    self.conn.rollback()
                    raise
            else:
                self.conn.executemany(sql, rows)
                self.conn.commit()
        self._retry(run)

    def insert_id(self, sql: str, args=()) -> int:
        def run():
            if self.pg:
                cur = self.conn.cursor()
                try:
                    cur.execute(self._sql(sql) + " RETURNING id", tuple(args))
                    new = cur.fetchone()[0]
                    self.conn.commit()
                    return int(new)
                except Exception:
                    self.conn.rollback()
                    raise
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return int(cur.lastrowid)
        return self._retry(run)


class Store:
    def __init__(self, path: str, telemetry_every_s: float = 0.0, forecast_every_s: float = 0.0,
                 retention_s: float = 0.0):
        self.db = _Db(path)
        self.lock = threading.Lock()
        # Telemetry and forecast rows are buffered and written in batches (fast at scale); reads flush first.
        self.tel_every, self.fc_every = telemetry_every_s, forecast_every_s
        self.retention_s = retention_s
        self._tel: list = []
        self._fc: list = []
        self._last_tel: dict = {}
        self._last_fc: dict = {}
        self._last_flush = time.time()
        self._last_purge = time.time()
        with self.lock:
            self.db.script()

    @property
    def backend(self) -> str:
        return "postgres" if self.db.pg else "sqlite"

    # -- buffered writes -----------------------------------------------------------------
    def buffer_telemetry(self, ev: dict, risk: float) -> None:
        d, ts = ev["deviceId"], ev["ts"]
        if ts - self._last_tel.get(d, -1e18) < self.tel_every:
            return
        self._last_tel[d] = ts
        with self.lock:
            self._tel.append((d, ts, ev["lat"], ev["lon"], ev["speed"], ev["temp"], ev["fuel"], int(ev["ignition"]), risk))
            self._maybe_flush_locked()

    def buffer_forecast(self, device: str, ts: float, risk: float, risk_pred: float, temp: Optional[float],
                        temp_eta: Optional[float], fuel: Optional[float], fuel_min: Optional[float]) -> None:
        if ts - self._last_fc.get(device, -1e18) < self.fc_every:
            return
        self._last_fc[device] = ts
        with self.lock:
            self._fc.append((device, ts, risk, risk_pred, temp, temp_eta, fuel, fuel_min))
            self._maybe_flush_locked()

    def _maybe_flush_locked(self) -> None:
        # a remote database is slower per round trip, so flush it less often
        gap = 3.0 if self.db.pg else 1.0
        if len(self._tel) + len(self._fc) >= 1000 or time.time() - self._last_flush >= gap:
            self._flush_locked()

    def _flush_locked(self) -> None:
        if self._tel:
            self.db.many("INSERT INTO telemetry(device,ts,lat,lon,speed,temp,fuel,ignition,risk) VALUES(?,?,?,?,?,?,?,?,?)", self._tel)
            self._tel = []
        if self._fc:
            self.db.many("INSERT INTO forecast_log(device,ts,risk,risk_pred,temp,temp_eta,fuel,fuel_min) VALUES(?,?,?,?,?,?,?,?)", self._fc)
            self._fc = []
        self._last_flush = time.time()
        if self.retention_s > 0 and time.time() - self._last_purge >= 600:
            cutoff = time.time() - self.retention_s
            self.db.x("DELETE FROM telemetry WHERE ts<?", (cutoff,))
            self.db.x("DELETE FROM forecast_log WHERE ts<?", (cutoff,))
            self._last_purge = time.time()

    def flush(self) -> None:
        with self.lock:
            self._flush_locked()

    def critical_devices(self, since: float) -> int:
        self.flush()
        with self.lock:
            return int(self.db.q("SELECT COUNT(DISTINCT device) AS n FROM incidents WHERE severity='critical' AND ts>=?",
                                 (since,))[0]["n"])

    # -- custom geofences ------------------------------------------------------------------
    def add_zone(self, z: dict) -> None:
        with self.lock:
            self.db.x("INSERT INTO custom_zones(id,name,kind,spec,created) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                      "name=excluded.name, kind=excluded.kind, spec=excluded.spec, created=excluded.created",
                      (z["id"], z["name"], z["kind"], json.dumps(z), time.time()))

    def delete_zone(self, zone_id: str) -> bool:
        with self.lock:
            return self.db.x("DELETE FROM custom_zones WHERE id=?", (zone_id,)) > 0

    def list_zones(self) -> List[dict]:
        with self.lock:
            return [json.loads(r["spec"]) for r in self.db.q("SELECT spec FROM custom_zones ORDER BY created")]

    # -- cab trips (kept long term; upserted by trip id so a replayed backfill never duplicates) ------------
    def upsert_trip(self, t: dict) -> None:
        with self.lock:
            self.db.x("INSERT INTO trips(trip_id,device,platform,status,ts,data) VALUES(?,?,?,?,?,?) ON CONFLICT(trip_id) DO UPDATE SET "
                      "device=excluded.device, platform=excluded.platform, status=excluded.status, ts=excluded.ts, data=excluded.data",
                      (t["id"], t["device"], t["platform"], t["status"], t["ts"], json.dumps({k: v for k, v in t.items() if not k.startswith("_")})))

    def add_contact(self, c: dict) -> None:
        with self.lock:
            self.db.x("INSERT INTO contact_requests(id,ts,name,email,message,page) VALUES(?,?,?,?,?,?)",
                      (c["id"], c["ts"], c["name"], c["email"], c["message"], c["page"]))

    def count_contacts(self) -> int:
        with self.lock:
            return int(self.db.q("SELECT COUNT(*) AS n FROM contact_requests")[0]["n"])

    def list_contacts(self, limit: int = 200) -> List[dict]:
        with self.lock:
            return [dict(r) for r in self.db.q("SELECT id,ts,name,email,message,page FROM contact_requests ORDER BY ts DESC LIMIT ?", (limit,))]

    def load_trips(self, since: float) -> List[dict]:
        with self.lock:
            return [json.loads(r["data"]) for r in self.db.q("SELECT data FROM trips WHERE ts>=? ORDER BY ts", (since,))]

    def add_incident(self, inc: dict) -> int:
        with self.lock:
            return self.db.insert_id(
                "INSERT INTO incidents(device,ts,type,severity,title,detail,lat,lon,score_after) VALUES(?,?,?,?,?,?,?,?,?)",
                (inc["deviceId"], inc["ts"], inc["type"], inc["severity"], inc["title"],
                 json.dumps(inc["detail"]), inc["lat"], inc["lon"], inc.get("score_after")))

    @staticmethod
    def _inc(r: dict) -> dict:
        return {"id": r["id"], "deviceId": r["device"], "ts": r["ts"], "type": r["type"],
                "severity": r["severity"], "title": r["title"], "detail": json.loads(r["detail"]),
                "lat": r["lat"], "lon": r["lon"], "score_after": r["score_after"]}

    def incidents(self, limit: int = 100, severity: Optional[str] = None, type_: Optional[str] = None,
                  device: Optional[str] = None, since: Optional[float] = None, until: Optional[float] = None,
                  hide_info: bool = False) -> List[dict]:
        self.flush()
        q, args = "SELECT * FROM incidents WHERE 1=1", []
        if severity:
            q += " AND severity=?"; args.append(severity)
        if type_:
            q += " AND type=?"; args.append(type_)
        if device:
            q += " AND device=?"; args.append(device)
        if since is not None:
            q += " AND ts>=?"; args.append(since)
        if until is not None:
            q += " AND ts<=?"; args.append(until)
        if hide_info:
            q += " AND severity!='info'"
        q += " ORDER BY ts DESC, id DESC LIMIT ?"; args.append(limit)
        with self.lock:
            return [self._inc(r) for r in self.db.q(q, args)]

    def count_by_type(self, since: float) -> dict:
        self.flush()
        with self.lock:
            rows = self.db.q("SELECT type, severity, COUNT(*) AS n FROM incidents WHERE ts>=? AND severity!='info' "
                             "GROUP BY type, severity", (since,))
        out: dict = {}
        for r in rows:
            out.setdefault(r["type"], {})[r["severity"]] = r["n"]
        return out

    def trail(self, device: str, limit: int = 120) -> List[dict]:
        self.flush()
        with self.lock:
            rows = self.db.q("SELECT ts,lat,lon,speed,temp,risk FROM telemetry WHERE device=? ORDER BY ts DESC LIMIT ?",
                             (device, limit))
        return list(reversed(rows))

    def trip(self, device: str, since: float, until: Optional[float] = None, max_points: int = 600) -> List[dict]:
        """Telemetry for one vehicle between since and until, evenly thinned to at most max_points."""
        self.flush()
        q, args = "SELECT ts,lat,lon,speed,temp,fuel,risk FROM telemetry WHERE device=? AND ts>=?", [device, since]
        if until is not None:
            q += " AND ts<=?"; args.append(until)
        q += " ORDER BY ts"
        with self.lock:
            rows = self.db.q(q, args)
        if len(rows) > max_points:
            step = len(rows) / float(max_points)
            rows = [rows[int(i * step)] for i in range(max_points)] + [rows[-1]]
        return rows

    # -- forecasts, replay and backtesting ------------------------------------
    def timeline(self) -> Optional[dict]:
        self.flush()
        with self.lock:
            r = self.db.q("SELECT MIN(ts) AS a, MAX(ts) AS b FROM telemetry")[0]
        return {"start": r["a"], "end": r["b"]} if r and r["a"] is not None else None

    def replay(self, ts: float, devices: List[str], window_s: float = 60.0) -> dict:
        """Fleet state as it was at `ts`: last telemetry at or before ts, plus the forecast we had then."""
        self.flush()
        vehicles = []
        with self.lock:
            for d in devices:
                rows = self.db.q("SELECT ts,lat,lon,speed,temp,fuel,ignition,risk FROM telemetry WHERE device=? AND ts<=? "
                                 "ORDER BY ts DESC LIMIT 1", (d, ts))
                if not rows or ts - rows[0]["ts"] > 30:
                    continue
                t = rows[0]
                f = self.db.q("SELECT ts,risk,risk_pred,temp_eta,fuel_min FROM forecast_log WHERE device=? AND ts<=? "
                              "ORDER BY ts DESC LIMIT 1", (d, ts))
                vehicles.append({"deviceId": d, "ts": t["ts"], "lat": t["lat"], "lon": t["lon"], "speed": t["speed"],
                                 "engineTemperature": t["temp"], "fuelLevel": t["fuel"],
                                 "ignition": bool(t["ignition"]), "riskScore": t["risk"],
                                 "logged": f[0] if f else None})
            inc = self.db.q("SELECT * FROM incidents WHERE ts<=? AND ts>? AND severity!='info' ORDER BY ts DESC LIMIT 40",
                            (ts, ts - window_s))
        return {"ts": ts, "vehicles": vehicles, "incidents": [self._inc(r) for r in inc]}

    def forecast_rows(self, device: Optional[str] = None, since: Optional[float] = None) -> List[dict]:
        self.flush()
        q, args = "SELECT device,ts,risk,risk_pred,temp,temp_eta,fuel,fuel_min FROM forecast_log WHERE 1=1", []
        if device:
            q += " AND device=?"; args.append(device)
        if since is not None:
            q += " AND ts>=?"; args.append(since)
        q += " ORDER BY device, ts"
        with self.lock:
            return self.db.q(q, args)


def pair_forecasts(rows: List[dict], horizon_s: float, tol_s: float = 6.0) -> List[dict]:
    """For each logged row at time t, find the row logged ~horizon earlier and attach what it predicted for t.

    `rows` must be sorted by (device, ts). Returns rows with predicted_for_now and naive_for_now.
    """
    out: List[dict] = []
    by_dev: dict = {}
    for r in rows:
        by_dev.setdefault(r["device"], []).append(r)
    for dev_rows in by_dev.values():
        times = [r["ts"] for r in dev_rows]
        for r in dev_rows:
            target = r["ts"] - horizon_s
            i = bisect.bisect_left(times, target)
            cands = [j for j in (i - 1, i) if 0 <= j < len(times)]
            if not cands:
                out.append({**r, "predicted_for_now": None, "naive_for_now": None})
                continue
            j = min(cands, key=lambda k: abs(times[k] - target))
            if abs(times[j] - target) > tol_s:
                out.append({**r, "predicted_for_now": None, "naive_for_now": None})
            else:
                out.append({**r, "predicted_for_now": dev_rows[j]["risk_pred"], "naive_for_now": dev_rows[j]["risk"]})
    return out


def accuracy(paired: List[dict]) -> dict:
    ok = [r for r in paired if r["predicted_for_now"] is not None]
    if not ok:
        return {"n": 0, "mae_model": None, "mae_naive": None}
    mae_m = sum(abs(r["predicted_for_now"] - r["risk"]) for r in ok) / len(ok)
    mae_n = sum(abs(r["naive_for_now"] - r["risk"]) for r in ok) / len(ok)
    return {"n": len(ok), "mae_model": round(mae_m, 2), "mae_naive": round(mae_n, 2)}


def temp_eta_accuracy(rows: List[dict], crit: float = 110.0, max_lead_s: float = 900.0) -> dict:
    """Overheat alerts (ETA <= 15 min): how many came true, and how far off was the predicted time?

    `rows` must be sorted by (device, ts) and contain temp and temp_eta from the forecast log.
    """
    by_dev: dict = {}
    for r in rows:
        by_dev.setdefault(r["device"], []).append(r)
    n = hits = 0
    errs: List[float] = []
    for dev_rows in by_dev.values():
        for i, r in enumerate(dev_rows):
            eta = r.get("temp_eta")
            if eta is None or eta <= 0 or eta > max_lead_s or r["temp"] is None or r["temp"] >= crit:
                continue
            n += 1
            for x in dev_rows[i + 1:]:
                if x["ts"] - r["ts"] > max_lead_s * 1.5:
                    break
                if x["temp"] is not None and x["temp"] >= crit:
                    hits += 1
                    errs.append(abs((x["ts"] - r["ts"]) - eta))
                    break
    return {"n": n, "hit_rate": round(hits / n, 2) if n else None,
            "mae_s": round(sum(errs) / len(errs), 1) if errs else None}

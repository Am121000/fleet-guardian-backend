"""Streaming forecasters (pure Python, no training step, state updates on every event).

* Engine temperature: rolling least-squares trend over the last ~90 s -> time until a threshold is crossed.
* Fuel: burn rate per minute and per km from a rolling window -> range, minutes left, nearest refuel station.
* Risk: known score decay (incidents ageing out of the window) + expected new points from exponentially
  decayed per-signal incident rates, capped by the same per-signal caps the live score uses.
"""
from __future__ import annotations

import json
import math
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .config import ForecastConfig, RiskConfig
from .geofence import haversine_m

DEFAULT_STATIONS = [
    {"id": "mg-road", "name": "MG Road Fuel Hub", "lat": 12.9755, "lon": 77.6070},
    {"id": "koramangala", "name": "Koramangala Fuel Station", "lat": 12.9352, "lon": 77.6245},
    {"id": "yeshwanthpur", "name": "Yeshwanthpur Fuel Point", "lat": 13.0285, "lon": 77.5400},
    {"id": "jayanagar", "name": "Jayanagar Fuel Stop", "lat": 12.9250, "lon": 77.5830},
    {"id": "hebbal", "name": "Hebbal Fuel Point", "lat": 13.0358, "lon": 77.5970},
]

LABEL = {"overspeed": "Speeding", "geofence": "Zone violations", "harsh_braking": "Hard braking"}


def load_stations(path: str = "") -> List[dict]:
    if path:
        with open(path) as fh:
            return json.load(fh)
    return DEFAULT_STATIONS


def lsq(points: List[Tuple[float, float]]) -> Optional[Tuple[float, float, float]]:
    """Least-squares line fit. Returns (slope, slope_stderr, fitted_value_at_last_x) or None."""
    n = len(points)
    if n < 8:
        return None
    mt = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = sum((p[0] - mt) ** 2 for p in points)
    if sxx <= 0:
        return None
    slope = sum((p[0] - mt) * (p[1] - my) for p in points) / sxx
    resid = sum((p[1] - (my + slope * (p[0] - mt))) ** 2 for p in points)
    se = math.sqrt(max(resid, 1e-12) / (n - 2) / sxx)
    return slope, se, my + slope * (points[-1][0] - mt)


def _mins(seconds: float) -> str:
    m = seconds / 60.0
    return "under a minute" if m < 1 else "about %d min" % round(m)


class VehicleForecaster:
    def __init__(self, cfg: ForecastConfig):
        self.cfg = cfg
        self.temp: Deque[Tuple[float, float]] = deque()
        self.fuel: Deque[Tuple[float, float, float]] = deque()   # (t, fuel_pct, cumulative_m)
        self.cum_m = 0.0
        self.last_pos: Optional[Tuple[float, float]] = None
        self.first_ts: Optional[float] = None
        self.counts: Dict[str, List[float]] = {}                 # type -> [decayed count, last t]
        self.last_fuel_t = -1e18
        self.on_incident = None                                   # fleet-level aggregate hook

    # -- ingest ------------------------------------------------------------
    def update(self, ev: dict, incidents: List[dict]) -> None:
        t = ev["ts"]
        if self.first_ts is None:
            self.first_ts = t
        if ev.get("temp") is not None and (not self.temp or t - self.temp[-1][0] >= self.cfg.temp_sample_s):
            self.temp.append((t, ev["temp"]))
        while self.temp and t - self.temp[0][0] > self.cfg.temp_window_s:
            self.temp.popleft()
        pos = (ev["lat"], ev["lon"])
        if self.last_pos is not None:
            d = haversine_m(self.last_pos[0], self.last_pos[1], pos[0], pos[1])
            if d < 5000:
                self.cum_m += d
        self.last_pos = pos
        if ev.get("fuel") is not None and t - self.last_fuel_t >= self.cfg.fuel_sample_s:
            self.last_fuel_t = t
            self.fuel.append((t, ev["fuel"], self.cum_m))
        while self.fuel and t - self.fuel[0][0] > self.cfg.fuel_window_s:
            self.fuel.popleft()
        for inc in incidents:
            if inc["severity"] != "info" and inc["type"] in LABEL:
                self._bump(inc["type"], t)
                if self.on_incident is not None:
                    self.on_incident(inc["type"], t)

    def _bump(self, typ: str, t: float) -> None:
        cur = self.counts.get(typ)
        val = self._decayed(typ, t) + 1.0
        self.counts[typ] = [val, t]

    def _decayed(self, typ: str, now: float) -> float:
        cur = self.counts.get(typ)
        if not cur:
            return 0.0
        return cur[0] * math.exp(-max(0.0, now - cur[1]) / self.cfg.rate_tau_s)

    # -- engine temperature --------------------------------------------------
    def temp_forecast(self, warn_c: float, crit_c: float) -> dict:
        pts = list(self.temp)
        fit = lsq(pts) if pts and pts[-1][0] - pts[0][0] >= 20 else None
        if fit is None:
            return {"state": "learning", "message": "Collecting engine temperature data"}
        slope, se, level = fit
        rate_min = slope * 60.0
        out = {"state": "stable", "level": round(level, 1), "rate_c_per_min": round(rate_min, 2),
               "threshold": crit_c, "etaCritical_s": None, "etaWarn_s": None,
               "temp_in_5min": round(level, 1), "message": "Engine temperature is stable"}
        significant = se > 0 and abs(slope) / se >= self.cfg.temp_min_significance
        rising = significant and rate_min >= self.cfg.temp_min_rate_c_per_min
        if level >= crit_c:
            out.update(state="critical", etaCritical_s=0, message="Engine is already overheating (%.0f °C)" % level)
            return out
        if rising:
            out["temp_in_5min"] = round(min(160.0, level + slope * 300.0), 1)
            if level < warn_c:
                out["etaWarn_s"] = round((warn_c - level) / slope)
            eta = (crit_c - level) / slope
            out["etaCritical_s"] = round(eta)
            if eta <= self.cfg.temp_eta_max_s:
                out.update(state="overheating_soon",
                           message="Will reach %.0f °C in %s (rising %.1f °C/min)" % (crit_c, _mins(eta), rate_min))
            else:
                out.update(state="warming", message="Warming up %.1f °C/min, no overheating expected soon" % rate_min)
        elif significant and rate_min <= -self.cfg.temp_min_rate_c_per_min:
            out.update(state="cooling", temp_in_5min=round(max(40.0, level + slope * 300.0), 1),
                       message="Cooling down (%.1f °C/min)" % rate_min)
        return out

    # -- fuel -----------------------------------------------------------------
    def fuel_forecast(self, stations: List[dict]) -> Optional[dict]:
        pts = list(self.fuel)
        if not pts:
            return None
        t0, f0, d0 = pts[0]
        t1, f1, d1 = pts[-1]
        out = {"fuel_pct": round(f1, 1), "burn_pct_per_min": None, "burn_pct_per_km": None, "range_km": None,
               "minutes_left": None, "station": None, "station_km": None, "urgency": "ok",
               "message": "Fuel level is fine"}
        span = t1 - t0
        drop = f0 - f1
        if span >= 30 and drop > 0:
            burn_s = drop / span
            out["burn_pct_per_min"] = round(burn_s * 60, 2)
            out["minutes_left"] = round(f1 / burn_s / 60.0, 1)
            if d1 - d0 >= 200:
                per_km = drop / ((d1 - d0) / 1000.0)
                out["burn_pct_per_km"] = round(per_km, 3)
                out["range_km"] = round(f1 / per_km, 1) if per_km > 1e-6 else None
        if self.last_pos and stations:
            best = min(stations, key=lambda s: haversine_m(self.last_pos[0], self.last_pos[1], s["lat"], s["lon"]))
            out["station"] = best["name"]
            out["station_km"] = round(haversine_m(self.last_pos[0], self.last_pos[1], best["lat"], best["lon"]) / 1000.0, 1)
        need = f1 <= self.cfg.fuel_low_pct or (out["minutes_left"] is not None and out["minutes_left"] <= 15)
        if need:
            tight = out["range_km"] is not None and out["station_km"] is not None and out["range_km"] <= out["station_km"] * 1.3
            out["urgency"] = "now" if tight or f1 <= 8 else "soon"
            left = []
            if out["range_km"] is not None:
                left.append("%.0f km" % out["range_km"])
            if out["minutes_left"] is not None:
                left.append("%.0f min" % out["minutes_left"])
            where = " Refuel at %s (%.1f km away)." % (out["station"], out["station_km"]) if out["station"] else ""
            out["message"] = ("Fuel is low (%.0f%%)." % f1) + (" About %s left." % " / ".join(left) if left else "") + where
        return out

    # -- risk ------------------------------------------------------------------
    def risk_forecast(self, now: float, score_now: float, score_fn: Callable[[float], Tuple[float, List[dict]]],
                      temp_fc: dict, rcfg: RiskConfig, count_fn: Optional[Callable[[float], int]] = None,
                      prior: Optional[Dict[str, float]] = None) -> dict:
        H = self.cfg.horizon_s
        base, parts = score_fn(now + H)               # known: incidents ageing out of the window
        by = {p["signal"]: p["points"] for p in parts}
        tau = self.cfg.rate_tau_s                   # rate = decayed incident count per time constant (conservative)
        pts = {"overspeed": rcfg.overspeed_base + 8.0, "geofence": rcfg.geofence_per_episode,
               "harsh_braking": rcfg.brake_per_episode}
        caps = {"overspeed": rcfg.overspeed_cap, "geofence": rcfg.geofence_cap, "harsh_braking": rcfg.brake_cap}
        add = 0.0
        exp_total = 0.0
        drivers: List[Tuple[float, str]] = []
        for typ in pts:
            # partial pooling: shrink this vehicle's rate toward the fleet average (m pseudo-observations)
            c = self._decayed(typ, now)
            if prior is not None:
                c = (c + self.cfg.pool_strength * prior.get(typ, 0.0)) / (1.0 + self.cfg.pool_strength)
            lam = c / tau                              # incidents per second
            exp_n = lam * H
            exp_total += exp_n
            if exp_n < 0.05:
                continue
            gain = min(max(0.0, caps[typ] - by.get(typ, 0.0)), exp_n * pts[typ])
            if gain >= 1.0:
                add += gain
                every = 1.0 / lam / 60.0
                drivers.append((gain, "%s roughly every %d min" % (LABEL[typ], max(1, round(every)))))
        if temp_fc.get("state") == "overheating_soon" and (temp_fc.get("etaCritical_s") or 1e9) <= H:
            gain = min(max(0.0, rcfg.temp_cap - by.get("engine_temp", 0.0)), rcfg.temp_critical_points)
            if gain >= 1.0:
                add += gain
                drivers.append((gain + 5, "Engine expected to overheat in %s" % _mins(temp_fc["etaCritical_s"])))
        if count_fn is not None and "repeat_incidents" not in by:      # repeat-incident bonus may be reached
            reach = count_fn(now + H) + exp_total
            bonus = rcfg.repeat_points * min(1.0, max(0.0, reach - (rcfg.repeat_threshold - 1)))
            if bonus >= 1.0:
                add += bonus
                drivers.append((bonus, "Likely to trigger the repeat-incident penalty"))
        if score_now - base >= 5:
            drivers.append((score_now - base, "Earlier incidents age out (-%d)" % round(score_now - base)))
        pred = round(min(100.0, base + add), 1)
        delta = pred - score_now
        trend = "rising" if delta >= 8 else "falling" if delta <= -8 else "steady"
        drivers.sort(key=lambda d: -d[0])
        return {"horizon_s": H, "risk_now": round(score_now, 1), "risk_pred": pred, "risk_if_quiet": round(base, 1),
                "trend": trend,
                "drivers": [d[1] for d in drivers[:3]]}


class FleetForecaster:
    def __init__(self, cfg: ForecastConfig, rcfg: RiskConfig, stations: Optional[List[dict]] = None):
        self.cfg, self.rcfg = cfg, rcfg
        self.stations = stations if stations is not None else DEFAULT_STATIONS
        self.v: Dict[str, VehicleForecaster] = {}
        self.fleet: Dict[str, List[float]] = {}                  # fleet-wide decayed incident counts (O(1) updates)

    def vehicle(self, device: str) -> VehicleForecaster:
        if device not in self.v:
            vf = VehicleForecaster(self.cfg)
            vf.on_incident = self._fleet_bump
            self.v[device] = vf
        return self.v[device]

    def _fleet_decayed(self, typ: str, now: float) -> float:
        cur = self.fleet.get(typ)
        return 0.0 if not cur else cur[0] * math.exp(-max(0.0, now - cur[1]) / self.cfg.rate_tau_s)

    def _fleet_bump(self, typ: str, t: float) -> None:
        self.fleet[typ] = [self._fleet_decayed(typ, t) + 1.0, t]

    def update(self, device: str, ev: dict, incidents: List[dict]) -> None:
        self.vehicle(device).update(ev, incidents)

    def predict(self, device: str, now: float, score_now: float, score_fn, count_fn=None) -> dict:
        vf = self.vehicle(device)
        temp = vf.temp_forecast(self.rcfg.temp_warn_c, self.rcfg.temp_critical_c)
        n = max(1, len(self.v))
        prior = {t: self._fleet_decayed(t, now) / n for t in LABEL}      # fleet mean, maintained incrementally
        return {"risk": vf.risk_forecast(now, score_now, score_fn, temp, self.rcfg, count_fn, prior), "temp": temp,
                "fuel": vf.fuel_forecast(self.stations)}

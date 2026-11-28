"""Maintenance prediction from telemetry trends (streaming, rule-based, no failure-history training).

For each vehicle we watch the signals that degrade before a breakdown and compare them with the vehicle's *own*
early baseline, so it works for any vehicle type:

* Engine temperature while moving: slow drift above the vehicle's baseline (a failing cooling system), plus
  repeated overheating episodes.
* Tyre pressure (front/rear): drop below the baseline and a leak rate, with a time-to-flat estimate.
* Battery voltage: low level and a declining trend, with a time estimate to the threshold.

Output per vehicle: findings (component, severity, plain-language message, optional ETA), an overall status
(ok / watch / service_soon / urgent) and a 0-100 priority. These are advisories from trends, not a guarantee.
"""
from __future__ import annotations

from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

RANK = {"ok": 0, "watch": 1, "service_soon": 2, "urgent": 3}
BASE_SAMPLES = 12            # tyre samples (~1 min) used as the baseline
TEMP_REF_N = 60              # moving samples used as the engine-temperature baseline
SAMPLE_S = 5.0


def _slope_per_min(pts: List[Tuple[float, float]]) -> Optional[float]:
    """Least-squares slope in units per minute (None if too little or too short data)."""
    n = len(pts)
    if n < 12 or pts[-1][0] - pts[0][0] < 45:
        return None
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    if sxx <= 0:
        return None
    return sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx * 60.0


def _eta_min(value: float, slope: float, threshold: float) -> Optional[float]:
    if slope == 0 or (threshold - value) / slope <= 0:
        return None
    return (threshold - value) / slope


class MaintTracker:
    def __init__(self):
        self.ref_n, self.ref_sum, self.ref_temp = 0, 0.0, None
        self.temp_ewma: Optional[float] = None
        self.temp_hist: Deque[Tuple[float, float]] = deque(maxlen=120)
        self.tyre: Dict[str, Deque[Tuple[float, float]]] = {"f": deque(maxlen=60), "r": deque(maxlen=60)}
        self.tyre_base: Dict[str, Optional[float]] = {"f": None, "r": None}
        self.tyre_early: Dict[str, List[float]] = {"f": [], "r": []}
        self.batt: Deque[Tuple[float, float]] = deque(maxlen=120)
        self.batt_ewma: Optional[float] = None
        self.coolant_gap: Optional[float] = None
        self.heat_episodes = 0
        self._last = {"t": -1e18, "tyre": -1e18, "batt": -1e18}
        self.samples = 0
        self._cache: Optional[dict] = None
        self._cache_ts = -1e18

    def update(self, ev: dict, heat_episodes: int = 0) -> None:
        ts = ev["ts"]
        self.heat_episodes = heat_episodes
        self.samples += 1
        t = ev.get("temp")
        if t is not None and ev["speed"] > 10 and ts - self._last["t"] >= 2.0:
            self._last["t"] = ts
            if self.ref_temp is None:
                self.ref_n += 1
                self.ref_sum += t
                if self.ref_n >= TEMP_REF_N:
                    self.ref_temp = self.ref_sum / self.ref_n
                    self.temp_ewma = self.ref_temp
            else:
                self.temp_ewma += 0.04 * (t - self.temp_ewma)
                if ts - (self.temp_hist[-1][0] if self.temp_hist else -1e18) >= 10:
                    self.temp_hist.append((ts, self.temp_ewma))
        if ev.get("coolant") is not None and t is not None:
            self.coolant_gap = t - ev["coolant"]
        if ts - self._last["tyre"] >= SAMPLE_S:
            self._last["tyre"] = ts
            for k, key in (("f", "tyre_f"), ("r", "tyre_r")):
                v = ev.get(key)
                if v is None:
                    continue
                self.tyre[k].append((ts, v))
                if self.tyre_base[k] is None:
                    self.tyre_early[k].append(v)
                    if len(self.tyre_early[k]) >= BASE_SAMPLES:
                        e = sorted(self.tyre_early[k])
                        self.tyre_base[k] = e[len(e) // 2]
        v = ev.get("battery")
        if v is not None and ev.get("ignition", True) and ts - self._last["batt"] >= SAMPLE_S:
            self._last["batt"] = ts
            self.batt_ewma = v if self.batt_ewma is None else self.batt_ewma + 0.2 * (v - self.batt_ewma)
            self.batt.append((ts, self.batt_ewma))

    # -- findings ---------------------------------------------------------------------------
    def report(self) -> dict:
        f: List[dict] = []

        def add(component: str, sev: str, msg: str, eta: Optional[float] = None, action: str = ""):
            f.append({"component": component, "severity": sev, "message": msg,
                      "etaMin": round(eta) if eta is not None else None, "action": action})

        # engine / cooling
        if self.ref_temp is not None and self.temp_ewma is not None:
            drift = self.temp_ewma - self.ref_temp
            slope = _slope_per_min(list(self.temp_hist))
            eta = _eta_min(self.temp_ewma, slope, 100.0) if slope and slope > 0.1 else None
            if drift >= 11:
                add("Cooling system", "urgent", "Engine runs %.0f °C hotter than its normal baseline." % drift, eta,
                    "Stop for a cooling-system inspection (coolant, thermostat, radiator).")
            elif drift >= 7:
                add("Cooling system", "service_soon", "Engine runs %.0f °C hotter than its normal baseline and rising." % drift,
                    eta, "Book a cooling-system check this week.")
            elif drift >= 4:
                add("Cooling system", "watch", "Engine temperature is drifting %.0f °C above its normal baseline." % drift,
                    eta, "Check coolant level at the next stop.")
        if self.heat_episodes >= 3:
            add("Cooling system", "service_soon", "%d overheating episodes this session." % self.heat_episodes, None,
                "Book a cooling-system check this week.")
        elif self.heat_episodes == 2:
            add("Cooling system", "watch", "Overheated twice this session.", None, "Check coolant level.")
        # tyres
        for k, label in (("f", "Front tyre"), ("r", "Rear tyre")):
            base, hist = self.tyre_base[k], list(self.tyre[k])
            if base is None or not hist:
                continue
            cur = sum(p[1] for p in hist[-3:]) / len(hist[-3:])
            slope = _slope_per_min(hist[-24:])
            drop = hist[-24:][0][1] - hist[-1][1] if len(hist) >= 12 else 0.0
            leak = slope is not None and slope <= -0.25 and drop >= 0.6
            eta = _eta_min(cur, slope, 0.80 * base) if leak else None
            if cur < 0.80 * base:
                add(label, "urgent", "%s pressure is %.0f psi, %.0f%% below normal." % (label, cur, 100 * (1 - cur / base)), None,
                    "Stop and inflate or repair the tyre before driving on.")
            elif cur < 0.88 * base:
                add(label, "service_soon", "%s pressure is %.0f psi, %.0f%% below normal%s." %
                    (label, cur, 100 * (1 - cur / base), " and still dropping" if leak else ""), eta,
                    "Inflate and check for a puncture or valve leak today.")
            elif leak:
                add(label, "watch", "%s is losing about %.1f psi per minute (slow leak)." % (label, -slope), eta,
                    "Inspect for a nail or valve leak.")
        # battery
        if self.batt_ewma is not None:
            v = self.batt_ewma
            slope = _slope_per_min(list(self.batt))
            falling = slope is not None and slope <= -0.02
            eta = _eta_min(v, slope, 12.0) if falling else None
            if v < 11.6:
                add("Battery", "urgent", "Battery at %.1f V, too low to rely on." % v, None, "Replace or charge the battery now.")
            elif v < 12.0:
                add("Battery", "service_soon", "Battery at %.1f V and weak." % v, eta, "Test and likely replace the battery this week.")
            elif v < 12.4 or falling:
                add("Battery", "watch", "Battery voltage is %s (%.1f V)." % ("declining" if falling else "lowish", v), eta,
                    "Check the alternator and battery terminals.")
        f.sort(key=lambda x: -RANK[x["severity"]])
        status = f[0]["severity"] if f else "ok"
        pri = {"ok": 0, "watch": 25, "service_soon": 55, "urgent": 85}[status] + min(14, 4 * max(0, len(f) - 1))
        return {"status": status, "priority": pri if f else 0, "findings": f,
                "ready": self.ref_temp is not None or any(b is not None for b in self.tyre_base.values()) or self.batt_ewma is not None,
                "action": f[0]["action"] if f else "No maintenance needed from current trends."}

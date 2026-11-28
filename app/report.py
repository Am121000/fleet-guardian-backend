"""Fleet report: a JSON summary and a printable HTML page (open it and use Print / Save as PDF)."""
from __future__ import annotations

import html
import time
from datetime import datetime, timezone
from typing import List

from .alerts import describe
from .store import accuracy, pair_forecasts

TYPE_LABEL = {"overspeed": "Speeding", "geofence": "Zone violations", "engine_temp": "Engine heat", "harsh_braking": "Hard braking"}


def build(core, now: float = 0.0) -> dict:
    now = now or time.time()
    snaps = [core.engine.snapshot(v) for v in core.engine.vehicles.values() if v.last][:300]
    cards = core.ranked_cards()
    fuel = []
    for v in snaps:
        fu = (v.get("forecast") or {}).get("fuel") or {}
        if fu.get("urgency") in ("now", "soon") or (v.get("fuelLevel") is not None and v["fuelLevel"] <= core.s.forecast.fuel_low_pct):
            fuel.append({"deviceId": v["deviceId"], "driver": core.drivers.name(v["deviceId"]), "fuelLevel": v.get("fuelLevel"),
                         "minutesLeft": fu.get("minutes_left"), "station": fu.get("station"), "urgency": fu.get("urgency", "soon")})
    fuel.sort(key=lambda r: (r["urgency"] != "now", r["fuelLevel"] if r["fuelLevel"] is not None else 100))
    maint = [{"deviceId": v["deviceId"], "driver": core.drivers.name(v["deviceId"]), **v["maintenance"]}
             for v in snaps if v["maintenance"]["status"] != "ok"]
    maint.sort(key=lambda r: -r["priority"])
    crit = core.store.incidents(limit=10, severity="critical", since=now - 3600)
    acc = accuracy(pair_forecasts(core.store.forecast_rows(), core.s.forecast.horizon_s))
    biz = core.business(7) if core.ledger.trips else None
    return {"business": biz, 
        "generatedAt": now, "summary": core.summary(),
        "incidentsLastHour": core.store.count_by_type(now - 3600),
        "bestDrivers": cards[:5], "worstDrivers": list(reversed(cards[-5:])) if cards else [],
        "needFuel": fuel, "needMaintenance": maint, "criticalIncidents": crit,
        "events": core.events.analysis(core.engine.vehicles, now), "forecastAccuracy": acc,
        "fleetAverageDriverScore": round(sum(c["score"] for c in cards) / len(cards), 1) if cards else None,
    }


def _inr(x) -> str:
    return ("-" if x < 0 else "") + "&#8377;{:,.0f}".format(abs(x))


def _business_html(b) -> str:
    if not b:
        return ""
    f = b["fleet"]
    kpis = ("<div class=\"kpis\"><div class=\"kpi\"><b>%s</b><span class=\"muted\">net profit, 7 days</span></div>"
            "<div class=\"kpi\"><b>%s</b><span class=\"muted\">profit per cab per day</span></div>"
            "<div class=\"kpi\"><b>%.0f%%</b><span class=\"muted\">utilisation</span></div>"
            "<div class=\"kpi\"><b>%.0f%%</b><span class=\"muted\">empty km</span></div></div>") % (_inr(f["profit"]), _inr(f["profitPerCabDay"]), f["utilisation"] * 100, f["emptyShare"] * 100)
    rows = [[_e(p["name"]), str(p["trips"]), _inr(p["avgFare"]), "%.0f%%" % (p["takeRate"] * 100), _inr(p["netPerBusyHour"]),
             "%.0f%%" % (p["cancelRate"] * 100), "%.2f" % p["avgRating"] if p["avgRating"] else "-", _inr(p["net"])] for p in b["platforms"]]
    plat = _table(["Platform", "Trips", "Avg fare", "Cut kept", "Net / busy hour", "Cancel", "Rating", "Net total"], rows, "No trips yet.")
    ins = "".join("<li><b>%s</b><br><span class=\"muted\">%s</span><br>%s</li>" % (_e(i["title"]), _e(i["body"]), _e(i["action"])) for i in b["insights"][:5])
    return ("<h2>Earnings and platforms (last 7 days)</h2>%s%s<h2>Recommendations</h2>%s<p class=\"muted\">%s</p>" %
            (kpis, plat, "<ul>%s</ul>" % ins if ins else "<p class=\"muted\">Not enough trips yet.</p>", _e(b["dataNote"])))


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def _table(head: List[str], rows: List[List[str]], empty: str) -> str:
    if not rows:
        return '<p class="muted">%s</p>' % _e(empty)
    th = "".join("<th>%s</th>" % _e(h) for h in head)
    tr = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in r) for r in rows)
    return "<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (th, tr)


def render_html(r: dict) -> str:
    s = r["summary"]
    when = datetime.fromtimestamp(r["generatedAt"], timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    inc = r["incidentsLastHour"]
    inc_rows = [[_e(TYPE_LABEL.get(t, t)), str(sum(v.values())), str(v.get("critical", 0))] for t, v in sorted(inc.items())]
    best = [[_e(c["driver"]), _e(c["deviceId"]), str(c["score"]), _e(c["grade"])] for c in r["bestDrivers"]]
    worst = [[_e(c["driver"]), _e(c["deviceId"]), str(c["score"]), _e(c["grade"])] for c in r["worstDrivers"]]
    fuel = [[_e(f["driver"]), _e(f["deviceId"]), "%s%%" % round(f["fuelLevel"]) if f["fuelLevel"] is not None else "-",
             ("about %d min" % round(f["minutesLeft"])) if f["minutesLeft"] is not None else "-", _e(f["station"] or "-")]
            for f in r["needFuel"]]
    mt = [[_e(m["driver"]), _e(m["deviceId"]), _e(m["status"].replace("_", " ")),
           "<br>".join(_e(x["component"] + ": " + x["message"]) for x in m["findings"]), _e(m["action"])]
          for m in r["needMaintenance"]]
    ev = [[_e(e["name"]), _e(e["status"]), str(e["vehiclesNear"]),
           "%d%%" % round(100 * e["congestion"]) if e["congestion"] is not None else "-", _e(e["advice"])]
          for e in r["events"]]
    crit = [[_e(datetime.fromtimestamp(i["ts"], timezone.utc).strftime("%H:%M:%S")), _e(i["deviceId"]), _e(describe(i))]
            for i in r["criticalIncidents"]]
    acc = r["forecastAccuracy"]
    acc_txt = ("Risk forecast over %d checks: average error %.1f points vs %.1f for 'nothing changes'." %
               (acc["n"], acc["mae_model"], acc["mae_naive"])) if acc.get("n") else "Not enough history yet to score the forecasts."
    return """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Fleet report</title>
<style>
body{font-family:Inter,system-ui,sans-serif;color:#0a0a0b;margin:0;background:#fff}
main{max-width:900px;margin:0 auto;padding:32px 24px}
h1{font-size:26px;margin:0}h2{font-size:15px;margin:28px 0 8px;padding-bottom:6px;border-bottom:2px solid #2563eb}
.muted{color:#6b7280;font-size:13px}.kpis{display:flex;gap:12px;margin:18px 0}
.kpi{flex:1;border:1px solid #e2e6ee;border-radius:12px;padding:12px 14px}.kpi b{display:block;font-size:24px}
table{width:100%%;border-collapse:collapse;font-size:13px}th{text-align:left;color:#6b7280;font-weight:500;padding:6px 8px;border-bottom:1px solid #e2e6ee}
td{padding:7px 8px;border-bottom:1px solid #eef1f6;vertical-align:top}
button{background:#0a0a0b;color:#fff;border:0;border-radius:999px;padding:8px 16px;cursor:pointer;float:right}
@media print{button{display:none}}
</style></head><body><main>
<button onclick="window.print()">Print / Save as PDF</button>
<h1>Fleet Guardian report</h1><div class="muted">Generated %(when)s</div>
<div class="kpis">
<div class="kpi"><b>%(total)s</b><span class="muted">vehicles</span></div>
<div class="kpi"><b>%(crit)s</b><span class="muted">had a critical alert</span></div>
<div class="kpi"><b>%(risk)s</b><span class="muted">average risk</span></div>
<div class="kpi"><b>%(drv)s</b><span class="muted">avg driver score</span></div></div>
%(biz)s
<h2>Incidents in the last hour</h2>%(inc)s
<h2>Latest critical incidents</h2>%(crit_tbl)s
<h2>Best drivers</h2>%(best)s
<h2>Drivers who need coaching</h2>%(worst)s
<h2>Vehicles that need fuel</h2>%(fuel)s
<h2>Vehicles that need maintenance</h2>%(mt)s
<h2>City events and traffic impact (synthetic events)</h2>%(ev)s
<h2>Forecast accuracy</h2><p class="muted">%(acc)s</p>
</main></body></html>""" % {
        "when": when, "total": s["totalVehicles"], "crit": s["criticalVehicles"], "risk": s["avgRisk"],
        "drv": r["fleetAverageDriverScore"] if r["fleetAverageDriverScore"] is not None else "-",
        "inc": _table(["Type", "Incidents", "Critical"], inc_rows, "No incidents in the last hour."),
        "crit_tbl": _table(["Time", "Vehicle", "What happened"], crit, "No critical incidents in the last hour."),
        "best": _table(["Driver", "Vehicle", "Score", "Grade"], best, "No drivers yet."),
        "worst": _table(["Driver", "Vehicle", "Score", "Grade"], worst, "Everyone is doing fine."),
        "fuel": _table(["Driver", "Vehicle", "Fuel", "Time left", "Nearest station"], fuel, "No vehicle needs fuel."),
        "mt": _table(["Driver", "Vehicle", "Status", "Why", "Recommended action"], mt, "No maintenance needed from current trends."),
        "ev": _table(["Event", "Status", "Vehicles near", "Slowdown", "Advice"], ev, "No events right now."),
        "acc": _e(acc_txt), "biz": _business_html(r.get("business")),
    }

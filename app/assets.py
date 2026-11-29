"""Non-cab assets (for example the freight trucks of the Condense Data Simulator) seen on the telemetry feed.

The enrichment stage tags them fleet_segment="other_asset". They are kept out of the cab engine, so they never skew
cab KPIs, risk scores or the leaderboard, and are listed here so the feed's contents stay visible and honest.
"""
from __future__ import annotations

import time
from typing import Dict, List

from .engine import ValidationError, parse_ts

MAX_ASSETS = 500


class OtherAssets:
    def __init__(self):
        self.items: Dict[str, dict] = {}

    def record(self, raw: dict) -> dict:
        asset = str(raw.get("asset_id") or raw.get("device_id") or "")
        if not asset:
            raise ValidationError("other asset has no asset_id")
        if asset not in self.items and len(self.items) >= MAX_ASSETS:
            raise ValidationError("too many other assets")
        gps = raw.get("gps") if isinstance(raw.get("gps"), dict) else {}
        geo = raw.get("geo") if isinstance(raw.get("geo"), dict) else {}
        rec = {
            "assetId": asset, "type": raw.get("asset_type"), "model": raw.get("make_model"),
            "registration": raw.get("registration"), "depot": raw.get("depot"), "driver": raw.get("driver"),
            "lat": gps.get("latitude"), "lon": gps.get("longitude"), "speed": raw.get("speed_kmh"),
            "fuel": raw.get("fuel_level_pct"), "nearestCity": geo.get("nearest_city"), "state": geo.get("state"),
            "inServiceArea": geo.get("in_service_area"), "flags": raw.get("flags") or [],
            "ts": parse_ts(raw.get("timestamp")), "seenAt": time.time(),
        }
        self.items[asset] = rec
        return rec

    def list(self) -> List[dict]:
        return sorted(self.items.values(), key=lambda r: r["assetId"])

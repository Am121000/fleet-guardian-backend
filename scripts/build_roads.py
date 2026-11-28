"""Compact an OpenStreetMap Overpass response into backend/app/data/roads.json.

    # 1. fetch once (see README, "Road data")
    # 2. python scripts/build_roads.py raw_overpass.json

Road data (c) OpenStreetMap contributors, ODbL. Speed limits come from the OSM `maxspeed` tag where present,
otherwise from a class default (trunk 60, primary 50, secondary/tertiary 40, links 30-40 km/h).
"""
import json
import math
import os
import re
import sys

CENTER = (12.9716, 77.5946)
KEEP_RADIUS_M = 8000
DEFAULT_LIMIT = {"trunk": 60, "primary": 50, "secondary": 40, "tertiary": 40,
                 "trunk_link": 40, "primary_link": 30, "secondary_link": 30, "tertiary_link": 30}
CLASS_CODE = {k: i for i, k in enumerate(DEFAULT_LIMIT)}


def dist_m(lat, lon):
    return math.hypot((lat - CENTER[0]) * 110540.0, (lon - CENTER[1]) * 111320.0 * math.cos(math.radians(CENTER[0])))


def parse_speed(tag):
    if not tag:
        return None
    m = re.match(r"^\s*(\d+)\s*(mph)?", str(tag))
    if not m:
        return None
    v = int(m.group(1)) * (1.609 if m.group(2) else 1.0)
    return int(round(v)) if 10 <= v <= 130 else None


def main(path):
    raw = json.load(open(path))
    ways, explicit = [], 0
    for el in raw["elements"]:
        t = el.get("tags", {})
        hw = t.get("highway")
        if hw not in DEFAULT_LIMIT or not el.get("geometry"):
            continue
        pts = [(round(p["lat"], 5), round(p["lon"], 5)) for p in el["geometry"]]
        if not any(dist_m(*p) <= KEEP_RADIUS_M for p in pts):
            continue
        speed = parse_speed(t.get("maxspeed"))
        explicit += speed is not None
        ow = t.get("oneway")
        oneway = 1 if ow in ("yes", "true", "1") or t.get("junction") == "roundabout" else -1 if ow == "-1" else 0
        ways.append([CLASS_CODE[hw], speed or DEFAULT_LIMIT[hw], 1 if speed else 0, oneway,
                     (t.get("name") or t.get("ref") or "")[:40], [c for p in pts for c in p]])
    out = {"center": CENTER, "classes": list(DEFAULT_LIMIT), "ways": ways,
           "source": "OpenStreetMap contributors (ODbL)"}
    dest = os.path.join(os.path.dirname(__file__), "..", "app", "data", "roads.json")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w") as fh:
        json.dump(out, fh, separators=(",", ":"))
    print("ways kept: %d (explicit maxspeed on %d) -> %s (%.0f KB)" % (len(ways), explicit, os.path.abspath(dest), os.path.getsize(dest) / 1024))


if __name__ == "__main__":
    main(sys.argv[1])

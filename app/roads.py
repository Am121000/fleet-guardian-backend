"""Road network (OpenStreetMap): driving graph for the simulator and GPS-to-road matching for speed limits.

Data: app/data/roads.json, built by scripts/build_roads.py. (c) OpenStreetMap contributors, ODbL.
Speed limits use the OSM `maxspeed` tag where present, otherwise a class default.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import random
from typing import Dict, List, Optional, Tuple

DEFAULT_ROADS = os.path.join(os.path.dirname(__file__), "data", "roads.json")
CELL_M = 100.0

# (to_node, way_index, length_m, bearing_deg)
Edge = Tuple[int, int, float, float]


class RoadNetwork:
    def __init__(self, data: dict):
        self.lat0, self.lon0 = data["center"]
        self.ky = 110540.0
        self.kx = 111320.0 * math.cos(math.radians(self.lat0))
        classes = data["classes"]
        self.ways: List[dict] = []
        self.node_xy: List[Tuple[float, float]] = []
        self.node_ll: List[Tuple[float, float]] = []
        index: Dict[Tuple[int, int], int] = {}
        self.adj: List[List[Edge]] = []
        self.segs: List[Tuple[float, float, float, float, int]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = {}

        def node(lat: float, lon: float) -> int:
            key = (round(lat * 1e5), round(lon * 1e5))
            i = index.get(key)
            if i is None:
                i = len(self.node_ll)
                index[key] = i
                self.node_ll.append((lat, lon))
                self.node_xy.append(self.to_xy(lat, lon))
                self.adj.append([])
            return i

        for cls, limit, explicit, oneway, name, flat in data["ways"]:
            wi = len(self.ways)
            self.ways.append({"name": name, "limit": limit, "cls": classes[cls], "explicit": bool(explicit)})
            ids = [node(flat[k], flat[k + 1]) for k in range(0, len(flat), 2)]
            for a, b in zip(ids, ids[1:]):
                if a == b:
                    continue
                (ax, ay), (bx, by) = self.node_xy[a], self.node_xy[b]
                length = math.hypot(bx - ax, by - ay)
                if length < 0.5:
                    continue
                brg = math.degrees(math.atan2(bx - ax, by - ay)) % 360
                if oneway >= 0:
                    self.adj[a].append((b, wi, length, brg))
                if oneway <= 0:
                    self.adj[b].append((a, wi, length, (brg + 180) % 360))
                si = len(self.segs)
                self.segs.append((ax, ay, bx, by, wi))
                for cell in self._cells(ax, ay, bx, by):
                    self.grid.setdefault(cell, []).append(si)
        self.center_dist = [math.hypot(x, y) for x, y in self.node_xy]
        nbrs: List[set] = [set() for _ in self.adj]
        for a, edges in enumerate(self.adj):
            for e in edges:
                nbrs[a].add(e[0])
                nbrs[e[0]].add(a)
        self._junction_grid: Dict[Tuple[int, int], List[int]] = {}
        for i, ns in enumerate(nbrs):
            if len(ns) >= 3:                                   # three or more directions meet: a junction
                x, y = self.node_xy[i]
                self._junction_grid.setdefault((int(x // CELL_M), int(y // CELL_M)), []).append(i)
        self._start_cache: Dict[float, List[int]] = {}
        self._drive_nodes: Optional[List[int]] = None
        self._node_grid: Dict[Tuple[int, int], List[int]] = {}
        for i, (x, y) in enumerate(self.node_xy):
            self._node_grid.setdefault((int(x // CELL_M), int(y // CELL_M)), []).append(i)

    # -- geometry ------------------------------------------------------------------
    def to_xy(self, lat: float, lon: float) -> Tuple[float, float]:
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky

    def to_ll(self, x: float, y: float) -> Tuple[float, float]:
        return self.lat0 + y / self.ky, self.lon0 + x / self.kx

    @staticmethod
    def _cells(ax, ay, bx, by):
        n = max(1, int(math.hypot(bx - ax, by - ay) // (CELL_M / 2)) + 1)
        out = set()
        for k in range(n + 1):
            t = k / n
            out.add((int((ax + (bx - ax) * t) // CELL_M), int((ay + (by - ay) * t) // CELL_M)))
        return out

    # -- matching: which road is this GPS point on, and what is its limit? ----------
    def match(self, lat: float, lon: float, max_m: float = 35.0) -> Optional[dict]:
        x, y = self.to_xy(lat, lon)
        cx, cy = int(x // CELL_M), int(y // CELL_M)
        best, best_d = None, max_m
        seen = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for si in self.grid.get((cx + dx, cy + dy), ()):
                    if si in seen:
                        continue
                    seen.add(si)
                    ax, ay, bx, by, wi = self.segs[si]
                    vx, vy = bx - ax, by - ay
                    L2 = vx * vx + vy * vy
                    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((x - ax) * vx + (y - ay) * vy) / L2))
                    d = math.hypot(x - (ax + t * vx), y - (ay + t * vy))
                    if d < best_d:
                        best, best_d = wi, d
        if best is None:
            return None
        w = self.ways[best]
        return {"name": w["name"], "limit": w["limit"], "cls": w["cls"], "explicit": w["explicit"],
                "distance_m": round(best_d, 1)}

    def junction_near(self, lat: float, lon: float, radius_m: float = 45.0) -> bool:
        """True if a junction (3+ road directions) is within radius_m of the point."""
        x, y = self.to_xy(lat, lon)
        cx, cy = int(x // CELL_M), int(y // CELL_M)
        r2 = radius_m * radius_m
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for i in self._junction_grid.get((cx + dx, cy + dy), ()):
                    nx, ny = self.node_xy[i]
                    if (nx - x) ** 2 + (ny - y) ** 2 <= r2:
                        return True
        return False

    def start_nodes(self, max_center_m: float) -> List[int]:
        """Drivable nodes within max_center_m of the centre (cached; used to place many vehicles quickly)."""
        if max_center_m not in self._start_cache:
            self._start_cache[max_center_m] = [n for n in self.drive_nodes() if self.center_dist[n] < max_center_m]
        return self._start_cache[max_center_m]

    # -- driving graph for the simulator ---------------------------------------------
    def drive_nodes(self) -> List[int]:
        """Nodes in the largest strongly connected component (a vehicle can never get stuck)."""
        if self._drive_nodes is not None:
            return self._drive_nodes
        n = len(self.adj)
        radj: List[List[int]] = [[] for _ in range(n)]
        for a in range(n):
            for e in self.adj[a]:
                radj[e[0]].append(a)
        order, seen = [], [False] * n
        for s in range(n):
            if seen[s]:
                continue
            stack = [(s, iter(self.adj[s]))]
            seen[s] = True
            while stack:
                v, it = stack[-1]
                for e in it:
                    if not seen[e[0]]:
                        seen[e[0]] = True
                        stack.append((e[0], iter(self.adj[e[0]])))
                        break
                else:
                    order.append(v)
                    stack.pop()
        comp, best = [-1] * n, []
        for s in reversed(order):
            if comp[s] != -1:
                continue
            members, stack = [], [s]
            comp[s] = s
            while stack:
                v = stack.pop()
                members.append(v)
                for u in radj[v]:
                    if comp[u] == -1:
                        comp[u] = s
                        stack.append(u)
            if len(members) > len(best):
                best = members
        self._drive_nodes = sorted(best)
        self._drive_set = set(best)
        return self._drive_nodes

    def in_drive(self, node: int) -> bool:
        self.drive_nodes()
        return node in self._drive_set

    def nearest_node(self, lat: float, lon: float, drivable: bool = True) -> int:
        x, y = self.to_xy(lat, lon)
        cx, cy = int(x // CELL_M), int(y // CELL_M)
        for r in range(0, 30):
            cands = []
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    for i in self._node_grid.get((cx + dx, cy + dy), ()):
                        if not drivable or self.in_drive(i):
                            cands.append(i)
            if cands:
                return min(cands, key=lambda i: (self.node_xy[i][0] - x) ** 2 + (self.node_xy[i][1] - y) ** 2)
        raise ValueError("no road near point")

    def random_next(self, node: int, came_from: Optional[int], rng: random.Random, max_radius: float,
                    heading: Optional[float] = None) -> Edge:
        """Pick the next edge: keep going straight when possible, avoid U-turns, stay within max_radius."""
        outs = [e for e in self.adj[node] if self.in_drive(e[0])]
        ok = [e for e in outs if e[0] != came_from and self.center_dist[e[0]] <= max_radius]
        if not ok:
            ok = [e for e in outs if self.center_dist[e[0]] <= max_radius] or outs
        if heading is None or len(ok) == 1:
            return rng.choice(ok)
        weights = []
        for e in ok:
            turn = abs(((e[3] - heading + 540) % 360) - 180)
            weights.append(math.exp(-turn / 45.0) + 0.02)
        return rng.choices(ok, weights)[0]

    def shortest_path(self, src: int, dst: int) -> List[int]:
        """A* over the driving graph; returns the node list (empty if unreachable)."""
        gx, gy = self.node_xy[dst]
        h = lambda n: math.hypot(self.node_xy[n][0] - gx, self.node_xy[n][1] - gy)
        openq = [(h(src), 0.0, src)]
        best, prev = {src: 0.0}, {}
        while openq:
            _, g, v = heapq.heappop(openq)
            if v == dst:
                path = [v]
                while path[-1] in prev:
                    path.append(prev[path[-1]])
                return path[::-1]
            if g > best.get(v, 1e18):
                continue
            for to, _wi, length, _b in self.adj[v]:
                if not self.in_drive(to):
                    continue
                ng = g + length
                if ng < best.get(to, 1e18):
                    best[to] = ng
                    prev[to] = v
                    heapq.heappush(openq, (ng + h(to), ng, to))
        return []

    def edge(self, a: int, b: int) -> Optional[Edge]:
        for e in self.adj[a]:
            if e[0] == b:
                return e
        return None


def load_roads(path: str = "") -> Optional[RoadNetwork]:
    """Load the bundled road file. Returns None if it is missing (callers fall back to a no-roads mode)."""
    path = path or DEFAULT_ROADS
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        return RoadNetwork(json.load(fh))

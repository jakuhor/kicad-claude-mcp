"""The way along one net's tracks: what a current from a pad reaches first.

`pcb_netlist.build_connectivity` says which pads are joined; this module keeps
the lengths, so a part in line can be told from one on a side branch. Tracks,
vias and pads only: a net that runs through a pour has no single path.

shortcut: arcs count as their chord, and two tracks that cross without either
one ending there are not joined; add both if a real board needs them.
"""

from __future__ import annotations

import heapq
import math
from collections import defaultdict

from kicad_claude.adapters.pcb_netlist import (
    _point_in_polygon,
    _point_segment_distance,
    _quad_gap,
    _segments_cross,
    _touches,
)


def _project(p, a, b) -> tuple[float, float]:
    """(distance from `a` along a-b, distance from the line) of `p`'s foot."""
    length = math.dist(a, b)
    if length < 1e-9:
        return 0.0, math.dist(p, a)
    s = ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / length
    s = min(max(s, 0.0), length)
    foot = (a[0] + (b[0] - a[0]) * s / length, a[1] + (b[1] - a[1]) * s / length)
    return round(s, 4), math.dist(p, foot)


def _on_pad(pad: dict, t: dict) -> bool:
    """The track's copper overlaps the pad's outline (not its bounding circle:
    a track passing close by is not connected)."""
    poly = pad.get("corners") or []
    if t["layer"] not in pad["layers"] or len(poly) != 4:
        return _touches(pad, t)
    a, b = t["start"], t["end"]
    if _point_in_polygon(a, poly) or _point_in_polygon(b, poly):
        return True
    edges = [(poly[i], poly[(i + 1) % 4]) for i in range(4)]
    return any(_segments_cross(a, b, p, q) for p, q in edges) or min(
        min(_point_segment_distance(p, a, b), _point_segment_distance(a, p, q),
            _point_segment_distance(b, p, q)) for p, q in edges) <= t["width_mm"] / 2 + 1e-4


def net_graph(pads: list[dict], tracks: list[dict], vias: list[dict]) -> dict:
    """{node: [(neighbour, mm)]} of one net's copper. Nodes: ("pad", i),
    ("via", i) and ("track", i, mm from its start)."""
    graph: dict[tuple, list] = defaultdict(list)

    def link(a, b, mm):
        graph[a].append((b, mm))
        graph[b].append((a, mm))

    for k, t in enumerate(tracks):
        a, b = t["start"], t["end"]
        on = {0.0, round(math.dist(a, b), 4)}
        for j, o in enumerate(tracks):
            if j == k or o["layer"] != t["layer"]:
                continue
            for end, at in ((o["start"], 0.0), (o["end"], round(math.dist(o["start"], o["end"]), 4))):
                s, off = _project(end, a, b)
                if off <= (t["width_mm"] + o["width_mm"]) / 2 + 1e-4:
                    on.add(s)
                    link(("track", k, s), ("track", j, at), off)
        for i, v in enumerate(vias):
            s, off = _project(v["point"], a, b)
            if t["layer"] in v["layers"] and off <= v["radius_mm"] + t["width_mm"] / 2 + 1e-4:
                on.add(s)
                link(("track", k, s), ("via", i), off)
        for i, p in enumerate(pads):
            if _on_pad(p, t):
                s, off = _project(p["point"], a, b)
                on.add(s)
                link(("track", k, s), ("pad", i), off)
        stops = sorted(on)
        for s0, s1 in zip(stops, stops[1:]):
            link(("track", k, s0), ("track", k, s1), s1 - s0)
    for i, p in enumerate(pads):
        for j, v in enumerate(vias):
            d = math.dist(p["point"], v["point"])
            if d <= p["radius_mm"] and set(p["layers"]) & set(v["layers"]):
                link(("pad", i), ("via", j), d)
        for j in range(i + 1, len(pads)):       # stacked lands (USB-C A4 / B9)
            q = pads[j]
            if set(p["layers"]) & set(q["layers"]) and len(p["corners"]) == 4 == len(q["corners"]) \
                    and _quad_gap(p["corners"], q["corners"]) <= 1e-6:
                link(("pad", i), ("pad", j), math.dist(p["point"], q["point"]))
    return graph


def shortest_paths(graph: dict, start: tuple) -> tuple[dict, dict]:
    """({node: mm from `start`}, {node: previous node})."""
    dist, prev, heap = {start: 0.0}, {}, [(0.0, start)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist[node]:
            continue
        for other, mm in graph.get(node, ()):
            if d + mm < dist.get(other, math.inf) - 1e-9:
                dist[other], prev[other] = d + mm, node
                heapq.heappush(heap, (d + mm, other))
    return dist, prev


def branch_point(prev: dict, a: tuple, b: tuple) -> tuple:
    """Last node the paths to `a` and `b` share."""
    seen = {a}
    while a in prev:
        a = prev[a]
        seen.add(a)
    while b not in seen:
        b = prev[b]
    return b

"""3D-print files for a trial fit: board, board with connectors, front panel.

A connector is cut into slabs parallel to the wall. Each slab is the filled
outline of the 3D model there, so models with gaps or open shells still give
closed bodies. The bodies overlap a little; a slicer joins them. KiCAD does the
polygon work (`SHAPE_POLY_SET`) and makes the plates (`pcb export stl`).

Frame of the slabs: `d` outward through the wall, `a` along the wall (board x or
y), `u` up from the board's top face. In mm.
"""

from __future__ import annotations

import json
import math
import re
import struct
import tempfile
from pathlib import Path

from kicad_claude.adapters import assembly_review, kicad_cli, kicad_python, panel_fit, parts3d, sch_io
from kicad_claude.adapters.pcb_geometry import board_area_mm2, board_outline_loops, polygon_area
from kicad_claude.adapters.sch_io import find_child, find_children, sym

SLAB_MM = 0.5
OVERLAP_MM = 0.02         # between neighbouring slabs, so that no gap is left
MIN_HOLE_MM = 0.5         # smaller holes are not printable (thermal vias)
MOCK_HOLE_MM = 3.0        # with connectors on it: their pins close their own holes
MARGIN_MM = 3.0           # panel past the board ends and around the openings

_SCRIPT = r"""
import base64, json, math, sys
import numpy as np
import pcbnew as p
job = json.load(open(sys.argv[1], encoding="utf-8"))
MM, ERR, ROUND, Poly = 1000000, p.FromMM(0.005), p.CORNER_STRATEGY_ROUND_ALL_CORNERS, p.SHAPE_POLY_SET
HALF = 0.05                                 # closes gaps of up to 0.1 mm in a model

def put(s, points):
    s.NewOutline()
    for a, u in points: s.Append(int(round(a * MM)), int(round(u * MM)))

def contour(points):
    s = Poly(); put(s, points); return s

def rect(a0, u0, a1, u1): return contour([(a0, u0), (a1, u0), (a1, u1), (a0, u1)])

def grown(s, mm):
    t = Poly(s)
    if mm > 0: t.Inflate(int(mm * MM), ROUND, ERR)
    if mm < 0: t.Deflate(int(-mm * MM), ROUND, ERR)
    return t

def chain(c): return [[c.CPoint(k).x / MM, c.CPoint(k).y / MM] for k in range(c.PointCount())]

def outer(s):
    s = Poly(s); s.SimplifyOutlines(int(.01 * MM))
    return [chain(s.Outline(i)) for i in range(s.OutlineCount()) if s.Outline(i).PointCount() > 2]

def triangles(ref):
    found = [np.array(job["solids"][ref], float).reshape(-1, 3, 3)] if ref in job["solids"] else []
    for name, mesh, m in job["inst"]:
        if name != ref: continue
        m = np.array(m).reshape(4, 4).T
        for _, points, faces, wide, step in job["meshes"][str(mesh)]:
            v = np.frombuffer(base64.b64decode(points), "<i2").reshape(-1, 3) * step
            v = v @ m[:3, :3].T + m[:3, 3]                       # x, up from the board bottom, board y
            out, along = (0, 2) if job["axis"] == 0 else (2, 0)
            v = np.stack([v[:, out] * job["sign"], v[:, along], v[:, 1] - job["thickness"]], 1)
            found.append(v[np.frombuffer(base64.b64decode(faces), "<u4" if wide else "<u2").reshape(-1, 3)])
    return np.concatenate(found)

def section(t, depths):
    # Filled outline of what the planes at `depths` cut.
    s = Poly()
    for d in depths:
        side = t[:, :, 0] > d
        cut = side.any(1) & ~side.all(1)
        q, side = t[cut], side[cut]
        ends = []
        for i, j in ((0, 1), (1, 2), (2, 0)):
            crossed = side[:, i] != side[:, j]
            with np.errstate(divide="ignore", invalid="ignore"):
                f = (d - q[:, i, 0]) / (q[:, j, 0] - q[:, i, 0])
                e = q[:, i, 1:] + (q[:, j, 1:] - q[:, i, 1:]) * f[:, None]
            e[~crossed] = np.nan; ends.append(e)
        if not len(q): continue
        e = np.stack(ends, 1)
        for a0, u0, a1, u1 in np.unique(np.round(e[~np.isnan(e[:, :, 0])].reshape(-1, 4), 3), axis=0):
            n = math.hypot(a1 - a0, u1 - u0)
            if n < 1e-6: continue
            x, y = (a1 - a0) / n * HALF, (u1 - u0) / n * HALF       # a strip around the segment
            put(s, [(a0 - x + y, u0 - y - x), (a1 + x + y, u1 + y - x),
                    (a1 + x - y, u1 + y + x), (a0 - x - y, u0 - y + x)])
    s.Simplify()
    full = Poly()
    for i in range(s.OutlineCount()): full.AddOutline(s.Outline(i))   # without the holes
    full.Simplify()
    return grown(full, -HALF)

inner, clear = job["inner"], job["clearance"]
slabs = {}
for ref in job["refs"]:
    t = triangles(ref); lo, hi = t[:, :, 0].min(), t[:, :, 0].max()
    first = math.floor((lo - inner) / job["slab"]); rows = []
    while inner + first * job["slab"] < hi - 1e-6:
        a = max(lo, inner + first * job["slab"]); b = min(hi, inner + (first + 1) * job["slab"]); first += 1
        if b - a < .005: continue
        eps = min(.01, (b - a) / 4)
        s = section(t, (a + eps, (a + b) / 2, b - eps))
        if s.OutlineCount(): rows.append((a, b, s))
    slabs[ref] = rows

openings, holes = Poly(), {}
for ref in job["refs"]:
    past = [s for a, b, s in slabs[ref] if b > inner + .005]
    if ref in job["openings"]:
        holes[ref] = Poly()
        for c in job["openings"][ref]: holes[ref].BooleanAdd(contour(c))
    elif past:
        holes[ref] = Poly()
        for s in past: holes[ref].BooleanAdd(s)
        holes[ref] = grown(holes[ref], clear); holes[ref].SimplifyOutlines(int(.02 * MM))
    if ref in holes: openings.BooleanAdd(holes[ref])
for ref, contours in job["openings"].items():
    if ref not in slabs:
        for c in contours: openings.BooleanAdd(contour(c))

room, blocked, bodies = grown(openings, -clear), {}, {}
above = rect(-1000, -job["thickness"], 2000, 1000)          # flat bottom: nothing below the board
for ref, rows in slabs.items():
    bodies[ref] = []
    for a, b, s in rows:
        if b > inner + .005:
            rest = Poly(s); rest.BooleanSubtract(openings)
            area = rest.Area() / MM / MM
            if area > .05:
                old = blocked.get(ref, {"area_mm2": 0})
                blocked[ref] = {"area_mm2": max(old["area_mm2"], round(area, 2)), "from_mm": old.get("from_mm", a - inner)}
            s.BooleanIntersection(room)
        s.BooleanIntersection(above)
        if s.OutlineCount(): bodies[ref].append([a, b, outer(s)])

box = job["panel"]
if not box:
    b = openings.BBox(); m = job["margin"]
    (a0, a1), used = job["ends"], openings.OutlineCount() > 0
    box = [min(a0, b.GetX() / MM if used else a0) - m, max(a1, b.GetRight() / MM if used else a1) + m,
           min(-job["thickness"], b.GetY() / MM if used else 0) - m, max(0, b.GetBottom() / MM if used else 0) + m]
plate = rect(box[0], box[2], box[1], box[3]); plate.BooleanSubtract(openings)
plate.SimplifyOutlines(int(.005 * MM))      # KiCAD drops cutouts with tiny segments
whole = plate.OutlineCount() == 1 and plate.Outline(0).PointCount() == 4
print("RESULT_JSON:" + json.dumps({
    "bodies": bodies, "blocked": blocked, "panel_box": box, "whole": whole,
    "panel": [chain(plate.Outline(0))] + [chain(plate.Hole(0, h)) for h in range(plate.HoleCount(0))] if whole else [],
    "openings": {r: [v / MM for v in (h.BBox().GetX(), h.BBox().GetRight(), h.BBox().GetY(), h.BBox().GetBottom())]
                 for r, h in holes.items()}}))
"""


def _ears(points: list) -> list[tuple[int, int, int]]:
    """Triangles of a simple polygon, by clipping ears."""
    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    left = list(range(len(points)))
    if sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(points, points[1:] + points[:1])) < 0:
        left.reverse()
    out = []
    while len(left) > 3:
        n = len(left)
        around = [(left[i - 1], left[i], left[(i + 1) % n]) for i in range(n)]
        turns = [cross(points[a], points[b], points[c]) for a, b, c in around]
        reflex = [left[i] for i in range(n) if turns[i] <= 0]
        for i in range(n):
            a, b, c = (points[k] for k in around[i])
            if turns[i] > 0 and not any(
                    r not in around[i] and cross(a, b, points[r]) >= 0 and cross(b, c, points[r]) >= 0
                    and cross(c, a, points[r]) >= 0 for r in reflex):
                break
        else:                             # touching or collinear points: the flattest corner
            i = min(range(n), key=lambda k: abs(turns[k]))
        out.append(around[i])
        del left[i]
    return [*out, tuple(left)]


def _volume(tris: list) -> float:
    return sum(a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
               + a[2] * (b[0] * c[1] - b[1] * c[0]) for a, b, c in tris) / 6


def _prism(points: list, low: float, high: float, place) -> list:
    """Closed solid over `points` from `low` to `high`, normals outward after
    `place(p, q, level)`; triangles of three points."""
    n = len(points)
    ring = [[place(*p, level) for p in points] for level in (low, high)]
    tris = [t for a, b, c in _ears(points) for t in ((ring[0][c], ring[0][b], ring[0][a]),
                                                      (ring[1][a], ring[1][b], ring[1][c]))]
    if sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(points, points[1:] + points[:1])) < 0:
        ring = [r[::-1] for r in ring]
    for i in range(n):
        j = (i + 1) % n
        tris += [(ring[0][i], ring[0][j], ring[1][j]), (ring[0][i], ring[1][j], ring[1][i])]
    return tris if _volume(tris) > 0 else [t[::-1] for t in tris]


def _circle(x: float, y: float, r: float, clip: float = math.inf) -> list:
    n = max(24, min(128, math.ceil(math.pi / math.acos(1 - min(0.5, 0.01 / r)))))
    points = [(r * math.cos(2 * math.pi * k / n), r * math.sin(2 * math.pi * k / n)) for k in range(n)]
    return [(x + max(-clip, min(clip, a)), y + max(-clip, min(clip, b))) for a, b in points]


def _solid(prims: list, place) -> list:
    """Triangles of `shapes` primitives (see `parts3d.check_shapes`)."""
    out = []
    for p in prims:
        if "box" in p:
            x0, x1, y0, y1, z0, z1 = p["box"]
            out += _prism([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0, z1, place)
        elif "up" in p:
            r, low, high = p["up"]
            out += _prism(_circle(*p["at"], r), low, high, place)
        else:
            r, low, high = p["cyl"]
            points = list(dict.fromkeys(_circle(*p["at"], r)))
            if p.get("clip"):
                (cx, cz), c = p["at"], p["clip"]
                points = list(dict.fromkeys((max(cx - c, min(cx + c, x)), max(cz - c, min(cz + c, z)))
                                            for x, z in points))
            out += _prism(points, low, high, lambda x, z, y: place(x, y, z))
    return out


def _openings(given: dict, refs: dict, across: int) -> dict:
    """{ref: [contour, ...]} in (a, u) from {ref: [{"round"} or {"rect"}]}."""
    out = {}
    for ref, items in given.items():
        if ref not in refs:
            raise ValueError(f"openings[{ref!r}]: no such part on the board")
        if not isinstance(items, list) or not items:
            raise ValueError(f"openings[{ref!r}] must be a list")
        at = refs[ref][across]
        out[ref] = []
        for item in items:
            kind = next((k for k, n in (("round", 3), ("rect", 4)) if isinstance(item, dict) and set(item) == {k}
                         and isinstance(item[k], (list, tuple)) and len(item[k]) == n
                         and all(isinstance(v, (int, float)) for v in item[k]) and min(item[k][2:]) > 0), None)
            if not kind:
                raise ValueError(f"openings[{ref!r}]: {item} is not {{'round': [along, up, diameter]}} or "
                                 "{'rect': [along, up, width, height]}")
            a, u, w, h = (*item[kind], 0)[:4]
            a += at
            out[ref].append(_circle(a, u, w / 2) if kind == "round" else
                            [(a - w / 2, u - h / 2), (a + w / 2, u - h / 2), (a + w / 2, u + h / 2), (a - w / 2, u + h / 2)])
    return out


def _bare_board(tree: list, min_hole: float, extra: float) -> tuple[list, list[float]]:
    """The board with its outline and the holes from `min_hole` up, made `extra`
    wider, and the area of each hole."""
    out, holes = [tree[0]], []
    for node in tree[1:]:
        head = sch_io.head_of(node)
        layer = find_child(node, "layer") if isinstance(node, list) else None
        if head == "footprint":
            pads = []
            for pad in find_children(node, "pad"):
                drill = find_child(pad, "drill")
                sizes = [v for v in (drill or [])[1:] if isinstance(v, (int, float))]
                if sizes and min(sizes) >= min_hole:
                    new = [v + extra if isinstance(v, (int, float)) else v for v in drill]
                    pads.append([new if n is drill else n for n in pad])
                    w, h = min(sizes) + extra, max(sizes) + extra
                    holes.append(w * (h - w) + math.pi * w * w / 4)
            out.append([n for n in node if sch_io.head_of(n) not in ("pad", "model", "zone")] + pads)
        elif head in ("version", "generator", "generator_version", "general", "paper", "layers") or (
                str(head).startswith("gr_") and layer and str(layer[1]) == "Edge.Cuts"):
            out.append(node)
    return out, holes


def _plate(outlines: list, thickness: float) -> list:
    def line(points):
        return [sym("gr_poly"), [sym("pts"), *([sym("xy"), round(x, 4), round(-y, 4)] for x, y in points)],
                [sym("stroke"), [sym("width"), 0.05], [sym("type"), sym("solid")]], [sym("fill"), sym("no")],
                [sym("layer"), "Edge.Cuts"]]
    return [sym("kicad_pcb"), [sym("version"), 20260206], [sym("generator"), "pcbnew"],
            [sym("general"), [sym("thickness"), thickness]],
            [sym("layers"), [0, "F.Cu", sym("signal")], [2, "B.Cu", sym("signal")], [25, "Edge.Cuts", sym("user")]],
            *map(line, outlines)]


def _plate_triangles(tree: list, folder: Path, name: str, thickness: float, area: float,
                     timeout: float) -> list:
    """KiCAD's solid of a board without parts, x right, y up, bottom at 0.
    `area` guards against cutouts that KiCAD leaves out without an error."""
    pcb, stl = folder / f"{name}.kicad_pcb", folder / f"{name}.stl"
    sch_io.write_file(pcb, tree)
    kicad_cli._run(["pcb", "export", "stl", "-f", "--board-only", "--user-origin", "0x0mm",
                    "-o", str(stl), str(pcb)], timeout=timeout)
    if not stl.is_file():
        raise RuntimeError(f"KiCAD made no body of the {name.replace('_', ' ')}")
    points = [tuple(map(float, m)) for m in re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", stl.read_text("ascii"))]
    up = thickness / max(p[2] for p in points)      # KiCAD leaves out the outer copper
    points = [(x, y, z * up) for x, y, z in points]
    tris = list(zip(points[::3], points[1::3], points[2::3]))
    got = _volume(tris) / thickness
    if abs(got - area) > max(1.0, 0.01 * area):
        raise RuntimeError(f"KiCAD's body of the {name.replace('_', ' ')} has {got:.0f} mm2 instead of {area:.0f}: "
                           "an outline, cutout or hole is missing in it")
    return tris


def _write_stl(path: Path, tris: list) -> dict:
    low = [min(p[k] for t in tris for p in t) for k in range(3)]
    high = [max(p[k] for t in tris for p in t) for k in range(3)]
    data = bytearray(b"kicad-claude fit model, mm".ljust(80) + struct.pack("<I", len(tris)))
    for a, b, c in tris:
        n = [(b[i] - a[i]) * (c[j] - a[j]) - (b[j] - a[j]) * (c[i] - a[i]) for i, j in ((1, 2), (2, 0), (0, 1))]
        size = math.hypot(*n) or 1.0
        data += struct.pack("<12fH", *(v / size for v in n), *(p[k] - low[k] for p in (a, b, c) for k in range(3)), 0)
    path.write_bytes(data)
    return {"file": str(path), "size_mm": [round(h - lo, 2) for lo, h in zip(low, high)]}


def export(pcb: Path, out: Path, edge: str, wall_mm: float, wall_gap_mm: float, shapes: dict, openings: dict,
           panel_mm: list[float] | None, clearance_mm: float, hole_extra_mm: float, timeout: float = 180.0) -> dict:
    """See `export_fit_model`."""
    if not 0 <= clearance_mm <= 2 or not 0 <= hole_extra_mm <= 1:
        raise ValueError("clearance_mm must be 0 to 2 and hole_extra_mm 0 to 1")
    if panel_mm is not None and (len(panel_mm) != 4 or panel_mm[0] >= panel_mm[1] or panel_mm[2] >= panel_mm[3]):
        raise ValueError("panel_mm is [along from, along to, up from, up to]")
    parts3d.check_shapes(shapes)
    tree = sch_io.parse_file(pcb)
    axis, sign = panel_fit.SIDES[edge]
    across = axis ^ 1
    fps = {f["ref"]: f for f in assembly_review.footprints(tree)}
    cuts = _openings(openings, {r: (f["x"], f["y"]) for r, f in fps.items()}, across)
    fit = panel_fit.check(pcb, tree, edge, wall_mm, wall_gap_mm, {}, timeout)
    refs = [p["ref"] for p in fit["parts"]]
    ends = [p[across] for p in board_outline_loops(tree)[0]]

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        scene = parts3d.load(pcb, tree, folder / "parts.glb", timeout, refs) if refs else {
            "inst": [], "meshes": {}, "t": parts3d.thickness(tree)}
        t = scene["t"]
        have = {i[0] for i in scene["inst"]}
        used, rows, plain = parts3d._substitutes(tree, have, shapes)
        solids = {}
        for ref, key, x, y, rot, back in rows:
            if ref not in refs or ref in plain:
                continue

            def place(px, py, pz, x=x, y=y, rot=rot, back=back):
                at = assembly_review.pad_to_board_xy(x, y, rot, px, -py if back else py)
                return at[axis] * sign, at[across], -t - pz if back else pz
            solids[ref] = _solid(used[key], place)
        solid_refs = [r for r in refs if r in have or r in solids]
        job = folder / "job.json"
        job.write_text(json.dumps({
            "axis": axis, "sign": sign, "thickness": t, "inner": fit["wall_mm"]["inside"] * sign, "slab": SLAB_MM,
            "clearance": clearance_mm, "refs": solid_refs, "solids": solids, "inst": scene["inst"],
            "meshes": scene["meshes"], "openings": cuts, "panel": panel_mm, "margin": MARGIN_MM,
            "ends": [min(ends), max(ends)]}), encoding="utf-8")
        text = kicad_python._run_pcbnew_script(_SCRIPT, str(job), timeout=timeout)
        got = json.loads(next(line for line in text.splitlines() if line.startswith("RESULT_JSON:"))[12:])
        if not got["whole"]:
            raise ValueError(f"an opening reaches the border of the panel {[round(v, 1) for v in got['panel_box']]}: "
                             "give a larger panel_mm")

        area = board_area_mm2(tree)
        bare, holes = _bare_board(tree, MIN_HOLE_MM, hole_extra_mm)
        board = _plate_triangles(bare, folder, "board", t, area - sum(holes), timeout)
        bare, large = _bare_board(tree, MOCK_HOLE_MM, hole_extra_mm)
        mock = _plate_triangles(bare, folder, "board_with_parts", t, area - sum(large), timeout)

        def stand(a, u, d):
            x, y = (d * sign, a) if axis == 0 else (a, d * sign)
            return x, -y, u + t
        for slabs in got["bodies"].values():
            for low, high, contours in slabs:
                for c in contours:
                    mock += _prism(c, low - OVERLAP_MM, high + OVERLAP_MM, stand)
        # seen from outside, the wall's right-hand side is -x at the top edge and -y at the right one
        right = 1 if edge in ("bottom", "left") else -1
        panel = _plate_triangles(_plate([[(a * right, u) for a, u in c] for c in got["panel"]], wall_mm),
                                 folder, "front_panel", wall_mm,
                                 polygon_area(got["panel"][0]) - sum(map(polygon_area, got["panel"][1:])), timeout)

    out.mkdir(parents=True, exist_ok=True)
    files = {name: _write_stl(out / f"{name}.stl", tris)
             for name, tris in (("board", board), ("board_with_parts", mock), ("front_panel", panel))}
    findings = [{"kind": "left_out", "refs": [r], "message":
                 f"{r}: no 3D model and no entry in shapes, so it is not in board_with_parts"
                 + ("" if r in cuts else " and has no opening")} for r in refs if r not in solid_refs]
    findings += [{"kind": "blocked", "refs": [r], "message":
                  f"{r} does not pass its opening from the inside: {b['area_mm2']} mm2 are outside it, "
                  f"{b['from_mm']:.1f} mm past the wall's inside. Cut off in the print so that the panel slides on"}
                 for r, b in got["blocked"].items()]
    return {
        "files": files, "holes": len(holes), "parts": solid_refs,
        "openings_mm": {r: [round(v, 2) for v in b] for r, b in got["openings"].items()},
        "panel_mm": [round(v, 2) for v in got["panel_box"]], "findings": findings,
    }

"""Assembly review and schematic <-> PCB cross-verify (OP-3).

Assembly (from the `.kicad_pcb`):
  - courtyards: each footprint's courtyard (F.CrtYd / B.CrtYd lines, rects,
    polys, circles, arcs end points) as a convex hull on the board; hulls on
    the same side that overlap (AS-CRTYD-OVERLAP) or are closer than
    `min_spacing_mm` (AS-CRTYD-SPACING); courtyard beyond / within
    `edge_clearance_mm` of the board edge (AS-EDGE; info for connectors,
    which often overhang on purpose); footprints without a courtyard
    (AS-NO-CRTYD);
  - sides: fitted SMD parts on a side the assembler does not populate
    (`assembly_sides`, AS-SIDE), through-hole parts (AS-THT, info);
  - fiducials: fewer than `fiducials_min` on a side carrying SMD parts
    (AS-FIDUCIAL);
  - pad entry: tracks that enter an SMD pad at a corner or along its edge
    (AS-PAD-ENTRY);
  - polarity: polarized parts (diodes, LEDs, polarized caps, ICs) with no
    silkscreen graphic of their own (AS-SILK-POLARITY, info).

Cross-verify (KiCAD netlist vs board): part on one side only (XV-MISSING /
XV-EXTRA), symbol pin numbers vs footprint pad numbers (XV-PADS), and
Value / Footprint / MPN differing between schematic and board (XV-FIELD).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import Path

from kicad_claude.adapters.pcb_editor import get_footprint_reference, iter_footprints
from kicad_claude.adapters.pcb_geometry import board_outline_loops
from kicad_claude.adapters.pcb_netlist import pad_to_board_xy
from kicad_claude.adapters.sch_io import find_child, find_children
from kicad_claude.utils.kicad_config import expand_uri, path_vars

POLARIZED_RE = re.compile(r"^(D|LED|U|IC|Q|BT)\d|CP|Polarized|Electrolytic|Tantal", re.I)
CONNECTOR_RE = re.compile(r"^(J|P|CN|X|USB)\d")


def _f(sev: str, rule: str, ref: str, msg: str) -> dict:
    return {"severity": sev, "rule": rule, "ref": ref, "message": msg}


def _hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set((round(x, 4), round(y, 4)) for x, y in points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _xy(node, key):
    n = find_child(node, key)
    return (float(n[1]), float(n[2])) if n and len(n) > 2 else None


def footprints(tree: list) -> list[dict]:
    out = []
    for fp in iter_footprints(tree):
        at = find_child(fp, "at")
        fx, fy = (float(at[1]), float(at[2])) if at else (0.0, 0.0)
        rot = float(at[3]) if at and len(at) > 3 else 0.0
        layer = find_child(fp, "layer")
        side = "B" if layer and str(layer[1]).startswith("B.") else "F"
        attr = find_child(fp, "attr")
        attrs = {str(a) for a in (attr or [])[1:]}
        props = {str(p[1]): str(p[2]) for p in find_children(fp, "property") if len(p) >= 3}
        if "Value" not in props:                   # a footprint text instead of a property
            from kicad_claude.adapters.pcb_editor import get_fp_text
            v = get_fp_text(fp, "value")
            if v is not None:
                props["Value"] = v
        crt, silk, segs, silk_pts = [], 0, [], []
        for g in fp[1:]:
            if not isinstance(g, list) or not g or str(g[0]) not in (
                    "fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
                continue
            gl = find_child(g, "layer")
            lname = str(gl[1]) if gl else ""
            if not (lname.endswith("SilkS") or lname.endswith("CrtYd")):
                continue
            kind = str(g[0])
            local = []
            if kind == "fp_circle":
                c, e = _xy(g, "center"), _xy(g, "end")
                if c and e:
                    r = math.dist(c, e)
                    local = [(c[0] + r * math.cos(a), c[1] + r * math.sin(a))
                             for a in [k * math.pi / 8 for k in range(16)]]
            elif kind == "fp_poly":
                pts = find_child(g, "pts")
                local = [(float(p[1]), float(p[2])) for p in find_children(pts, "xy")] if pts else []
            elif kind == "fp_rect":
                s, e = _xy(g, "start"), _xy(g, "end")
                if s and e:
                    local = [s, (e[0], s[1]), e, (s[0], e[1])]
            else:
                local = [p for p in (_xy(g, "start"), _xy(g, "mid"), _xy(g, "end")) if p]
            pts = [pad_to_board_xy(fx, fy, rot, x, y) for x, y in local]
            if lname.endswith("SilkS"):
                silk += 1
                # sample along lines so a mark is found by its nearest point
                for a, c in zip(pts, pts[1:]) if kind in ("fp_line", "fp_arc") else \
                        zip(pts, pts[1:] + pts[:1]):
                    n = max(1, int(math.dist(a, c) / 0.2))
                    silk_pts += [(a[0] + (c[0] - a[0]) * t / n, a[1] + (c[1] - a[1]) * t / n)
                                 for t in range(n + 1)]
                if len(pts) == 1:
                    silk_pts += pts
                continue
            crt += pts
            if kind in ("fp_line", "fp_arc"):
                segs += list(zip(pts, pts[1:]))
            elif len(pts) >= 3:
                segs += list(zip(pts, pts[1:] + pts[:1]))
        pads = []
        for pad in find_children(fp, "pad"):
            if len(pad) > 2:
                pat = find_child(pad, "at")
                size = find_child(pad, "size")
                px, py = (float(pat[1]), float(pat[2])) if pat else (0.0, 0.0)
                pn = find_child(pad, "net")          # (net "N") in 10, (net 3 "N") before
                zc = find_child(pad, "zone_connect")
                pads.append({"number": str(pad[1]), "type": str(pad[2]),
                             "net": str(pn[-1]) if pn and len(pn) > 1 else "",
                             "zone_connect": int(zc[1]) if zc and len(zc) > 1 else None,
                             "at": pad_to_board_xy(fx, fy, rot, px, py),
                             "r": (math.hypot(float(size[1]), float(size[2])) / 2
                                   if size and len(size) > 2 else 0.3)})
        models = []
        for m in find_children(fp, "model"):
            if find_child(m, "hide") is not None:
                continue

            def xyz(key, default, m=m):
                n = find_child(find_child(m, key) or [], "xyz")
                return tuple(float(v) for v in n[1:4]) if n and len(n) >= 4 else default
            models.append({"path": str(m[1]), "offset": xyz("offset", (0.0, 0.0, 0.0)),
                           "scale": xyz("scale", (1.0, 1.0, 1.0)),
                           "rotate": xyz("rotate", (0.0, 0.0, 0.0))})
        out.append({"ref": get_footprint_reference(fp) or "?", "lib": str(fp[1]) if len(fp) > 1 else "",
                    "x": fx, "y": fy, "rot": rot, "side": side, "attrs": attrs, "props": props,
                    "zone_connect": (lambda z: int(z[1]) if z and len(z) > 1 else None)(
                        find_child(fp, "zone_connect")),
                    "hull": _hull(crt), "segments": segs, "silk_items": silk,
                    "silk_points": silk_pts, "pads": pads, "models": models})
    return out


def _seg_cross(p1, p2, q1, q2) -> bool:
    def o(a, b_, c):
        v = (b_[0] - a[0]) * (c[1] - a[1]) - (b_[1] - a[1]) * (c[0] - a[0])
        return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)
    d1, d2, d3, d4 = o(p1, p2, q1), o(p1, p2, q2), o(q1, q2, p1), o(q1, q2, p2)
    return d1 * d2 < 0 and d3 * d4 < 0


def _inside_soup(x: float, y: float, segs: list) -> bool:
    """Even-odd ray cast over a set of closed-outline segments."""
    inside = False
    for (x1, y1), (x2, y2) in segs:
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def courtyards_overlap(a: dict, b: dict) -> bool:
    """Real (possibly non-convex) courtyard outlines: edges cross, or one lies
    inside the other."""
    sa, sb = a["segments"], b["segments"]
    if any(_seg_cross(p1, p2, q1, q2) for p1, p2 in sa for q1, q2 in sb):
        return True
    return _probe_inside(sa, sb) or _probe_inside(sb, sa)


def _probe_inside(sa: list, sb: list) -> bool:
    """Any vertex or edge midpoint of outline `sa`, nudged 1 um toward its
    own centroid, strictly inside outline `sb`. Nudging keeps shapes that
    only touch (shared edge or corner) from counting, and edge midpoints
    catch aligned overlaps where no edges properly cross."""
    if not sa or not sb:
        return False
    pts = [p for seg in sa for p in seg]
    cx = sum(x for x, _ in pts) / len(pts)
    cy = sum(y for _, y in pts) / len(pts)
    probes = []
    for (x1, y1), (x2, y2) in sa:
        probes += [(x1, y1), ((x1 + x2) / 2, (y1 + y2) / 2)]
    for x, y in probes:
        d = math.hypot(cx - x, cy - y)
        if d < 1e-9:
            continue
        px, py = x + (cx - x) / d * 1e-3, y + (cy - y) / d * 1e-3
        if _inside_soup(px, py, sb):
            return True
    return False


def courtyard_distance(a: dict, b: dict) -> float:
    if courtyards_overlap(a, b):
        return 0.0
    best = math.inf
    for P, Q in ((a["segments"], b["segments"]), (b["segments"], a["segments"])):
        for p1, p2 in P:
            for q1, q2 in Q:
                best = min(best, _seg_dist(p1, q1, q2), _seg_dist(p2, q1, q2))
    return best


def _seg_dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    t = 0 if not L2 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def _inside(x: float, y: float, poly: list) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


_STEP_PT = re.compile(r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*\(\s*([-\d.Ee+]+)\s*,\s*"
                      r"([-\d.Ee+]+)\s*,\s*([-\d.Ee+]+)\s*\)")
_BBOX_CACHE: dict[str, tuple | None] = {}


def step_bbox(path: str) -> tuple | None:
    """(xmin, ymin, zmin, xmax, ymax, zmax) in mm of a STEP file's points
    (all CARTESIAN_POINTs: a bounding box, not a solid model). Cached."""
    if path in _BBOX_CACHE:
        return _BBOX_CACHE[path]
    p = Path(path)
    if p.suffix.lower() == ".wrl" and p.with_suffix(".step").is_file():
        p = p.with_suffix(".step")
    bb = None
    if p.is_file() and p.suffix.lower() in (".step", ".stp"):
        xs, ys, zs = [], [], []
        for m in _STEP_PT.finditer(p.read_text(encoding="utf-8", errors="replace")):
            xs.append(float(m.group(1)))
            ys.append(float(m.group(2)))
            zs.append(float(m.group(3)))
        if zs:
            bb = (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))
    _BBOX_CACHE[path] = bb
    return bb


def model_file(path: str, variables: dict) -> Path | None:
    """The file a footprint's 3D model path names, as KiCAD looks it up:
    variables, else relative to the project (`KIPRJMOD`). A `.wrl` that is
    gone is replaced by the `.step` beside it, as kicad-cli renders it."""
    p = Path(expand_uri(path, variables) or path)
    if not p.is_absolute() and variables.get("KIPRJMOD"):
        p = Path(variables["KIPRJMOD"]) / p
    if not p.is_file() and p.suffix.lower() == ".wrl":
        p = p.with_suffix(".step")
    return p if p.is_file() else None


def _has_body(f: dict) -> bool:
    """Something to see in 3D: not a hole, fiducial, test point or logo."""
    return bool(f["pads"]) and not f["lib"].startswith(("MountingHole:", "Fiducial:")) \
        and not re.match(r"(TP|H|MH|FID)\d", f["ref"])


def parts_without_model(tree: list, project_dir: Path, step: bool = False,
                        no_dnp: bool = False, only: str = "") -> dict:
    """Parts a 3D render (or `step` export) of the board leaves out: `none`,
    no visible model on the footprint; `file_not_found` {path: references}.
    A STEP export also skips VRML models (`vrml`). `no_dnp` and `only`
    (comma-separated wildcards) are the export's own filters."""
    variables = {**path_vars(), "KIPRJMOD": str(project_dir)}
    none, lost, vrml = [], defaultdict(list), []
    wanted = [w.strip() for w in only.split(",") if w.strip()]
    parts = [f for f in footprints(tree) if _has_body(f)
             and not (no_dnp and "dnp" in f["attrs"])
             and (not wanted or any(fnmatchcase(f["ref"], w) for w in wanted))]
    for f in parts:
        paths = [m["path"] for m in f["models"]]
        usable = [p for p in paths if not (step and p.lower().endswith((".wrl", ".wrz")))]
        if not paths:
            none.append(f["ref"])
        elif not usable:
            vrml.append(f["ref"])
        elif not any(p.startswith("kicad-embed://") or model_file(p, variables) for p in usable):
            lost[usable[0]].append(f["ref"])
    count = len(none) + len(vrml) + sum(len(r) for r in lost.values())
    return {"count": count, "of_parts": len(parts), **({"none": sorted(none)} if none else {}),
            **({"file_not_found": {p: sorted(r) for p, r in sorted(lost.items())}} if lost else {}),
            **({"vrml": sorted(vrml)} if vrml else {})}


def model_height(model: dict, variables: dict) -> tuple[float | None, str]:
    """Height above the board of one footprint 3D model (mm), and a status:
    `ok`, `missing` (path does not resolve to a file), `unsupported`
    (not STEP / no STEP next to the WRL), `rotated` (x / y rotation applied
    to the box corners — approximate)."""
    if model["path"].startswith("kicad-embed://"):
        return None, "unsupported"
    p = model_file(model["path"], variables)
    if p is None:
        return None, "missing"
    bb = step_bbox(str(p))
    if bb is None:
        return None, "unsupported"
    sx, sy, sz = model["scale"]
    ox, oy, oz = model["offset"]
    rx, ry, _ = (math.radians(a) for a in model["rotate"])
    corners = [(x * sx, y * sy, z * sz) for x in (bb[0], bb[3]) for y in (bb[1], bb[4])
               for z in (bb[2], bb[5])]
    zmax = -math.inf
    for x, y, z in corners:
        y, z = y * math.cos(rx) - z * math.sin(rx), y * math.sin(rx) + z * math.cos(rx)
        x, z = x * math.cos(ry) + z * math.sin(ry), -x * math.sin(ry) + z * math.cos(ry)
        zmax = max(zmax, z)
    status = "rotated" if (rx or ry) else "ok"
    return round(zmax + oz, 3), status


def pin1_marked(f: dict) -> bool:
    """A silkscreen point within reach of pad 1 (pad radius + 1.5 mm) whose
    point reflection through the pads' centre has no silk counterpart
    (0.15 mm): an asymmetric pin-1 dot, cathode bar or chamfer. A symmetric
    outline is not a mark, however close it runs to pad 1."""
    p1 = next((p for p in f["pads"] if p["number"] == "1"), None)
    named = [p for p in f["pads"] if p["number"]]
    if not p1 or len(named) < 2:
        return True                       # nothing to tell pin 1 from
    if not f["silk_points"]:
        return False
    cx = sum(p["at"][0] for p in named) / len(named)
    cy = sum(p["at"][1] for p in named) / len(named)
    pts = f["silk_points"]
    grid = defaultdict(list)
    for s in pts:
        grid[(round(s[0] / 0.15), round(s[1] / 0.15))].append(s)

    def has_near(q):
        gx, gy = round(q[0] / 0.15), round(q[1] / 0.15)
        return any(math.dist(q, s) <= 0.15 for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                   for s in grid.get((gx + dx, gy + dy), []))
    for s in pts:
        if math.dist(s, p1["at"]) > p1["r"] + 1.5:
            continue
        if not has_near((2 * cx - s[0], 2 * cy - s[1])):
            return True
    return False


ENTRY_MARGIN_MM = 0.04    # track edge to pad corner: closer counts as the corner
ENTRY_CENTRED_MM = 0.05   # a centre line this close to the pad's axis is centred

_SMALL_PKG = re.compile(r"(?<!\d)(01005|0201|0402)(?!\d)|_(0603|1005)Metric")


def _tombstoning(tree: list, fps: list[dict], findings: list,
                 dru_text: str | None = None) -> list[dict]:
    """0201 / 0402 passives whose two pads heat unequally in reflow:
    - warning: one pad joined solid to a filled pour of its own net (pad,
      footprint or zone setting; the pad centre inside the fill), or on a
      via in the pad that lands in that net's pour on another layer, while the
      other pad sees only a track;
    - info: solid on one side and a thermal relief on the other, or the two
      pads' track widths differing more than 3x.
    Thermal reliefs on both pads are the remedy and are not reported. A
    `zone_connection` rule in the board's custom DRC rules (`dru_text`)
    can override these settings; it is not evaluated, only stated."""
    from kicad_claude.adapters.pcb_editor import net_of
    from kicad_claude.adapters.pcb_geometry import _pts_polygon, point_in_polygon
    from kicad_claude.adapters.pcb_netlist import _tracks, _vias, copper_layers
    polys = defaultdict(list)                  # (layer, net) -> [(polygon, zone mode)]
    for z in find_children(tree, "zone"):
        if find_child(z, "keepout") is not None:
            continue
        cp = find_child(z, "connect_pads")
        tok = str(cp[1]) if cp and len(cp) > 1 and not isinstance(cp[1], list) else ""
        mode = {"yes": "solid", "no": None, "thru_hole_only": "solid"}.get(tok, "relief")
        net = net_of(z, tree)
        for fpoly in find_children(z, "filled_polygon"):
            ly = find_child(fpoly, "layer")
            poly = _pts_polygon(find_child(fpoly, "pts"))
            if net and ly and len(poly) >= 3:
                polys[(str(ly[1]), net)].append((poly, mode))
    if not polys:
        return []
    # KiCAD ZONE_CONNECTION (pcbnew/zones.h): 0 none, 1 thermal, 2 full,
    # 3 THT_THERMAL = reliefs on through-hole pads only, so an SMD pad is solid
    by_code = {0: None, 1: "relief", 2: "solid", 3: "solid"}
    vias = [(v["point"], v["net_name"], set(v["layers"])) for v in _vias(tree, copper_layers(tree))]
    widths = defaultdict(list)                 # (layer, net) -> [(end, width)]
    for t in _tracks(tree):
        for e in (t["start"], t["end"]):
            widths[(t["layer"], t["net_name"])].append((e, t["width_mm"]))

    def state(f, pad, layer):
        net = pad.get("net") or ""
        x, y = pad["at"]
        for pt, n, lys in vias:                # via in pad, into its net's pour on another layer
            if n == net and math.dist(pt, (x, y)) <= 0.7 * pad["r"] and any(
                    point_in_polygon(pt[0], pt[1], poly) for ly in lys - {layer}
                    for poly, _m in polys.get((ly, net), [])):
                return "via"
        hit = [m for poly, m in polys.get((layer, net), []) if point_in_polygon(x, y, poly)]
        if not hit:
            return None
        for code in (pad.get("zone_connect"), f.get("zone_connect")):   # pad, then footprint
            if code is not None:
                return by_code.get(code, "relief")
        return "solid" if "solid" in hit else ("relief" if "relief" in hit else None)

    def track_w(pad, layer):
        ws = [w for e, w in widths.get((layer, pad.get("net") or ""), [])
              if math.dist(e, pad["at"]) <= pad["r"]]
        return max(ws) if ws else None
    out = []
    for f in fps:
        if "dnp" in f["attrs"] or "smd" not in f["attrs"] or len(f["pads"]) != 2 \
                or not re.match(r"(R|C|L|FB)\d", f["ref"]):
            continue
        m = _SMALL_PKG.search(f["lib"])
        if not m:
            continue
        layer = "F.Cu" if f["side"] == "F" else "B.Cu"
        pkg = m.group(1) or m.group(2)
        st = [state(f, p, layer) for p in f["pads"]]
        heavy = [i for i, x in enumerate(st) if x in ("solid", "via")]
        row = None
        if len(heavy) == 1 and st[1 - heavy[0]] in (None, "relief"):
            k = heavy[0]
            pour, how, other = f["pads"][k], st[k], st[1 - k]
            sev = "warning" if other is None else "info"
            row = {"ref": f["ref"], "package": pkg, "pad_in_pour": pour["number"],
                   "pour_net": pour.get("net"), "connection": how,
                   "other_pad": other or "track"}
            findings.append(_f(sev, "AS-TOMBSTONE", f["ref"],
                               f"{f['ref']} ({pkg}): pad {pour['number']} is "
                               + (f"joined solid to the {pour.get('net')} pour" if how == "solid"
                                  else f"on a via in pad into the {pour.get('net')} plane")
                               + ", the other pad " + ("only to a track" if other is None
                                                       else "through a thermal relief")
                               + " - unequal heating in reflow can stand the part up: "
                               + ("use a thermal relief on that pad." if how == "solid"
                                  else "move the via off the pad (dog-bone).")))
        elif not heavy:
            w = [track_w(p, layer) for p in f["pads"]]
            if all(w) and max(w) > 3 * min(w):
                row = {"ref": f["ref"], "package": pkg, "track_widths_mm": w}
                findings.append(_f("info", "AS-TOMBSTONE", f["ref"],
                                   f"{f['ref']} ({pkg}): tracks of {w[0]:g} and {w[1]:g} mm on its "
                                   "two pads (> 3x): the wide side takes longer to reflow."))
        if row:
            out.append(row)
    if out and dru_text and re.search(r"\(constraint\s+zone_connection", dru_text):
        findings.append(_f("info", "AS-TOMBSTONE", "",
                           "The board's custom DRC rules set zone_connection: per-pad or zone "
                           "settings above may be overridden there (not evaluated)."))
    return out


def _pad_entry(tree: list, skip: set[str]) -> list[dict]:
    """SMD pads a same-net track enters at a corner or along an edge, the
    worst entry per pad. In the pad's own frame, each track centre line is cut
    with the four outline edges (extended by half the track): copper past the
    end of the edge is `corner` when the centre line still crosses the edge,
    `edge` when it passes outside the pad and only skims it; less than
    ENTRY_MARGIN_MM left to the corner is `corner` as well.

    Not judged: round, oval and custom pads (no corners), exposed pads, a pad
    joined to a filled pour or carrying a via (the copper around it is what
    the solder sees), and a track as wide as the pad when it is centred."""
    from kicad_claude.adapters import dfm
    from kicad_claude.adapters.board_thermal import exposed_pads
    from kicad_claude.adapters.pcb_netlist import _filled_zones, _zone_touches_pad
    items = dfm.board_items(tree)
    tracks, vias, by_ref = defaultdict(list), defaultdict(list), defaultdict(list)
    for t in items["tracks"]:
        tracks[(t["layer"], t["net"])].append(t)
    for v in items["vias"]:
        vias[v["net"]].append(v["p"])
    fills = defaultdict(list)
    for z in _filled_zones(tree)[0]:
        xs, ys = [p[0] for p in z["points"]], [p[1] for p in z["points"]]
        fills[(z["layer"], z["net_name"])].append(
            (min(xs), min(ys), max(xs), max(ys), z["points"]))
    for p in items["pads"]:
        by_ref[p["ref"]].append(p)
    out = []
    for ref, pads in by_ref.items():
        if ref in skip:
            continue
        exposed = {id(p) for p in exposed_pads({"pads": pads})}
        for p in pads:
            if p["type"] != "smd" or p["shape"] not in ("rect", "roundrect") or not p["net"] \
                    or not p["number"] or id(p) in exposed:
                continue
            layer = next((x for x in p["layers"] if x in ("F.Cu", "B.Cu")), "")
            near = tracks.get((layer, p["net"]))
            if not near or any(dfm._in_pad(v, p) for v in vias[p["net"]]):
                continue
            (cx, cy), half = p["c"], (p["w"] / 2, p["h"] / 2)
            reach = math.hypot(*half)
            if any(x0 - reach <= cx <= x1 + reach and y0 - reach <= cy <= y1 + reach
                   and _zone_touches_pad({"point": p["c"], "corners": p["corners"]}, poly)
                   for x0, y0, x1, y1, poly in fills[(layer, p["net"])]):
                continue
            ca, sa = math.cos(p["angle"]), math.sin(p["angle"])

            def local(q, cx=cx, cy=cy, ca=ca, sa=sa):
                dx, dy = q[0] - cx, q[1] - cy
                return dx * ca - dy * sa, dx * sa + dy * ca
            worst = None
            for t in near:
                if _seg_dist(p["c"], t["a"], t["b"]) > reach + t["w"] / 2:
                    continue
                u, v, w = local(t["a"]), local(t["b"]), t["w"] / 2
                for ax in (0, 1):
                    d, end = v[ax] - u[ax], half[1 - ax]   # `end`: the edge's half length
                    if abs(d) < 1e-6:
                        continue
                    for sign in (-1, 1):
                        k = (sign * half[ax] - u[ax]) / d
                        if not 0 <= k <= 1:
                            continue
                        off = abs(u[1 - ax] + k * (v[1 - ax] - u[1 - ax]))
                        past = off + w - end           # copper beyond the corner
                        if off > end + w or past <= -ENTRY_MARGIN_MM or off <= max(
                                ENTRY_CENTRED_MM, (0.25 * end if w >= end else 0)):
                            continue
                        if worst is None or past > worst[0]:
                            m = [0.0, 0.0]
                            m[ax] = sign * half[ax]
                            worst = (past, "edge" if off > end else "corner",
                                     (cx + m[0] * ca + m[1] * sa, cy - m[0] * sa + m[1] * ca))
            if worst:
                out.append({"ref": ref, "pad": p["number"], "net": p["net"], "layer": layer,
                            "entry": worst[1], "past_corner_mm": round(worst[0], 3),
                            "pad_at_mm": [round(cx, 3), round(cy, 3)],
                            "enter_at_mm": [round(c, 3) for c in worst[2]]})
    return out


def _orientation(fps: list[dict]) -> list[dict]:
    """Two-pad SMD passives per side against the side's majority angle (0
    and 180 count as one). Data only: pick-and-place handles any angle, and
    a mixed 0 / 90 board is normal; it matters only for a wave-soldered
    side, which the caller knows."""
    from collections import Counter
    out = []
    for side in ("F", "B"):
        parts = [(f["ref"], round(f.get("rot", 0.0)) % 180) for f in fps
                 if f["side"] == side and "dnp" not in f["attrs"] and "smd" in f["attrs"]
                 and len(f["pads"]) == 2 and re.match(r"(R|C|L)\d", f["ref"])]
        if len(parts) < 5:
            continue
        major, _n = Counter(a for _, a in parts).most_common(1)[0]
        off = [r for r, a in parts if a != major]
        out.append({"side": "top" if side == "F" else "bottom", "passives": len(parts),
                    "majority_deg": major, "deviating": off})
    return out


def _testpoint_coverage(fps: list[dict], findings: list) -> dict:
    """Nets reached by a test-point footprint (TP* reference or a TestPoint
    library); supply rails without one are named, since bring-up probes
    them first. Info only: bed-of-nails coverage is the test house's call."""
    from kicad_claude.adapters.emc_review import is_power_net
    pads_on = defaultdict(int)
    tp_nets = set()
    for f in fps:
        if "dnp" in f["attrs"]:
            continue
        is_tp = bool(re.match(r"TP\d", f["ref"])) or "testpoint" in f["lib"].lower()
        for p in f["pads"]:
            n = p.get("net") or ""
            if not n or n.rsplit("/", 1)[-1].startswith("unconnected-"):
                continue
            if is_tp:
                tp_nets.add(n)
            else:
                pads_on[n] += 1
    nets = {n for n, k in pads_on.items() if k >= 2 or n in tp_nets}
    if not nets:
        return {}
    rails = sorted(n for n in nets if is_power_net(n) and n not in tp_nets)
    got = len(nets & tp_nets)
    findings.append(_f("info", "AS-TESTPOINT", "",
                       f"Test points reach {got} of {len(nets)} nets ({100 * got // len(nets)} %)"
                       + (f"; supply rails without one: {', '.join(rails[:12])}"
                          f"{' …' if len(rails) > 12 else ''}." if rails else
                          "; every supply rail has one.")))
    return {"nets": len(nets), "with_testpoint": got, "rails_without": rails}


# Supply / power-path net names: VIN, +24V, LED_24V, VBUS, +3V3, ...
POWER_PATH_RE = re.compile(r"(^|[_+/-])(\d+V\d*|VIN|VBUS|VBAT|VSYS|VCC|VDD|VOUT|VMOT|PWR)"
                           r"($|[_+-])", re.I)


def power_path_blocks(fps: list[dict], min_run_mm: float = 5.0) -> list[dict]:
    """Parts that stand in a supply net's straight run: the net's
    footprints joined by a minimum spanning tree (pad-group centres), and a
    part with no pad on that net whose courtyard that tree's edge crosses.
    A floorplan smell: the power path is split by another block (the buck
    placed between the input jack and the load switch)."""
    from kicad_claude.adapters.pcb_geometry import is_ground_net

    by_net: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for f in fps:
        for pad in f["pads"]:
            if pad["net"] and POWER_PATH_RE.search(pad["net"].lstrip("/")) \
                    and not is_ground_net(pad["net"]):
                by_net[pad["net"]][f["ref"]].append(pad["at"])
    fitted = [f for f in fps if "dnp" not in f["attrs"] and len(f["hull"]) >= 3]
    out = []
    for net, groups in sorted(by_net.items()):
        if len(groups) < 2:
            continue
        nodes = [(ref, (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)))
                 for ref, pts in groups.items()]
        # Prim's minimum spanning tree over the footprints of the net.
        done, edges = {0}, []
        while len(done) < len(nodes):
            i, j = min(((i, j) for i in done for j in range(len(nodes)) if j not in done),
                       key=lambda e: math.dist(nodes[e[0]][1], nodes[e[1]][1]))
            done.add(j)
            edges.append((nodes[i], nodes[j]))
        for (ra, pa), (rb, pb) in edges:
            if math.dist(pa, pb) < min_run_mm:
                continue
            for f in fitted:
                if f["ref"] in groups:
                    continue
                hull = f["hull"]
                crosses = any(_seg_cross(pa, pb, hull[k], hull[(k + 1) % len(hull)])
                              for k in range(len(hull)))
                if crosses or _inside((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2, hull):
                    out.append({"net": net, "ref": f["ref"], "between": [ra, rb]})
    return out


def check_assembly(tree: list, assembly_sides: str = "auto", min_spacing_mm: float = 0.0,
                   edge_clearance_mm: float = 0.3, fiducials_min: int = 2,
                   tall_mm: float = 5.0, tall_edge_mm: float = 3.0,
                   max_height_top_mm: float | None = None,
                   max_height_bottom_mm: float | None = None,
                   heights: bool = True, dru_text: str | None = None,
                   project_dir: Path | None = None) -> dict:
    fps = footprints(tree)
    findings: list[dict] = []
    fitted = [f for f in fps if "dnp" not in f["attrs"] and "exclude_from_pos_files" not in f["attrs"]]
    smd = [f for f in fitted if "smd" in f["attrs"]]
    tht = [f for f in fitted if "through_hole" in f["attrs"]]
    if assembly_sides == "auto":
        # the board says where the parts are; a side the assembler skips is
        # the caller's to state, so only the cost of a second side is noted
        by = {s: [f["ref"] for f in smd if f["side"] == s] for s in ("F", "B")}
        if by["F"] and by["B"]:
            few = min(by.values(), key=len)
            side = "bottom" if few is by["B"] else "top"
            findings.append(_f("info", "AS-SIDE", ",".join(few[:20]),
                               f"SMD parts on both sides ({len(by['F'])} top, {len(by['B'])} "
                               f"bottom): a second reflow pass for the {len(few)} on the {side}. "
                               "Pass assembly_sides to check against your assembler."))
        sides = {"F", "B"}
    else:
        sides = {"top": {"F"}, "bottom": {"B"}, "both": {"F", "B"}}[assembly_sides]

    for f in smd:
        if f["side"] not in sides:
            findings.append(_f("error", "AS-SIDE", f["ref"],
                               f"SMD part on the {'bottom' if f['side'] == 'B' else 'top'} side, but "
                               f"assembly is {assembly_sides}-side only."))
    if tht:
        findings.append(_f("info", "AS-THT", ",".join(f["ref"] for f in tht[:20]),
                           f"{len(tht)} through-hole part(s): selective / hand soldering step."))

    fid = [f for f in fps if re.match(r"FID", f["ref"]) or "fiducial" in f["lib"].lower()]
    for s in ("F", "B"):
        if any(f["side"] == s for f in smd):
            n = sum(1 for f in fid if f["side"] == s)
            if n < fiducials_min:
                findings.append(_f("info", "AS-FIDUCIAL", "",
                                   f"{n} fiducial(s) on the {'top' if s == 'F' else 'bottom'} side "
                                   f"with SMD parts (assembler may want >= {fiducials_min}, or panel "
                                   "fiducials)."))

    hulls = [f for f in fitted if len(f["hull"]) >= 3]
    for f in fitted:
        if len(f["hull"]) < 3 and f["pads"] and not re.match(r"(TP|H|MH|FID)\d", f["ref"]):
            findings.append(_f("info", "AS-NO-CRTYD", f["ref"], "Footprint has no courtyard."))
    pairs = []
    for i, a in enumerate(hulls):
        ax = [p[0] for p in a["hull"]]
        ay = [p[1] for p in a["hull"]]
        for b in hulls[i + 1:]:
            if a["side"] != b["side"]:
                continue
            bx = [p[0] for p in b["hull"]]
            by = [p[1] for p in b["hull"]]
            if min(bx) > max(ax) + min_spacing_mm + 0.01 or min(ax) > max(bx) + min_spacing_mm + 0.01 \
                    or min(by) > max(ay) + min_spacing_mm + 0.01 or min(ay) > max(by) + min_spacing_mm + 0.01:
                continue
            if courtyards_overlap(a, b):
                pairs.append((a["ref"], b["ref"], 0.0))
                findings.append(_f("warning", "AS-CRTYD-OVERLAP", f"{a['ref']},{b['ref']}",
                                   f"Courtyards of {a['ref']} and {b['ref']} overlap."))
            elif min_spacing_mm > 0:
                d = courtyard_distance(a, b)
                if d < min_spacing_mm:
                    pairs.append((a["ref"], b["ref"], round(d, 3)))
                    findings.append(_f("warning", "AS-CRTYD-SPACING", f"{a['ref']},{b['ref']}",
                                       f"Courtyards of {a['ref']} and {b['ref']} are {d:.2f} mm apart "
                                       f"(< {min_spacing_mm} mm)."))

    loops = board_outline_loops(tree)
    outline = loops[0] if loops else None
    edge = []
    if outline:
        for f in hulls:
            out_pts = [p for p in f["hull"] if not _inside(p[0], p[1], outline)]
            d = min((_seg_dist(p, outline[i], outline[(i + 1) % len(outline)])
                     for p in f["hull"] for i in range(len(outline))), default=math.inf)
            if out_pts or d < edge_clearance_mm:
                conn = bool(CONNECTOR_RE.match(f["ref"]))
                edge.append({"ref": f["ref"], "beyond_edge": bool(out_pts),
                             "edge_distance_mm": 0.0 if out_pts else round(d, 3)})
                findings.append(_f("info" if conn else "warning", "AS-EDGE", f["ref"],
                                   f"{f['ref']} courtyard "
                                   + ("extends beyond the board edge" if out_pts
                                      else f"is {d:.2f} mm from the edge (< {edge_clearance_mm} mm)")
                                   + (" (connector: usually intended)." if conn else
                                      ": depanelling / handling stress.")))

    for f in fitted:
        text = f"{f['ref']} {f['lib']} {f['props'].get('Value', '')}"
        if not (POLARIZED_RE.search(text) and f["pads"]):
            continue
        if f["silk_items"] == 0:
            findings.append(_f("info", "AS-SILK-POLARITY", f["ref"],
                               "Polarized part with no silkscreen graphic of its own (no outline / "
                               "pin-1 or polarity mark for assembly inspection)."))
        elif not pin1_marked(f):
            findings.append(_f("info", "AS-PIN1-MARK", f["ref"],
                               "Polarized part whose silkscreen has no mark nearer pad 1 than the "
                               "other pads (no pin-1 dot / cathode bar / chamfer found)."))

    testpoints = _testpoint_coverage(fps, findings)
    tombstones = _tombstoning(tree, fps, findings, dru_text)
    orientation = _orientation(fps)

    height_rows = []
    if heights:
        variables = {**path_vars(), **({"KIPRJMOD": str(project_dir)} if project_dir else {})}
        missing = defaultdict(list)
        for f in fitted:
            if not f["models"]:
                if _has_body(f):
                    findings.append(_f("info", "AS-3D-NONE", f["ref"], "Footprint has no 3D model."))
                continue
            hs = [model_height(m, variables) for m in f["models"]]
            for m, (_, st) in zip(f["models"], hs):
                if st == "missing":
                    missing[m["path"]].append(f["ref"])
            known = [h for h, _ in hs if h is not None]
            if not known:
                continue
            h = max(known)
            approx = any(st == "rotated" for _, st in hs)
            row = {"ref": f["ref"], "side": f["side"], "height_mm": h, "approximate": approx}
            height_rows.append(row)
            limit = max_height_top_mm if f["side"] == "F" else max_height_bottom_mm
            if limit is not None and h > limit:
                findings.append(_f("warning", "AS-HEIGHT", f["ref"],
                                   f"{h:.2f} mm tall on the {'top' if f['side'] == 'F' else 'bottom'} "
                                   f"side, above the {limit} mm limit (enclosure clearance)"
                                   + (" (rotated model, approximate)" if approx else "") + "."))
            if h >= tall_mm and outline and len(f["hull"]) >= 3:
                d = min((_seg_dist(p, outline[i], outline[(i + 1) % len(outline)])
                         for p in f["hull"] for i in range(len(outline))), default=math.inf)
                if d < tall_edge_mm:
                    conn = bool(CONNECTOR_RE.match(f["ref"]))
                    findings.append(_f("info" if conn else "warning", "AS-TALL-EDGE", f["ref"],
                                       f"{h:.1f} mm tall part {d:.1f} mm from the board edge: "
                                       "exposed to handling, depanelling and wave-solder shadowing."))
        for path, refs in sorted(missing.items()):
            findings.append(_f("info", "AS-3D-MISSING", ",".join(refs[:10]),
                               f"3D model {path} does not resolve to a file: no height, no render."))
    by_ref: dict[str, list[dict]] = defaultdict(list)
    for b in power_path_blocks(fps):
        by_ref[b["ref"]].append(b)
    for ref, hits in sorted(by_ref.items()):
        runs = "; ".join(f"{h['net']} {h['between'][0]}-{h['between'][1]}" for h in hits[:3])
        findings.append(_f("info", "AS-POWER-PATH", ref,
                           f"sits in the straight run of a supply net ({runs}"
                           f"{'; ...' if len(hits) > 3 else ''}): the power path detours "
                           f"around it. Keep the input -> protection -> switch / regulator "
                           f"chain in one region, unless this part belongs there."))
    entries = _pad_entry(tree, {f["ref"] for f in fps if "dnp" in f["attrs"]})
    for e in entries:
        x, y = e["enter_at_mm"]
        findings.append(_f("warning", "AS-PAD-ENTRY", e["ref"],
                           f"Pad {e['pad']} ({e['net']}): a track "
                           + ("runs along the pad edge" if e["entry"] == "edge" else
                              "enters at the pad corner")
                           + ": uneven copper can pull the part aside in reflow. Enter straight "
                             f"through the middle of that edge, ({x:g}, {y:g})."))
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda x: (order[x["severity"]], x["rule"], x["ref"]))
    return {"footprints": len(fps), "fitted": len(fitted), "smd": len(smd), "tht": len(tht),
            "fiducials": [f["ref"] for f in fid], "courtyard_conflicts": pairs,
            "edge": edge, "heights": sorted(height_rows, key=lambda r: -r["height_mm"]),
            "testpoints": testpoints, "tombstoning": tombstones, "orientation": orientation,
            "pad_entry": entries,
            "findings": findings,
            "counts": {k: sum(1 for x in findings if x["severity"] == k) for k in order}}


def cross_verify(tree: list, nl) -> dict:
    """KiCAD netlist (`power_review.Netlist`) vs the board."""
    fps = {f["ref"]: f for f in footprints(tree)}
    findings = []
    sch = nl.components
    for ref in sorted(set(sch) - set(fps)):
        if not sch[ref].get("dnp") and not str(sch[ref].get("footprint", "")) == "":
            findings.append(_f("error", "XV-MISSING", ref, "In the schematic, not on the board."))
    for ref in sorted(set(fps) - set(sch)):
        if not re.match(r"(H|MH|FID|LOGO|G|REF\*\*)", ref) and ref != "?":
            findings.append(_f("warning", "XV-EXTRA", ref, "On the board, not in the schematic."))
    pad_rows = []
    for ref in sorted(set(fps) & set(sch)):
        pins = {p.number for p in nl.pins.get(ref, [])}
        pads = {p["number"] for p in fps[ref]["pads"]
                if p["number"] and p["type"] != "np_thru_hole"}
        missing = sorted(pins - pads)
        extra = sorted(pads - pins)
        if missing:
            pad_rows.append({"ref": ref, "pins_without_pad": missing, "pads_without_pin": extra})
            findings.append(_f("error", "XV-PADS", ref,
                               f"Symbol pins {', '.join(missing)} have no pad of that number in "
                               f"footprint {fps[ref]['lib']}"
                               + (f" (unmatched pads: {', '.join(extra)})" if extra else "") + "."))
        elif extra:
            pad_rows.append({"ref": ref, "pins_without_pad": [], "pads_without_pin": extra})
        s, b = sch[ref], fps[ref]
        checks = (("Value", s.get("value", ""), b["props"].get("Value", "")),
                  ("Footprint", s.get("footprint", ""), b["lib"]),
                  ("MPN", (s.get("fields") or {}).get("MPN", ""), b["props"].get("MPN", "")))
        for name, sv, bv in checks:
            if sv and bv and sv != bv:
                findings.append(_f("warning", "XV-FIELD", ref,
                                   f"{name}: schematic {sv!r} vs board {bv!r} "
                                   "(update_pcb_from_schematic scope='fields')."))
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda x: (order[x["severity"]], x["rule"], x["ref"]))
    return {"pad_mismatches": pad_rows, "findings": findings,
            "counts": {k: sum(1 for x in findings if x["severity"] == k) for k in order}}


# ---- assembly complexity ---------------------------------------------------- #

# Package difficulty for machine placement and inspection. Scope and weights
# follow kicad-happy 3.0.1 (MIT, © 2025 Andrew Klofas):
# kicad/scripts/schematic/system_analyses.py:analyze_assembly_complexity.
_HARD = ("bga", "wlcsp", "ucsp", "flip_chip", "qfn", "dfn", "mlp", "son", "lga")
_MEDIUM = ("tssop", "msop", "ssop", "lqfp", "tqfp", "qfp")
_PASSIVE = re.compile(r"(?<!\d)(01005|0201|0402|0603|0805|1206|1210|1812|2010|2220|2512)"
                      r"(?:_\d{4,5}Metric)?", re.I)
_PASSIVE_RANK = ("01005", "0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010",
                 "2220", "2512")
_PITCH = re.compile(r"_P(\d+(?:\.\d+)?)mm", re.I)


def _difficulty(fp: dict) -> tuple[str, str]:
    name = fp["lib"].split(":")[-1]
    low = name.lower()
    if "through_hole" in fp["attrs"]:
        return "THT", "easy"
    m = _PASSIVE.search(name)
    if m:
        pkg = m.group(1)
        return pkg, ("hard" if pkg in ("01005", "0201", "0402") else
                     "medium" if pkg in ("0603", "0805") else "easy")
    for k in _HARD:
        if re.search(rf"(?<![a-z]){k}", low):
            return k.upper(), "hard"
    for k in _MEDIUM:
        if k in low:
            return k.upper(), "medium"
    return "other", "medium" if "smd" in fp["attrs"] else "easy"


def complexity(tree: list) -> dict:
    """Assembly complexity 0-100 with its factors: package difficulty mix
    (hard 80 / medium 40 / easy 10, weighted by placements), unique parts
    above 15 (+2 each, at most 20), both sides populated (+10), THT next to
    SMD (+5), fine pitch < 0.5 mm and BGA / exposed-pad parts (+2 each, at
    most 10)."""
    fps = footprints(tree)
    placed = [f for f in fps if "exclude_from_pos_files" not in f["attrs"]
              and "exclude_from_bom" not in f["attrs"] and f["ref"][:3] not in ("FID", "MH", "H")
              and f["pads"]]
    dnp = [f["ref"] for f in placed if "dnp" in f["attrs"]]
    fitted = [f for f in placed if "dnp" not in f["attrs"]]
    if not fitted:
        return {"score": 0, "placements": 0, "factors": [], "dnp": len(dnp)}
    diff = {"hard": 0, "medium": 0, "easy": 0}
    pkgs: dict[str, int] = {}
    fine, ep_bga, sizes = [], [], []
    for f in fitted:
        pkg, d = _difficulty(f)
        diff[d] += 1
        pkgs[pkg] = pkgs.get(pkg, 0) + 1
        if pkg in _PASSIVE_RANK:
            sizes.append(pkg)
        m = _PITCH.search(f["lib"])
        if m and float(m.group(1)) < 0.5:
            fine.append({"ref": f["ref"], "pitch_mm": float(m.group(1))})
        if re.search(r"BGA|WLCSP|\d*EP(?![A-Za-z])|ThermalVias|ExposedPad", f["lib"], re.I):
            ep_bga.append(f["ref"])
    unique = {(f["props"].get("MPN") or f["props"].get("Value", ""), f["lib"]) for f in fitted}
    sides = sorted({f["side"] for f in fitted})
    tht = [f["ref"] for f in fitted if "through_hole" in f["attrs"]]
    n = len(fitted)
    factors = [{"factor": "package mix", "points": round((diff["hard"] * 80 + diff["medium"] * 40
                                                           + diff["easy"] * 10) / n, 1),
                "detail": diff}]
    if len(unique) > 15:
        factors.append({"factor": "unique parts", "points": min(20, (len(unique) - 15) * 2),
                        "detail": len(unique)})
    if len(sides) == 2:
        factors.append({"factor": "both sides populated", "points": 10, "detail": sides})
    if tht and len(tht) < n:
        factors.append({"factor": "THT with SMD", "points": 5, "detail": len(tht)})
    special = len(fine) + len(set(ep_bga) - {x["ref"] for x in fine})
    if special:
        factors.append({"factor": "fine pitch / BGA / exposed pad", "points": min(10, 2 * special),
                        "detail": special})
    score = min(100, round(sum(x["points"] for x in factors)))
    smallest = min(sizes, key=_PASSIVE_RANK.index) if sizes else None
    return {"score": score, "factors": factors, "placements": n, "unique_parts": len(unique),
            "sides": sides, "tht": len(tht), "fine_pitch": fine, "bga_or_exposed_pad": ep_bga,
            "smallest_passive": smallest, "dnp": len(dnp), "packages": pkgs}


"""How the parts at one board edge meet a wall or front panel.

Bodies come from KiCAD's own 3D export, so model offsets and rotations count.
Everything a model does not have (flanges, housings that are no footprint)
is given by the caller, with its source.

Directions: `out` points from the board to the wall, `along` is the board
coordinate that runs along the wall (x for top and bottom, y for left and
right), heights are from the board's top face.
"""

from __future__ import annotations

import base64
import re
import tempfile
from array import array
from pathlib import Path

from kicad_claude.adapters import assembly_review, parts3d
from kicad_claude.adapters.pcb_geometry import board_outline_loops
from kicad_claude.adapters.sch_io import find_child, find_children

SIDES = {"left": (0, -1), "right": (0, 1), "top": (1, -1), "bottom": (1, 1)}   # axis, sign of `out`
NUMBERS = ("front_mm", "width_mm", "height_mm", "axis_mm", "offset_mm")
SEARCH_MM = 25.0          # parts this far behind the wall are looked at
AT_EDGE_MM = 1.0          # a body this close to the board edge belongs to the edge
LED_MM = (0.0, 1.0)       # height of a chip LED above its board face


def check_parts(parts: dict, refs: set[str]) -> dict:
    """The caller's dimensions, validated."""
    for name, p in parts.items():
        where = f"parts[{name!r}]"
        if not isinstance(p, dict) or set(p) - {*NUMBERS, "flange_mm", "on", "source"}:
            raise ValueError(f"{where}: allowed keys are {', '.join(NUMBERS)}, flange_mm, on, source")
        if name not in refs and p.get("on") not in refs:
            raise ValueError(f"{where} is not on the board: name the part it sits around in 'on'")
        if name in refs and "on" in p:
            raise ValueError(f"{where} is on the board, so 'on' does not apply")
        flange = p.get("flange_mm", [1, 1])
        if not isinstance(flange, (list, tuple)) or len(flange) != 2:
            raise ValueError(f"{where}: flange_mm is [width along the wall, height]")
        values = [p[k] for k in NUMBERS if k in p]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in [*values, *flange]):
            raise ValueError(f"{where}: dimensions are numbers in mm")
        if min(*flange, p.get("width_mm", 1)) <= 0:
            raise ValueError(f"{where}: widths must be positive")
        if (values or "flange_mm" in p) and not str(p.get("source", "")).strip():
            raise ValueError(f"{where}: name the 'source' of the dimensions (drawing, datasheet, measured)")
    return parts


def _bodies(pcb: Path, tree: list, refs: list[str], timeout: float) -> tuple[dict, float]:
    """{ref: (x0, y0, x1, y1, z0, z1)} in board mm, z from the board bottom, and the thickness."""
    with tempfile.TemporaryDirectory() as tmp:
        scene = parts3d.load(pcb, tree, Path(tmp) / "parts.glb", timeout, refs)
    boxes: dict[str, list[float]] = {}
    for ref, mesh, m in scene["inst"]:
        box = boxes.setdefault(ref, [9e9, 9e9, -9e9, -9e9, 9e9, -9e9])
        for _, packed, _, _, step in scene["meshes"][mesh]:
            points = array("h")
            points.frombytes(base64.b64decode(packed))
            for row, low, high in ((0, 0, 2), (2, 1, 3), (1, 4, 5)):      # scene x, z, y
                a, b, c, d = m[row] * step, m[4 + row] * step, m[8 + row] * step, m[12 + row]
                values = [a * x + b * y + c * z + d
                          for x, y, z in zip(points[::3], points[1::3], points[2::3])]
                box[low], box[high] = min(box[low], *values), max(box[high], *values)
    return {r: tuple(b) for r, b in boxes.items()}, scene["t"]


def _edge_at(loops: list, axis: int, sign: int, along: float) -> float | None:
    """Outermost outline position (times `sign`) at `along`."""
    found = []
    for loop in loops:
        for p, q in zip(loop, loop[1:] + loop[:1]):
            a, b = p[axis ^ 1], q[axis ^ 1]
            if min(a, b) <= along <= max(a, b):
                found += [p[axis], q[axis]] if a == b else [p[axis] + (q[axis] - p[axis]) * (along - a) / (b - a)]
    return max((v * sign for v in found), default=None)


def _is_led(f: dict) -> bool:
    text = f"{f['lib']} {f['props'].get('Value', '')}"
    return bool(re.match(r"(D|LED)\d", f["ref"]) and re.search(r"(?<![A-Za-z])LED(?![A-Za-z])", text))


def check(pcb: Path, tree: list, edge: str, wall_mm: float, wall_gap_mm: float,
          parts: dict, timeout: float = 180.0) -> dict:
    """See `check_panel_fit`."""
    if wall_mm <= 0:
        raise ValueError("wall_mm must be positive")
    axis, sign = SIDES[edge]
    across = axis ^ 1
    placed = assembly_review.footprints(tree)
    fps = {f["ref"]: f for f in placed}
    nodes = {f["ref"]: n for f, n in zip(placed, find_children(tree, "footprint"))}
    check_parts(parts, set(fps))
    loops = board_outline_loops(tree)
    if not loops:
        raise ValueError("the board has no closed outline on Edge.Cuts")
    board_edge = max(p[axis] * sign for p in loops[0])
    inner = board_edge + wall_gap_mm
    outer = inner + wall_mm
    origin = {r: (f["x"], f["y"]) for r, f in fps.items()}

    def outline(ref: str) -> tuple[float, float, float]:
        """front, low and high end along the wall of the F.Fab drawing or the pads."""
        f = fps[ref]
        x0, x1, y0, y1 = parts3d._outline(nodes[ref])
        pts = [assembly_review.pad_to_board_xy(f["x"], f["y"], f["rot"], x, y) for x in (x0, x1) for y in (y0, y1)]
        side = [p[across] for p in pts]
        return max(p[axis] * sign for p in pts), min(side), max(side)

    near = [r for r, f in fps.items() if r in parts or (
        assembly_review._has_body(f) and "dnp" not in f["attrs"] and outline(r)[0] > board_edge - SEARCH_MM)]
    bodies, thickness = _bodies(pcb, tree, near, timeout) if near else ({}, 1.6)

    rows, leds = [], []
    for name in dict.fromkeys([*near, *parts]):
        given = parts.get(name, {})
        base = given.get("on", name)
        f = fps[base]
        top = bottom = front = low = high = None
        source = []
        if name in bodies:
            b = bodies[name]
            front = max(b[axis] * sign, b[axis + 2] * sign)
            low, high = b[across], b[across + 2]
            bottom, top = b[4] - thickness, b[5] - thickness
            source.append("3D model")
        elif name in fps:
            front, low, high = outline(name)
            source.append("footprint drawing")
        local = _edge_at(loops, axis, sign, origin[base][across])
        local = board_edge if local is None else local
        if name in fps and _is_led(f):
            zone = LED_MM if f["side"] == "F" else (-thickness - LED_MM[1], -thickness)
            leds.append((name, origin[name][across], origin[name][axis] * sign, zone))
            if not given:
                continue
        if not given and front < local - AT_EDGE_MM and front < inner:
            continue
        if any(k in given for k in (*NUMBERS, "flange_mm")):
            source.append(str(given["source"]))
        if "front_mm" in given:
            front = origin[base][axis] * sign + given["front_mm"]
        centre = origin[base][across] + given.get("offset_mm", 0.0)
        if "width_mm" in given:
            low, high = centre - given["width_mm"] / 2, centre + given["width_mm"] / 2
        top = given.get("height_mm", top)
        row = {"ref": name, "along": centre, "low": low, "high": high, "front": front, "top": top,
               "bottom": bottom, "edge": local, "base": base, "source": " + ".join(source),
               "side": f["side"], "back": None, "flange": None}
        if name in bodies:
            row["back"] = min(b[axis] * sign, b[axis + 2] * sign)
        if "flange_mm" in given:
            w, h = given["flange_mm"]
            up = given.get("axis_mm")
            row["flange"] = (centre - w / 2, centre + w / 2, None if up is None else (up - h / 2, up + h / 2))
        rows.append(row)
    rows.sort(key=lambda r: r["along"])

    findings: list[dict] = []

    def finding(kind: str, refs: list[str], text: str) -> None:
        findings.append({"kind": kind, "refs": refs, "message": text})

    out = []
    for r in rows:
        missing = [k for k, v in (("front_mm", r["front"]), ("width_mm", r["low"]), ("height_mm", r["top"]))
                   if v is None]
        if r["flange"] and r["flange"][2] is None:
            missing.append("axis_mm")
        item = {"ref": r["ref"], "along_mm": r["along"], "source": r["source"]}
        if r["front"] is not None:
            item.update(past_board_edge_mm=r["front"] - r["edge"], past_wall_inside_mm=r["front"] - inner,
                        past_wall_outside_mm=r["front"] - outer)
        if r["low"] is not None:
            item["body_along_mm"] = [r["low"], r["high"]]
        if r["top"] is not None:
            item["above_board_mm"] = r["top"]
        if r["bottom"] is not None:
            item["below_board_mm"] = max(0.0, -thickness - r["bottom"])
        if r["flange"]:
            item["flange_along_mm"] = list(r["flange"][:2])
        if missing:
            item["missing"] = missing
            finding("missing", [r["ref"]], f"{r['ref']}: no {', '.join(missing)}; take it from the drawing "
                                           "and pass it in parts")
        elif r["source"] == "footprint drawing":
            finding("missing", [r["ref"]], f"{r['ref']}: no 3D model, sizes are from the footprint drawing only")
        out.append({k: round(v, 2) if isinstance(v, float) else [round(x, 2) for x in v]
                    if k.endswith("along_mm") and isinstance(v, list) else v for k, v in item.items()})

    def at_wall(r: dict) -> tuple:
        """Extent along the wall outside it: the flange, or a body that reaches the wall."""
        return r["flange"][:2] if r["flange"] else (r["low"], r["high"]) if (r["front"] or 0) > inner else (None, None)

    spacing = []
    for i, a in enumerate(rows):
        later = [b for b in rows[i + 1:] if b["base"] != a["base"]]
        for b in later:
            pair = {"between": [a["ref"], b["ref"]], "pitch_mm": round(b["along"] - a["along"], 2)}
            for key, (_, end), (start, _) in (("body_gap_mm", (a["low"], a["high"]), (b["low"], b["high"])),
                                              ("flange_gap_mm", at_wall(a), at_wall(b))):
                if None not in (end, start) and (key == "body_gap_mm" or a["flange"] or b["flange"]):
                    pair[key] = round(start - end, 2)
            if b["base"] == later[0]["base"]:                 # the next part, with its housing
                spacing.append(pair)
            for key, what in (("body_gap_mm", "bodies"), ("flange_gap_mm", "flanges or openings")):
                if pair.get(key, 1) < 0:
                    finding("overlap", pair["between"],
                            f"{a['ref']} and {b['ref']}: {what} overlap by {-pair[key]:.2f} mm along the wall")

    def covers(r: dict, at: float, zone: tuple[float, float]) -> str:
        """What of `r` stands between a point behind the wall and the wall."""
        for what, low, high, heights in (
                ("flange", *(r["flange"] or (None, None, None))),
                ("body", r["low"], r["high"], None if r["top"] is None or r["bottom"] is None
                 else (r["bottom"], r["top"]))):
            if low is not None and low < at < high and (
                    heights is None or (heights[0] < zone[1] and heights[1] > zone[0])):
                return what
        return ""

    lights = []
    for ref, at, depth, zone in sorted(leds, key=lambda x: x[1]):
        behind = {r["ref"]: what for r in rows if r["ref"] != ref and (what := covers(r, at, zone))}
        lights.append({"ref": ref, "along_mm": round(at, 2), "behind_wall_mm": round(inner - depth, 2),
                       "covered_by": behind})
        for name, what in behind.items():
            finding("led_covered", [ref, name], f"{ref} is behind the {what} of {name}: its light needs a "
                                                "light pipe through that part, or another place")

    for t in find_children(tree, "gr_text"):
        at, layer = find_child(t, "at"), str(find_child(t, "layer")[1])
        if not at or not layer.endswith("SilkS"):
            continue
        p = (float(at[1]), float(at[2]))
        for r in rows:
            if r["back"] is not None and r["side"] == layer[0] and r["low"] < p[across] < r["high"] \
                    and r["back"] < p[axis] * sign < r["front"]:
                finding("label_covered", [r["ref"]], f"silkscreen text {str(t[1])!r} is under the body of {r['ref']}")
    return {
        "edge": edge,
        "along_axis": "xy"[across],
        "board_edge_mm": round(board_edge * sign, 3),
        "wall_mm": {"inside": round(inner * sign, 3), "outside": round(outer * sign, 3)},
        "parts": out, "spacing": spacing, "leds": lights, "findings": findings,
    }

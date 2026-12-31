"""`viewer/parts3d.js` of a project page: the part bodies of a board for three.js.

Bodies come from KiCAD's own GLB export (one mesh per model, shared by its
parts). A part without a usable model gets a shape: the caller's, else a plain
box over its F.Fab outline. The page paints the board faces from board.js.

    const PARTS3D = {
      t: board thickness, mats: [[r, g, b], ...],
      meshes: {id: [[material, positions, indices, 32-bit?, mm per step], ...]},
      inst: [[reference, mesh id, 4 x 4 matrix by columns, mm], ...],
      shapes: {key: [primitive, ...]}, subst: [[reference, key, x, y, angle, back], ...]}

Positions are base64 int16, indices uint16 or uint32. Scene axes as KiCAD's
GLB: x right, z = board y, y up, board bottom at 0.
"""

from __future__ import annotations

import base64
import json
import math
import re
import struct
from array import array
from pathlib import Path

from kicad_claude.adapters import assembly_review, kicad_cli
from kicad_claude.adapters.sch_io import find_child, find_children, head_of

GREY = [0.45, 0.45, 0.45]        # faces the model leaves uncoloured
BOX_COLOR = "#17181a"
BOX_HEIGHT_MM = 1.0
_COMPONENT = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5125: "I", 5126: "f"}
_WIDTH = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}


def check_shapes(shapes: dict) -> dict:
    """{reference or footprint name prefix: [primitive, ...]}, validated."""
    for key, prims in shapes.items():
        if not key or not isinstance(prims, list) or not prims:
            raise ValueError(f"shapes[{key!r}] must be a list of primitives")
        for p in prims:
            kind = {"box": 6, "cyl": 3, "up": 3}
            named = [k for k in kind if k in p]
            numbers = [*p.get(named[0], []), *p.get("at", []), p.get("clip", 0)] if named else []
            if (len(named) != 1 or len(p[named[0]]) != kind[named[0]]
                    or (named[0] != "box" and len(p.get("at", [])) != 2)
                    or not all(isinstance(v, (int, float)) for v in numbers)
                    or not re.fullmatch(r"#[0-9a-fA-F]{6}", p.get("c", BOX_COLOR))
                    or set(p) - {named[0], "at", "clip", "c"}):
                raise ValueError(
                    f"shapes[{key!r}]: {p} is not {{'box': [x0, x1, y0, y1, z0, z1]}}, "
                    "{'cyl' or 'up': [radius, from, to], 'at': [a, b]}, with an optional "
                    "'c': '#rrggbb'")
    return shapes


def _accessor(gltf: dict, data: bytes, index: int) -> array:
    a = gltf["accessors"][index]
    view = gltf["bufferViews"][a["bufferView"]]
    code, width = _COMPONENT[a["componentType"]], _WIDTH[a["type"]]
    size = struct.calcsize(code) * width
    start = view.get("byteOffset", 0) + a.get("byteOffset", 0)
    step = view.get("byteStride", size)
    out = array(code)
    if step == size:
        out.frombytes(data[start:start + size * a["count"]])
    else:
        for i in range(a["count"]):
            out.frombytes(data[start + i * step:start + i * step + size])
    return out


def _b64(a: array) -> str:
    return base64.b64encode(a.tobytes()).decode()


def _mesh(gltf: dict, data: bytes, index: int, uncoloured: int) -> list:
    """One entry per colour; faces keep their own vertices, so edges stay sharp."""
    by_material: dict[int, tuple[list, list]] = {}
    for prim in gltf["meshes"][index]["primitives"]:
        if prim.get("mode", 4) != 4:
            continue                                   # triangles only
        points, faces = by_material.setdefault(prim.get("material", uncoloured), ([], []))
        first = len(points) // 3
        got = _accessor(gltf, data, prim["attributes"]["POSITION"])
        faces += ([first + i for i in _accessor(gltf, data, prim["indices"])]
                  if "indices" in prim else range(first, first + len(got) // 3))
        points += got
    out = []
    for material, (points, faces) in by_material.items():
        reach = max(map(abs, points), default=0) * 1000            # m -> mm
        step = max(0.01, reach / 32000)
        wide = len(points) // 3 > 65535
        out.append([material, _b64(array("h", (round(v * 1000 / step) for v in points))),
                    _b64(array("I" if wide else "H", faces)), int(wide), round(step, 5)])
    return out


def _matrix(node: dict) -> list[list[float]]:
    if "matrix" in node:
        m = node["matrix"]
        return [[m[r + 4 * c] for c in range(4)] for r in range(4)]
    x, y, z, w = node.get("rotation", (0, 0, 0, 1))
    rot = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
           [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
           [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    s, t = node.get("scale", (1, 1, 1)), node.get("translation", (0, 0, 0))
    return [[rot[r][c] * s[c] for c in range(3)] + [t[r]] for r in range(3)] + [[0, 0, 0, 1]]


def _mul(a, b):
    return [[sum(a[r][k] * b[k][c] for k in range(4)) for c in range(4)] for r in range(4)]


def read_glb(raw: bytes, refs: set[str]) -> dict:
    """mats, meshes and inst (see the module text) of a KiCAD GLB export."""
    if raw[:4] != b"glTF":
        raise ValueError("not a GLB file")
    n = struct.unpack("<I", raw[12:16])[0]
    gltf, data = json.loads(raw[20:20 + n]), raw[28 + n:]
    mats = [m.get("pbrMetallicRoughness", {}).get("baseColorFactor", GREY)[:3]
            for m in gltf.get("materials", [])]
    inst: list = []

    def walk(index: int, matrix, ref):
        node = gltf["nodes"][index]
        matrix = _mul(matrix, _matrix(node))
        ref = node["name"] if node.get("name") in refs else ref
        if "mesh" in node and ref:
            by_column = [matrix[r][c] * (1000 if c == 3 and r < 3 else 1)
                         for c in range(4) for r in range(4)]
            inst.append([ref, node["mesh"], [round(v, 5) for v in by_column]])
        for child in node.get("children", []):
            walk(child, matrix, ref)
    unit = [[float(r == c) for c in range(4)] for r in range(4)]
    for root in gltf["scenes"][gltf.get("scene", 0)].get("nodes", []):
        walk(root, unit, None)
    return {"mats": [[round(v, 4) for v in m] for m in mats] + [GREY], "inst": inst,
            "meshes": {m: _mesh(gltf, data, m, len(mats)) for m in sorted({i[1] for i in inst})}}


def _outline(fp: list) -> tuple[float, float, float, float]:
    """x0, x1, y0, y1 of the F.Fab / B.Fab drawing, else of the pads, in the
    footprint's own frame as stored in the board."""
    xs: list[float] = []
    ys: list[float] = []
    for g in fp[1:]:
        layer = find_child(g, "layer") if isinstance(g, list) else None
        if head_of(g) not in ("fp_line", "fp_rect", "fp_arc", "fp_poly", "fp_circle") \
                or not layer or str(layer[1]) not in ("F.Fab", "B.Fab"):
            continue
        points = [n for n in g[1:] if head_of(n) in ("start", "mid", "end", "center")]
        points += find_children(find_child(g, "pts") or [], "xy")
        if head_of(g) == "fp_circle":
            c, e = find_child(g, "center"), find_child(g, "end")
            r = math.dist((float(c[1]), float(c[2])), (float(e[1]), float(e[2])))
            points = [[None, float(c[1]) + s * r, float(c[2]) + s * r] for s in (-1, 1)]
        xs += [float(p[1]) for p in points]
        ys += [float(p[2]) for p in points]
    if not xs or max(xs) - min(xs) < 0.1 or max(ys) - min(ys) < 0.1:
        xs, ys = [], []
        for pad in find_children(fp, "pad"):
            at, size = find_child(pad, "at"), find_child(pad, "size")
            half = max(float(size[1]), float(size[2])) / 2
            xs += [float(at[1]) - half, float(at[1]) + half]
            ys += [float(at[2]) - half, float(at[2]) + half]
    return min(xs), max(xs), min(ys), max(ys)


def _substitutes(tree: list, have: set[str], shapes: dict) -> tuple[dict, list, list]:
    """(shapes used, subst rows, references that got only a plain box)."""
    used, rows, plain = {}, [], []
    nodes = find_children(tree, "footprint")
    for f, fp in zip(assembly_review.footprints(tree), nodes):
        if f["ref"] in have or not assembly_review._has_body(f) \
                or {"dnp", "exclude_from_pos_files"} & set(f["attrs"]):
            continue
        name, back = f["lib"].split(":")[-1], f["side"] == "B"
        key = f["ref"] if f["ref"] in shapes else max(
            (k for k in shapes if name.startswith(k)), key=len, default=None)
        if key is None:
            x0, x1, y0, y1 = _outline(fp)
            if back:                 # the board stores a flipped part mirrored in y
                y0, y1 = -y1, -y0
            key = f"box {f['ref']}"
            used[key] = [{"box": [round(v, 3) for v in (x0, x1, y0, y1, 0, BOX_HEIGHT_MM)],
                          "c": BOX_COLOR}]
            plain.append(f["ref"])
        else:
            used[key] = shapes[key]
        rows.append([f["ref"], key, f["x"], f["y"], f["rot"], int(back)])
    return used, rows, sorted(plain)


def thickness(tree: list) -> float:
    general = find_child(tree, "general")
    t = find_child(general, "thickness") if general else None
    return float(t[1]) if t else 1.6


def load(pcb: Path, tree: list, glb: Path, timeout: float, only: list[str] | None = None) -> dict:
    """t, mats, meshes and inst (see the module text) of the board's parts, or of `only` some."""
    kicad_cli._run(["pcb", "export", "glb", "-f", "--no-board-body", "--no-dnp", "--subst-models",
                    *(["--component-filter", ",".join(only)] if only else []),
                    "-o", str(glb), str(pcb)], timeout=timeout)
    refs = {f["ref"] for f in assembly_review.footprints(tree)}
    # a board whose parts have no model at all gives no file
    return {"t": thickness(tree), **(
        read_glb(glb.read_bytes(), refs) if glb.is_file() else {"mats": [GREY], "inst": [], "meshes": {}})}


def export(pcb: Path, tree: list, out: Path, shapes: dict, timeout: float) -> dict:
    """Write parts3d.js; returns what the caller should tell the user."""
    parts = load(pcb, tree, out.with_suffix(".glb"), timeout)
    fps = assembly_review.footprints(tree)
    have = {i[0] for i in parts["inst"]}
    used, rows, plain = _substitutes(tree, have, shapes)
    parts = {**parts, "shapes": used, "subst": rows}
    out.write_text("const PARTS3D = " + json.dumps(parts, separators=(",", ":")) + ";\n",
                   encoding="utf-8", newline="\n")
    own: dict[str, list[str]] = {}
    for f in fps:
        for m in f["models"]:
            if f["ref"] in have and not re.match(r"\$[{(]KICAD\d*_3DMODEL_DIR[})]", m["path"]):
                own.setdefault(re.split(r"[\\/]", m["path"])[-1], []).append(f["ref"])
    return {"with_model": len(have), "simplified": sorted(r[0] for r in rows),
            **({"plain_box": plain} if plain else {}), **({"own_models": own} if own else {})}

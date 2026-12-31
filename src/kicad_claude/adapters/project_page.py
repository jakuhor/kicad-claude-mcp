"""Data files and starter page of an interactive HTML project page (OP-75).

`export_sections` writes, next to an `index.html` that belongs to the user:

    viewer/board.js        `const BOARD = {...}`: outline, copper, silkscreen
    viewer/parts3d.js      `const PARTS3D = {...}`: part bodies, see `parts3d`
    viewer/bom.js          `const BOM = {...}`: priced parts list, see `parts_cost`
    viewer/schematic.pdf   every sheet, without KiCad's embedded JavaScript
    viewer/page.js         `const PAGE = {...}`: name, dates, and a hash of the
                           source of each section, for `out_of_date`

The page itself is copied from `data/project_page/index.html` once and never
overwritten. Lengths in board.js are integers in 0.01 mm; polygons are flat
lists, first point then deltas. The layout exporter is based on the viewer of
MADI_coax_cat5 (`docs/viewer/make_viewer.py`).
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import tempfile
from datetime import date
from pathlib import Path

from kicad_claude.adapters import kicad_cli, kicad_python, parts3d, parts_cost, sch_editor, sch_io

SECTIONS = ("layout", "schematic", "3d", "parts")
FILES = {"layout": "board.js", "schematic": "schematic.pdf", "3d": "parts3d.js", "parts": "bom.js"}
FORMAT = 1                      # raise when a data file changes shape: old exports turn stale
PART_FIELDS = ("Reference", "Value", "Footprint", "MPN", "Manufacturer", "LCSC")
TEMPLATE = Path(__file__).resolve().parent.parent / "data" / "project_page" / "index.html"

_BOARD_SCRIPT = r"""
import json, math, sys
import pcbnew as p
board_path, out_path = sys.argv[1], sys.argv[2]
b = p.LoadBoard(board_path)
LAYERS = list(b.GetEnabledLayers().CuStack())
SILK = [p.F_SilkS, p.B_SilkS]
ERR = p.FromMM(0.01)
u = lambda v: int(round(v / 10000))
pt = lambda v: [u(v.x), u(v.y)]

def polys(ps):
    out = []
    for i in range(ps.OutlineCount()):
        for c in [ps.Outline(i)] + [ps.Hole(i, h) for h in range(ps.HoleCount(i))]:
            flat, last = [], (0, 0)
            for k in range(c.PointCount()):
                q = c.CPoint(k); q = (u(q.x), u(q.y))
                if k and q == last: continue
                flat += [q[0] - last[0], q[1] - last[1]]; last = q
            out.append(flat)
    return out

def shape(item, layer):
    ps = p.SHAPE_POLY_SET()
    if hasattr(item, "TransformTextToPolySet"): item.TransformTextToPolySet(ps, 0, ERR, p.ERROR_INSIDE)
    else: item.TransformShapeToPolygon(ps, layer, 0, ERR, p.ERROR_INSIDE)
    return polys(ps)

nets, index = [], {}
def net(item):
    n = item.GetNetname()
    if not n: return -1
    if n not in index:
        index[n] = len(nets); nets.append({"n": n, "c": item.GetNetClassName()})
    return index[n]

edge = p.SHAPE_POLY_SET()
if not b.GetBoardPolygonOutlines(edge, True) or not edge.OutlineCount():
    print("the board has no closed Edge.Cuts outline", file=sys.stderr); sys.exit(1)
tb = b.GetTitleBlock()
D = dict(title=tb.GetTitle(), rev=tb.GetRevision(), layers=[b.GetLayerName(l) for l in LAYERS],
         edge=polys(edge), tracks=[], vias=[], zones=[], pads=[], parts=[], silk=[[], []])
count = dict(parts=0, tracks=0, vias=0, pads=0, unfilled_zones=0)
for t in b.GetTracks():
    if t.Type() == p.PCB_VIA_T:
        count["vias"] += 1
        D["vias"].append(pt(t.GetPosition()) + [u(t.GetWidth(t.TopLayer())), u(t.GetDrillValue()), net(t)])
        continue
    count["tracks"] += 1
    points = [t.GetStart(), t.GetEnd()]
    if t.Type() == p.PCB_ARC_T:
        c, a0, sweep = t.GetCenter(), math.radians(t.GetArcAngleStart().AsDegrees()), math.radians(t.GetAngle().AsDegrees())
        r = max(t.GetRadius(), 2 * ERR)
        n = max(2, math.ceil(abs(sweep) / (2 * math.acos(1 - ERR / r))))
        points[1:1] = [p.VECTOR2I(int(c.x + r * math.cos(a0 + sweep * k / n)), int(c.y + r * math.sin(a0 + sweep * k / n)))
                       for k in range(1, n)]
    for a, c in zip(points, points[1:]):
        D["tracks"].append([LAYERS.index(t.GetLayer())] + pt(a) + pt(c) + [u(t.GetWidth()), net(t)])
for z in b.Zones():
    if z.GetIsRuleArea(): continue
    if not z.IsFilled(): count["unfilled_zones"] += 1
    for k, l in enumerate(LAYERS):
        if z.IsOnLayer(l): D["zones"].append([k, net(z), polys(z.GetFilledPolysList(l))])

def silk(item):
    for k, l in enumerate(SILK):
        if item.IsOnLayer(l): D["silk"][k] += shape(item, l)

for g in b.GetDrawings(): silk(g)
for f in sorted(b.GetFootprints(), key=lambda f: f.GetReference()):
    i, fields = count["parts"], dict(f.GetFieldsText())
    count["parts"] += 1
    back = int(f.IsFlipped())
    box = f.GetCourtyard(p.B_CrtYd if back else p.F_CrtYd)
    if not box.OutlineCount(): box = p.SHAPE_POLY_SET(f.GetBoundingHull())
    D["parts"].append(dict(r=f.GetReference(), v=f.GetValue(), f=str(f.GetFPID().GetLibItemName()),
        mpn=fields.get("MPN", ""), mfr=fields.get("Manufacturer", ""), lcsc=fields.get("LCSC", ""),
        dnp=int(f.IsDNP()), back=back, box=polys(box)))
    for g in f.GraphicalItems(): silk(g)
    for t in f.GetFields():
        if t.IsVisible(): silk(t)
    for a in f.Pads():
        count["pads"] += 1
        ls = [k for k, l in enumerate(LAYERS) if a.IsOnLayer(l)]
        hole = a.GetDrillSize()
        if not ls and not hole.x: continue
        D["pads"].append([i, a.GetNumber(), net(a), ls,
            polys(a.GetEffectivePolygon(LAYERS[ls[0]] if ls else p.F_Cu, p.ERROR_INSIDE)),
            pt(a.GetPosition()) + [u(hole.x), u(hole.y), round(a.GetOrientation().AsDegrees(), 1)]])
D["nets"] = nets
with open(out_path, "w", encoding="utf-8", newline="\n") as f:
    f.write("const BOARD = " + json.dumps(D, separators=(",", ":"), ensure_ascii=False) + ";\n")
print("COUNTS " + json.dumps(count))
"""


class ProjectPageError(RuntimeError):
    pass


def _hash(paths: list[Path], root: Path) -> str:
    """Of the files' names and content; line endings do not count (git)."""
    h = hashlib.sha256(str(FORMAT).encode())
    for p in paths:
        name = os.path.relpath(p, root).replace("\\", "/")
        h.update(name.encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def _sources(section: str, sch: Path, pcb: Path) -> list[Path]:
    return sch_editor.hierarchy_sch_paths(sch) if section == "schematic" else [pcb]


def _fingerprint(section: str, sch: Path, pcb: Path, prices: Path | None) -> str:
    if section != "parts":
        return _hash(_sources(section, sch, pcb), sch.parent)
    # the fitted parts, not the board file: moving a track does not age the prices
    parts = json.dumps(parts_cost.fitted(sch_io.parse_file(pcb))[0], sort_keys=True)
    return hashlib.sha256(parts.encode() + prices.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def read_record(out_dir: Path) -> dict | None:
    """The PAGE record of an earlier export into `out_dir`."""
    path = out_dir / "viewer" / "page.js"
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        record = json.loads(text[text.index("{"):text.rindex("}") + 1])
        return record if isinstance(record["sections"], dict) else None
    except (ValueError, KeyError, TypeError):
        return None


def status(out_dir: Path, sch: Path, pcb: Path, prices: Path | None = None) -> dict[str, str]:
    """{section: "up to date" | "out of date" | "not exported"}; a parts list
    without its price file at hand is "unknown: give bom_csv"."""
    done = (read_record(out_dir) or {"sections": {}})["sections"]
    out = {}
    for s in SECTIONS:
        if s not in done or not (out_dir / "viewer" / FILES[s]).is_file():
            out[s] = "not exported"
        elif s == "parts" and prices is None:
            out[s] = "unknown: give bom_csv"
        else:
            same = done[s]["source"] == _fingerprint(s, sch, pcb, prices)
            out[s] = "up to date" if same else "out of date"
    return out


def _board_js(pcb: Path, out: Path, timeout: float) -> dict:
    text = kicad_python._run_pcbnew_script(_BOARD_SCRIPT, str(pcb), str(out), timeout=timeout)
    got = json.loads(next(ln for ln in text.splitlines() if ln.startswith("COUNTS "))[7:])
    # counted a second time from the file: a part or track must not get lost
    tree = sch_io.parse_file(pcb)
    heads = [sch_io.head_of(n) for n in tree[1:]]
    footprints = sch_io.find_children(tree, "footprint")
    want = {"parts": len(footprints), "tracks": heads.count("segment") + heads.count("arc"),
            "vias": heads.count("via"),
            "pads": sum(len(sch_io.find_children(f, "pad")) for f in footprints)}
    wrong = {k: {"board": n, "exported": got[k]} for k, n in want.items() if got[k] != n}
    if wrong:
        raise ProjectPageError(f"export does not match the board: {wrong}; nothing written")
    return got


def _schematic_pdf(sch: Path, out: Path, timeout: float) -> dict:
    """KiCad's PDF carries popup JavaScript even with popups off. Only the
    pages are copied, so the scripts, links and metadata stay behind."""
    from pypdf import PdfReader, PdfWriter
    raw = out.with_suffix(".raw.pdf")
    kicad_cli._run(["sch", "export", "pdf", "--exclude-pdf-property-popups",
                    str(sch), "-o", str(raw)], timeout=timeout)
    writer = PdfWriter()
    for page in PdfReader(raw).pages:
        page.pop("/Annots", None)
        page.pop("/AA", None)
        writer.add_page(page)
    writer.write(out)
    data = out.read_bytes()
    if b"/JavaScript" in data or b"/JS" in data:
        raise ProjectPageError("the schematic PDF still holds JavaScript; nothing written")
    return {"pages": len(writer.pages)}


def export_sections(out_dir: Path, sch: Path, pcb: Path, name: str,
                    sections: list[str], shapes: dict | None = None,
                    prices: Path | None = None, timeout: float = 120.0) -> dict:
    """Write the data files of `sections`, and `index.html` when there is none.
    `shapes` (see `parts3d.check_shapes`) are kept in the record for later runs."""
    if shapes is not None:
        parts3d.check_shapes(shapes)
    if "parts" in sections and prices is None:
        raise ProjectPageError("the parts section needs a price list: run "
                               "enrich_bom_with_sourcing, or give bom_csv")
    if "3d" in sections and "layout" not in sections:
        sections = ["layout", *sections]       # the 3D view paints the board from board.js
    viewer, index = out_dir / "viewer", out_dir / "index.html"
    record = read_record(out_dir)
    if record is None:
        taken = [f for f in (*FILES.values(), "page.js") if (viewer / f).exists()]
        if taken:
            raise ProjectPageError(f"{viewer} already holds {', '.join(taken)} from something "
                                   "else; choose another out_dir")
        record = {"sections": {}}
    counts: dict = {}
    # hash first: an edit during the export then shows as out of date
    sources = {s: _fingerprint(s, sch, pcb, prices) for s in sections}
    viewer.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tmp-", dir=viewer) as tmp:
        for s in sections:
            target = Path(tmp) / FILES[s]
            if s == "3d":
                record["shapes"] = record.get("shapes", {}) if shapes is None else shapes
                counts[s] = parts3d.export(pcb, sch_io.parse_file(pcb), target,
                                           record["shapes"], timeout)
            elif s == "parts":
                counts[s] = parts_cost.export(prices, sch_io.parse_file(pcb), target)
            else:
                counts[s] = (_board_js(pcb, target, timeout) if s == "layout"
                             else _schematic_pdf(sch, target, timeout))
        for s in sections:                    # all exports worked: now replace
            os.replace(Path(tmp) / FILES[s], viewer / FILES[s])
            record["sections"][s] = {"date": date.today().isoformat(), "source": sources[s],
                                     **({"pages": counts[s]["pages"]} if s == "schematic" else {})}
        record["name"] = name
        page = Path(tmp) / "page.js"
        page.write_text("const PAGE = " + json.dumps(record, indent=1, ensure_ascii=False)
                        + ";\n", encoding="utf-8", newline="\n")
        os.replace(page, viewer / "page.js")
    created = not index.exists()
    if created:
        index.write_text(TEMPLATE.read_text(encoding="utf-8").replace("__NAME__", html.escape(name)),
                         encoding="utf-8", newline="\n")
    page_text = index.read_text(encoding="utf-8")
    lacks = [n for s, n in (("3d", "3D view"), ("parts", "parts list"))
             if s in sections and f"viewer/{FILES[s]}" not in page_text]
    return {"counts": counts, "index_created": created, "index_lacks": lacks,
            "files": {f.name: f.stat().st_size for f in sorted(viewer.iterdir()) if f.is_file()}}

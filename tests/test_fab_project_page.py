"""`export_project_page`: data files, starter page, staleness (OP-75)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_claude import state
from kicad_claude.adapters import kicad_python, project_page, sch_io
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.fab import project_page as tool
from kicad_claude.utils.kicad_paths import find_kicad_cli


def _fp(ref, x, layer="F.Cu", extra=""):
    side = layer[0]
    return (f'(footprint "Lib:R_0603" (layer "{layer}") (at {x} 10) '
            f'(property "Reference" "{ref}" (at 0 -2) (layer "{side}.SilkS") '
            '(effects (font (size 1 1) (thickness 0.15)))) '
            f'(property "Value" "<b>10k</b>" (at 0 2) (layer "{side}.Fab")) '
            '(property "MPN" "RC0603" (at 0 0) (layer "F.Fab") (hide yes)) (attr smd) '
            f'(fp_line (start -1 -1) (end 1 -1) (stroke (width 0.12) (type solid)) (layer "{side}.SilkS")) '
            f'(pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "{layer}") (net "A")) '
            f'(pad "2" smd rect (at 0.8 0) (size 0.8 0.8) (layers "{layer}") (net "B")) {extra})')


BOARD = ('(kicad_pcb (version 20260206) (generator "pcbnew") (general (thickness 1.6)) '
         '(title_block (title "Demo") (rev "B")) '
         '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) '
         '(5 "F.SilkS" user) (7 "B.SilkS" user) (25 "Edge.Cuts" user) (35 "F.Fab" user) '
         '(33 "B.Fab" user)) '
         '(gr_rect (start 0 0) (end 40 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts")) '
         '(gr_text "HI" (at 20 3) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15)))) '
         + _fp("R1", 10) + _fp("R2", 30, "B.Cu")
         + '(segment (start 10.8 10) (end 20 10) (width 0.25) (layer "F.Cu") (net "B")) '
         '(arc (start 20 10) (mid 22.929 11.213) (end 24.142 14.142) (width 0.25) (layer "In1.Cu") (net "B")) '
         '(via (at 20 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "B")) '
         '(zone (net "A") (layer "In2.Cu") (hatch edge 0.5) (connect_pads (clearance 0.2)) '
         '(min_thickness 0.25) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
         '(polygon (pts (xy 1 1) (xy 39 1) (xy 39 19) (xy 1 19)))))')


@pytest.fixture
def page(tmp_path):
    from mcp.server.fastmcp import FastMCP
    write_blank_project(tmp_path / "demo", "demo")
    proj = state.set_active(tmp_path / "demo", "demo")
    proj.pcb_path.write_text(BOARD, encoding="utf-8")
    mcp = FastMCP("t")
    tool.register(mcp)
    fn = mcp._tool_manager.get_tool("export_project_page").fn
    yield proj, fn
    state.clear_active()


@pytest.mark.slow
def test_page_export_counts_staleness_and_the_edited_index(page):
    if not (kicad_python.find_kicad_python() and find_kicad_cli()):
        pytest.skip("needs KiCAD")
    proj, export = page
    before = proj.pcb_path.read_bytes()
    r = export()
    out = Path(r["out_dir"])
    assert proj.pcb_path.read_bytes() == before
    assert r["counts"] == {"layout": {"parts": 2, "tracks": 2, "vias": 1, "pads": 4},
                           "schematic": {"pages": 1}}
    assert r["index_created"] and r["status"] == {"layout": "up to date", "schematic": "up to date"}
    assert "1 zones have no fill" in r["warnings"][0]

    text = (out / "viewer" / "board.js").read_text(encoding="utf-8")
    b = json.loads(text[text.index("{"):text.rindex("}") + 1])
    assert b["layers"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"] and b["rev"] == "B"
    assert [(p["r"], p["back"], p["mpn"], p["v"]) for p in b["parts"]] == [
        ("R1", 0, "RC0603", "<b>10k</b>"), ("R2", 1, "RC0603", "<b>10k</b>")]
    arc = [t for t in b["tracks"] if t[0] == 1]
    assert max(abs(((t[1] - 2000) ** 2 + (t[2] - 1414) ** 2) ** 0.5 - 414) for t in arc) < 2
    assert len(arc) > 3 and arc[0][1:3] == [2000, 1000] and arc[-1][3:5] == [2414, 1414]
    assert b["silk"][0] and b["silk"][1]                       # both sides, text included
    pdf = (out / "viewer" / "schematic.pdf").read_bytes()
    assert pdf.startswith(b"%PDF") and b"/JavaScript" not in pdf
    for f in out.rglob("*"):                                   # nothing about this computer
        if f.is_file():
            data = f.read_bytes().lower()
            assert str(proj.path.parent).lower().encode() not in data
            assert proj.path.parent.as_posix().lower().encode() not in data

    index = out / "index.html"
    index.write_text("<p>mine</p>", encoding="utf-8")
    tree = sch_io.parse_file(proj.pcb_path)
    sch_io.find_child(sch_io.find_child(tree, "segment"), "end")[1] = 19
    sch_io.write_file(proj.pcb_path, tree)
    data = (out / "viewer" / "board.js").read_bytes()
    r = export(check_only=True)
    assert r["status"] == {"layout": "out of date", "schematic": "up to date"}
    assert r["out_of_date"] == ["layout"] and (out / "viewer" / "board.js").read_bytes() == data
    r = export(sections=["layout"])
    assert not r["index_created"] and index.read_text(encoding="utf-8") == "<p>mine</p>"
    assert r["status"] == {"layout": "up to date", "schematic": "up to date"}


def test_a_lost_track_or_a_foreign_folder_writes_nothing(page, monkeypatch):
    proj, export = page

    def fake(script, pcb, out, timeout):
        Path(out).write_text("const BOARD = {};", encoding="utf-8")
        return 'COUNTS {"parts": 2, "tracks": 1, "vias": 1, "pads": 4, "unfilled_zones": 0}\n'
    monkeypatch.setattr(kicad_python, "_run_pcbnew_script", fake)
    with pytest.raises(project_page.ProjectPageError, match="tracks"):
        export(sections=["layout"])
    out = proj.path / "page"
    assert not (out / "index.html").exists() and not list((out / "viewer").iterdir())
    assert export(check_only=True)["status"]["layout"] == "not exported"

    other = proj.path / "docs"
    (other / "viewer").mkdir(parents=True)
    (other / "viewer" / "board.js").write_text("someone else's")
    with pytest.raises(project_page.ProjectPageError, match="already holds board.js"):
        export(out_dir=str(other), sections=["layout"])
    assert (other / "viewer" / "board.js").read_text() == "someone else's"


def test_staleness_ignores_line_endings(tmp_path):
    a = tmp_path / "a.kicad_pcb"
    a.write_bytes(b"(a\n)\n")
    first = project_page._hash([a], tmp_path)
    a.write_bytes(b"(a\r\n)\r\n")
    assert project_page._hash([a], tmp_path) == first
    a.write_bytes(b"(b\n)\n")
    assert project_page._hash([a], tmp_path) != first


def test_starter_page_puts_board_text_in_as_text():
    page = project_page.TEMPLATE.read_text(encoding="utf-8")
    assert "innerHTML" not in page and "document.write" not in page
    assert page.count("__NAME__") == 2

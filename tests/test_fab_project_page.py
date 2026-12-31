"""`export_project_page`: data files, starter page, staleness (OP-75)."""

from __future__ import annotations

import importlib.util
import json
import re
import struct
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state, toolsets
from kicad_claude.adapters import kicad_python, parts3d, parts_cost, project_page, sch_io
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
         + _fp("R1", 10, extra='(model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step" '
               '(offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))') + _fp("R2", 30, "B.Cu")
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
                           "schematic": {"pages": 1},
                           "3d": {"with_model": 1, "simplified": ["R2"], "plain_box": ["R2"]}}
    assert r["index_created"] and r["status"].pop("parts") == "not exported"   # no price list
    assert set(r["status"].values()) == {"up to date"}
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
    text = (out / "viewer" / "parts3d.js").read_text(encoding="utf-8")
    p3 = json.loads(text[text.index("{"):text.rindex("}") + 1])
    m = p3["inst"][0][2]                                       # R1 at (10, 10), on top
    assert {i[0] for i in p3["inst"]} == {"R1"} and m[12] == pytest.approx(10, abs=0.1)
    assert m[14] == pytest.approx(10, abs=0.1) and 1.5 < m[13] < 1.8
    assert p3["subst"] == [["R2", "box R2", 30.0, 10.0, 0.0, 1]] and p3["t"] == 1.6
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
    assert r["status"] == {"layout": "out of date", "schematic": "up to date",
                           "3d": "out of date", "parts": "not exported"}
    assert r["out_of_date"] == ["layout", "3d"] and (out / "viewer" / "board.js").read_bytes() == data
    shape = {"R_06": [{"up": [1, 0, 2], "at": [0, 0]}]}
    r = export(sections=["3d"], shapes=shape)                  # brings the layout along
    assert not r["index_created"] and index.read_text(encoding="utf-8") == "<p>mine</p>"
    assert r["status"]["layout"] == r["status"]["3d"] == "up to date" and "plain_box" not in r["counts"]["3d"]
    assert any("no 3D view" in w for w in r["warnings"])
    export(sections=["3d"])                                    # the shapes are remembered
    assert '"shapes":{"R_06":' in (out / "viewer" / "parts3d.js").read_text(encoding="utf-8")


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


def _glb(nodes, mesh, data):
    gltf = json.dumps({"scenes": [{"nodes": [0]}], "nodes": nodes, "meshes": [mesh],
                       "materials": [{"pbrMetallicRoughness": {"baseColorFactor": [1, 0, 0, 1]}}],
                       "bufferViews": [{"byteOffset": 0, "byteStride": 16, "byteLength": 48},
                                       {"byteOffset": 48, "byteLength": 6}],
                       "accessors": [
                           {"bufferView": 0, "componentType": 5126, "type": "VEC3", "count": 3},
                           {"bufferView": 1, "componentType": 5123, "type": "SCALAR", "count": 3}]})
    gltf += " " * (-len(gltf) % 4)
    return (struct.pack("<4sIII4s", b"glTF", 2, 0, len(gltf), b"JSON") + gltf.encode()
            + struct.pack("<I4s", len(data), b"BIN\0") + data)


def test_glb_places_a_mesh_through_its_parent_nodes():
    # a triangle in metres, 16-byte stride; its part is turned a quarter about y
    data = b"".join(struct.pack("<4f", *p, 9) for p in ((0, 0, 0), (0.1, 0, 0), (0, 0, 0.002)))
    data += struct.pack("<3H", 0, 1, 2)
    raw = _glb([{"name": "board", "translation": [0.01, 0, 0], "children": [1]},
                {"name": "R1", "rotation": [0, 0.5 ** 0.5, 0, 0.5 ** 0.5], "children": [2]},
                {"name": "body", "mesh": 0, "translation": [0.001, 0, 0]}],
               {"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "material": 0},
                               {"attributes": {"POSITION": 0}}]}, data)
    got = parts3d.read_glb(raw, {"R1"})
    (ref, mesh, m), = got["inst"]
    assert (ref, mesh) == ("R1", 0) and m[12:15] == pytest.approx([10, 0, -1])
    assert got["mats"] == [[1, 0, 0], parts3d.GREY]
    red, bare = got["meshes"][0]
    assert red[0] == 0 and bare[0] == 1                        # no colour: the grey
    import base64
    xyz = struct.unpack("<9h", base64.b64decode(red[1]))
    assert [round(v * red[4], 2) for v in xyz] == [0, 0, 0, 100, 0, 0, 0, 0, 2]
    assert parts3d.read_glb(raw, {"R9"})["inst"] == []


def test_a_part_without_a_model_gets_a_box_or_the_given_shape():
    fab = '(fp_rect (start -1 -2) (end 3 1) (stroke (width 0.1) (type solid)) (layer "{}.Fab"))'
    tree = sexpdata.loads(
        "(kicad_pcb " + _fp("U1", 10, extra=fab.format("F")) + _fp("U2", 20, "B.Cu", fab.format("B"))
        + _fp("TP1", 25) + _fp("R3", 30).replace("(attr smd)", "(attr smd dnp)")
        + _fp("R4", 35) + ")")
    used, rows, plain = parts3d._substitutes(tree, {"R4"}, {})
    assert plain == ["U1", "U2"] and [(r[0], r[5]) for r in rows] == [("U1", 0), ("U2", 1)]
    assert used["box U1"][0]["box"][:4] == [-1, 3, -2, 1]
    assert used["box U2"][0]["box"][:4] == [-1, 3, -1, 2]      # stored mirrored on the back
    shapes = {"R_": [{"up": [1, 0, 1], "at": [0, 0]}], "U2": [{"box": [0, 1, 0, 1, 0, 1]}]}
    used, rows, plain = parts3d._substitutes(tree, {"R4"}, shapes)
    assert not plain and [r[1] for r in rows] == ["R_", "U2"]  # the reference wins


@pytest.mark.parametrize("prim", [
    {}, {"box": [0, 1]}, {"up": [1, 0, 1]}, {"cyl": [1, 0, "x"], "at": [0, 0]},
    {"box": [0, 1, 0, 1, 0, 1], "c": "red"}, {"box": [0, 1, 0, 1, 0, 1], "size": 3}])
def test_a_wrong_shape_is_refused(prim):
    with pytest.raises(ValueError, match="shapes"):
        parts3d.check_shapes({"U1": [prim]})


HEAD = ("Reference,Value,MPN,Manufacturer,Qty,Note,off_board,best_source,best_sku,best_buy_qty,"
        "best_line_total,best_currency,best_total,best_total_currency,best_url,boards,quoted\n")
LINE = "\"R1,R2\",<b>10k</b>,rc0603,Yageo,2,,,lcsc,C1,100,0.5,USD,11.5,CZK,https://x.test/1,5,2026-12-30\n"


def test_parts_and_cost_from_a_priced_bom(page):
    proj, export = page
    csv_path = proj.path / "fab" / "demo-bom-enriched.csv"
    csv_path.parent.mkdir()
    with pytest.raises(project_page.ProjectPageError, match="enrich_bom_with_sourcing"):
        export(sections=["parts"])
    csv_path.write_text(
        HEAD + LINE + "TP1,TP,,,1,,,,,,,,,,,5,2026-12-31\n"
        ",Cable,CBL-1,Acme,2,to the panel,1,mouser,7-CBL,10,200,CZK,200,CZK,javascript:x,5,2026-12-31\n",
        encoding="utf-8")
    board = proj.pcb_path.read_text(encoding="utf-8")
    proj.pcb_path.write_text(board[:-1] + _fp("TP1", 35) + ")", encoding="utf-8")
    r = export(sections=["parts"])
    assert r["counts"]["parts"] == {"lines": 2, "boards": 5, "quoted": "2026-12-30",
                                    "totals": {"CZK": 211.5}, "not_fitted_skipped": ["TP1"]}
    assert r["status"]["parts"] == "up to date" and "warnings" not in r
    text = (proj.path / "page" / "viewer" / "bom.js").read_text(encoding="utf-8")
    bom = json.loads(text[text.index("{"):text.rindex("}") + 1])
    cable, res = bom["lines"]                                  # dearest first
    assert cable["off"] == 1 and cable["need"] == 10 and cable["url"] == ""    # https only
    assert res["refs"] == ["R1", "R2"] and res["need"] == 10 and res["own"] == [0.5, "USD"]
    assert res["unit"] == 0.005 and bom["shops"] == [["Mouser", "CZK", 1, 200.0], ["LCSC", "CZK", 1, 11.5]]

    text = proj.pcb_path.read_text(encoding="utf-8")           # a track does not age the prices
    proj.pcb_path.write_text(text.replace("(end 20 10)", "(end 19 10)"), encoding="utf-8")
    assert export(check_only=True)["status"]["parts"] == "up to date"
    proj.pcb_path.write_text(text.replace('"RC0603"', '"RC0604"', 1), encoding="utf-8")
    assert export(check_only=True)["out_of_date"] == ["parts"]
    with pytest.raises(parts_cost.PriceListError, match="R1 is RC0604 on the board, rc0603 in"):
        export(sections=["parts"])
    csv_path.unlink()
    assert export(check_only=True)["status"]["parts"] == "unknown: give bom_csv"
    with pytest.raises(FileNotFoundError):
        export(bom_csv=str(proj.path / "none.csv"))


@pytest.mark.parametrize("text, error", [
    (LINE.replace("R1,R2", "R1"), "not in the price list: R2"),
    (LINE.replace("R1,R2", "R1-R3"), "R3 is not fitted"),
    (LINE + LINE, "R1 is listed twice"),
    (LINE.replace(",100,", ",9,"), "10 needed for 5 boards, 9 priced"),
    (LINE.replace(",0.5,", ",nan,"), "best_line_total is 'nan'"),
    (LINE.replace(",5,2026", ",x,2026"), "'boards' must be one number"),
    (LINE.replace("2026-12-30", "yesterday"), "'quoted' must be a date"),
    (LINE.replace("2026-12-30", ""), "'quoted' must be a date")])
def test_a_price_list_that_does_not_fit_the_board_is_refused(tmp_path, text, error):
    path = tmp_path / "p.csv"
    path.write_text(HEAD + text, encoding="utf-8")
    with pytest.raises(parts_cost.PriceListError, match=error):
        parts_cost.build(path, sexpdata.loads(BOARD))


def test_price_list_columns_and_mixed_currencies(tmp_path):
    path = tmp_path / "p.csv"
    path.write_text("Reference,MPN\nR1,RC0603\n", encoding="utf-8")
    with pytest.raises(parts_cost.PriceListError, match="no column best_source, best_buy_qty"):
        parts_cost.build(path, sexpdata.loads(BOARD))
    a = LINE.replace("R1,R2", "R1").replace("11.5,CZK", ",")
    path.write_text(HEAD + a + a.replace("R1", "R2").replace("USD", "EUR"), encoding="utf-8")
    bom, got = parts_cost.build(path, sexpdata.loads(BOARD))
    assert got["totals"] == {"USD": 0.5, "EUR": 0.5} and "own" not in bom["lines"][0]
    path.write_text(HEAD + LINE.replace("lcsc,C1,100,0.5,USD,11.5,CZK", ",,,,,,"), encoding="utf-8")
    assert parts_cost.build(path, sexpdata.loads(BOARD))[1]["unpriced"] == ["R1, R2"]


SKILL = Path(__file__).parents[1] / "skills" / "project-page"


def test_skill_names_real_tools_and_page_parts():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    head = text.split("---")[1]
    assert "name: project-page" in head and "description: " in head
    named = set(re.findall(r"`(?:help\(\")?([a-z0-9]+(?:_[a-z0-9]+)+)\b", text)) - {"part_fields", "own_models", "out_of_date",
                                                                                "out_dir", "bom_csv", "load_toolset"}
    assert "export_project_page" in named and [n for n in named if not toolsets.owner_of(n)] == []
    index = (Path(project_page.__file__).parents[1] / "data" / "project_page" / "index.html").read_text(encoding="utf-8")
    for part in ('<p id="about">', "Project sections", '<nav class="toc"', "--fg:", "--accent:", "viewer/page.js"):
        assert part in index


@pytest.mark.slow
def test_skill_browser_check_passes_the_starter_and_finds_faults(page, tmp_path):
    spec = importlib.util.spec_from_file_location("check_page", SKILL / "scripts" / "check_page.py")
    check_page = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_page)
    browser = check_page.find_browser()
    if not (browser and kicad_python.find_kicad_python()):
        pytest.skip("needs KiCAD and Edge or Chrome")
    out = Path(page[1](sections=["layout"])["out_dir"])          # needs no library from the internet
    result = check_page.check(browser, out, tmp_path, "phone", "dark")[1]
    assert (result["errors"], result["sections"], result["overflow"]) == ([], {"layout": "ok"}, 0)
    assert Path(result["screenshot"]).read_bytes().startswith(b"\x89PNG")

    index = out / "index.html"
    index.write_text(index.read_text(encoding="utf-8").replace(
        '<section id="schematic"', '<section id="model"><h2>Model</h2><div></div></section>'
        '<section id="wide"><p style="width:900px">x</p></section><script>lost()</script><section id="schematic"'),
        encoding="utf-8")
    result = check_page.check(browser, out, tmp_path, "phone", "light")[1]
    assert "lost is not defined" in result["errors"][0] and result["overflow"] > 0
    assert result["sections"] == {"model": "empty", "wide": "ok", "layout": "ok"}

"""Manufacturing exports.

Strategy:
- Unit tests: validate adapter invariants (input checks).
- @pytest.mark.slow: build a tiny board via the pcb tools, run real
  kicad-cli exports, verify expected files exist.

Skipped when kicad-cli or the library index aren't available.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_claude import state
from kicad_claude.adapters import kicad_cli
from kicad_claude.indexer import kicad_libs
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.tools.fab import exports as mfg_tools
from kicad_claude.tools.pcb import layout as pcb_tools
from kicad_claude.utils.kicad_paths import find_kicad_cli


# ===== Unit: argument validation =========================================== #


def test_export_pos_rejects_bad_side(tmp_path: Path):
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.export_pos(
            tmp_path / "fake.kicad_pcb", tmp_path / "x.csv", side="upside-down"
        )


def test_export_pos_rejects_bad_format(tmp_path: Path):
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.export_pos(
            tmp_path / "fake.kicad_pcb", tmp_path / "x.bin", fmt="binary"
        )


def test_export_netlist_rejects_unknown_format(tmp_path: Path):
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.export_netlist(
            tmp_path / "fake.kicad_sch", tmp_path / "x.txt", fmt="lispy"
        )


def test_render_pcb_rejects_bad_side(tmp_path: Path):
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.render_pcb(
            tmp_path / "fake.kicad_pcb", tmp_path / "x.png", side="upside"
        )


def test_list_files_returns_empty_for_missing_dir(tmp_path: Path):
    assert kicad_cli._list_files(tmp_path / "nope") == []


# ===== Slow acceptance: real kicad-cli on a tiny board ===================== #


def _have_prerequisites() -> tuple[bool, str]:
    if find_kicad_cli() is None:
        return False, "kicad-cli not available"
    if kicad_libs.load_cache() is None:
        return False, "library index not built"
    return True, ""


@pytest.fixture
def tiny_board(tmp_path: Path):
    """Build a 50×30 board with two SMD resistors + a track."""
    ok, why = _have_prerequisites()
    if not ok:
        pytest.skip(why)
    state.clear_active()
    lib_tools._index = kicad_libs.load_cache()

    files = write_blank_project(tmp_path / "tb", "tb")
    state.set_active(tmp_path / "tb", "tb")

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    pcb_tools.register(mcp)
    mfg_tools.register(mcp)

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_board_outline", width_mm=50, height_mm=30)
    call(
        "add_footprint",
        lib_id="Resistor_SMD:R_0603_1608Metric",
        reference="R1", value="10k", x_mm=20, y_mm=15,
    )
    call(
        "add_footprint",
        lib_id="Resistor_SMD:R_0603_1608Metric",
        reference="R2", value="1k", x_mm=35, y_mm=15,
    )
    call("add_track", x1_mm=20, y1_mm=15, x2_mm=35, y2_mm=15)

    yield {"call": call, "files": files, "tmp_path": tmp_path}
    state.clear_active()


@pytest.mark.slow
def test_export_gerbers_writes_per_layer_files(tiny_board):
    res = tiny_board["call"]("export", kind="gerbers")
    assert res["kind"] == "gerbers"
    # Expect at least F.Cu and B.Cu and Edge.Cuts
    names = " ".join(res["files"])
    assert "F_Cu" in names or "F.Cu" in names
    assert "Edge_Cuts" in names or "Edge.Cuts" in names
    assert res["file_count"] >= 8  # at minimum: 2 cu + edge + masks + silks + .gbrjob


@pytest.mark.slow
def test_export_drill_writes_excellon_and_map(tiny_board):
    res = tiny_board["call"]("export", kind="drill")
    assert res["kind"] == "drill"
    names = " ".join(res["files"])
    assert ".drl" in names
    # PTH/NPTH separate by default, plus map files
    assert any("PTH" in f for f in res["files"])
    assert any(".pdf" in f for f in res["files"])  # map_format=pdf default


@pytest.mark.slow
def test_export_pos_csv_has_footprint_rows(tiny_board):
    res = tiny_board["call"]("export", kind="pos", options={"format": "csv"})
    assert res["kind"] == "pos"
    text = Path(res["output_path"]).read_text()
    # Header + 2 rows for R1, R2
    assert "R1" in text
    assert "R2" in text


@pytest.mark.slow
def test_export_bom_runs_without_schematic_symbols(tiny_board):
    """BOM is empty (no schematic symbols) but must still produce a valid CSV."""
    res = tiny_board["call"]("export", kind="bom")
    assert res["kind"] == "bom"
    assert Path(res["output_path"]).is_file()
    # At least the header row
    assert res["line_count"] >= 1


@pytest.mark.slow
def test_export_netlist_kicadsexpr(tiny_board):
    res = tiny_board["call"]("export", kind="netlist", options={"format": "kicadsexpr"})
    assert res["kind"] == "netlist"
    text = Path(res["output_path"]).read_text()
    assert text.lstrip().startswith("(")  # s-expression


@pytest.mark.slow
def test_export_pcb_svg_writes_per_layer_files(tiny_board):
    res = tiny_board["call"]("export", kind="svg", options={"layers": ["F.Cu", "B.Cu", "Edge.Cuts"]})
    assert res["kind"] == "svg"
    assert res["file_count"] >= 1
    names = " ".join(res["files"])
    assert ".svg" in names.lower()


@pytest.mark.slow
def test_render_pcb_3d_top_view(tiny_board):
    res = tiny_board["call"](
        "export", kind="render", options={"side": "top", "width": 400, "height": 300, "quality": "basic"},
    )
    assert res["kind"] == "render"
    p = Path(res["output_path"])
    assert p.is_file()
    assert p.stat().st_size > 1024  # PNG with content, not zero-byte


@pytest.mark.slow
def test_export_fab_package_bundles_everything(tiny_board):
    """One-shot fab package writes gerbers + drill + pos + bom under <project>/fab/."""
    res = tiny_board["call"]("export_fab_package", include_render=False)
    assert "gerbers" in res["steps"]
    assert "drill" in res["steps"]
    assert "pos" in res["steps"]
    assert "bom" in res["steps"]
    # No errors in mandatory steps
    for must_pass in ("gerbers", "drill"):
        assert "error" not in res["steps"][must_pass]
    assert res["total_artifact_count"] >= 10
    base = Path(res["output_dir"])
    assert (base / "gerbers").is_dir()
    assert (base / "drill").is_dir()


# ===== Defaults that used to fail ========================================= #


def test_svg_export_has_a_default_layer_set():
    """`kicad-cli pcb export svg` refuses to run without `--layers`."""
    assert "F.Cu" in kicad_cli.DEFAULT_SVG_LAYERS
    assert "Edge.Cuts" in kicad_cli.DEFAULT_SVG_LAYERS


def test_fab_package_bom_asks_for_the_sourcing_fields():
    """An assembly house cannot quote a BOM with no part number on it."""
    from kicad_claude.tools.fab.exports import DEFAULT_BOM_FIELDS

    assert "MPN" in DEFAULT_BOM_FIELDS
    assert "Manufacturer" in DEFAULT_BOM_FIELDS
    assert DEFAULT_BOM_FIELDS[:3] == ("Reference", "Value", "Footprint")


@pytest.mark.slow
def test_export_pcb_svg_without_arguments(tiny_board):
    """The bare call used to fail: 'At least one layer must be specified'."""
    res = tiny_board["call"]("export", kind="svg")
    assert res["kind"] == "svg"
    assert res["file_count"] >= 1


@pytest.mark.slow
def test_fab_package_bom_carries_the_mpn_column(tiny_board):
    res = tiny_board["call"]("export_fab_package", include_render=False)
    bom = res["steps"]["bom"]
    assert "error" not in bom
    header = Path(bom["output_path"]).read_text(encoding="utf-8").splitlines()[0]
    assert "MPN" in header
    assert "Manufacturer" in header


def test_export_rejects_an_option_its_kind_does_not_take():
    from mcp.server.fastmcp import FastMCP

    from kicad_claude.tools.fab import exports as manufacturing

    mcp = FastMCP("t")
    manufacturing.register(mcp)
    fn = mcp._tool_manager.get_tool("export").fn
    with pytest.raises(ValueError, match=r"unknown option\(s\) \['layers'\].*accepted"):
        fn(kind="drill", options={"layers": "F.Cu"})


# ===== Parts without a 3D model (OP-74) =================================== #


def _model_board(tmp_path):
    from kicad_claude.adapters import sch_io
    (tmp_path / "lib").mkdir()
    for name in ("own.step", "rel.step", "old.wrl", "gone_wrl.step"):
        (tmp_path / "lib" / name).write_text("x")

    def fp(ref, model="", lib="L:P", attr="smd"):
        m = f'(model "{model}" (offset (xyz 0 0 0)))' if model else ""
        return (f'(footprint "{lib}" (layer "F.Cu") (at 5 5) (property "Reference" "{ref}") '
                f'(attr {attr}) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")) {m})')
    p = tmp_path / "m.kicad_pcb"
    p.write_text('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) '
                 + " ".join([
                     fp("U1", "${KIPRJMOD}/lib/own.step"), fp("U2", "lib/rel.step"),
                     fp("U3", "kicad-embed://a.step"), fp("U4", "lib/old.wrl"),
                     fp("U5", "lib/gone_wrl.wrl"), fp("R1"), fp("R2", attr="smd dnp"),
                     fp("C1", "${NOPE}/x.step"), fp("C2", "${NOPE}/x.step"),
                     fp("H1"), fp("X9", lib="Fiducial:Fiducial_1mm"),
                     fp("X8", lib="MountingHole:MountingHole_3.2mm")]) + ")", encoding="utf-8")
    return sch_io.parse_file(p)


def test_parts_without_model(tmp_path):
    from kicad_claude.adapters.assembly_review import check_assembly, parts_without_model
    tree = _model_board(tmp_path)
    lost = {"${NOPE}/x.step": ["C1", "C2"]}
    assert parts_without_model(tree, tmp_path) == {
        "count": 4, "of_parts": 9, "none": ["R1", "R2"], "file_not_found": lost}
    assert parts_without_model(tree, tmp_path, step=True, no_dnp=True) == {
        "count": 5, "of_parts": 8, "none": ["R1"], "file_not_found": lost, "vrml": ["U4", "U5"]}
    assert parts_without_model(tree, tmp_path, only="U1, R*")["none"] == ["R1", "R2"]
    # a model under ${KIPRJMOD} was reported as missing
    found = [f["message"] for f in check_assembly(tree, project_dir=tmp_path)["findings"]
             if f["rule"] == "AS-3D-MISSING"]
    assert len(found) == 1 and "${NOPE}" in found[0]


@pytest.mark.slow
def test_render_and_step_name_the_parts_they_miss(tiny_board):
    from kicad_claude.adapters import sch_io
    path = state.get_active_board_path()
    tree = sch_io.parse_file(path)
    for f in sch_io.find_children(tree, "footprint"):
        if "R2" in str(f):
            f[:] = [n for n in f if sch_io.head_of(n) != "model"]
    sch_io.write_file(path, tree)
    r = tiny_board["call"]("export", kind="render", options={"width": 200, "height": 150})
    assert r["without_model"] == {"count": 1, "of_parts": 2, "none": ["R2"]}
    r = tiny_board["call"]("export", kind="step")
    assert r["without_model"]["none"] == ["R2"]
    r = tiny_board["call"]("export", kind="step", options={"component_filter": "R1"})
    assert "without_model" not in r


# ===== IPC-D-356 and IPC-2581 (OP-46) ====================================== #


@pytest.mark.slow
def test_d356_and_ipc2581(tiny_board):
    """Both files, and the net check of the D-356 file against the board."""
    import re

    from kicad_claude.adapters import gerber_review

    pcb, call = Path(tiny_board["files"]["pcb"]), tiny_board["call"]
    # aliases, spaces, a case twin; a short name keeps its escaped slash in the file
    nets = iter(["/a very long{slash}net name Übersicht", "A{slash}B", "a{slash}b", "+3V3"])
    text = re.sub(r'\(pad "[12]" smd \w+', lambda m: f'{m[0]} (net "{next(nets)}")', pcb.read_text(encoding="utf-8"))
    pcb.write_text(text, encoding="utf-8")

    res = call("export_fab_package", include_render=False)
    d356 = Path(res["steps"]["d356"]["output_path"])
    assert d356.name == "tb.d356" and gerber_review.check_d356(d356, pcb)[1] == []
    gerbers = Path(res["output_dir"]) / "gerbers"
    found = gerber_review.analyze(gerbers, None, pcb)
    assert "GB-NO-DRILL" not in {f["rule"] for f in found["findings"]} and found["drills"]
    assert found["d356"]["nets"] == 3 and not [f for f in found["findings"] if f["rule"] == "GB-NETLIST"]
    pcb.write_text(text.replace('"+3V3"', '"+5V"'), encoding="utf-8")
    bad = [f for f in gerber_review.analyze(gerbers, None, pcb)["findings"] if f["rule"] == "GB-NETLIST"]
    assert "+5V" in bad[0]["message"] and "+3V3" in bad[0]["message"] and bad[0]["severity"] == "error"

    xml = call("export", kind="ipc2581", options={"version": "B"})
    assert '<IPC-2581 revision="B"' in Path(xml["output_path"]).read_text(encoding="utf-8")[:600]
    assert "d356" not in call("export_fab_package", include_render=False, include_d356=False)["steps"]


@pytest.mark.parametrize("bad", [{"version": "D"}, {"units": "mil"}])
def test_ipc2581_rejects_bad_choices(tmp_path, bad):
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.export_ipc2581(tmp_path / "x.kicad_pcb", tmp_path / "x.xml", **bad)

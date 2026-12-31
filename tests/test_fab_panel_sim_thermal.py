"""Panelization, SPICE wrapper, thermal/EMC closed-form FEM.

Pure-Python tests for the math + adapter logic. Slow tests verify the
panel survives kicad-cli pcb drc.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import (
    pcb_editor as pcb_ed, panelization, sch_io, thermal_emc,
)
from kicad_claude.adapters.sch_io import sym
from kicad_claude.indexer import kicad_libs
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.utils.kicad_paths import find_kicad_cli


# ===== Panelization adapter ================================================ #


def test_translate_segment_moves_endpoints():
    seg = [
        sym("segment"),
        [sym("start"), 10.0, 20.0],
        [sym("end"), 30.0, 20.0],
        [sym("width"), 0.25],
        [sym("layer"), "F.Cu"],
        [sym("net"), 0],
        [sym("uuid"), "u1"],
    ]
    new = panelization.translate_element(seg, dx_kicad=5.0, dy_kicad=10.0)
    start = sch_io.find_child(new, "start")
    end = sch_io.find_child(new, "end")
    assert start[1] == 15.0 and start[2] == 30.0
    assert end[1] == 35.0 and end[2] == 30.0
    # UUID should be refreshed
    new_uuid = sch_io.find_child(new, "uuid")[1]
    assert new_uuid != "u1"


def test_translate_via_moves_at():
    via = [
        sym("via"),
        [sym("at"), 50.0, 50.0],
        [sym("size"), 0.6],
        [sym("drill"), 0.3],
        [sym("layers"), "F.Cu", "B.Cu"],
        [sym("net"), 0],
        [sym("uuid"), "v1"],
    ]
    new = panelization.translate_element(via, dx_kicad=10, dy_kicad=20)
    at = sch_io.find_child(new, "at")
    assert at[1] == 60.0 and at[2] == 70.0


def test_translate_zone_moves_polygon_points():
    zone = [
        sym("zone"),
        [sym("net"), 0],
        [sym("net_name"), "GND"],
        [sym("layer"), "F.Cu"],
        [sym("uuid"), "z1"],
        [sym("polygon"),
         [sym("pts"),
          [sym("xy"), 0.0, 0.0],
          [sym("xy"), 10.0, 0.0],
          [sym("xy"), 10.0, 10.0],
          [sym("xy"), 0.0, 10.0]]],
    ]
    new = panelization.translate_element(zone, dx_kicad=5, dy_kicad=5)
    pts = sch_io.find_child(sch_io.find_child(new, "polygon"), "pts")
    coords = [(c[1], c[2]) for c in pts[1:] if sch_io.is_call(c, "xy")]
    assert (5, 5) in coords
    assert (15, 5) in coords
    assert (15, 15) in coords


def test_panelize_grid_full_run(tmp_path: Path):
    """Build a tiny source PCB, panelize 2x2, verify cell count + outline."""
    state.clear_active()
    files = write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")

    tree = sch_io.parse_file(files["pcb"])
    pcb_ed.set_board_outline(tree, 30, 20)
    sch_io.write_file(files["pcb"], tree)

    src = sch_io.parse_file(files["pcb"])
    res = panelization.panelize_grid(
        src, rows=2, cols=2, h_gap_mm=1.0, v_gap_mm=1.0, mouse_bites=False,
    )
    assert res["cell_count"] == 4
    # Panel outline = 2*30 + 1 = 61 wide, 2*20 + 1 = 41 tall
    assert res["outline_size_mm"] == [61.0, 41.0]
    state.clear_active()


def test_panelize_rejects_no_outline(tmp_path: Path):
    state.clear_active()
    files = write_blank_project(tmp_path / "q", "q")
    state.set_active(tmp_path / "q", "q")
    src = sch_io.parse_file(files["pcb"])  # no outline
    with pytest.raises(RuntimeError, match="rectangular"):
        panelization.panelize_grid(src, rows=2, cols=2)
    state.clear_active()


def test_panelize_rejects_bad_grid(tmp_path: Path):
    state.clear_active()
    files = write_blank_project(tmp_path / "r", "r")
    state.set_active(tmp_path / "r", "r")
    tree = sch_io.parse_file(files["pcb"])
    pcb_ed.set_board_outline(tree, 20, 20)
    sch_io.write_file(files["pcb"], tree)
    src = sch_io.parse_file(files["pcb"])
    with pytest.raises(ValueError):
        panelization.panelize_grid(src, rows=0, cols=2)
    with pytest.raises(ValueError):
        panelization.panelize_grid(src, rows=1, cols=-1)
    state.clear_active()


def test_panelize_includes_mouse_bites(tmp_path: Path):
    state.clear_active()
    files = write_blank_project(tmp_path / "s", "s")
    state.set_active(tmp_path / "s", "s")
    tree = sch_io.parse_file(files["pcb"])
    pcb_ed.set_board_outline(tree, 30, 20)
    sch_io.write_file(files["pcb"], tree)
    src = sch_io.parse_file(files["pcb"])
    res = panelization.panelize_grid(
        src, rows=1, cols=2, h_gap_mm=2.0, v_gap_mm=2.0,
        mouse_bites=True, mouse_bite_spacing_mm=2.0,
    )
    panel = res["tree"]
    # gr_circle nodes on Edge.Cuts are mouse bites
    edge_cuts_circles = [
        c for c in sch_io.find_children(panel, "gr_circle")
        if (sch_io.find_child(c, "layer") or [None, ""])[1] == "Edge.Cuts"
    ]
    assert len(edge_cuts_circles) >= 5  # at least 5 holes between 2 cells
    state.clear_active()


# ===== Thermal network ===================================================== #


def test_thermal_simple_one_component():
    res = thermal_emc.solve_thermal_network(
        [{"reference": "U1", "power_w": 1.0, "r_jc_c_per_w": 1.5, "r_ca_c_per_w": 50}],
        ambient_c=25,
    )
    assert len(res) == 1
    expected_t = 25 + 1.0 * (1.5 + 50)
    assert math.isclose(res[0]["junction_temp_c"], expected_t, abs_tol=0.01)


def test_thermal_sorts_hottest_first():
    res = thermal_emc.solve_thermal_network(
        [
            {"reference": "Q1", "power_w": 0.1},
            {"reference": "U1", "power_w": 5.0},
            {"reference": "C1", "power_w": 0.0},
        ],
    )
    assert res[0]["reference"] == "U1"
    assert res[-1]["reference"] == "C1"


def test_thermal_warning_thresholds():
    res = thermal_emc.solve_thermal_network([
        {"reference": "OK", "power_w": 0.5, "r_jc_c_per_w": 1, "r_ca_c_per_w": 50},
        {"reference": "WARN", "power_w": 1.5, "r_jc_c_per_w": 1, "r_ca_c_per_w": 50},
        {"reference": "BAD", "power_w": 3.0, "r_jc_c_per_w": 1, "r_ca_c_per_w": 50},
    ])
    by_ref = {r["reference"]: r for r in res}
    assert by_ref["OK"]["warning"] == ""
    assert "approaching" in by_ref["WARN"]["warning"]
    assert "exceeds" in by_ref["BAD"]["warning"]


# ===== Crosstalk =========================================================== #


def test_crosstalk_decreases_with_separation():
    near = thermal_emc.estimate_crosstalk_coupling(
        parallel_length_mm=20, separation_mm=0.2,
        dielectric_height_mm=0.21, rise_time_ns=1.0,
    )
    far = thermal_emc.estimate_crosstalk_coupling(
        parallel_length_mm=20, separation_mm=2.0,
        dielectric_height_mm=0.21, rise_time_ns=1.0,
    )
    assert near["coupling_factor"] > far["coupling_factor"]
    assert near["near_end_crosstalk_ratio"] > far["near_end_crosstalk_ratio"]


def test_crosstalk_increases_with_length():
    short = thermal_emc.estimate_crosstalk_coupling(
        parallel_length_mm=5, separation_mm=0.3,
        dielectric_height_mm=0.21, rise_time_ns=1.0,
    )
    long = thermal_emc.estimate_crosstalk_coupling(
        parallel_length_mm=50, separation_mm=0.3,
        dielectric_height_mm=0.21, rise_time_ns=1.0,
    )
    assert long["far_end_crosstalk_ratio"] > short["far_end_crosstalk_ratio"]


def test_crosstalk_rejects_invalid():
    with pytest.raises(ValueError):
        thermal_emc.estimate_crosstalk_coupling(
            parallel_length_mm=0, separation_mm=0.3,
            dielectric_height_mm=0.21, rise_time_ns=1.0,
        )
    with pytest.raises(ValueError):
        thermal_emc.estimate_crosstalk_coupling(
            parallel_length_mm=10, separation_mm=-0.1,
            dielectric_height_mm=0.21, rise_time_ns=1.0,
        )


# ===== Return path heuristic =============================================== #


def test_return_path_full_coverage():
    """Track sitting in the middle of a GND zone gets 100% coverage."""
    seg = [{
        "net": "DATA", "layer": "F.Cu",
        "start": (15.0, 100.0), "end": (25.0, 100.0),
    }]
    zone = [{
        "layer": "B.Cu",
        "polygon": [(0, 80), (40, 80), (40, 120), (0, 120)],
    }]
    findings = thermal_emc.check_return_path(seg, zone)
    assert findings == []  # fully covered, no issues


def test_return_path_no_zone_flagged():
    seg = [{"net": "DATA", "layer": "F.Cu", "start": (0, 0), "end": (10, 0)}]
    findings = thermal_emc.check_return_path(seg, [])
    assert len(findings) == 1
    assert "no GND reference" in findings[0]["issue"]


def test_return_path_partial_coverage_flagged():
    """Track halfway outside a zone gets <80% coverage and is flagged."""
    seg = [{
        "net": "DATA", "layer": "F.Cu",
        "start": (0.0, 0.0), "end": (20.0, 0.0),  # 20 mm long
    }]
    zone = [{
        "layer": "B.Cu",
        "polygon": [(0, -5), (10, -5), (10, 5), (0, 5)],  # only first 10 mm
    }]
    findings = thermal_emc.check_return_path(seg, zone)
    assert len(findings) == 1
    assert findings[0]["coverage_pct"] < 80


# ===== Tool layer ========================================================== #


def _make_panelize_mcp(tmp_path):
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built")
    state.clear_active()
    lib_tools._index = cached
    files = write_blank_project(tmp_path / "src", "src")
    state.set_active(tmp_path / "src", "src")

    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.library import index as library
    from kicad_claude.tools.pcb import layout as pcb_tools
    from kicad_claude.tools.fab import panelization as pan_tools
    mcp = FastMCP("t")
    for mod in (library, pcb_tools, pan_tools):
        mod.register(mcp)
    return mcp, files


def _call(mcp, _name, **kw):
    return mcp._tool_manager.get_tool(_name).fn(**kw)


def test_panelize_tool_writes_panel(tmp_path: Path):
    mcp, files = _make_panelize_mcp(tmp_path)
    _call(mcp, "set_board_outline", width_mm=30, height_mm=20)
    _call(mcp, "add_footprint", lib_id="Resistor_SMD:R_0603_1608Metric",
          reference="R1", value="10k", x_mm=15, y_mm=10)

    res = _call(mcp, "panelize_board_grid", rows=2, cols=2)
    panel_path = Path(res["panel_path"])
    assert panel_path.is_file()
    assert res["cell_count"] == 4
    # Verify the panel file is parseable
    panel_tree = sch_io.parse_file(panel_path)
    fps = sch_io.find_children(panel_tree, "footprint")
    # 4 cells × 1 footprint = 4 footprints
    assert len(fps) == 4
    # References suffixed
    refs = []
    for fp in fps:
        for prop in sch_io.find_children(fp, "property"):
            if len(prop) >= 3 and prop[1] == "Reference":
                refs.append(prop[2])
    assert sorted(refs) == ["R1_R1C1", "R1_R1C2", "R1_R2C1", "R1_R2C2"]
    state.clear_active()


def test_simulation_tools_thermal_and_crosstalk(tmp_path: Path):
    mcp, files = _make_panelize_mcp(tmp_path)
    from kicad_claude.tools.emc_si import signal_integrity as signal_integrity
    from kicad_claude.tools.emc_si import thermal as thermal
    thermal.register(mcp)
    signal_integrity.register(mcp)

    res = _call(mcp, "simulate_thermal_steady_state",
                components=[
                    {"reference": "U1", "power_w": 2, "r_jc_c_per_w": 2, "r_ca_c_per_w": 50},
                    {"reference": "Q1", "power_w": 0.5, "r_jc_c_per_w": 1.5, "r_ca_c_per_w": 60},
                ],
                ambient_c=25)
    assert res["component_count"] == 2
    assert res["max_junction_temp_c"] > 25
    # Hottest first
    assert res["components"][0]["reference"] == "U1"

    res = _call(mcp, "estimate_crosstalk",
                parallel_length_mm=15, separation_mm=0.3,
                dielectric_height_mm=0.21, rise_time_ns=1.0)
    assert "near_end_crosstalk_ratio" in res
    assert 0 < res["coupling_factor"] <= 1
    state.clear_active()


# ===== Slow acceptance ==================================================== #


@pytest.mark.slow
def test_acceptance_panel_kicad_cli_parses(tmp_path: Path):
    """The generated panel file must be readable by kicad-cli."""
    if find_kicad_cli() is None:
        pytest.skip("kicad-cli not available")
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built")

    state.clear_active()
    lib_tools._index = cached
    write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")

    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.library import index as library
    from kicad_claude.tools.pcb import layout as pcb_tools
    from kicad_claude.tools.fab import panelization as pan_tools
    mcp = FastMCP("t")
    for mod in (library, pcb_tools, pan_tools):
        mod.register(mcp)
    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_board_outline", width_mm=30, height_mm=20)
    call("add_footprint",
         lib_id="Resistor_SMD:R_0603_1608Metric",
         reference="R1", value="10k", x_mm=15, y_mm=10)
    call("add_track", x1_mm=15, y1_mm=10, x2_mm=20, y2_mm=10)

    res = call("panelize_board_grid", rows=2, cols=3,
               h_gap_mm=2, v_gap_mm=2, mouse_bites=True)

    import subprocess
    cli = find_kicad_cli()
    r = subprocess.run(
        [str(cli), "pcb", "drc", "--format", "json", res["panel_path"]],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0
    state.clear_active()


@pytest.mark.slow
def test_acceptance_spice_netlist_export(tmp_path: Path):
    if find_kicad_cli() is None:
        pytest.skip("kicad-cli not available")
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built")

    state.clear_active()
    lib_tools._index = cached
    write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")

    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.library import index as library
    from kicad_claude.tools import sim as spice_tools
    mcp = FastMCP("t")
    for mod in (library, spice_tools):
        mod.register(mcp)
    res = mcp._tool_manager.get_tool("export_spice_netlist").fn()
    assert Path(res["netlist_path"]).is_file()
    assert res["size_bytes"] > 0
    state.clear_active()


# ===== KiCAD 10 zones, rounded outlines ===================================== #

# A 40 x 30 board with 5 mm corner radii (lines + arcs, as KiCAD draws a
# rounded rectangle), a 4-layer GND zone in the KiCAD 10 form
# `(net "GND") (layers ...)` with one filled island per layer, and a GND_USB
# zone. The In1 fill has a 4 x 4 mm hole at x 18..22 (fractured: a zero-width
# slit joins the hole to the outer edge, as KiCAD stores it).
_ROUNDED_BOARD = """
(kicad_pcb
 (gr_line (start 15 10) (end 45 10) (layer "Edge.Cuts"))
 (gr_arc (start 45 10) (mid 48.535534 11.464466) (end 50 15) (layer "Edge.Cuts"))
 (gr_line (start 50 15) (end 50 35) (layer "Edge.Cuts"))
 (gr_arc (start 50 35) (mid 48.535534 38.535534) (end 45 40) (layer "Edge.Cuts"))
 (gr_line (start 45 40) (end 15 40) (layer "Edge.Cuts"))
 (gr_arc (start 15 40) (mid 11.464466 38.535534) (end 10 35) (layer "Edge.Cuts"))
 (gr_line (start 10 35) (end 10 15) (layer "Edge.Cuts"))
 (gr_arc (start 10 15) (mid 11.464466 11.464466) (end 15 10) (layer "Edge.Cuts"))
 (zone (net "GND") (layers "F.Cu" "In1.Cu" "In2.Cu" "B.Cu") (uuid "a")
  (polygon (pts (xy 10 10) (xy 40 10) (xy 40 40) (xy 10 40)))
  (filled_polygon (layer "In1.Cu")
   (pts (xy 10 10) (xy 40 10) (xy 40 40) (xy 10 40) (xy 10 27)
        (xy 18 27) (xy 18 23) (xy 22 23) (xy 22 27) (xy 18 27) (xy 10 27)))
  (filled_polygon (layer "B.Cu")
   (pts (xy 10 10) (xy 40 10) (xy 40 40) (xy 10 40))))
 (zone (net "GND_USB") (layers "In1.Cu") (uuid "b")
  (polygon (pts (xy 40 10) (xy 50 10) (xy 50 40) (xy 40 40))))
 (zone (net "+5V") (layer "F.Cu") (uuid "c")
  (polygon (pts (xy 10 10) (xy 50 10) (xy 50 40) (xy 10 40)))
  (filled_polygon (layer "F.Cu") (pts (xy 10 10) (xy 50 10) (xy 50 40) (xy 10 40))))
 (zone (net "") (layers "F.Cu") (uuid "d") (keepout (tracks not_allowed))
  (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))
)
"""


def _rounded_tree():
    return sexpdata.loads(_ROUNDED_BOARD)


def test_outline_loops_chain_lines_and_arcs():
    from kicad_claude.adapters import pcb_geometry as geo
    tree = _rounded_tree()
    loops = geo.board_outline_loops(tree)
    assert len(loops) == 1
    expected = 40 * 30 - (4 - math.pi) * 5 ** 2  # rounded rectangle
    assert geo.polygon_area(loops[0]) == pytest.approx(expected, rel=2e-3)
    assert pcb_ed.get_board_outline_polygon_kicad(tree) == loops[0]


def test_outline_cutout_is_subtracted():
    from kicad_claude.adapters import pcb_geometry as geo
    tree = _rounded_tree()
    tree.append(sexpdata.loads(
        '(gr_rect (start 20 20) (end 30 30) (layer "Edge.Cuts"))'))
    expected = 40 * 30 - (4 - math.pi) * 25 - 100
    assert geo.board_area_mm2(tree) == pytest.approx(expected, rel=2e-3)


def test_zone_layer_polygons_reads_kicad10_multilayer_zones():
    from kicad_claude.adapters import pcb_geometry as geo
    zones = list(geo.zone_layer_polygons(_rounded_tree(), pcb_ed.net_of))
    got = sorted((z["net"], z["layer"], z["filled"]) for z in zones)
    assert got == [
        ("+5V", "F.Cu", True),
        ("GND", "B.Cu", True),
        ("GND", "In1.Cu", True),
        ("GND_USB", "In1.Cu", False),  # never filled: outline fallback
    ]  # keepout skipped


def test_ground_net_names():
    from kicad_claude.adapters.pcb_geometry import is_ground_net
    for n in ("GND", "GND_USB", "AGND", "PGND", "GNDPWR", "VSS", "VSSA", "0V",
              "/sheet/GND_ISO"):
        assert is_ground_net(n), n
    for n in ("+5V", "VCC", "SIGNAL", "LEGEND", "10V", ""):
        assert not is_ground_net(n), n


def test_return_path_sees_fractured_hole_and_adjacency():
    from kicad_claude.adapters import pcb_geometry as geo
    gnd = [z for z in geo.zone_layer_polygons(_rounded_tree(), pcb_ed.net_of)
           if geo.is_ground_net(z["net"])]
    adj = {"F.Cu": ["In1.Cu"], "In1.Cu": ["F.Cu", "In2.Cu"],
           "In2.Cu": ["In1.Cu", "B.Cu"], "B.Cu": ["In2.Cu"]}
    over_hole = {"net": "S", "layer": "F.Cu", "start": (16.0, 25.0), "end": (24.0, 25.0)}
    clear = {"net": "S", "layer": "F.Cu", "start": (12.0, 15.0), "end": (38.0, 15.0)}
    f = thermal_emc.check_return_path([over_hole, clear], gnd, reference_layers=adj)
    assert [x["start"] for x in f] == [(16.0, 25.0)]
    # F.Cu may not use B.Cu as reference when adjacency is enforced ...
    only_b = [z for z in gnd if z["layer"] == "B.Cu"]
    f = thermal_emc.check_return_path([clear], only_b, reference_layers=adj)
    assert len(f) == 1 and "adjacent" in f[0]["issue"]
    # ... but may without it.
    assert thermal_emc.check_return_path([clear], only_b) == []


def test_return_path_end_clearance_ignores_via_antipads():
    # Plane with a 0.8 mm antipad around a via at each end of a 3 mm stub.
    def antipad(cx):
        return [(cx - 0.4, 0.4), (cx - 0.4, -0.4), (cx + 0.4, -0.4), (cx + 0.4, 0.4)]
    plane = [(0, -5), (10, -5), (10, 5), (0, 5), (0, 0.4)]
    plane += antipad(2.0) + [(2.0 - 0.4, 0.4)] + antipad(5.0) + [(5.0 - 0.4, 0.4), (0, 0.4)]
    zones = [{"layer": "In1.Cu", "polygon": plane}]
    seg = [{"net": "S", "layer": "F.Cu", "start": (2.0, 0.0), "end": (5.0, 0.0)}]
    # Without a margin the samples inside both antipads drag coverage below 80 %.
    assert len(thermal_emc.check_return_path(seg, zones, end_clearance_mm=0)) == 1
    assert thermal_emc.check_return_path(seg, zones, end_clearance_mm=0.6) == []
    # Shorter than 2 x margin: not judged at all, even with no plane.
    short = [{"net": "S", "layer": "F.Cu", "start": (2.0, 0.0), "end": (3.0, 0.0)}]
    assert thermal_emc.check_return_path(short, zones, end_clearance_mm=0.6) == []


def _project_with_board(tmp_path, board_text: str):
    files = write_blank_project(tmp_path / "rp", "rp")
    tree = sch_io.parse_file(files["pcb"])
    pcb_ed.set_copper_layer_count(tree, 4)
    for node in sexpdata.loads(board_text)[1:]:
        tree.append(node)
    sch_io.write_file(files["pcb"], tree)
    state.clear_active()
    state.set_active(tmp_path / "rp", "rp")
    return files


def test_tools_on_rounded_kicad10_board(tmp_path):
    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.emc_si import emc as emc
    from kicad_claude.tools.emc_si import signal_integrity as signal_integrity
    board = _ROUNDED_BOARD.rstrip().rstrip(")") + """
 (segment (start 16 25) (end 24 25) (width 0.2) (layer "F.Cu") (net "SIG") (uuid "s1"))
 (segment (start 12 15) (end 38 15) (width 0.2) (layer "F.Cu") (net "SIG") (uuid "s2"))
 (segment (start 12 18) (end 38 18) (width 0.2) (layer "F.Cu") (net "/sheet/+18V") (uuid "s3"))
)"""
    _project_with_board(tmp_path, board)
    try:
        mcp = FastMCP("t")
        emc.register(mcp)
        signal_integrity.register(mcp)

        def call(n, **k):
            return mcp._tool_manager.get_tool(n).fn(**k)

        cov = call("analyze_ground_coverage")
        assert cov["board_area_mm2"] == pytest.approx(1200 - (4 - math.pi) * 25, rel=2e-3)
        by = {r["layer"]: r for r in cov["by_layer"]}
        assert by["B.Cu"]["area_source"] == "filled"
        assert by["In1.Cu"]["nets"] == ["GND", "GND_USB"]
        assert by["In1.Cu"]["area_source"] == "filled+outline"
        assert "F.Cu" not in by  # +5V pour is not ground

        rp = call("check_return_path_continuity")
        assert rp["segments_checked"] == 2  # the +18V rail is skipped
        assert rp["reference_rule"] == "adjacent copper layer"
        assert [tuple(f["start"]) for f in rp["findings"]] == [(16.0, 25.0)]
        assert {(z["net"], z["layer"]) for z in rp["gnd_zones"]} == {
            ("GND", "In1.Cu"), ("GND", "B.Cu"), ("GND_USB", "In1.Cu")}
    finally:
        state.clear_active()


def test_parts_on_one_heatsink_heat_each_other():
    """OP-73: DC load, nine power resistors on one sink, plus a part beside it."""
    from kicad_claude.tools.emc_si import thermal
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    thermal.register(mcp)
    parts = [{"reference": f"R{i}", "power_w": 10, "max_case_c": 100} for i in range(1, 10)]
    sink = {"r_sa_c_per_w": 0.7, "parts": {f"R{i}": 0.3 for i in range(1, 10)}}
    sink["parts"]["R9"] = 1.5
    u1 = {"reference": "U1", "power_w": 1, "r_ca_c_per_w": 40}
    res = _call(mcp, "simulate_thermal_steady_state", components=[*parts, u1], ambient_c=25,
                heatsink=sink)
    assert res["heatsink"]["power_w"] == 90 and res["heatsink"]["sink_temp_c"] == 88.0
    assert "even sink temperature" in res["heatsink"]["note"]
    got = {c["reference"]: c for c in res["components"]}
    assert got["R1"]["case_temp_c"] == 91.0 and got["R1"]["case_margin_c"] == 9.0
    assert got["R1"]["warning"] == ""                     # judged by its case, not Tj 85
    assert got["R9"]["case_temp_c"] == 103.0 and "case above its limit" in got["R9"]["warning"]
    assert got["U1"]["case_temp_c"] == 65.0 and got["U1"]["junction_temp_c"] == 66.0

    for bad, why in (({"r_sa_c_per_w": 1}, "needs"), ({"r_sa_c_per_w": 0, "parts": {"R1": 1}}, "positive"),
                     ({"r_sa_c_per_w": 1, "parts": {"R99": 1}}, "exactly once"),
                     ({"r_sa_c_per_w": 1, "parts": {"U1": 1}}, "does not apply")):
        with pytest.raises(ValueError, match=why):
            _call(mcp, "simulate_thermal_steady_state", components=[*parts, u1], heatsink=bad)

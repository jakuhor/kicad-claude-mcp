"""Schematic editing.

Strategy:
- Unit tests for geometry, sch_io, sch_editor that don't need KiCAD.
- Integration tests that build a real schematic, write it, then verify with
  kicad-cli (marked @pytest.mark.slow).
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import sch_editor as ed
from kicad_claude.adapters import kicad_prettify
from kicad_claude.adapters import sch_io
from kicad_claude.indexer import kicad_libs
from kicad_claude.templates.blank import write_blank_project, write_blank_schematic
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.tools.sch import schematic as sch_tools
from kicad_claude.utils.geometry import (
    file_to_pcb_xy,
    normalize_rotation,
    pcb_to_file_xy,
    rotate_xy,
    snap_xy,
)
from kicad_claude.utils.kicad_paths import find_kicad_cli, find_symbol_lib_dirs

FIXTURES = Path(__file__).parent / "fixtures"


# ===== Geometry ============================================================ #


def test_pcb_coords_are_kicad_native():
    """Issue 2: the PCB Y flip is gone — MCP coords are the file's own."""
    assert pcb_to_file_xy(100.0, 30.0) == (100.0, 30.0)
    assert file_to_pcb_xy(*pcb_to_file_xy(50, 70)) == (50.0, 70.0)


def test_pcb_grid_point_survives_the_transform():
    """The old flip around 297 mm (A3) knocked every grid point off-grid."""
    for y in (1.27, 25.4, 147.32):
        gx, gy = pcb_to_file_xy(0.0, y)
        assert snap_xy(gx, gy) == (0.0, y)


def test_normalize_rotation_accepts_right_angles():
    for r in (0, 90, 180, 270, 360, -90):
        normalize_rotation(r)


def test_normalize_rotation_rejects_other_angles():
    with pytest.raises(ValueError):
        normalize_rotation(45)


def test_rotate_xy_90_ccw():
    x, y = rotate_xy(1, 0, 90)
    assert math.isclose(x, 0, abs_tol=1e-9)
    assert math.isclose(y, 1, abs_tol=1e-9)


# ===== sch_io pretty-printer =============================================== #


def test_pretty_print_inline_atoms():
    import sexpdata

    node = [sexpdata.Symbol("at"), 39.37, 29.21, 0]
    assert sch_io.dumps(node).rstrip("\n") == "(at 39.37 29.21 0)"


def test_pretty_print_multiline_when_list_children():
    import sexpdata

    node = [
        sexpdata.Symbol("symbol"),
        "Foo",
        [sexpdata.Symbol("at"), 0, 0, 0],
        [sexpdata.Symbol("uuid"), "abc"],
    ]
    out = sch_io.dumps(node)
    assert "(symbol \"Foo\"\n" in out
    assert "\t(at 0 0 0)" in out
    assert "\t(uuid \"abc\")" in out


def test_pretty_print_round_trip_blank_project(tmp_path: Path):
    files = write_blank_project(tmp_path, "p")
    tree = sch_io.parse_file(files["sch"])
    out = tmp_path / "rt.kicad_sch"
    sch_io.write_file(out, tree)
    # Re-parse our own output — should give an equivalent tree.
    tree2 = sch_io.parse_file(out)
    assert sch_io.dumps(tree) == sch_io.dumps(tree2)


# ===== sch_editor on the blank template (no library lookups) =============== #


@pytest.fixture
def blank_project(tmp_path: Path):
    state.clear_active()
    files = write_blank_project(tmp_path / "demo", "demo")
    state.set_active(tmp_path / "demo", "demo")
    yield files
    state.clear_active()


def test_add_wire_then_round_trip(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 50, 50, 80, 50)
    sch_io.write_file(sch_path, tree)
    tree2 = sch_io.parse_file(sch_path)
    wires = sch_io.find_children(tree2, "wire")
    assert len(wires) == 1


def test_add_label_then_read_back(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_label(tree, "VBUS", 60, 100, "right")
    sch_io.write_file(sch_path, tree)
    tree2 = sch_io.parse_file(sch_path)
    labels = sch_io.find_children(tree2, "label")
    assert len(labels) == 1
    assert labels[0][1] == "VBUS"


def test_backup_creates_dot_backups_dir(blank_project):
    sch_path = blank_project["sch"]
    backup = ed.backup_file(sch_path)
    assert backup is not None
    assert backup.parent.name == ".backups"
    assert backup.is_file()


# ===== add_symbol with a fixture lib (no real KiCAD libs needed) =========== #


def _patched_index_with_minilib(tmp_path):
    """Build an index pointing only at our MiniLib.kicad_sym fixture."""
    sym_dir = tmp_path / "syms"
    sym_dir.mkdir()
    shutil.copy(FIXTURES / "MiniLib.kicad_sym", sym_dir / "MiniLib.kicad_sym")
    return kicad_libs.build_index(symbol_dirs=[sym_dir], footprint_dirs=[])


def test_add_symbol_via_editor(blank_project, tmp_path, monkeypatch):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)

    # Fetch lib symbol def from the fixture.
    sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
    ed.add_symbol(
        tree,
        qualified_lib_id="MiniLib:Resistor",
        reference="R1",
        value="10k",
        x_mm=100,
        y_mm=80,
        rotation=0,
        sym_def_node=sym_def,
        project_name="demo",
    )
    sch_io.write_file(sch_path, tree)

    tree2 = sch_io.parse_file(sch_path)
    s = ed.find_symbol_by_reference(tree2, "R1")
    assert s is not None
    assert ed.get_symbol_property(s, "Value") == "10k"
    # lib_symbols injected
    assert ed.find_lib_symbol_def(tree2, "MiniLib:Resistor") is not None


def test_get_pin_position_for_symbol_at_origin(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
    # Our MiniLib resistor has pin1 at local (0, 2.54) and pin2 at (0, -2.54).
    # Symbol Y is "down" in lib coords.
    ed.add_symbol(
        tree,
        qualified_lib_id="MiniLib:Resistor",
        reference="R1",
        value="10k",
        x_mm=100,
        y_mm=100,
        rotation=0,
        sym_def_node=sym_def,
        project_name="demo",
    )
    pins = ed.list_pins_for_symbol(tree, "R1")
    assert len(pins) == 2
    by_num = {p["number"]: p for p in pins}
    # In MCP coords (Y up), the lib pin at lib-y=2.54 is BELOW symbol origin
    # (KiCAD lib Y is "down"), so MCP-y < 100. Pin at lib-y=-2.54 is above.
    assert by_num["1"]["position_mm"][0] == 100.0
    assert by_num["2"]["position_mm"][0] == 100.0
    # Symmetry: pin1 and pin2 mirror around symbol y
    y1 = by_num["1"]["position_mm"][1]
    y2 = by_num["2"]["position_mm"][1]
    assert math.isclose(y1 + y2, 200.0, abs_tol=0.01)  # 2 * symbol_y_mcp


def test_remove_symbol_returns_false_when_missing(blank_project):
    tree = sch_io.parse_file(blank_project["sch"])
    assert ed.remove_symbol(tree, "DOES_NOT_EXIST") is False


def test_duplicate_reference_rejected(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
    ed.add_symbol(
        tree,
        qualified_lib_id="MiniLib:Resistor",
        reference="R1",
        value="10k",
        x_mm=100,
        y_mm=80,
        rotation=0,
        sym_def_node=sym_def,
        project_name="demo",
    )
    # Second R1 should fail — even with a fresh def.
    sym_def2 = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
    with pytest.raises(ValueError, match="already exists"):
        ed.add_symbol(
            tree,
            qualified_lib_id="MiniLib:Resistor",
            reference="R1",
            value="other",
            x_mm=120,
            y_mm=80,
            rotation=0,
            sym_def_node=sym_def2,
            project_name="demo",
        )


# ===== Tool layer (via FastMCP) ============================================ #


def _make_mcp_with_fixture_index(monkeypatch, tmp_path):
    """Patch lib_tools to expose the MiniLib fixture as the only indexed lib."""
    from mcp.server.fastmcp import FastMCP

    idx = _patched_index_with_minilib(tmp_path)
    monkeypatch.setattr(lib_tools, "load_cache", lambda: idx)
    monkeypatch.setattr(lib_tools, "_index", None)

    mcp = FastMCP("test")
    sch_tools.register(mcp)
    lib_tools.register(mcp)
    return mcp


def _call(mcp, tool_name, /, **kwargs):
    """Call a registered tool. Positional-only name, so a tool may take `name`."""
    return mcp._tool_manager.get_tool(tool_name).fn(**kwargs)


def test_add_symbol_tool_writes_schematic(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    res = _call(
        mcp,
        "add_symbol",
        lib_id="MiniLib:Resistor",
        reference="R1",
        value="10k",
        x_mm=100,
        y_mm=80,
    )
    assert res["reference"] == "R1"
    assert res["pin_count"] == 2
    # Read the schematic back to confirm persisted
    tree = sch_io.parse_file(blank_project["sch"])
    assert ed.find_symbol_by_reference(tree, "R1") is not None


def test_get_pin_position_tool(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1", value="10k", x_mm=100, y_mm=100)
    res = _call(mcp, "get_pin_position", reference="R1", pin="1")
    assert res["reference"] == "R1"
    assert res["pin"] == "1"
    # 100 mm snaps to 100.33 (79 x 1.27); pins sit on the same vertical line.
    assert res["position_mm"][0] == 100.33


def test_move_then_remove_via_tools(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1", value="10k", x_mm=100, y_mm=100)
    _call(mcp, "move_item", reference="R1", x_mm=50, y_mm=60, rotation=90)
    tree = sch_io.parse_file(blank_project["sch"])
    s = ed.find_symbol_by_reference(tree, "R1")
    at = sch_io.find_child(s, "at")
    # Native KiCAD coords, snapped to 1.27 mm: 50 -> 49.53, 60 -> 59.69.
    assert at[1] == 49.53
    assert at[2] == 59.69
    assert at[3] == 90
    # Now remove
    _call(mcp, "remove_symbol", reference="R1")
    tree = sch_io.parse_file(blank_project["sch"])
    assert ed.find_symbol_by_reference(tree, "R1") is None


# ===== Acceptance: voltage divider (slow, real KiCAD libs) ================= #


@pytest.mark.slow
def test_voltage_divider_acceptance(tmp_path):
    """End-to-end: build a 10k/1k divider between +5V and GND. kicad-cli must parse."""
    cli = find_kicad_cli()
    if not cli or not find_symbol_lib_dirs():
        pytest.skip("no kicad-cli or KiCAD symbol libs available")

    # Need a real library index (from cache if it exists, else build it).
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built; run `index_libraries` first")
    state.clear_active()
    lib_tools._index = cached  # warm tool memo

    files = write_blank_project(tmp_path / "divider", "divider")
    state.set_active(tmp_path / "divider", "divider")

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("test")
    sch_tools.register(mcp)
    lib_tools.register(mcp)

    # Layout: vertical strip at x=100, +5V at top (y=160), GND at bottom (y=40).
    _call(mcp, "add_power_symbol", net="+5V", x_mm=100, y_mm=160)
    _call(mcp, "add_symbol", lib_id="Device:R", reference="R1", value="10k",
          x_mm=100, y_mm=130)
    _call(mcp, "add_symbol", lib_id="Device:R", reference="R2", value="1k",
          x_mm=100, y_mm=80)
    _call(mcp, "add_power_symbol", net="GND", x_mm=100, y_mm=40)

    # Wire R1 between +5V and the mid-node
    _call(mcp, "add_wire", x1_mm=100, y1_mm=160, x2_mm=100, y2_mm=140)  # +5V → R1.top
    _call(mcp, "add_wire", x1_mm=100, y1_mm=120, x2_mm=100, y2_mm=90)   # R1.bot → R2.top
    _call(mcp, "add_wire", x1_mm=100, y1_mm=70, x2_mm=100, y2_mm=40)    # R2.bot → GND

    sch_path = files["sch"]
    state.clear_active()

    # kicad-cli must parse the file (returncode 0). ERC violations are OK.
    r = subprocess.run(
        [str(cli), "sch", "erc", str(sch_path)],
        capture_output=True, text=True, timeout=60,
        cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# ===== Issue 1 — control characters in string literals ===================== #


def test_escape_control_characters():
    r"""`sexpdata` decodes \n on read; a naive dump would write a raw newline.

    A TAB stays raw — that is what KiCAD itself writes.
    """
    node = [sch_io.sym("text"), "TODO:\n+ USB PD\t- \"EMI\"\\filter\r"]
    out = sch_io.dumps(node).rstrip("\n")  # dumps ends with KiCAD's own newline
    assert "\n" not in out[out.index('"'):]  # no raw newline inside the literal
    assert out == '(text "TODO:\\n+ USB PD\t- \\"EMI\\"\\\\filter\\r")'


def test_multiline_text_round_trip(tmp_path: Path):
    files = write_blank_project(tmp_path, "p")
    tree = sch_io.parse_file(files["sch"])
    original = 'line1\nline2\twith "quotes" and \\ backslash'
    tree.append([sch_io.sym("text"), original, [sch_io.sym("uuid"), "u1"]])
    sch_io.write_file(files["sch"], tree)

    tree2 = sch_io.parse_file(files["sch"])
    texts = sch_io.find_children(tree2, "text")
    assert len(texts) == 1
    assert texts[0][1] == original


@pytest.mark.slow
def test_multiline_text_still_loads_in_kicad_cli(tmp_path: Path):
    """Regression for the blocker: a re-written sheet with \n must still load."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    files = write_blank_project(tmp_path / "mt", "mt")
    tree = sch_io.parse_file(files["sch"])
    tree.append([
        sch_io.sym("text"),
        "TODO:\n+ USB PD\n- EMI filter design",
        [sch_io.sym("at"), 100.0, 100.0, 0],
        [sch_io.sym("effects"), [sch_io.sym("font"), [sch_io.sym("size"), 1.27, 1.27]]],
        [sch_io.sym("uuid"), "00000000-0000-0000-0000-000000000001"],
    ])
    sch_io.write_file(files["sch"], tree)

    r = subprocess.run(
        [str(cli), "sch", "erc", str(files["sch"])],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# ===== Issue 5 — #PWR references unique across the hierarchy =============== #


def test_hierarchy_sch_paths_walks_subsheets(tmp_path: Path):
    files = write_blank_project(tmp_path / "h", "h")
    root = files["sch"]
    child = root.parent / "child.kicad_sch"
    write_blank_schematic(child)

    tree = sch_io.parse_file(root)
    ed.add_sheet_node(tree, sheet_name="child", sheet_filename="child.kicad_sch",
                      x_mm=50, y_mm=150, width_mm=30, height_mm=20,
                      project_name="h")
    sch_io.write_file(root, tree)

    paths = ed.hierarchy_sch_paths(root)
    assert [p.name for p in paths] == ["h.kicad_sch", "child.kicad_sch"]


def test_next_power_reference_skips_numbers_used_on_other_sheets(tmp_path, monkeypatch):
    idx = _patched_index_with_minilib(tmp_path)
    monkeypatch.setattr(lib_tools, "_index", idx)

    state.clear_active()
    files = write_blank_project(tmp_path / "h2", "h2")
    root = files["sch"]
    child = root.parent / "child.kicad_sch"
    write_blank_schematic(child)
    state.set_active(tmp_path / "h2", "h2")
    try:
        # Child sheet already owns #PWR0001.
        child_tree = sch_io.parse_file(child)
        sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
        ed.add_symbol(
            child_tree, qualified_lib_id="MiniLib:Resistor", reference="#PWR0001",
            value="GND", x_mm=50, y_mm=50, rotation=0, sym_def_node=sym_def,
            project_name="h2", instance_path="/",
        )
        sch_io.write_file(child, child_tree)

        root_tree = sch_io.parse_file(root)
        ed.add_sheet_node(root_tree, sheet_name="child", sheet_filename="child.kicad_sch",
                          x_mm=50, y_mm=150, width_mm=30, height_mm=20,
                          project_name="h2")
        sch_io.write_file(root, root_tree)

        assert sch_tools._next_virtual_reference(sch_io.parse_file(root)) == "#PWR0002"
    finally:
        state.clear_active()


# ===== Issue 2 — native coordinates and grid snapping ===================== #


def test_sch_to_file_xy_is_identity():
    from kicad_claude.utils.geometry import file_to_sch_xy, sch_to_file_xy

    assert sch_to_file_xy(228.6, 147.32) == (228.6, 147.32)
    assert file_to_sch_xy(*sch_to_file_xy(10, 20)) == (10.0, 20.0)


def test_snap_mm_rounds_to_grid():
    from kicad_claude.utils.geometry import snap_mm, snap_xy

    assert snap_mm(147.32) == 147.32           # already on grid (116 x 1.27)
    assert snap_mm(147.5) == 147.32
    assert snap_mm(0) == 0
    assert snap_xy(100.0, 149.68) == (100.33, 149.86)


def test_snap_mm_rejects_non_positive_grid():
    from kicad_claude.utils.geometry import snap_mm

    with pytest.raises(ValueError):
        snap_mm(10.0, grid_mm=0)


def test_placement_lands_on_grid_and_keeps_y_down(blank_project, tmp_path, monkeypatch):
    """Issue 2: a grid-aligned input must stay grid-aligned in the file."""
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=228.6, y_mm=147.32)
    tree = sch_io.parse_file(blank_project["sch"])
    at = sch_io.find_child(ed.find_symbol_by_reference(tree, "R1"), "at")
    # Y is written as given — no page-height flip — and both are grid multiples.
    assert (at[1], at[2]) == (228.6, 147.32)
    for value in (at[1], at[2]):
        assert math.isclose(value / 1.27, round(value / 1.27), abs_tol=1e-6)


def test_snap_to_grid_false_keeps_exact_position(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.0, y_mm=100.0, snap_to_grid=False)
    tree = sch_io.parse_file(blank_project["sch"])
    at = sch_io.find_child(ed.find_symbol_by_reference(tree, "R1"), "at")
    assert (at[1], at[2]) == (100.0, 100.0)


def test_add_wire_snaps_both_endpoints(blank_project):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("t")
    sch_tools.register(mcp)
    res = mcp._tool_manager.get_tool("add_wire").fn(
        x1_mm=100.0, y1_mm=50.0, x2_mm=130.0, y2_mm=50.0
    )
    assert res["from_mm"] == [100.33, 49.53]
    assert res["to_mm"] == [129.54, 49.53]
    tree = sch_io.parse_file(blank_project["sch"])
    pts = sch_io.find_child(sch_io.find_children(tree, "wire")[0], "pts")
    assert [pts[1][1], pts[1][2]] == [100.33, 49.53]


# ===== Issue 6 — deletion primitives ====================================== #


def _mcp_with_sch_tools():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("t")
    sch_tools.register(mcp)
    return mcp


def test_remove_wire_matches_either_endpoint_order(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 50, 50, 80, 50)
    sch_io.write_file(sch_path, tree)

    mcp = _mcp_with_sch_tools()
    res = mcp._tool_manager.get_tool("remove_item").fn(kind="wire",
        x1_mm=80, y1_mm=50, x2_mm=50, y2_mm=50, snap_to_grid=False
    )
    assert res["removed"] == "wire"
    tree2 = sch_io.parse_file(sch_path)
    assert sch_io.find_children(tree2, "wire") == []


def test_remove_wire_missing_raises(blank_project):
    mcp = _mcp_with_sch_tools()
    with pytest.raises(KeyError):
        mcp._tool_manager.get_tool("remove_item").fn(kind="wire",
            x1_mm=1, y1_mm=1, x2_mm=2, y2_mm=2, snap_to_grid=False
        )


def test_add_junction_is_idempotent(blank_project):
    mcp = _mcp_with_sch_tools()
    first = mcp._tool_manager.get_tool("add_junction").fn(x_mm=100.33, y_mm=50.8)
    second = mcp._tool_manager.get_tool("add_junction").fn(x_mm=100.33, y_mm=50.8)
    assert first["created"] is True
    assert second["created"] is False
    tree = sch_io.parse_file(blank_project["sch"])
    assert len(sch_io.find_children(tree, "junction")) == 1

    removed = mcp._tool_manager.get_tool("remove_item").fn(kind="junction", x_mm=100.33, y_mm=50.8)
    assert removed["removed"] == "junction"
    tree = sch_io.parse_file(blank_project["sch"])
    assert sch_io.find_children(tree, "junction") == []


def test_remove_items_in_box_keeps_crossing_wire(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 50, 50, 60, 50)       # fully inside
    ed.add_wire(tree, 50, 60, 200, 60)      # crosses the right edge
    ed.add_junction(tree, 55, 50)           # inside
    ed.add_label(tree, "VBUS", 300, 300)    # far outside
    sch_io.write_file(sch_path, tree)

    mcp = _mcp_with_sch_tools()
    res = mcp._tool_manager.get_tool("remove_items_in_box").fn(
        x1_mm=40, y1_mm=40, x2_mm=100, y2_mm=100
    )
    assert res["removed"] == {"wire": 1, "junction": 1}
    tree2 = sch_io.parse_file(sch_path)
    assert len(sch_io.find_children(tree2, "wire")) == 1
    assert len(sch_io.find_children(tree2, "label")) == 1


def test_remove_items_in_box_clips_or_removes_crossing_wires(blank_project):
    """OP-52: `crossing="clip"` cuts a crossing wire at the box edge (one
    passing right through becomes two); `"remove"` drops it whole."""
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 50, 60, 200, 60)      # crosses the right edge
    ed.add_wire(tree, 20, 70, 200, 70)      # passes right through
    sch_io.write_file(sch_path, tree)
    tool = _mcp_with_sch_tools()._tool_manager.get_tool("remove_items_in_box").fn
    res = tool(x1_mm=40, y1_mm=40, x2_mm=100, y2_mm=100, crossing="clip")
    assert res["removed"] == {"wire_clipped": 2}
    segs = sorted(tuple(map(tuple, ed.node_points(w)))
                  for w in sch_io.find_children(sch_io.parse_file(sch_path), "wire"))
    assert segs == [((20.0, 70.0), (40.0, 70.0)), ((100.0, 60.0), (200.0, 60.0)),
                    ((100.0, 70.0), (200.0, 70.0))]
    res = tool(x1_mm=90, y1_mm=50, x2_mm=150, y2_mm=80, crossing="remove")
    assert res["removed"] == {"wire": 2}
    assert len(sch_io.find_children(sch_io.parse_file(sch_path), "wire")) == 1


def test_remove_items_in_box_rejects_unknown_kind(blank_project):
    mcp = _mcp_with_sch_tools()
    with pytest.raises(ValueError, match="unknown kinds"):
        mcp._tool_manager.get_tool("remove_items_in_box").fn(
            x1_mm=0, y1_mm=0, x2_mm=10, y2_mm=10, kinds=["footprint"]
        )


def test_remove_items_in_box_skips_symbols_by_default(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=50.8, y_mm=50.8)
    _call(mcp, "remove_items_in_box", x1_mm=0, y1_mm=0, x2_mm=100, y2_mm=100)
    tree = sch_io.parse_file(blank_project["sch"])
    assert ed.find_symbol_by_reference(tree, "R1") is not None

    _call(mcp, "remove_items_in_box", x1_mm=0, y1_mm=0, x2_mm=100, y2_mm=100,
          kinds=["symbol"])
    tree = sch_io.parse_file(blank_project["sch"])
    assert ed.find_symbol_by_reference(tree, "R1") is None


def test_remove_symbol_cleans_dangling_stubs_only(blank_project, tmp_path, monkeypatch):
    """Issue 6: stubs on the removed pins go; a wire still reaching R2 stays."""
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R2",
          value="1k", x_mm=100.33, y_mm=120.65)

    tree = sch_io.parse_file(blank_project["sch"])
    r1_pins = {p["number"]: p["position_mm"] for p in ed.list_pins_for_symbol(tree, "R1")}
    r2_pins = {p["number"]: p["position_mm"] for p in ed.list_pins_for_symbol(tree, "R2")}
    top = r1_pins["1"] if r1_pins["1"][1] < r1_pins["2"][1] else r1_pins["2"]
    bottom = r1_pins["2"] if r1_pins["1"][1] < r1_pins["2"][1] else r1_pins["1"]
    r2_top = r2_pins["1"] if r2_pins["1"][1] < r2_pins["2"][1] else r2_pins["2"]

    # Stub above R1 (connects to nothing) and a wire from R1's bottom pin to R2.
    _call(mcp, "add_wire", x1_mm=top[0], y1_mm=top[1],
          x2_mm=top[0], y2_mm=top[1] - 5.08, snap_to_grid=False)
    _call(mcp, "add_wire", x1_mm=bottom[0], y1_mm=bottom[1],
          x2_mm=r2_top[0], y2_mm=r2_top[1], snap_to_grid=False)
    _call(mcp, "add_no_connect", reference="R1", pin="1")

    res = _call(mcp, "remove_symbol", reference="R1", remove_connected_wires=True)
    assert res["removed_wires"] == 1       # the dangling stub only
    assert res["removed_no_connects"] == 1

    tree = sch_io.parse_file(blank_project["sch"])
    wires = sch_io.find_children(tree, "wire")
    assert len(wires) == 1                 # the R1-R2 wire survives (still on R2)
    assert sch_io.find_children(tree, "no_connect") == []
    assert ed.find_symbol_by_reference(tree, "R1") is None


def test_remove_symbol_leaves_wires_when_not_asked(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    tree = sch_io.parse_file(blank_project["sch"])
    pin = ed.list_pins_for_symbol(tree, "R1")[0]["position_mm"]
    _call(mcp, "add_wire", x1_mm=pin[0], y1_mm=pin[1],
          x2_mm=pin[0] + 10.16, y2_mm=pin[1], snap_to_grid=False)

    res = _call(mcp, "remove_symbol", reference="R1")
    assert res["removed_wires"] == 0
    tree = sch_io.parse_file(blank_project["sch"])
    assert len(sch_io.find_children(tree, "wire")) == 1


@pytest.mark.slow
def test_deletion_round_trip_still_loads(tmp_path, monkeypatch):
    """A sheet edited by the deletion tools must still load in kicad-cli."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    state.clear_active()
    files = write_blank_project(tmp_path / "del", "del")
    state.set_active(tmp_path / "del", "del")
    try:
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        _call(mcp, "add_wire", x1_mm=50.8, y1_mm=50.8, x2_mm=76.2, y2_mm=50.8)
        _call(mcp, "add_junction", x_mm=63.5, y_mm=50.8)
        _call(mcp, "remove_item", kind="junction", x_mm=63.5, y_mm=50.8)
        _call(mcp, "remove_item", kind="wire", x1_mm=50.8, y1_mm=50.8, x2_mm=76.2, y2_mm=50.8)
        _call(mcp, "remove_symbol", reference="R1", remove_connected_wires=True)
        sch_path = files["sch"]
    finally:
        state.clear_active()

    r = subprocess.run(
        [str(cli), "sch", "erc", str(sch_path)],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# ===== Issue 8 — output matches KiCAD 10's own formatting ================== #

KICAD10_FIXTURE = FIXTURES / "kicad10_ecc83-pp_v2.kicad_sch"


def test_dump_of_kicad_written_file_is_byte_identical():
    """parse -> dump of a file KiCAD 10 wrote must reproduce it exactly."""
    original = KICAD10_FIXTURE.read_text(encoding="utf-8")
    tree = sch_io.parse_file(KICAD10_FIXTURE)
    assert sch_io.dumps(tree) == original


def test_write_file_of_kicad_written_file_changes_nothing(tmp_path: Path):
    """The same, through write_file — a no-op edit must leave the file alone."""
    target = tmp_path / "copy.kicad_sch"
    target.write_bytes(KICAD10_FIXTURE.read_bytes())
    before = target.read_text(encoding="utf-8")
    sch_io.write_file(target, sch_io.parse_file(target))
    assert target.read_text(encoding="utf-8") == before


def test_pts_points_are_packed_and_wrapped():
    pts = [sch_io.sym("pts")] + [
        [sch_io.sym("xy"), float(i), 0.0] for i in range(12)
    ]
    out = sch_io.dumps([sch_io.sym("polyline"), pts])
    point_lines = [ln for ln in out.splitlines() if ln.lstrip("\t").startswith("(xy ")]
    assert 1 < len(point_lines) < 40  # packed, and wrapped more than once

    # A line only ends because the next point would start at or past column 99,
    # so every line but the last must already have reached it.
    limit = kicad_prettify.XY_SPECIAL_CASE_COLUMN_LIMIT
    assert all(len(ln) >= limit for ln in point_lines[:-1])


def test_data_chunks_are_one_per_line():
    node = [sch_io.sym("data"), "A" * 76, "B" * 76, "C" * 4]
    lines = sch_io.dumps(node).splitlines()
    assert lines[0] == '(data "' + "A" * 76 + '"'
    assert lines[1] == "\t" + '"' + "B" * 76 + '"'
    assert lines[2] == "\t" + '"' + "C" * 4 + '"'   # short chunk still alone
    assert lines[3] == ")"


def test_sheet_fill_alpha_uses_format_double2str():
    """KiCAD 10 prints a sheet fill's alpha with `FormatDouble2Str`, like any
    other double — `(color 0 0 0 0)`, not the `%.4f` of KiCAD 8/9."""
    sheet = [
        sch_io.sym("sheet"),
        [sch_io.sym("at"), 0, 0],
        [sch_io.sym("fill"), [sch_io.sym("color"), 0, 0, 0, 0.0]],
    ]
    assert "(color 0 0 0 0)" in sch_io.dumps(sheet)
    junction = [sch_io.sym("junction"), [sch_io.sym("color"), 0, 0, 0, 0.5]]
    assert "(color 0 0 0 0.5)" in sch_io.dumps(junction)


def test_float_uses_kicad10_precision():
    """KiCAD 10 prints `{:.10g}` — 10 significant digits, no exponent here."""
    node = [sch_io.sym("at"), 59.209102362204725, 270]
    assert sch_io.dumps(node).rstrip("\n") == "(at 59.20910236 270)"


def test_small_float_avoids_exponent():
    """Below 0.0001 KiCAD switches to `{:.10f}`, trailing zeros trimmed."""
    node = [sch_io.sym("at"), 0.00001, 0]
    assert sch_io.dumps(node).rstrip("\n") == "(at 0.00001 0)"


def test_negative_zero_keeps_its_sign():
    """`{:.10g}` of -0.0 is `-0`, which is what KiCAD writes in `(xyz ...)`."""
    node = [sch_io.sym("xyz"), 0.0, -0.0, -0.0]
    assert sch_io.dumps(node).rstrip("\n") == "(xyz 0 -0 -0)"


# --------------------------------------------------------------------------- #
# KiCAD `{brace}` escapes and `(property private ...)`
# --------------------------------------------------------------------------- #


class TestBraceEscapes:
    """`utils/kicad_strings.py` — KiCAD's own name codec."""

    def test_unescape_known_sequences(self):
        from kicad_claude.utils.kicad_strings import unescape_braces

        assert unescape_braces("VBUS{slash}5V") == "VBUS/5V"
        assert unescape_braces("A{dblquote}B") == 'A"B'
        assert unescape_braces("{lt}x{gt}") == "<x>"
        assert unescape_braces("a{space}b") == "a b"

    def test_unescape_leaves_unknown_sequence_alone(self):
        from kicad_claude.utils.kicad_strings import unescape_braces

        assert unescape_braces("NET{foo}1") == "NET{foo}1"

    def test_unescape_is_a_noop_without_braces(self):
        from kicad_claude.utils.kicad_strings import unescape_braces

        assert unescape_braces("VBUS_5V") == "VBUS_5V"

    def test_escape_round_trips(self):
        from kicad_claude.utils.kicad_strings import escape_braces, unescape_braces

        for raw in ["VBUS/5V", 'A"B', "<x>", "a b", "p{q}", "a|b:c", "tab\there"]:
            assert unescape_braces(escape_braces(raw)) == raw

    def test_escape_handles_literal_brace_first(self):
        from kicad_claude.utils.kicad_strings import escape_braces

        # A literal `{` must not be left to look like the start of a sequence.
        assert escape_braces("{slash}") == "{brace}slash}"

    def test_normalize_matches_both_spellings(self):
        from kicad_claude.utils.kicad_strings import normalize_name

        assert normalize_name("VBUS{slash}5V") == normalize_name("VBUS/5V")


class TestPropertyPrivateOffset:
    """KiCAD 9+ may write `(property private "Name" "Value" ...)`."""

    @staticmethod
    def _symbol(private: bool) -> list:
        head = [sexpdata.Symbol("property")]
        if private:
            head.append(sexpdata.Symbol("private"))
        return [
            sexpdata.Symbol("symbol"),
            [sexpdata.Symbol("lib_id"), "Device:R"],
            head + ["Reference", "R1", [sexpdata.Symbol("at"), 0, 0, 0]],
            [sexpdata.Symbol("property"), "Value", "10k"],
        ]

    def test_property_name_index(self):
        plain = [sexpdata.Symbol("property"), "Reference", "R1"]
        private = [sexpdata.Symbol("property"), sexpdata.Symbol("private"), "Reference", "R1"]
        assert sch_io.property_name_index(plain) == 1
        assert sch_io.property_name_index(private) == 2

    @pytest.mark.parametrize("private", [False, True])
    def test_get_property(self, private):
        node = self._symbol(private)
        assert sch_io.get_property(node, "Reference") == "R1"
        assert sch_io.get_property(node, "Value") == "10k"
        assert sch_io.get_property(node, "Nope") is None

    @pytest.mark.parametrize("private", [False, True])
    def test_get_properties_lowercases_keys(self, private):
        props = sch_io.get_properties(self._symbol(private))
        assert props["reference"] == "R1"
        assert props["value"] == "10k"

    @pytest.mark.parametrize("private", [False, True])
    def test_set_symbol_property_writes_the_value_slot(self, private):
        node = self._symbol(private)
        ed.set_symbol_property(node, "Reference", "R7")
        assert sch_io.get_property(node, "Reference") == "R7"
        # The `private` token itself must survive.
        prop = sch_io.find_children(node, "property")[0]
        assert sch_io.is_symbol(prop[1], "private") is private

    @pytest.mark.parametrize("private", [False, True])
    def test_find_symbol_by_reference(self, private):
        tree = [sexpdata.Symbol("kicad_sch"), self._symbol(private)]
        assert ed.find_symbol_by_reference(tree, "R1") is not None
        assert ed.find_symbol_by_reference(tree, "R9") is None

    def test_find_symbol_by_reference_matches_escaped_form(self):
        node = [
            sexpdata.Symbol("symbol"),
            [sexpdata.Symbol("lib_id"), "Device:R"],
            [sexpdata.Symbol("property"), "Reference", "R{slash}1"],
        ]
        tree = [sexpdata.Symbol("kicad_sch"), node]
        assert ed.find_symbol_by_reference(tree, "R/1") is node
        assert ed.find_symbol_by_reference(tree, "R{slash}1") is node


class TestHasFlag:
    """Three spellings of a boolean flag across KiCAD versions."""

    def test_bare_token(self):
        node = [sexpdata.Symbol("pin"), sexpdata.Symbol("hide")]
        assert sch_io.has_flag(node, "hide") is True

    def test_boolean_yes(self):
        node = [sexpdata.Symbol("pin"), [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")]]
        assert sch_io.has_flag(node, "hide") is True

    def test_boolean_no(self):
        node = [sexpdata.Symbol("pin"), [sexpdata.Symbol("hide"), sexpdata.Symbol("no")]]
        assert sch_io.has_flag(node, "hide") is False

    def test_absent(self):
        node = [sexpdata.Symbol("pin"), [sexpdata.Symbol("at"), 0, 0]]
        assert sch_io.has_flag(node, "hide") is False


class TestFindDeep:
    def test_finds_nested_nodes_outermost_first(self):
        tree = sexpdata.loads("(a (b 1) (c (b 2) (d (b 3))))")
        found = sch_io.find_deep(tree, "b")
        assert [n[1] for n in found] == [1, 2, 3]

    def test_returns_empty_for_missing_head(self):
        assert sch_io.find_deep(sexpdata.loads("(a (b 1))"), "zz") == []

    def test_tolerates_an_atom(self):
        assert sch_io.find_deep(sexpdata.Symbol("a"), "b") == []


class TestParseFileErrors:
    """`parse_file` must name the file it could not read."""

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.kicad_sch"
        p.write_text("", encoding="utf-8")
        with pytest.raises(ValueError, match="empty"):
            sch_io.parse_file(p)

    def test_truncated_file(self, tmp_path):
        p = tmp_path / "trunc.kicad_sch"
        p.write_text("(kicad_sch (version 20260306) (symbol", encoding="utf-8")
        with pytest.raises(ValueError, match="well-formed"):
            sch_io.parse_file(p)

    def test_good_file_still_parses(self, tmp_path):
        p = tmp_path / "ok.kicad_sch"
        p.write_text("(kicad_sch (version 20260306))", encoding="utf-8")
        assert sch_io.head_of(sch_io.parse_file(p)) == "kicad_sch"


class TestLineEndingsPreserved:
    """Issue 8: a write must not flip the whole file's line endings."""

    FIXTURE = FIXTURES / "kicad10_ecc83-pp_v2.kicad_sch"

    def _rewrite(self, tmp_path, raw: bytes) -> bytes:
        target = tmp_path / "sheet.kicad_sch"
        target.write_bytes(raw)
        sch_io.write_file(target, sch_io.parse_file(target))
        return target.read_bytes()

    def test_lf_file_stays_lf(self, tmp_path):
        raw = self.FIXTURE.read_bytes().replace(b"\r\n", b"\n")
        out = self._rewrite(tmp_path, raw)
        assert out == raw
        assert b"\r\n" not in out

    def test_crlf_file_stays_crlf(self, tmp_path):
        raw = self.FIXTURE.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        out = self._rewrite(tmp_path, raw)
        assert out == raw
        assert out.count(b"\r\n") == out.count(b"\n")

    def test_detect_newline_on_a_missing_file_is_the_platform_default(self, tmp_path):
        assert sch_io.detect_newline(tmp_path / "nope.kicad_sch") == os.linesep

    def test_mixed_endings_take_the_majority(self, tmp_path):
        p = tmp_path / "mixed.kicad_sch"
        p.write_bytes(b"(a\r\n(b 1)\r\n(c 2)\n)\r\n")
        assert sch_io.detect_newline(p) == "\r\n"


# --------------------------------------------------------------------------- #
# Point 3 — symbol properties and flags
# --------------------------------------------------------------------------- #


def _sheet_with_r1(sch_path: Path) -> list:
    """Place R1 on a blank sheet and return the re-parsed tree."""
    tree = sch_io.parse_file(sch_path)
    sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
    ed.add_symbol(
        tree, qualified_lib_id="MiniLib:Resistor", reference="R1", value="10k",
        x_mm=100, y_mm=80, rotation=0, sym_def_node=sym_def, project_name="demo",
    )
    sch_io.write_file(sch_path, tree)
    return sch_io.parse_file(sch_path)


class TestSymbolProperties:
    def test_add_property_then_read_it_back(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        ed.add_symbol_property(s, "MPN", "RC0603FR-0710KL")
        sch_io.write_file(blank_project["sch"], tree)

        again = sch_io.parse_file(blank_project["sch"])
        s2 = ed.find_symbol_by_reference(again, "R1")
        assert ed.get_symbol_property(s2, "MPN") == "RC0603FR-0710KL"

    def test_added_property_is_hidden_and_placed_like_value(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        node = ed.add_symbol_property(s, "LCSC", "C25804")
        assert sch_io.has_flag(sch_io.find_child(node, "effects"), "hide") is True

        value_at = sch_io.find_child(
            [p for p in sch_io.find_children(s, "property")
             if p[sch_io.property_name_index(p)] == "Value"][0], "at")
        assert sch_io.find_child(node, "at")[1:3] == value_at[1:3]

    def test_add_duplicate_property_rejected(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        with pytest.raises(ValueError, match="already exists"):
            ed.add_symbol_property(s, "Value", "22k")

    def test_remove_property(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        ed.add_symbol_property(s, "MPN", "X")
        assert ed.remove_symbol_property(s, "MPN") is True
        assert ed.get_symbol_property(s, "MPN") is None
        assert ed.remove_symbol_property(s, "MPN") is False

    def test_set_property_keeps_the_rest_of_the_node(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        prop = [p for p in sch_io.find_children(s, "property")
                if p[sch_io.property_name_index(p)] == "Value"][0]
        before = len(prop)
        ed.set_symbol_property(s, "Value", "22k")
        assert ed.get_symbol_property(s, "Value") == "22k"
        assert len(prop) == before  # (at ...) and (effects ...) untouched


class TestSymbolFlags:
    def test_blank_symbol_flags_match_kicad_defaults(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        assert ed.get_symbol_flag(s, "dnp") is False
        assert ed.get_symbol_flag(s, "in_bom") is True
        assert ed.get_symbol_flag(s, "on_board") is True

    def test_set_dnp_round_trips(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        ed.set_symbol_flag(s, "dnp", True)
        sch_io.write_file(blank_project["sch"], tree)

        again = sch_io.parse_file(blank_project["sch"])
        s2 = ed.find_symbol_by_reference(again, "R1")
        assert ed.get_symbol_flag(s2, "dnp") is True
        ed.set_symbol_flag(s2, "dnp", False)
        assert ed.get_symbol_flag(s2, "dnp") is False

    def test_missing_flag_node_is_inserted_before_uuid(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        assert sch_io.find_child(s, "dnp") is not None
        s.remove(sch_io.find_child(s, "dnp"))
        assert sch_io.find_child(s, "dnp") is None

        ed.set_symbol_flag(s, "dnp", True)
        heads = [sch_io.head_of(c) for c in s]
        assert heads.index("dnp") < heads.index("uuid")

    def test_unknown_flag_rejected(self, blank_project):
        tree = _sheet_with_r1(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        with pytest.raises(ValueError, match="unknown symbol flag"):
            ed.set_symbol_flag(s, "not_a_flag", True)


class TestSymbolPropertyTools:
    """The MCP tool layer for point 3."""

    def test_set_property_tool_writes_and_reports_previous(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100, y_mm=80)
        res = _call(mcp, "set_symbol_property", reference="R1",
                    name="Value", value="22k")
        assert res["previous"] == "10k"
        assert res["created"] is False

        props = _call(mcp, "get_symbol_properties", reference="R1")
        assert props["properties"]["Value"] == "22k"

    def test_set_property_needs_create_for_a_new_field(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100, y_mm=80)
        with pytest.raises(KeyError, match="create=True"):
            _call(mcp, "set_symbol_property", reference="R1", name="MPN", value="X")

        res = _call(mcp, "set_symbol_property", reference="R1", name="MPN",
                    value="RC0603FR-0710KL", create=True)
        assert res["created"] is True
        props = _call(mcp, "get_symbol_properties", reference="R1")
        assert props["properties"]["MPN"] == "RC0603FR-0710KL"

    def test_reference_rename_refused(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100, y_mm=80)
        with pytest.raises(ValueError, match="annotate_schematic"):
            _call(mcp, "set_symbol_property", reference="R1",
                  name="Reference", value="R9")

    def test_mandatory_field_cannot_be_removed(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100, y_mm=80)
        with pytest.raises(ValueError, match="mandatory"):
            _call(mcp, "remove_symbol_property", reference="R1", name="Value")

    def test_flag_tools_round_trip(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100, y_mm=80)
        assert _call(mcp, "set_symbol_flags", reference="R1", dnp=True)["previous"]["dnp"] is False
        assert _call(mcp, "get_symbol_properties", reference="R1")["flags"]["dnp"] is True
        assert _call(mcp, "set_symbol_flags", reference="R1", in_bom=False)["flags"]["in_bom"] is False
        flags = _call(mcp, "get_symbol_properties", reference="R1")["flags"]
        assert flags["in_bom"] is False
        assert flags["on_board"] is True

    def test_unknown_reference_raises(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(KeyError, match="R99"):
            _call(mcp, "set_symbol_flags", reference="R99", dnp=True)


@pytest.mark.slow
def test_property_and_dnp_edits_still_pass_erc(tmp_path, monkeypatch):
    """Point 3 writes must leave the sheet loadable and ERC-clean."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    state.clear_active()
    files = write_blank_project(tmp_path / "prop", "prop")
    state.set_active(tmp_path / "prop", "prop")
    try:
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        _call(mcp, "set_symbol_property", reference="R1", name="Value", value="22k")
        _call(mcp, "set_symbol_property", reference="R1", name="MPN",
              value="RC0603FR-0722KL", create=True)
        _call(mcp, "set_symbol_flags", reference="R1", dnp=True)
        _call(mcp, "set_symbol_flags", reference="R1", in_bom=False)
        sch_path = files["sch"]
    finally:
        state.clear_active()

    r = subprocess.run(
        [str(cli), "sch", "erc", str(sch_path)],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# --------------------------------------------------------------------------- #
# Point 5 — text notes, label renaming, generic moves
# --------------------------------------------------------------------------- #


class TestTextNotes:
    def test_add_then_list(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        res = _call(mcp, "add_text", x_mm=50.8, y_mm=50.8, text="TODO: EMI filter")
        assert res["uuid"]
        items = _call(mcp, "list_texts")
        assert [i["text"] for i in items] == ["TODO: EMI filter"]
        assert items[0]["position_mm"] == [50.8, 50.8]

    def test_multiline_text_survives_a_round_trip(
        self, blank_project, tmp_path, monkeypatch
    ):
        """Issue 1 failure mode: a raw newline makes KiCAD refuse the file."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        body = "TODO:\n+ USB PD\n- EMI filter"
        _call(mcp, "add_text", x_mm=50.8, y_mm=50.8, text=body)

        raw = Path(blank_project["sch"]).read_text(encoding="utf-8")
        assert "\\n" in raw  # escaped on disk
        assert _call(mcp, "list_texts")[0]["text"] == body

    def test_set_text(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        u = _call(mcp, "add_text", x_mm=50.8, y_mm=50.8, text="old")["uuid"]
        res = _call(mcp, "set_text", uuid=u, text="new")
        assert res["previous"] == "old"
        assert _call(mcp, "list_texts")[0]["text"] == "new"

    def test_remove_text(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        u = _call(mcp, "add_text", x_mm=50.8, y_mm=50.8, text="gone")["uuid"]
        assert _call(mcp, "remove_item", uuid=u)["removed_text"] == "gone"
        assert _call(mcp, "list_texts") == []

    def test_unknown_uuid_raises(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(KeyError, match="no text item"):
            _call(mcp, "set_text", uuid="nope", text="x")

    def test_set_text_refuses_a_non_text_item(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_junction", x_mm=50.8, y_mm=50.8)
        tree = sch_io.parse_file(blank_project["sch"])
        j = [n for n in tree[1:] if sch_io.is_call(n, "junction")][0]
        with pytest.raises(KeyError, match="no text item"):
            _call(mcp, "set_text", uuid=ed.get_uuid(j), text="x")


class TestRenameLabel:
    def test_renames_label_and_hierarchical_label_together(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_label(tree, "+6V", 50.8, 50.8)
        ed.add_hierarchical_label(tree, net_name="+6V", x_mm=63.5, y_mm=50.8)
        counts = ed.rename_label_in_tree(tree, "+6V", "+5V")
        assert counts["label"] == 1
        assert counts["hierarchical_label"] == 1
        labels = [n[1] for n in tree[1:] if sch_io.head_of(n) == "label"]
        assert labels == ["+5V"]

    def test_leaves_other_names_alone(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_label(tree, "+6V", 50.8, 50.8)
        ed.add_label(tree, "GND", 63.5, 50.8)
        ed.rename_label_in_tree(tree, "+6V", "+5V")
        names = sorted(n[1] for n in tree[1:] if sch_io.head_of(n) == "label")
        assert names == ["+5V", "GND"]

    def test_matches_the_escaped_spelling(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_label(tree, "VBUS{slash}5V", 50.8, 50.8)
        counts = ed.rename_label_in_tree(tree, "VBUS/5V", "VBUS_5V")
        assert counts["label"] == 1

    def test_tool_reports_nothing_found(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(KeyError, match="no label named"):
            _call(mcp, "rename_label", old_name="NOPE", new_name="X")

    def test_tool_renames_on_the_active_sheet(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_label", net="+6V", x_mm=50.8, y_mm=50.8)
        res = _call(mcp, "rename_label", old_name="+6V", new_name="+5V")
        assert res["renamed"]["label"] == 1
        tree = sch_io.parse_file(blank_project["sch"])
        assert [n[1] for n in tree[1:] if sch_io.head_of(n) == "label"] == ["+5V"]

    def test_empty_new_name_rejected(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(ValueError, match="must not be empty"):
            _call(mcp, "rename_label", old_name="+6V", new_name="")


class TestMoveItem:
    def test_move_a_label(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_label", net="NET1", x_mm=50.8, y_mm=50.8)
        tree = sch_io.parse_file(blank_project["sch"])
        lbl = [n for n in tree[1:] if sch_io.head_of(n) == "label"][0]
        res = _call(mcp, "move_item", uuid=ed.get_uuid(lbl), x_mm=76.2, y_mm=63.5)
        assert res["previous_mm"] == [50.8, 50.8]

        again = sch_io.parse_file(blank_project["sch"])
        moved = [n for n in again[1:] if sch_io.head_of(n) == "label"][0]
        at = sch_io.find_child(moved, "at")
        assert [at[1], at[2]] == [76.2, 63.5]

    def test_move_a_wire_keeps_its_length(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_wire", x1_mm=50.8, y1_mm=50.8, x2_mm=76.2, y2_mm=50.8)
        tree = sch_io.parse_file(blank_project["sch"])
        wire = [n for n in tree[1:] if sch_io.head_of(n) == "wire"][0]
        _call(mcp, "move_item", uuid=ed.get_uuid(wire), x_mm=63.5, y_mm=63.5)

        again = sch_io.parse_file(blank_project["sch"])
        moved = [n for n in again[1:] if sch_io.head_of(n) == "wire"][0]
        xys = sch_io.find_children(sch_io.find_child(moved, "pts"), "xy")
        assert [[p[1], p[2]] for p in xys] == [[63.5, 63.5], [88.9, 63.5]]

    def test_move_a_symbol_drags_its_fields(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=50.8, y_mm=50.8)
        tree = sch_io.parse_file(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        prop_at = sch_io.find_child(
            [p for p in sch_io.find_children(s, "property")
             if p[sch_io.property_name_index(p)] == "Value"][0], "at")
        before = [float(prop_at[1]), float(prop_at[2])]

        _call(mcp, "move_item", uuid=ed.get_uuid(s), x_mm=76.2, y_mm=63.5)

        again = sch_io.parse_file(blank_project["sch"])
        s2 = ed.find_symbol_by_reference(again, "R1")
        at2 = sch_io.find_child(s2, "at")
        assert [at2[1], at2[2]] == [76.2, 63.5]
        prop_at2 = sch_io.find_child(
            [p for p in sch_io.find_children(s2, "property")
             if p[sch_io.property_name_index(p)] == "Value"][0], "at")
        # The field moved by the same delta (+25.4, +12.7).
        assert [float(prop_at2[1]), float(prop_at2[2])] == pytest.approx(
            [before[0] + 25.4, before[1] + 12.7]
        )

    def test_unknown_uuid_raises(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(KeyError, match="no item with uuid"):
            _call(mcp, "move_item", uuid="nope", x_mm=0, y_mm=0)


@pytest.mark.slow
def test_text_label_and_move_edits_still_pass_erc(tmp_path, monkeypatch):
    """Point 5 writes must leave the sheet loadable and ERC-clean."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    state.clear_active()
    files = write_blank_project(tmp_path / "txt", "txt")
    state.set_active(tmp_path / "txt", "txt")
    try:
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_text", x_mm=50.8, y_mm=25.4,
              text='Rev A notes:\n- check EMI\n- "quoted" and \\ backslash')
        _call(mcp, "add_wire", x1_mm=50.8, y1_mm=50.8, x2_mm=76.2, y2_mm=50.8)
        _call(mcp, "add_label", net="+6V", x_mm=50.8, y_mm=50.8)
        _call(mcp, "rename_label", old_name="+6V", new_name="+5V")
        tree = sch_io.parse_file(files["sch"])
        wire = [n for n in tree[1:] if sch_io.head_of(n) == "wire"][0]
        _call(mcp, "move_item", uuid=ed.get_uuid(wire), x_mm=63.5, y_mm=63.5)
        sch_path = files["sch"]
    finally:
        state.clear_active()

    r = subprocess.run(
        [str(cli), "sch", "erc", str(sch_path)],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# --------------------------------------------------------------------------- #
# P1 — replace_symbol
# --------------------------------------------------------------------------- #


def _wired_resistor(mcp, blank_project, ref="R1", lib="MiniLib:Resistor"):
    """Place a resistor and run a wire off each of its two pins."""
    _call(mcp, "add_symbol", lib_id=lib, reference=ref, value="10k",
          x_mm=100.33, y_mm=100.33)
    pins = {p["number"]: p["position_mm"] for p in _call(mcp, "list_pins", reference=ref)}
    for num, (px, py) in pins.items():
        _call(mcp, "add_wire", x1_mm=px, y1_mm=py, x2_mm=px + 25.4, y2_mm=py,
              snap_to_grid=False)
    return pins


class TestReplaceSymbol:
    def test_identity_swap_keeps_position_and_reference(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        before = sch_io.parse_file(blank_project["sch"])
        old = ed.find_symbol_by_reference(before, "R1")
        old_at = list(sch_io.find_child(old, "at")[1:4])
        old_uuid = ed.get_uuid(old)

        res = _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:R_Small")
        assert res["from_lib_id"] == "MiniLib:Resistor"
        assert res["to_lib_id"] == "MiniLib:R_Small"

        after = sch_io.parse_file(blank_project["sch"])
        new = ed.find_symbol_by_reference(after, "R1")
        assert list(sch_io.find_child(new, "at")[1:4]) == old_at
        assert ed.get_uuid(new) == old_uuid, "uuid must survive — the PCB keys off it"
        assert sch_io.find_child(new, "lib_id")[1] == "MiniLib:R_Small"

    def test_value_carries_over_unless_overridden(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:R_Small")
        assert _call(mcp, "get_symbol_properties", reference="R1")["properties"]["Value"] == "10k"

        _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor",
              value="22k")
        assert _call(mcp, "get_symbol_properties", reference="R1")["properties"]["Value"] == "22k"

    def test_flags_survive_the_swap(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        _call(mcp, "set_symbol_flags", reference="R1", dnp=True)
        _call(mcp, "set_symbol_flags", reference="R1", in_bom=False)
        _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:R_Small")

        flags = _call(mcp, "get_symbol_properties", reference="R1")["flags"]
        assert flags["dnp"] is True
        assert flags["in_bom"] is False

    def test_wires_follow_pins_to_their_new_positions(
        self, blank_project, tmp_path, monkeypatch
    ):
        """Resistor_Wide's pins sit 5.08 mm out, not 2.54 — the wires must move."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        before = _wired_resistor(mcp, blank_project)

        res = _call(mcp, "replace_symbol", reference="R1",
                    lib_id="MiniLib:Resistor_Wide")
        assert res["left_dangling"] == []
        assert res["new_pins_unconnected"] == []
        assert {r["items_moved"] for r in res["reconnected"]} == {1}

        after = {p["number"]: p["position_mm"]
                 for p in _call(mcp, "list_pins", reference="R1")}
        assert after != before

        # Every wire end that sat on a pin now sits on the new pin.
        tree = sch_io.parse_file(blank_project["sch"])
        ends = set()
        for node in tree[1:]:
            if sch_io.head_of(node) == "wire":
                for xy in sch_io.find_children(sch_io.find_child(node, "pts"), "xy"):
                    ends.add((round(float(xy[1]), 4), round(float(xy[2]), 4)))
        for pos in after.values():
            assert (round(pos[0], 4), round(pos[1], 4)) in ends

    def test_connectivity_survives_the_swap(
        self, blank_project, tmp_path, monkeypatch
    ):
        """The point of the tool: the nets are the same afterwards."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _wired_resistor(mcp, blank_project)
        before = {n["name"]: len(n["pins"]) for n in _call(mcp, "list_sch_nets")["nets"]}

        _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor_Wide")

        after = {n["name"]: len(n["pins"]) for n in _call(mcp, "list_sch_nets")["nets"]}
        assert after == before

    def test_explicit_pin_map_can_swap_pins(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _wired_resistor(mcp, blank_project)
        res = _call(mcp, "replace_symbol", reference="R1",
                    lib_id="MiniLib:Resistor_Wide",
                    pin_map={"1": "2", "2": "1"})
        pairs = {(r["from_pin"], r["to_pin"]) for r in res["reconnected"]}
        assert pairs == {("1", "2"), ("2", "1")}
        assert res["left_dangling"] == []

    def test_dropped_pin_is_reported_not_hidden(
        self, blank_project, tmp_path, monkeypatch
    ):
        """ESP32_Demo has 3 pins, Resistor has 2 — pin 3's wire must be flagged."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:ESP32_Demo", reference="U1",
              value="ESP32", x_mm=100.33, y_mm=100.33)
        pins = {p["number"]: p["position_mm"]
                for p in _call(mcp, "list_pins", reference="U1")}
        px, py = pins["3"]
        _call(mcp, "add_wire", x1_mm=px, y1_mm=py, x2_mm=px + 25.4, y2_mm=py,
              snap_to_grid=False)

        res = _call(mcp, "replace_symbol", reference="U1", lib_id="MiniLib:Resistor",
                    pin_map={"1": "1", "2": "2"})
        assert [d["pin"] for d in res["left_dangling"]] == ["3"]
        assert "wire" in res["left_dangling"][0]["items"]

    def test_new_pins_nothing_reached_are_listed(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        res = _call(mcp, "replace_symbol", reference="R1",
                    lib_id="MiniLib:ESP32_Demo", pin_map={"1": "1"})
        assert res["new_pins_unconnected"] == ["2", "3"]

    def test_unknown_reference_raises(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        with pytest.raises(KeyError, match="R99"):
            _call(mcp, "replace_symbol", reference="R99", lib_id="MiniLib:Resistor")

    def test_pin_map_naming_an_absent_old_pin_raises(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        with pytest.raises(KeyError, match="does not have"):
            _call(mcp, "replace_symbol", reference="R1",
                  lib_id="MiniLib:Resistor_Wide", pin_map={"9": "1"})

    def test_rejected_call_leaves_the_symbol_untouched(
        self, blank_project, tmp_path, monkeypatch
    ):
        """A raised pin_map error must not leave a half-swapped symbol behind."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        with pytest.raises(KeyError):
            _call(mcp, "replace_symbol", reference="R1",
                  lib_id="MiniLib:Resistor_Wide", pin_map={"1": "9"})

        tree = sch_io.parse_file(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "R1")
        assert sch_io.find_child(s, "lib_id")[1] == "MiniLib:Resistor"

    def test_user_fields_and_node_layout_survive(
        self, blank_project, tmp_path, monkeypatch
    ):
        """OP-41: the placement is edited in place, not rebuilt."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33,
              fields={"MPN": "RC0402FR-0710KL", "Mouser": "603-RC0402FR-0710KL"})
        tree = sch_io.parse_file(blank_project["sch"])
        node = ed.find_symbol_by_reference(tree, "R1")
        # KiCAD 10 nodes this server does not write itself.
        node.insert(node.index(sch_io.find_child(node, "dnp")),
                    [sch_io.sym("in_pos_files"), sch_io.sym("yes")])
        sch_io.write_file(blank_project["sch"], tree)

        res = _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor_Wide")
        props = _call(mcp, "get_symbol_properties", reference="R1")["properties"]
        assert props["MPN"] == "RC0402FR-0710KL"
        assert props["Mouser"] == "603-RC0402FR-0710KL"
        assert props["Description"].startswith("Resistor with pins further apart")
        assert props["Footprint"] == "Resistor_SMD:R_0603_1608Metric"
        assert "R_1206_3216Metric" in res["footprint_warning"]
        tree = sch_io.parse_file(blank_project["sch"])
        node = ed.find_symbol_by_reference(tree, "R1")
        assert sch_io.find_child(node, "in_pos_files") is not None
        # The old part's definition is gone, nothing else uses it.
        assert ed.find_lib_symbol_def(tree, "MiniLib:Resistor") is None

    def test_rotated_pin_map_moves_every_item_once(
        self, blank_project, tmp_path, monkeypatch
    ):
        """OP-41: 1->2, 2->3, 3->1 must not drag pin 1's wire on to pin 3."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:ESP32_Demo", reference="U1",
              value="ESP32", x_mm=101.6, y_mm=101.6)
        pins = {p["number"]: p["position_mm"] for p in _call(mcp, "list_pins", reference="U1")}
        out = {"1": (0, -12.7), "2": (0, 12.7), "3": (12.7, 0)}
        for num, net in (("1", "A"), ("2", "B"), ("3", "C")):
            (px, py), (dx, dy) = pins[num], out[num]
            _call(mcp, "add_wire", x1_mm=px, y1_mm=py, x2_mm=px + dx, y2_mm=py + dy)
            _call(mcp, "add_label", net=net, x_mm=px + dx, y_mm=py + dy)

        res = _call(mcp, "replace_symbol", reference="U1", lib_id="MiniLib:ESP32_Demo",
                    pin_map={"1": "2", "2": "3", "3": "1"})
        assert {r["items_moved"] for r in res["reconnected"]} == {1}
        assert res["new_pins_unconnected"] == []
        assert "diagonal_wires" not in res
        new = {p["number"]: tuple(p["position_mm"])
               for p in _call(mcp, "list_pins", reference="U1")}
        tree = sch_io.parse_file(blank_project["sch"])
        ends = []
        for w in (n for n in tree[1:] if sch_io.head_of(n) == "wire"):
            (x1, y1), (x2, y2) = ed.node_points(w)
            assert x1 == pytest.approx(x2) or y1 == pytest.approx(y2), "diagonal wire"
            ends += [(round(x1, 3), round(y1, 3)), (round(x2, 3), round(y2, 3))]
        for pos in new.values():  # one wire end on every pin, none stacked
            assert ends.count((round(pos[0], 3), round(pos[1], 3))) == 1

    def test_power_port_follows_its_pin(self, blank_project, tmp_path, monkeypatch):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=101.6, y_mm=101.6)
        # A `#` reference marks a power port; its pin 1 sits on R1 pin 2.
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="#PWR01",
              value="GND", x_mm=101.6, y_mm=106.68)
        res = _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor_Wide")
        assert [r["items_moved"] for r in res["reconnected"] if r["to_pin"] == "2"] == [1]
        r1 = {p["number"]: p["position_mm"] for p in _call(mcp, "list_pins", reference="R1")}
        port = {p["number"]: p["position_mm"]
                for p in _call(mcp, "list_pins", reference="#PWR01")}
        assert port["1"] == pytest.approx(r1["2"])

    def test_pin_to_pin_contact_is_reported_not_reached(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=101.6, y_mm=101.6)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R2",
              value="10k", x_mm=101.6, y_mm=106.68)  # R2.1 sits on R1.2
        res = _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor_Wide")
        pin2 = next(r for r in res["reconnected"] if r["to_pin"] == "2")
        assert pin2.get("not_reached") is True
        assert "2" in res["new_pins_unconnected"]

    def test_lib_symbols_gains_the_new_definition(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        _call(mcp, "replace_symbol", reference="R1", lib_id="MiniLib:Resistor_Wide")
        tree = sch_io.parse_file(blank_project["sch"])
        assert ed.find_lib_symbol_def(tree, "MiniLib:Resistor_Wide") is not None


@pytest.mark.slow
def test_replace_symbol_still_passes_erc(tmp_path, monkeypatch):
    """A swap that reconnects every pin must leave the sheet ERC-clean."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    state.clear_active()
    files = write_blank_project(tmp_path / "swap", "swap")
    state.set_active(tmp_path / "swap", "swap")
    try:
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
              value="10k", x_mm=100.33, y_mm=100.33)
        pins = {p["number"]: p["position_mm"]
                for p in _call(mcp, "list_pins", reference="R1")}
        for num in pins:
            _call(mcp, "add_no_connect", reference="R1", pin=num)
        res = _call(mcp, "replace_symbol", reference="R1",
                    lib_id="MiniLib:Resistor_Wide")
        assert res["left_dangling"] == []
        sch_path = files["sch"]
    finally:
        state.clear_active()

    r = subprocess.run(
        [str(cli), "sch", "erc", str(sch_path)],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr}"


# --------------------------------------------------------------------------- #
# P2 — symbol fields placed from the library's own offsets
# --------------------------------------------------------------------------- #


def _field_at(symbol_node: list, name: str) -> list:
    for prop in sch_io.find_children(symbol_node, "property"):
        i = sch_io.property_name_index(prop)
        if len(prop) > i and prop[i] == name:
            return sch_io.find_child(prop, "at")
    raise AssertionError(f"no {name} property")


class TestLibraryFieldOffsets:
    def test_reads_reference_and_value_only(self):
        sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
        offsets = ed.library_field_offsets(sym_def)
        assert set(offsets) == {"Reference", "Value"}

    def test_reports_the_libraries_own_numbers(self):
        sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
        ref = ed.library_field_offsets(sym_def)["Reference"]
        assert (ref["dx"], ref["dy"], ref["angle"]) == (0.0, 0.0, 0.0)

    def test_a_part_with_placed_fields_reports_them(self, tmp_path):
        """The official Device:C places its Reference above the body."""
        lib = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/Device.kicad_sym")
        if not lib.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        offsets = ed.library_field_offsets(ed.fetch_symbol_def(lib, "C"))
        assert offsets["Reference"]["dy"] == 2.54
        assert offsets["Value"]["dy"] == -2.54
        assert offsets["Reference"]["justify"] == ["left"]


class TestPlaceLibraryOffset:
    def test_no_rotation_subtracts_y(self):
        """Library +Y is up on screen, file +Y is down."""
        assert ed.place_library_offset(100.0, 50.0, 0, 0.635, 2.54) == (100.635, 47.46)

    def test_ninety_degrees(self):
        """Measured against KiCAD: 29 rotated demo symbols land exactly here."""
        assert ed.place_library_offset(100.0, 50.0, 90, 0.0, 2.54) == (97.46, 50.0)

    def test_one_eighty_negates(self):
        assert ed.place_library_offset(100.0, 50.0, 180, 0.635, 2.54) == (99.365, 52.54)


class TestTextAngle:
    def test_stays_within_half_a_turn(self):
        assert ed.text_angle(0, 0) == 0
        assert ed.text_angle(0, 90) == 90
        assert ed.text_angle(90, 90) == 0
        assert ed.text_angle(0, 180) == 0
        assert ed.text_angle(90, 270) == 0


class TestFieldsAutoplaced:
    def test_we_do_not_claim_kicad_autoplace(
        self, blank_project, tmp_path, monkeypatch
    ):
        """Library offsets are not KiCAD's autoplace, so the flag stays off."""
        mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="MiniLib:ESP32_Demo", reference="U1",
              value="ESP32", x_mm=100.33, y_mm=100.33)
        tree = sch_io.parse_file(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, "U1")
        assert sch_io.find_child(s, "fields_autoplaced") is None

    def test_fields_no_longer_all_sit_on_the_origin(
        self, blank_project, tmp_path, monkeypatch
    ):
        """Issue 7: Reference and Value used to land exactly on the symbol origin."""
        lib = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/Device.kicad_sym")
        if not lib.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_symbol(
            tree, qualified_lib_id="Device:C", reference="C1", value="100n",
            x_mm=100.33, y_mm=100.33, rotation=0,
            sym_def_node=ed.fetch_symbol_def(lib, "C"), project_name="demo",
        )
        s = ed.find_symbol_by_reference(tree, "C1")
        origin = sch_io.find_child(s, "at")
        ref_at = _field_at(s, "Reference")
        val_at = _field_at(s, "Value")

        assert [ref_at[1], ref_at[2]] != [origin[1], origin[2]]
        assert [val_at[1], val_at[2]] != [origin[1], origin[2]]
        # Reference above the body, Value below — KiCAD's own layout for a cap.
        assert float(ref_at[2]) < float(origin[2])
        assert float(val_at[2]) > float(origin[2])

    def test_offsets_rotate_with_the_symbol(self, blank_project):
        lib = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/Device.kicad_sym")
        if not lib.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        sym_def = ed.fetch_symbol_def(lib, "C")
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_symbol(
            tree, qualified_lib_id="Device:C", reference="C1", value="100n",
            x_mm=100.33, y_mm=100.33, rotation=90,
            sym_def_node=sym_def, project_name="demo",
        )
        s = ed.find_symbol_by_reference(tree, "C1")
        origin = sch_io.find_child(s, "at")
        ref_at = _field_at(s, "Reference")
        # Device:C places Reference at (0.635, 2.54). A quarter turn sends the
        # 2.54 into x and leaves only the 0.635 in y.
        assert float(ref_at[1]) == pytest.approx(float(origin[1]) - 2.54)
        assert float(ref_at[2]) == pytest.approx(float(origin[2]) - 0.635)

    def test_justify_carries_over_from_the_library(self, blank_project):
        lib = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/Device.kicad_sym")
        if not lib.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_symbol(
            tree, qualified_lib_id="Device:C", reference="C1", value="100n",
            x_mm=100.33, y_mm=100.33, rotation=0,
            sym_def_node=ed.fetch_symbol_def(lib, "C"), project_name="demo",
        )
        s = ed.find_symbol_by_reference(tree, "C1")
        for prop in sch_io.find_children(s, "property"):
            i = sch_io.property_name_index(prop)
            if prop[i] == "Reference":
                eff = sch_io.find_child(prop, "effects")
                just = sch_io.find_child(eff, "justify")
                assert just is not None and str(just[1]) == "left"
                return
        raise AssertionError("Reference property missing")

    def test_power_symbol_fields_are_placed_too(
        self, blank_project, tmp_path, monkeypatch
    ):
        """`#PWR0001` used to sit on top of the GND graphic."""
        lib = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/power.kicad_sym")
        if not lib.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        tree = sch_io.parse_file(blank_project["sch"])
        ed.add_symbol(
            tree, qualified_lib_id="power:GND", reference="#PWR0001", value="GND",
            x_mm=100.33, y_mm=100.33, rotation=0,
            sym_def_node=ed.fetch_symbol_def(lib, "GND"), project_name="demo",
        )
        s = ed.find_symbol_by_reference(tree, "#PWR0001")
        origin = sch_io.find_child(s, "at")
        ref_at = _field_at(s, "Reference")
        assert [ref_at[1], ref_at[2]] != [origin[1], origin[2]]


# ===== Removing off-grid items ============================================ #


def test_remove_wire_finds_an_off_grid_wire_with_default_snapping(blank_project):
    """A wire drawn to a pin sits off the 1.27 mm grid.

    `remove_wire` snapped the coordinates before looking, so the wire could
    not be removed without knowing to pass `snap_to_grid=False`.
    """
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 200.0, 140.0, 210.0, 140.0)
    sch_io.write_file(sch_path, tree)

    mcp = _mcp_with_sch_tools()
    res = mcp._tool_manager.get_tool("remove_item").fn(kind="wire",
        x1_mm=200.0, y1_mm=140.0, x2_mm=210.0, y2_mm=140.0
    )
    assert res["removed"] == "wire"
    assert sch_io.find_children(sch_io.parse_file(sch_path), "wire") == []


def test_remove_wire_still_finds_a_wire_placed_on_the_grid(blank_project):
    """The snapped point stays a fallback, for coordinates given roughly."""
    sch_path = blank_project["sch"]
    mcp = _mcp_with_sch_tools()
    mcp._tool_manager.get_tool("add_wire").fn(
        x1_mm=100.0, y1_mm=100.0, x2_mm=120.0, y2_mm=100.0)
    placed = sch_io.find_children(sch_io.parse_file(sch_path), "wire")
    assert placed, "the wire was snapped somewhere"

    res = mcp._tool_manager.get_tool("remove_item").fn(kind="wire",
        x1_mm=100.0, y1_mm=100.0, x2_mm=120.0, y2_mm=100.0)
    assert res["removed"] == "wire"
    assert sch_io.find_children(sch_io.parse_file(sch_path), "wire") == []


def test_remove_wire_error_lists_every_point_tried(blank_project):
    mcp = _mcp_with_sch_tools()
    with pytest.raises(KeyError, match="points tried"):
        mcp._tool_manager.get_tool("remove_item").fn(kind="wire",
            x1_mm=200.0, y1_mm=140.0, x2_mm=210.0, y2_mm=140.0)


def test_remove_junction_finds_an_off_grid_junction(blank_project):
    sch_path = blank_project["sch"]
    mcp = _mcp_with_sch_tools()
    mcp._tool_manager.get_tool("add_junction").fn(
        x_mm=200.0, y_mm=140.0, snap_to_grid=False)
    res = mcp._tool_manager.get_tool("remove_item").fn(kind="junction", x_mm=200.0, y_mm=140.0)
    assert res["removed"] == "junction"
    assert sch_io.find_children(sch_io.parse_file(sch_path), "junction") == []


# --------------------------------------------------------------------------- #
# PWR_FLAG takes the reference prefix its library part asks for
# --------------------------------------------------------------------------- #

POWER_LIB = Path("C:/Program Files/KiCad/10.0/share/kicad/symbols/power.kicad_sym")


class TestLibraryReferencePrefix:
    def test_reads_the_prefix_from_the_part(self):
        if not POWER_LIB.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        flag = ed.fetch_symbol_def(POWER_LIB, "PWR_FLAG")
        gnd = ed.fetch_symbol_def(POWER_LIB, "GND")
        assert ed.library_reference_prefix(flag) == "#FLG"
        assert ed.library_reference_prefix(gnd) == "#PWR"

    def test_falls_back_when_the_part_has_no_reference(self):
        node = [sch_io.sym("symbol"), "Nameless"]
        assert ed.library_reference_prefix(node) == "#PWR"
        assert ed.library_reference_prefix(node, default="#X") == "#X"


class TestNextVirtualReference:
    def test_numbers_each_prefix_independently(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
        for ref in ("#PWR0001", "#PWR0002", "#FLG0001"):
            ed.add_symbol(
                tree, qualified_lib_id="MiniLib:Resistor", reference=ref, value="x",
                x_mm=50, y_mm=50, rotation=0, sym_def_node=sym_def, project_name="demo",
            )
        assert sch_tools._next_virtual_reference(tree, "#PWR") == "#PWR0003"
        assert sch_tools._next_virtual_reference(tree, "#FLG") == "#FLG0002"

    def test_a_flag_does_not_consume_a_pwr_number(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        sym_def = ed.fetch_symbol_def(FIXTURES / "MiniLib.kicad_sym", "Resistor")
        ed.add_symbol(
            tree, qualified_lib_id="MiniLib:Resistor", reference="#FLG0001", value="x",
            x_mm=50, y_mm=50, rotation=0, sym_def_node=sym_def, project_name="demo",
        )
        assert sch_tools._next_virtual_reference(tree, "#PWR") == "#PWR0001"

    def test_the_pwr_alias_still_works(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        assert sch_tools._next_virtual_reference(tree) == "#PWR0001"

    def test_a_prefix_with_regex_characters_is_matched_literally(self, blank_project):
        tree = sch_io.parse_file(blank_project["sch"])
        assert sch_tools._next_virtual_reference(tree, "#P+W") == "#P+W0001"


class TestAddPowerSymbolPrefix:
    """The bug: every power part got `#PWR`, including PWR_FLAG."""

    def _mcp(self, monkeypatch, tmp_path):
        from mcp.server.fastmcp import FastMCP

        idx = kicad_libs.build_index(
            symbol_dirs=[Path("C:/Program Files/KiCad/10.0/share/kicad/symbols")],
            footprint_dirs=[],
        )
        monkeypatch.setattr(lib_tools, "load_cache", lambda: idx)
        monkeypatch.setattr(lib_tools, "_index", None)
        mcp = FastMCP("test")
        sch_tools.register(mcp)
        lib_tools.register(mcp)
        return mcp

    @pytest.mark.slow
    def test_pwr_flag_gets_flg_and_rails_get_pwr(
        self, blank_project, tmp_path, monkeypatch
    ):
        if not POWER_LIB.is_file():
            pytest.skip("KiCAD symbol libraries not installed")
        mcp = self._mcp(monkeypatch, tmp_path)

        got = [
            _call(mcp, "add_power_symbol", net=net, x_mm=50.8 + 12.7 * i, y_mm=50.8)[
                "reference"
            ]
            for i, net in enumerate(["GND", "+3V3", "PWR_FLAG", "PWR_FLAG", "GND"])
        ]
        assert got == ["#PWR0001", "#PWR0002", "#FLG0001", "#FLG0002", "#PWR0003"]


def test_add_symbol_footprint_and_fields(blank_project, tmp_path, monkeypatch):
    """Footprint and extra fields in the same call."""
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    res = _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
                value="10k", x_mm=100, y_mm=100,
                footprint="Resistor_SMD:R_0805_2012Metric",  # overrides lib default
                fields={"MPN": "RC0603FR-0710KL", "Manufacturer": "Yageo"})
    assert res["footprint"] == "Resistor_SMD:R_0805_2012Metric"
    assert res["fields"] == ["MPN", "Manufacturer"]  # sorted()
    tree = sch_io.parse_file(blank_project["sch"])
    s = ed.find_symbol_by_reference(tree, "R1")
    assert ed.get_symbol_property(s, "Footprint") == "Resistor_SMD:R_0805_2012Metric"
    assert ed.get_symbol_property(s, "MPN") == "RC0603FR-0710KL"
    assert ed.get_symbol_property(s, "Manufacturer") == "Yageo"

    res = _call(mcp, "add_symbol", lib_id="MiniLib:ESP32_Demo", reference="U1",
                value="ESP32", x_mm=150, y_mm=150)  # library has no footprint
    assert any("no footprint" in w for w in res.get("warnings", []))

    with pytest.raises(ValueError):
        _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R3",
              value="1k", x_mm=140, y_mm=100, fields={"Value": "2k"})


def test_move_symbol_carries_fields(blank_project, tmp_path, monkeypatch):
    """Fields follow a move and a rotation, landing where
    add_symbol would have put them at the new pose."""
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)

    def fields(ref):
        tree = sch_io.parse_file(blank_project["sch"])
        s = ed.find_symbol_by_reference(tree, ref)
        out = {}
        for p in sch_io.find_children(s, "property"):
            at = sch_io.find_child(p, "at")
            out[p[1]] = (at[1], at[2], at[3])
        return out

    # Reference: placed fresh at the target pose.
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R9",
          value="10k", x_mm=49.53, y_mm=59.69, rotation=90)
    want = fields("R9")
    _call(mcp, "remove_symbol", reference="R9")  # its fields would push R1's aside

    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    _call(mcp, "move_item", reference="R1", x_mm=49.53, y_mm=59.69, rotation=90)
    got = fields("R1")
    for name in ("Reference", "Value", "Footprint"):
        assert got[name][0] == pytest.approx(want[name][0], abs=1e-3), name
        assert got[name][1] == pytest.approx(want[name][1], abs=1e-3), name
        assert got[name][2] == want[name][2], name

    # Pure translation keeps every field's offset and angle.
    before = fields("R1")
    _call(mcp, "move_item", reference="R1", x_mm=49.53 + 12.7, y_mm=59.69)
    after = fields("R1")
    for name, (x, y, a) in before.items():
        assert after[name] == (pytest.approx(x + 12.7, abs=1e-3), pytest.approx(y, abs=1e-3), a)


def test_set_field_position(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    res = _call(mcp, "set_field_position", reference="R1", field="Value",
                x_mm=105.0, y_mm=98.0, angle=270, visible=False)
    assert res["now"] == {"x_mm": 105.0, "y_mm": 98.0, "angle": 90, "visible": False}
    res = _call(mcp, "set_field_position", reference="R1", field="Value", visible=True)
    assert res["now"]["visible"] is True and res["now"]["x_mm"] == 105.0
    res = _call(mcp, "set_field_position", reference="R1", field="Footprint", visible=True)
    assert res["previous"]["visible"] is False and res["now"]["visible"] is True
    with pytest.raises(KeyError):
        _call(mcp, "set_field_position", reference="R1", field="Nope", angle=0)
    with pytest.raises(ValueError):
        _call(mcp, "set_field_position", reference="R1", field="Value", x_mm=1.0)
    tree = sch_io.parse_file(blank_project["sch"])  # still parses
    assert ed.find_symbol_by_reference(tree, "R1") is not None


def test_power_symbol_reference_is_hidden():
    """Field visibility comes from the library part, and a
    `#` reference is never shown."""
    lib = sexpdata.loads('''(symbol "GND" (power)
      (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "GND" (at 0 -3.81 0) (effects (font (size 1.27 1.27))))
      (symbol "GND_0_1" (pin power_in line (at 0 0 270) (length 0) (name "~") (number "1"))))''')
    offsets = ed.library_field_offsets(lib)
    assert offsets["Reference"]["hidden"] is True
    assert offsets["Value"]["hidden"] is False
    inst = ed.build_symbol_instance(
        qualified_lib_id="power:GND", reference="#PWR01", value="GND",
        x_mcp=50.8, y_mcp=50.8, rotation_deg=0, pin_numbers=["1"],
        project_name="p", instance_path="/x", field_offsets=offsets)
    props = {p[1]: p for p in sch_io.find_children(inst, "property")}
    assert ed._field_hidden(props["Reference"])
    assert not ed._field_hidden(props["Value"])
    # Even without library offsets, a `#` designator is hidden.
    inst = ed.build_symbol_instance(
        qualified_lib_id="power:GND", reference="#FLG01", value="PWR_FLAG",
        x_mcp=50.8, y_mcp=50.8, rotation_deg=0, pin_numbers=["1"],
        project_name="p", instance_path="/x")
    props = {p[1]: p for p in sch_io.find_children(inst, "property")}
    assert ed._field_hidden(props["Reference"])


_MINI_POWER_LIB = """(kicad_symbol_lib (version 20251024) (generator "test")
  (symbol "GND" (power) (pin_names (offset 0)) (exclude_from_sim no) (in_bom yes) (on_board yes)
    (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Value" "GND" (at 0 -3.81 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Description" "ground" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (symbol "GND_1_1" (pin power_in line (at 0 0 270) (length 0) (name "~") (number "1"))))
  (symbol "VCC" (power) (pin_names (offset 0)) (exclude_from_sim no) (in_bom yes) (on_board yes)
    (property "Reference" "#PWR" (at 0 -3.81 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Value" "VCC" (at 0 3.556 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Description" "vcc" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (symbol "VCC_1_1" (pin power_in line (at 0 0 90) (length 0) (name "~") (number "1"))))
)
"""


def test_add_power_symbol_custom_net(blank_project, tmp_path, monkeypatch):
    """A net with no stock power symbol."""
    from mcp.server.fastmcp import FastMCP

    sym_dir = tmp_path / "psyms"
    sym_dir.mkdir()
    (sym_dir / "power.kicad_sym").write_text(_MINI_POWER_LIB, encoding="utf-8")
    idx = kicad_libs.build_index(symbol_dirs=[sym_dir], footprint_dirs=[])
    monkeypatch.setattr(lib_tools, "load_cache", lambda: idx)
    monkeypatch.setattr(lib_tools, "_index", None)
    mcp = FastMCP("t")
    sch_tools.register(mcp)
    lib_tools.register(mcp)

    r = _call(mcp, "add_power_symbol", net="GND", x_mm=50.8, y_mm=50.8)
    assert r["lib_id"] == "power:GND" and r["custom_net"] is False and "warnings" not in r
    r = _call(mcp, "add_power_symbol", net="GND_USB", x_mm=63.5, y_mm=50.8)
    assert r["lib_id"] == "power:GND" and r["custom_net"] is True
    assert any("PWR_FLAG" in w for w in r["warnings"])
    r = _call(mcp, "add_power_symbol", net="+18V", x_mm=76.2, y_mm=50.8)
    assert r["lib_id"] == "power:VCC"
    r = _call(mcp, "add_power_symbol", net="-18V", x_mm=88.9, y_mm=50.8, base_symbol="GND")
    assert r["lib_id"] == "power:GND"
    with pytest.raises(KeyError):
        _call(mcp, "add_power_symbol", net="X", x_mm=0, y_mm=0, base_symbol="power:NOPE")

    tree = sch_io.parse_file(blank_project["sch"])
    values = sorted(ed.get_symbol_property(s, "Value")
                    for s in sch_io.find_children(tree, "symbol"))
    assert values == ["+18V", "-18V", "GND", "GND_USB"]


def test_strict_args_aliases(blank_project, tmp_path, monkeypatch):
    """Old spellings work, say so, and unknown ones still fail."""
    import asyncio
    from mcp.server.fastmcp.exceptions import ToolError
    from kicad_claude import strict_args

    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    strict_args.install(mcp)
    mgr = mcp._tool_manager

    def call(name, **kw):
        return asyncio.run(mgr.call_tool(name, kw))

    r = call("add_label", text="VBUS", x_mm=50.8, y_mm=50.8)
    assert r["net"] == "VBUS"
    assert r["deprecated_arguments"] == [{"given": "text", "use": "net"}]
    r = call("add_label", net="VIN", x_mm=63.5, y_mm=50.8)
    assert "deprecated_arguments" not in r
    r = call("add_wire", start_x_mm=50.8, start_y_mm=50.8, end_x_mm=63.5, end_y_mm=50.8)
    assert r["to_mm"] == [63.5, 50.8] and len(r["deprecated_arguments"]) == 4
    with pytest.raises(ToolError, match="both"):
        call("add_label", net="A", text="B", x_mm=0, y_mm=0)
    # v2.0: `net_name` is no alias any more; the error names the right spelling.
    with pytest.raises(ToolError, match="did you mean net"):
        call("add_label", net_name="A", x_mm=0, y_mm=0)
    with pytest.raises(ToolError, match="unknown argument"):
        call("add_label", nett="A", x_mm=0, y_mm=0)
    # Converted (MCP wire) results also carry the notice.
    out = asyncio.run(mgr.call_tool(
        "add_label", {"text": "X", "x_mm": 76.2, "y_mm": 50.8}, None, True))
    assert "deprecated_arguments" in str(out)

    # add_no_connect by coordinates
    r = call("add_no_connect", x_mm=101.6, y_mm=101.6)
    assert r["position_mm"] == [101.6, 101.6]
    with pytest.raises(ToolError):
        call("add_no_connect", reference="R1")


# --------------------------------------------------------------------------- #
# Merged item tools: remove_item, move_item, set_symbol_flags (v2.0)
# --------------------------------------------------------------------------- #


def test_remove_item_by_uuid_removes_a_wire(blank_project):
    sch_path = blank_project["sch"]
    tree = sch_io.parse_file(sch_path)
    ed.add_wire(tree, 50.8, 50.8, 76.2, 50.8)
    sch_io.write_file(sch_path, tree)
    wire = sch_io.find_children(sch_io.parse_file(sch_path), "wire")[0]
    mcp = _mcp_with_sch_tools()
    res = mcp._tool_manager.get_tool("remove_item").fn(uuid=ed.get_uuid(wire))
    assert res["removed"] == "wire"
    assert sch_io.find_children(sch_io.parse_file(sch_path), "wire") == []


def test_remove_item_argument_errors(blank_project):
    fn = _mcp_with_sch_tools()._tool_manager.get_tool("remove_item").fn
    with pytest.raises(ValueError, match="pass uuid"):
        fn()
    with pytest.raises(ValueError, match="uuid alone"):
        fn(uuid="x", kind="junction", x_mm=1, y_mm=1)
    with pytest.raises(ValueError, match="both ends"):
        fn(kind="wire", x1_mm=1, y1_mm=1)
    with pytest.raises(ValueError, match="both ends"):
        fn(kind="wire", x_mm=1, y_mm=1, x2_mm=2, y2_mm=2)  # old v2.0-beta spelling
    with pytest.raises(ValueError, match="is a point"):
        fn(kind="junction", x1_mm=1, y1_mm=1, x2_mm=2, y2_mm=2)
    with pytest.raises(KeyError, match="no item with uuid"):
        fn(uuid="nope")


def test_remove_item_refuses_a_symbol(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    s = ed.find_symbol_by_reference(sch_io.parse_file(blank_project["sch"]), "R1")
    with pytest.raises(ValueError, match="remove_symbol"):
        _call(mcp, "remove_item", uuid=ed.get_uuid(s))


def test_move_item_needs_exactly_one_target(blank_project):
    fn = _mcp_with_sch_tools()._tool_manager.get_tool("move_item").fn
    with pytest.raises(ValueError, match="exactly one"):
        fn(x_mm=0, y_mm=0)
    with pytest.raises(ValueError, match="exactly one"):
        fn(x_mm=0, y_mm=0, reference="R1", uuid="u")


def test_move_item_rotates_a_symbol_found_by_uuid(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    s = ed.find_symbol_by_reference(sch_io.parse_file(blank_project["sch"]), "R1")
    res = _call(mcp, "move_item", uuid=ed.get_uuid(s), x_mm=76.2, y_mm=63.5, rotation=90)
    assert res["kind"] == "symbol" and res["reference"] == "R1"
    at = sch_io.find_child(
        ed.find_symbol_by_reference(sch_io.parse_file(blank_project["sch"]), "R1"), "at")
    assert [at[1], at[2], at[3]] == [76.2, 63.5, 90]


def test_set_symbol_flags_sets_several_and_needs_one(blank_project, tmp_path, monkeypatch):
    mcp = _make_mcp_with_fixture_index(monkeypatch, tmp_path)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="10k", x_mm=100.33, y_mm=100.33)
    res = _call(mcp, "set_symbol_flags", reference="R1", dnp=True, on_board=False)
    assert res["flags"] == {"dnp": True, "on_board": False}
    flags = _call(mcp, "get_symbol_properties", reference="R1")["flags"]
    assert flags["dnp"] is True and flags["on_board"] is False and flags["in_bom"] is True
    with pytest.raises(ValueError, match="at least one flag"):
        _call(mcp, "set_symbol_flags", reference="R1")


# --------------------------------------------------------------------------- #
# OP-59 — multi-unit parts: place every unit, swap every unit
# --------------------------------------------------------------------------- #

_FONT = "(effects (font (size 1.27 1.27)))"


def _pin(kind, x, angle, name, number):
    return (f'(pin {kind} line (at {x} 0 {angle}) (length 2.54) '
            f'(name "{name}" {_FONT}) (number "{number}" {_FONT}))')


def _dual(name):
    """A two-unit part: unit A pins 1/2, unit B pins 3/4, pin 8 common."""
    props = "".join(
        f'(property "{k}" "{v}" (at 0 0 0) {_FONT})'
        for k, v in (("Reference", "U"), ("Value", name), ("Footprint", ""),
                     ("Datasheet", ""), ("Description", "")))
    return (f'(symbol "{name}" (exclude_from_sim no) (in_bom yes) (on_board yes) {props}'
            f'(symbol "{name}_0_1" (pin power_in line (at 0 7.62 270) (length 2.54) '
            f'(name "V+" {_FONT}) (number "8" {_FONT})))'
            f'(symbol "{name}_1_1" {_pin("input", -7.62, 0, "A", 1)} '
            f'{_pin("output", 7.62, 180, "Y", 2)})'
            f'(symbol "{name}_2_1" {_pin("input", -7.62, 0, "A", 3)} '
            f'{_pin("output", 7.62, 180, "Y", 4)}))')


def _mcp_with_dual_lib(monkeypatch, tmp_path):
    from mcp.server.fastmcp import FastMCP

    sym_dir = tmp_path / "duals"
    sym_dir.mkdir()
    (sym_dir / "Duals.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20251024) (generator "kicad_symbol_editor") '
        f'(generator_version "10.0") {_dual("DualA")} {_dual("DualB")})', "utf-8")
    idx = kicad_libs.build_index(symbol_dirs=[sym_dir], footprint_dirs=[])
    monkeypatch.setattr(lib_tools, "load_cache", lambda: idx)
    monkeypatch.setattr(lib_tools, "_index", None)
    mcp = FastMCP("test")
    sch_tools.register(mcp)
    lib_tools.register(mcp)
    return mcp


class TestMultiUnit:
    def test_another_unit_of_a_placed_part_can_be_added(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _mcp_with_dual_lib(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9", value="DualA",
              x_mm=50.8, y_mm=50.8, footprint="Package_SO:SOIC-8", fields={"MPN": "X1"})
        res = _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                    value="DualA", x_mm=101.6, y_mm=50.8, unit=2)
        assert (res["unit"], res["unit_count"]) == (2, 2)

        tree = sch_io.parse_file(blank_project["sch"])
        units = ed.symbols_by_reference(tree, "U9")
        assert [ed.symbol_unit(u) for u in units] == [1, 2]
        b = units[1]
        assert [p[1] for p in sch_io.find_children(b, "pin")] == ["8", "3", "4"]
        assert ed.get_symbol_property(b, "Footprint") == "Package_SO:SOIC-8"
        assert ed.get_symbol_property(b, "MPN") == "X1"
        inst_unit = sch_io.find_child(sch_io.find_child(sch_io.find_child(
            sch_io.find_child(b, "instances"), "project"), "path"), "unit")
        assert inst_unit[1] == 2

    def test_a_duplicate_or_impossible_unit_is_refused(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _mcp_with_dual_lib(monkeypatch, tmp_path)
        _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9", value="DualA",
              x_mm=50.8, y_mm=50.8)
        with pytest.raises(ValueError, match="unit 1 already exists"):
            _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                  value="DualA", x_mm=101.6, y_mm=50.8)
        with pytest.raises(ValueError, match="unit 3 does not exist"):
            _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                  value="DualA", x_mm=101.6, y_mm=50.8, unit=3)
        with pytest.raises(ValueError, match="already exists"):
            _call(mcp, "add_symbol", lib_id="Duals:DualB", reference="U9",
                  value="DualA", x_mm=101.6, y_mm=50.8, unit=2)
        with pytest.raises(ValueError, match="share one Value"):
            _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                  value="other", x_mm=101.6, y_mm=50.8, unit=2)

    def test_replace_symbol_swaps_every_unit(self, blank_project, tmp_path, monkeypatch):
        mcp = _mcp_with_dual_lib(monkeypatch, tmp_path)
        for unit, x in ((1, 50.8), (2, 101.6)):
            _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                  value="DualA", x_mm=x, y_mm=50.8, unit=unit)
        res = _call(mcp, "replace_symbol", reference="U9", lib_id="Duals:DualB",
                    pin_map={"1": "1", "2": "2", "3": "3", "4": "4", "8": "8"})
        assert res["units_replaced"] == [1, 2]
        assert {e["unit"] for e in res["reconnected"]} == {1, 2}

        tree = sch_io.parse_file(blank_project["sch"])
        units = ed.symbols_by_reference(tree, "U9")
        assert [sch_io.find_child(u, "lib_id")[1] for u in units] == ["Duals:DualB"] * 2
        assert [ed.symbol_unit(u) for u in units] == [1, 2]
        assert ed.find_lib_symbol_def(tree, "Duals:DualA") is None  # no unit uses it

    def test_an_unknown_pin_in_pin_map_changes_nothing(
        self, blank_project, tmp_path, monkeypatch
    ):
        mcp = _mcp_with_dual_lib(monkeypatch, tmp_path)
        for unit, x in ((1, 50.8), (2, 101.6)):
            _call(mcp, "add_symbol", lib_id="Duals:DualA", reference="U9",
                  value="DualA", x_mm=x, y_mm=50.8, unit=unit)
        before = blank_project["sch"].read_bytes()
        with pytest.raises(KeyError, match=r"\['9'\]"):
            _call(mcp, "replace_symbol", reference="U9", lib_id="Duals:DualB",
                  pin_map={"9": "1"})
        assert blank_project["sch"].read_bytes() == before

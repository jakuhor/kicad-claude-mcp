"""Hierarchical schematics + multi-layer PCBs.

Strategy:
- Unit tests for the layer-name and stackup builders.
- Unit tests for sheet operations on synthetic trees.
- @pytest.mark.slow: real kicad-cli runs against:
    1) a 12-layer board with inner-layer tracks
    2) a 2-level hierarchical schematic
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_claude import state
from kicad_claude.adapters import pcb_editor as pcb_ed
from kicad_claude.adapters import pcb_layers, sch_editor as sch_ed, sch_io
from kicad_claude.indexer import kicad_libs
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.tools.pcb import layout as pcb_tools
from kicad_claude.tools.sch import schematic as sch_tools
from kicad_claude.utils.kicad_paths import find_kicad_cli, find_symbol_lib_dirs

FIXTURES = Path(__file__).parent / "fixtures"


# ===== Layer builders ====================================================== #


def test_copper_layer_names_for_supported_counts():
    assert pcb_layers.copper_layer_names(2) == ["F.Cu", "B.Cu"]
    assert pcb_layers.copper_layer_names(4) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert len(pcb_layers.copper_layer_names(12)) == 12
    assert pcb_layers.copper_layer_names(12)[0] == "F.Cu"
    assert pcb_layers.copper_layer_names(12)[-1] == "B.Cu"
    assert pcb_layers.copper_layer_names(12)[1:-1] == [f"In{k}.Cu" for k in range(1, 11)]


def test_copper_layer_id_matches_kicad_pattern():
    # Empirically verified against pcbnew's SetCopperLayerCount output
    assert pcb_layers.copper_layer_id("F.Cu") == 0
    assert pcb_layers.copper_layer_id("B.Cu") == 2
    assert pcb_layers.copper_layer_id("In1.Cu") == 4
    assert pcb_layers.copper_layer_id("In2.Cu") == 6
    assert pcb_layers.copper_layer_id("In10.Cu") == 22


def test_copper_layer_count_must_be_even_and_in_range():
    with pytest.raises(ValueError):
        pcb_layers.copper_layer_names(3)
    with pytest.raises(ValueError):
        pcb_layers.copper_layer_names(0)
    with pytest.raises(ValueError):
        pcb_layers.copper_layer_names(34)


def test_build_layers_block_has_signal_and_user_layers():
    block = pcb_layers.build_layers_block(4)
    # Skip header symbol; should have 4 signal rows + 18 user rows.
    rows = block[1:]
    signal_rows = [r for r in rows if str(r[2]) == "signal"]
    user_rows = [r for r in rows if str(r[2]) == "user"]
    assert len(signal_rows) == 4
    assert len(user_rows) == 18


def test_build_stackup_total_thickness_near_target():
    """Sanity: dielectric thickness chosen so total ≈ TARGET_BOARD_THICKNESS_MM."""
    for n in (2, 4, 6, 12):
        diel_t = pcb_layers._dielectric_thickness(n)
        total = n * pcb_layers.COPPER_THICKNESS_MM + (n - 1) * diel_t
        assert abs(total - pcb_layers.TARGET_BOARD_THICKNESS_MM) < 0.01


# ===== set_copper_layer_count on a tree ==================================== #


@pytest.fixture
def blank_project(tmp_path: Path):
    state.clear_active()
    files = write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")
    yield files
    state.clear_active()


def test_set_copper_layer_count_round_trip(blank_project):
    tree = sch_io.parse_file(blank_project["pcb"])
    assert pcb_ed.get_copper_layer_count(tree) == 2

    pcb_ed.set_copper_layer_count(tree, 6)
    assert pcb_ed.get_copper_layer_count(tree) == 6
    names = pcb_ed.get_copper_layer_names(tree)
    assert names == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]

    # Bring back down to 2; user layers must remain intact.
    pcb_ed.set_copper_layer_count(tree, 2)
    assert pcb_ed.get_copper_layer_count(tree) == 2


def test_set_copper_layer_count_rejects_invalid(blank_project):
    tree = sch_io.parse_file(blank_project["pcb"])
    with pytest.raises(ValueError):
        pcb_ed.set_copper_layer_count(tree, 3)
    with pytest.raises(ValueError):
        pcb_ed.set_copper_layer_count(tree, 0)


# ===== set_layer_count tool ================================================ #


def test_set_layer_count_tool(blank_project, monkeypatch):
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    pcb_tools.register(mcp)

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    res = call("set_layer_count", n=8)
    assert res["copper_layers"] == 8
    assert res["layer_names"] == ["F.Cu", *[f"In{k}.Cu" for k in range(1, 7)], "B.Cu"]

    tree = sch_io.parse_file(blank_project["pcb"])
    assert pcb_ed.get_copper_layer_count(tree) == 8


# ===== Hierarchical sheet helpers (unit) =================================== #


def test_add_sheet_node_appends_and_blocks_duplicates(blank_project):
    tree = sch_io.parse_file(blank_project["sch"])
    sch_ed.add_sheet_node(
        tree, sheet_name="PSU", sheet_filename="psu.kicad_sch",
        x_mm=50, y_mm=50, width_mm=30, height_mm=20, project_name="p",
    )
    sheets = sch_ed.list_sheets(tree)
    assert len(sheets) == 1
    assert sheets[0]["name"] == "PSU"
    # Adding same filename again raises
    with pytest.raises(ValueError):
        sch_ed.add_sheet_node(
            tree, sheet_name="OtherName", sheet_filename="psu.kicad_sch",
            x_mm=20, y_mm=20, width_mm=10, height_mm=10, project_name="p",
        )


def test_add_hierarchical_label_validates_shape(blank_project):
    tree = sch_io.parse_file(blank_project["sch"])
    sch_ed.add_hierarchical_label(
        tree, net_name="+5V", x_mm=50, y_mm=50, shape="input",
    )
    labels = sch_io.find_children(tree, "hierarchical_label")
    assert len(labels) == 1
    with pytest.raises(ValueError):
        sch_ed.add_hierarchical_label(
            tree, net_name="X", x_mm=0, y_mm=0, shape="bogus",
        )


# ===== Hierarchy via the MCP tool layer ==================================== #


def _patched_index_with_minilib(tmp_path):
    sym_dir = tmp_path / "syms"
    sym_dir.mkdir()
    shutil.copy(FIXTURES / "MiniLib.kicad_sym", sym_dir / "MiniLib.kicad_sym")
    return kicad_libs.build_index(symbol_dirs=[sym_dir], footprint_dirs=[])


def _make_mcp(monkeypatch, idx):
    from mcp.server.fastmcp import FastMCP
    monkeypatch.setattr(lib_tools, "load_cache", lambda: idx)
    monkeypatch.setattr(lib_tools, "_index", None)
    mcp = FastMCP("t")
    sch_tools.register(mcp)
    lib_tools.register(mcp)
    return mcp


def _call(mcp, name, **kw):
    return mcp._tool_manager.get_tool(name).fn(**kw)


def test_hierarchy_round_trip(blank_project, tmp_path, monkeypatch):
    idx = _patched_index_with_minilib(tmp_path)
    mcp = _make_mcp(monkeypatch, idx)

    # Initially on root
    assert _call(mcp, "get_active_sheet")["active_sheet"] == "root"

    # Create a child and switch to it
    res = _call(mcp, "add_sheet", sheet_name="Power", x_mm=70, y_mm=120)
    assert Path(res["child_path"]).is_file()

    sheets = _call(mcp, "list_sheets")
    assert sheets["count"] == 1
    assert sheets["children"][0]["name"] == "Power"

    _call(mcp, "set_active_sheet", sheet="Power")
    assert _call(mcp, "get_active_sheet")["active_sheet"] == "power.kicad_sch"

    # Add a symbol in the child — instance path must reference root_uuid + sheet_uuid
    _call(mcp, "add_symbol",
          lib_id="MiniLib:Resistor", reference="R1", value="10k",
          x_mm=80, y_mm=80)
    _call(mcp, "add_hierarchical_label",
          net="+5V", x_mm=60, y_mm=80, shape="input")

    # Back to root + add a sheet pin
    _call(mcp, "set_active_sheet", sheet="root")
    _call(mcp, "add_sheet_pin",
          sheet_name="Power", pin_name="+5V", shape="input",
          x_mm=70, y_mm=130)

    # Verify symbol instance path in the child file uses /<root>/<sheet>
    proj = state.get_active()
    child_tree = sch_io.parse_file(proj.path / "power.kicad_sch")
    r1 = sch_ed.find_symbol_by_reference(child_tree, "R1")
    assert r1 is not None
    instances = sch_io.find_child(r1, "instances")
    project_node = sch_io.find_child(instances, "project")
    path_node = sch_io.find_child(project_node, "path")
    instance_path = path_node[1]
    # Should be "/<root_uuid>/<sheet_uuid>" — two segments after the leading '/'
    parts = instance_path.strip("/").split("/")
    assert len(parts) == 2

    # Root has a (sheet ...) with one (pin "+5V" ...)
    root_tree = sch_io.parse_file(proj.sch_path)
    sheet_node = sch_ed.find_sheet_by_name(root_tree, "Power")
    pins = [c for c in sheet_node[1:] if sch_io.is_call(c, "pin")]
    assert any(p[1] == "+5V" for p in pins)


def test_set_active_sheet_root_returns_to_proj_sch(blank_project, tmp_path, monkeypatch):
    idx = _patched_index_with_minilib(tmp_path)
    mcp = _make_mcp(monkeypatch, idx)
    _call(mcp, "add_sheet", sheet_name="X")
    _call(mcp, "set_active_sheet", sheet="X")
    _call(mcp, "set_active_sheet", sheet="")  # back to root
    assert _call(mcp, "get_active_sheet")["active_sheet"] == "root"


def test_hierarchical_label_refused_on_root(blank_project, tmp_path, monkeypatch):
    idx = _patched_index_with_minilib(tmp_path)
    mcp = _make_mcp(monkeypatch, idx)
    with pytest.raises(RuntimeError, match="sub-sheet"):
        _call(mcp, "add_hierarchical_label", net="X", x_mm=10, y_mm=10)


# ===== Acceptance: kicad-cli erc on a hierarchical project ================= #


@pytest.mark.slow
def test_acceptance_hierarchy_kicad_cli(tmp_path):
    cli = find_kicad_cli()
    if not cli or not find_symbol_lib_dirs():
        pytest.skip("kicad-cli or KiCAD libs not available")
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built")

    state.clear_active()
    lib_tools._index = cached

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    sch_tools.register(mcp)
    lib_tools.register(mcp)

    files = write_blank_project(tmp_path / "h", "h")
    state.set_active(tmp_path / "h", "h")

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    # Root: power supply on a sub-sheet, peripherals on another
    call("add_sheet", sheet_name="PSU", x_mm=50, y_mm=140)
    call("add_sheet", sheet_name="Periph", x_mm=110, y_mm=140)

    # Inside PSU: +5V → R1 → GND
    call("set_active_sheet", sheet="PSU")
    call("add_power_symbol", net="+5V", x_mm=60, y_mm=120)
    call("add_symbol", lib_id="Device:R", reference="R1", value="10k",
         x_mm=60, y_mm=90)
    call("add_power_symbol", net="GND", x_mm=60, y_mm=70)

    # Inside Periph: another resistor
    call("set_active_sheet", sheet="Periph")
    call("add_symbol", lib_id="Device:R", reference="R2", value="1k",
         x_mm=60, y_mm=90)

    # Back to root
    call("set_active_sheet", sheet="")

    # kicad-cli must parse the hierarchy
    r = subprocess.run(
        [str(cli), "sch", "erc", "--format", "json", str(files["sch"])],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"erc failed: stderr={r.stderr[-300:]}"
    state.clear_active()


@pytest.mark.slow
def test_acceptance_12_layer_pcb_drc_clean(tmp_path):
    cli = find_kicad_cli()
    if not cli or not find_symbol_lib_dirs():
        pytest.skip("kicad-cli or KiCAD libs not available")
    cached = kicad_libs.load_cache()
    if cached is None:
        pytest.skip("library index not built")

    state.clear_active()
    lib_tools._index = cached

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    pcb_tools.register(mcp)

    files = write_blank_project(tmp_path / "deep", "deep")
    state.set_active(tmp_path / "deep", "deep")

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_layer_count", n=12)
    call("set_board_outline", width_mm=80, height_mm=60)
    # Add tracks scattered across copper layers
    call("add_track", x1_mm=20, y1_mm=20, x2_mm=60, y2_mm=20, layer="F.Cu")
    call("add_track", x1_mm=20, y1_mm=25, x2_mm=60, y2_mm=25, layer="In3.Cu")
    call("add_track", x1_mm=20, y1_mm=30, x2_mm=60, y2_mm=30, layer="In7.Cu")
    call("add_track", x1_mm=20, y1_mm=35, x2_mm=60, y2_mm=35, layer="B.Cu")

    r = subprocess.run(
        [str(cli), "pcb", "drc", "--format", "json", "-o",
         str(tmp_path / "drc.json"), str(files["pcb"])],
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
    )
    assert r.returncode == 0, f"drc parse failed: stderr={r.stderr[-300:]}"

    drc = json.loads((tmp_path / "drc.json").read_text())
    # No tracks-on-undefined-layer errors should appear (would mean layers
    # block doesn't actually contain those copper layers).
    bad = [
        v for v in drc.get("violations", [])
        if "layer" in (v.get("description") or "").lower()
        and "undefined" in (v.get("description") or "").lower()
    ]
    assert not bad, f"unexpected layer-related violations: {bad}"
    state.clear_active()


def test_root_selected_by_filename_is_root(blank_project, tmp_path, monkeypatch):
    """set_active_sheet('<root>.kicad_sch') then add_symbol
    raised 'not registered in the root schematic'."""
    idx = _patched_index_with_minilib(tmp_path)
    mcp = _make_mcp(monkeypatch, idx)
    _call(mcp, "add_sheet", sheet_name="X")
    res = _call(mcp, "set_active_sheet", sheet="p.kicad_sch")
    assert res["active_sheet"] == "root"
    assert state.get_active_sheet_filename() is None
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="1k", x_mm=50.8, y_mm=50.8)
    root = sch_io.parse_file(blank_project["sch"])
    syms = [s for s in sch_io.find_children(root, "symbol")
            if sch_io.get_property(s, "Reference") == "R1"]
    assert len(syms) == 1
    paths = sch_io.find_deep(syms[0], "path")
    root_uuid = sch_io.find_child(root, "uuid")[1]
    assert any(p[1] == f"/{root_uuid}" for p in paths)


def test_list_components_sheet_argument(blank_project, tmp_path, monkeypatch):
    """List one sheet without switching the active one."""
    from kicad_claude.tools.core import project as project_tools
    idx = _patched_index_with_minilib(tmp_path)
    mcp = _make_mcp(monkeypatch, idx)
    project_tools.register(mcp)
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R1",
          value="1k", x_mm=50.8, y_mm=50.8)
    _call(mcp, "add_sheet", sheet_name="Power")
    _call(mcp, "set_active_sheet", sheet="Power")
    _call(mcp, "add_symbol", lib_id="MiniLib:Resistor", reference="R2",
          value="2k", x_mm=50.8, y_mm=50.8)
    _call(mcp, "set_active_sheet", sheet="")

    assert [c["reference"] for c in _call(mcp, "list_components", sheet="Power")] == ["R2"]
    power_file = _call(mcp, "list_components", sheet="Power")[0]["sheet"]
    assert [c["reference"] for c in _call(mcp, "list_components", sheet=power_file)] == ["R2"]
    assert [c["reference"] for c in _call(mcp, "list_components", sheet="root")] == ["R1"]
    assert state.get_active_sheet_filename() is None  # active sheet untouched
    with pytest.raises(KeyError):
        _call(mcp, "list_components", sheet="Nope")
    with pytest.raises(ValueError):
        _call(mcp, "list_components", sheet="Power", scope="all")


# ===== Optional sheet / board argument (OP-16) ============================= #


def _sch_pcb_mcp():
    from mcp.server.fastmcp import FastMCP

    from kicad_claude.tools.pcb import layout as pcb_layout
    from kicad_claude.tools.sch import schematic as sch_schematic

    mcp = FastMCP("t")
    sch_schematic.register(mcp)
    pcb_layout.register(mcp)
    return mcp, lambda _tool, **kw: mcp._tool_manager.get_tool(_tool).fn(**kw)


def test_sheet_argument_edits_that_sheet_and_keeps_the_active_one(blank_project):
    mcp, call = _sch_pcb_mcp()
    call("add_sheet", sheet_name="Power", sheet_filename="power.kicad_sch")
    assert state.get_active_sheet_filename() is None
    call("add_label", net="VIN", x_mm=50.8, y_mm=50.8, sheet="power.kicad_sch")
    call("add_label", net="VOUT", x_mm=63.5, y_mm=50.8, sheet="Power")   # by sheet name
    root = blank_project["sch"].parent
    child = sch_io.parse_file(root / "power.kicad_sch")
    assert sorted(lb[1] for lb in sch_io.find_children(child, "label")) == ["VIN", "VOUT"]
    assert sch_io.find_children(sch_io.parse_file(blank_project["sch"]), "label") == []
    assert state.get_active_sheet_filename() is None          # still root
    with pytest.raises(KeyError, match="no sheet named"):
        call("add_label", net="X", x_mm=0, y_mm=0, sheet="Nope")
    assert state.get_active_sheet_filename() is None


def test_sheet_edits_name_their_sheet_and_warn_on_an_implicit_child(blank_project):
    """OP-49: every sheet-level result names the sheet it acted on; with no
    `sheet` while a child is active, it warns."""
    mcp, call = _sch_pcb_mcp()
    call("add_sheet", sheet_name="Power", sheet_filename="power.kicad_sch")
    out = call("add_label", net="A", x_mm=50.8, y_mm=50.8)
    assert out["sheet"] == "root" and "warnings" not in out
    call("set_active_sheet", sheet="Power")
    out = call("add_label", net="B", x_mm=63.5, y_mm=50.8)
    assert out["sheet"] == "power.kicad_sch"
    assert any("active sheet power.kicad_sch" in w for w in out["warnings"])
    out = call("add_label", net="C", x_mm=76.2, y_mm=50.8, sheet="root")
    assert out["sheet"] == "root" and "warnings" not in out
    call("set_active_sheet", sheet="")


def test_hier_labels_and_sheet_pins_as_batch_ops(blank_project):
    """OP-54: `hier_label` / `sheet_pin` ops in edit_schematic; a pin off
    the block edge or a hier label on the root is refused."""
    from kicad_claude.tools.sch import batch

    mcp, call = _sch_pcb_mcp()
    batch.register(mcp)
    call("add_sheet", sheet_name="Power", sheet_filename="power.kicad_sch",
         x_mm=50.8, y_mm=50.8, width_mm=25.4, height_mm=20.32)
    call("edit_schematic", sheet="Power", ops=[
        {"op": "hier_label", "net": "VIN", "x_mm": 25.4, "y_mm": 25.4, "shape": "input"},
        {"op": "hier_label", "net": "VOUT", "x_mm": 76.2, "y_mm": 25.4,
         "shape": "output", "orientation": "left"}])
    child = sch_io.parse_file(blank_project["sch"].parent / "power.kicad_sch")
    assert sorted(n[1] for n in sch_io.find_children(child, "hierarchical_label")) == [
        "VIN", "VOUT"]
    call("edit_schematic", sheet="root", ops=[
        {"op": "sheet_pin", "sheet": "Power", "name": "VIN", "x_mm": 50.8, "y_mm": 55.88},
        {"op": "sheet_pin", "sheet": "Power", "name": "VOUT", "shape": "output",
         "x_mm": 76.2, "y_mm": 55.88}])
    root = sch_io.parse_file(blank_project["sch"])
    pins = {p[1]: sch_io.find_child(p, "at")[3]
            for p in sch_io.find_children(root[[i for i, n in enumerate(root)
                                                if sch_io.head_of(n) == "sheet"][0]], "pin")}
    assert pins == {"VIN": 180, "VOUT": 0}
    with pytest.raises(ValueError, match="not on the edge"):
        call("edit_schematic", ops=[
            {"op": "sheet_pin", "sheet": "Power", "name": "X", "x_mm": 60.96, "y_mm": 60.96}])
    with pytest.raises(ValueError, match="child sheet"):
        call("edit_schematic", ops=[{"op": "hier_label", "net": "X", "x_mm": 0, "y_mm": 0}])


def test_board_argument_edits_that_board(blank_project):
    mcp, call = _sch_pcb_mcp()
    call("add_board", name="breakout")
    call("set_active_board", filename="")                      # back to the main board
    second = next(blank_project["pcb"].parent.glob("*breakout*.kicad_pcb"))
    call("set_board_outline", width_mm=20, height_mm=10, board=second.name)
    assert state.get_active_board_filename() is None
    edge = [r for r in sch_io.find_children(sch_io.parse_file(second), "gr_rect")]
    assert edge and not sch_io.find_children(sch_io.parse_file(blank_project["pcb"]), "gr_rect")


def test_sheet_and_board_arguments_are_in_the_schemas(blank_project):
    import asyncio

    mcp, _ = _sch_pcb_mcp()
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["add_wire"].inputSchema["properties"]["sheet"]["type"] == "string"
    assert "sheet" not in tools["add_wire"].inputSchema.get("required", [])
    assert tools["add_track"].inputSchema["properties"]["board"]["type"] == "string"


def test_remove_sheet_pin_and_sheet_block(blank_project):
    """OP-72: a pin goes alone; a block with parts below it needs a yes, and
    its file is never deleted."""
    from kicad_claude.tools.sch import batch

    mcp, call = _sch_pcb_mcp()
    batch.register(mcp)
    call("add_sheet", sheet_name="Power", sheet_filename="power.kicad_sch",
         x_mm=50.8, y_mm=50.8, width_mm=25.4, height_mm=20.32)
    root, child = blank_project["sch"], blank_project["sch"].parent / "power.kicad_sch"
    call("edit_schematic", sheet="root", ops=[
        {"op": "sheet_pin", "sheet": "Power", "name": "VIN", "x_mm": 50.8, "y_mm": 55.88},
        {"op": "sheet_pin", "sheet": "Power", "name": "VOUT", "x_mm": 76.2, "y_mm": 55.88},
        {"op": "wire", "x1_mm": 38.1, "y1_mm": 55.88, "x2_mm": 50.8, "y2_mm": 55.88}])

    before = root.read_text(encoding="utf-8")
    call("edit_schematic", sheet="root", ops=[{"op": "remove", "sheet": "Power", "pin": "VIN"}])
    after = root.read_text(encoding="utf-8")
    start = before.index('\t\t(pin "VIN"')
    end = before.index('\t\t(pin "VOUT"')
    assert after == before[:start] + before[end:]            # nothing else moved
    with pytest.raises(ValueError, match="no pin 'VIN'"):
        call("edit_schematic", ops=[{"op": "remove", "sheet": "Power", "pin": "VIN"}])

    call("edit_schematic", sheet="Power", ops=[
        {"op": "symbol", "lib_id": "Device:R", "ref": "R1", "value": "1k",
         "x_mm": 50.8, "y_mm": 50.8}])
    kept = child.read_bytes()
    with pytest.raises(ValueError, match=r"still holds 1 parts \(R1\)"):
        call("edit_schematic", sheet="root", ops=[{"op": "remove", "sheet": "Power"}])
    assert root.read_text(encoding="utf-8") == after
    out = call("edit_schematic", sheet="root", verbose=True, ops=[
        {"op": "remove", "sheet": "Power", "with_parts": True, "wires": True}])
    assert "R1" in str(out) and "power.kicad_sch" in str(out)
    tree = sch_io.parse_file(root)
    assert not sch_io.find_children(tree, "sheet") and child.read_bytes() == kept
    assert len(sch_io.find_children(tree, "wire")) == 1      # VIN's, its pin was already gone

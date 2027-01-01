"""PCB copper connectivity (the ratsnest).

Strategy, same as phase 16: the acceptance gate first. `kicad-cli pcb drc`
reports unconnected items, so KiCAD's own answer is available for any board.
The gate runs against five of KiCAD's demo boards, which between them cover
2-layer and 4-layer stacks, filled zones, thermal relief, inner-layer planes
reached only through vias, and T-joined tracks.

A negative control matters as much as the positive one: a checker that always
says "routed" passes every fully-routed board. `test_cutting_a_net_is_detected`
removes the copper of one net and requires both KiCAD and this module to notice.
"""

from __future__ import annotations

import collections
import json
import subprocess
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import pcb_netlist as pn
from kicad_claude.adapters import sch_io
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.tools.pcb import layout as pcb_tools
from kicad_claude.utils.kicad_paths import find_kicad_cli

DEMOS = Path("C:/Program Files/KiCad/10.0/share/kicad/demos")
DEMO_BOARDS = [
    DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb",
    DEMOS / "interf_u/interf_u.kicad_pcb",
    DEMOS / "complex_hierarchy/complex_hierarchy.kicad_pcb",
    DEMOS / "pic_programmer/pic_programmer.kicad_pcb",
    DEMOS / "video/video.kicad_pcb",
]


def _drc_unconnected(cli: Path, board: Path, out_dir: Path) -> int:
    out = out_dir / (board.stem + ".drc.json")
    subprocess.run(
        [str(cli), "pcb", "drc", "--format", "json", "--severity-all",
         "-o", str(out), str(board)],
        capture_output=True, text=True, timeout=600,
    )
    report = json.loads(out.read_text(encoding="utf-8"))
    return len(report.get("unconnected_items", []))


# ===== Acceptance gate ===================================================== #


@pytest.mark.slow
@pytest.mark.parametrize("board", DEMO_BOARDS, ids=lambda p: p.stem)
def test_unrouted_count_matches_kicad_drc(board, tmp_path):
    """The gate: same unconnected count as KiCAD's own DRC."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    if not board.is_file():
        pytest.skip(f"demo board not installed: {board}")

    expected = _drc_unconnected(cli, board, tmp_path)
    ours = pn.list_unrouted(sch_io.parse_file(board))
    assert ours["count"] == expected


@pytest.mark.slow
def test_cutting_a_net_is_detected(tmp_path):
    """Negative control — a checker that always says 'routed' must fail here."""
    cli = find_kicad_cli()
    if not cli:
        pytest.skip("no kicad-cli available")
    board = DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb"
    if not board.is_file():
        pytest.skip("demo board not installed")

    tree = sch_io.parse_file(board)
    counts = collections.Counter(
        pn._net_of(n)[0] for n in tree[1:] if sch_io.is_call(n, "segment")
    )
    # A net with several segments, but not the biggest — that one is ground.
    victim = counts.most_common(3)[-1][0]
    removed = 0
    for node in list(tree[1:]):
        if sch_io.is_call(node, "segment") and pn._net_of(node)[0] == victim:
            tree.remove(node)
            removed += 1
    assert removed > 0

    broken = tmp_path / "broken.kicad_pcb"
    sch_io.write_file(broken, tree)

    ours = pn.list_unrouted(sch_io.parse_file(broken))
    assert ours["count"] > 0
    assert ours["count"] == _drc_unconnected(cli, broken, tmp_path)


# ===== Pad geometry ======================================================== #


class TestPadTransform:
    def test_unrotated_pad_is_offset_from_the_footprint_origin(self):
        assert pn.pad_to_board_xy(100.0, 50.0, 0, 2.0, 1.0) == (102.0, 51.0)

    def test_ninety_degrees_rotates_in_kicad_y_down_sense(self):
        # (x, y) -> (y, -x) about the footprint origin.
        assert pn.pad_to_board_xy(100.0, 50.0, 90, 2.0, 0.0) == (100.0, 48.0)

    def test_one_eighty_negates_both(self):
        assert pn.pad_to_board_xy(100.0, 50.0, 180, 2.0, 1.0) == (98.0, 49.0)

    @pytest.mark.slow
    def test_rotated_pads_land_on_their_own_copper(self):
        """The check that picked this sign convention in the first place."""
        board = DEMOS / "interf_u/interf_u.kicad_pcb"
        if not board.is_file():
            pytest.skip("demo board not installed")
        tree = sch_io.parse_file(board)
        tracks = pn._tracks(tree)
        near = 0
        total = 0
        for pad in pn.list_pads(tree):
            if pad["net"] == 0:
                continue
            same = [t for t in tracks if t["net"] == pad["net"]]
            if not same:
                continue
            total += 1
            if any(pn._touches(pad, t) for t in same):
                near += 1
        assert total > 100
        assert near / total > 0.95


class TestPadListing:
    def test_pads_carry_net_and_layers(self):
        board = DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb"
        if not board.is_file():
            pytest.skip("demo board not installed")
        pads = pn.list_pads(sch_io.parse_file(board))
        assert pads
        through = [p for p in pads if p["type"] == "thru_hole"]
        assert through, "the ecc83 demo is a through-hole board"
        assert "F.Cu" in through[0]["layers"] and "B.Cu" in through[0]["layers"]

    def test_find_pad_by_reference(self):
        board = DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb"
        if not board.is_file():
            pytest.skip("demo board not installed")
        tree = sch_io.parse_file(board)
        any_pad = pn.list_pads(tree)[0]
        found = pn.find_pad(tree, any_pad["ref"], any_pad["pad"])
        assert found is not None
        assert found["point"] == any_pad["point"]

    def test_find_pad_returns_none_when_absent(self):
        board = DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb"
        if not board.is_file():
            pytest.skip("demo board not installed")
        assert pn.find_pad(sch_io.parse_file(board), "NOPE99", "1") is None


class TestGeometryHelpers:
    def test_point_segment_distance_perpendicular(self):
        assert pn._point_segment_distance((5.0, 2.0), (0.0, 0.0), (10.0, 0.0)) == 2.0

    def test_point_segment_distance_past_the_end(self):
        assert pn._point_segment_distance((13.0, 0.0), (0.0, 0.0), (10.0, 0.0)) == 3.0

    def test_point_in_polygon(self):
        square = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        assert pn._point_in_polygon((5.0, 5.0), square) is True
        assert pn._point_in_polygon((15.0, 5.0), square) is False

    def test_distance_to_polygon_from_inside(self):
        square = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        assert pn._distance_to_polygon((5.0, 5.0), square) == 5.0

    def test_zone_reaches_a_thermally_relieved_pad(self):
        """The pad centre sits in the pour's hole; spokes still connect it."""
        # A square pour with a square hole punched around the pad.
        ring = [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]
        pad = {"point": (10.0, 10.0), "radius_mm": 0.5}
        assert pn._zone_touches_pad(pad, ring) is True
        far = {"point": (40.0, 40.0), "radius_mm": 0.5}
        assert pn._zone_touches_pad(far, ring) is False


class TestUnfilledZones:
    def test_a_zone_without_fill_data_is_reported(self, tmp_path):
        tree = [
            sch_io.sym("kicad_pcb"),
            [sch_io.sym("version"), 20260206],
            [
                sch_io.sym("zone"),
                [sch_io.sym("net"), 1, "GND"],
                [sch_io.sym("layer"), "F.Cu"],
            ],
        ]
        result = pn.list_unrouted(tree)
        assert result["zones_filled"] is False
        assert result["unfilled_zones"] == 1


# ===== Tool layer ========================================================== #


@pytest.fixture
def blank_project(tmp_path: Path):
    state.clear_active()
    write_blank_project(tmp_path / "rat", "rat")
    state.set_active(tmp_path / "rat", "rat")
    yield tmp_path / "rat"
    state.clear_active()


def _make_mcp():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    pcb_tools.register(mcp)
    lib_tools.register(mcp)
    return mcp


def _call(mcp, tool_name, /, **kwargs):
    return mcp._tool_manager.get_tool(tool_name).fn(**kwargs)


class TestConnectivityTools:
    def test_empty_board_has_nothing_unrouted(self, blank_project):
        res = _call(_make_mcp(), "list_unrouted")
        assert res["count"] == 0

    def test_list_pads_on_an_empty_board(self, blank_project):
        assert _call(_make_mcp(), "list_pads") == []

    def test_get_pad_position_unknown_reference(self, blank_project):
        with pytest.raises(KeyError, match="no pad"):
            _call(_make_mcp(), "get_pad_position", reference="U1", pad="1")

    def test_net_route_status_unknown_net(self, blank_project):
        with pytest.raises(KeyError, match="no net named"):
            _call(_make_mcp(), "net_route_status", net="GND")

    def test_list_pads_unknown_reference(self, blank_project):
        with pytest.raises(KeyError, match="no footprint"):
            _call(_make_mcp(), "list_pads", reference="U99")


@pytest.mark.slow
class TestOnARealBoard:
    """Tool behaviour against a demo board copied into the active project."""

    @pytest.fixture
    def demo_project(self, tmp_path):
        board = DEMOS / "ecc83/ecc83-pp_v2.kicad_pcb"
        if not board.is_file():
            pytest.skip("demo board not installed")
        state.clear_active()
        files = write_blank_project(tmp_path / "demo", "demo")
        Path(files["pcb"]).write_bytes(board.read_bytes())
        state.set_active(tmp_path / "demo", "demo")
        yield files
        state.clear_active()

    def test_routed_board_reports_nothing_unrouted(self, demo_project):
        assert _call(_make_mcp(), "list_unrouted")["count"] == 0

    def test_net_route_status_says_routed(self, demo_project):
        res = _call(_make_mcp(), "net_route_status", net="GND")
        assert res["routed"] is True
        assert len(res["connected_groups"]) == 1
        assert res["pads"] > 1

    def test_get_pad_position_returns_the_net(self, demo_project):
        mcp = _make_mcp()
        pads = _call(mcp, "list_pads")
        first = next(p for p in pads if p["net"])
        res = _call(mcp, "get_pad_position",
                    reference=first["reference"], pad=first["pad"])
        assert res["position_mm"] == first["position_mm"]
        assert res["net"] == first["net"]


# ===== KiCAD 10 names its nets, and drops the net table =================== #
#
# Board format 20260206 writes `(net "GND")` on pads, zones, tracks and vias,
# and no top-level `(net N "name")` table at all. Every fixture above is an
# older board that still has the table, so these tests carry the new shape.


_K10_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(footprint "L:R"
\t\t(layer "F.Cu")
\t\t(uuid "11111111-1111-1111-1111-111111111111")
\t\t(at 100 100)
\t\t(property "Reference" "R1"
\t\t\t(at 0 0 0)
\t\t\t(layer "F.SilkS")
\t\t\t(uuid "11111111-1111-1111-1111-111111111112")
\t\t)
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t\t(net "SIG")
\t\t\t(uuid "11111111-1111-1111-1111-111111111113")
\t\t)
\t)
\t(footprint "L:R"
\t\t(layer "F.Cu")
\t\t(uuid "22222222-2222-2222-2222-222222222221")
\t\t(at 110 100)
\t\t(property "Reference" "R2"
\t\t\t(at 0 0 0)
\t\t\t(layer "F.SilkS")
\t\t\t(uuid "22222222-2222-2222-2222-222222222222")
\t\t)
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t\t(net "SIG")
\t\t\t(uuid "22222222-2222-2222-2222-222222222223")
\t\t)
\t)
)
"""


@pytest.fixture
def k10_board(tmp_path):
    path = tmp_path / "k10.kicad_pcb"
    path.write_text(_K10_BOARD, encoding="utf-8")
    return path


class TestKicad10NamedNets:
    def test_list_nets_finds_nets_without_a_table(self, k10_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(k10_board)
        assert ed.has_net_table(tree) is False
        assert ed.list_nets(tree) == [{"index": None, "name": "SIG"}]
        assert ed.net_exists(tree, "SIG") is True
        assert ed.net_exists(tree, "GND") is False

    def test_pads_report_their_net(self, k10_board):
        pads = pn.list_pads(sch_io.parse_file(k10_board))
        assert [p["net_name"] for p in pads] == ["SIG", "SIG"]

    def test_two_unjoined_pads_read_as_one_missing_link(self, k10_board):
        res = pn.list_unrouted(sch_io.parse_file(k10_board))
        assert res["count"] == 1
        assert res["unrouted"][0]["net"] == "SIG"

    def test_a_track_on_the_net_routes_it(self, k10_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(k10_board)
        node = ed.add_track(tree, 100, 100, 110, 100, width_mm=0.25,
                            layer="F.Cu", net="SIG")
        # The net is written the way this board spells nets: by name.
        assert sch_io.find_child(node, "net")[1] == "SIG"
        assert pn.list_unrouted(tree)["count"] == 0

    def test_a_track_on_an_unknown_net_is_refused(self, k10_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(k10_board)
        with pytest.raises(KeyError, match="not found on this board"):
            ed.add_track(tree, 100, 100, 110, 100, net="NOPE")

    def test_zone_is_written_by_name_and_never_on_net_0(self, k10_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(k10_board)
        zone = ed.add_zone(
            tree, net_name="SIG", layer="B.Cu",
            polygon_mcp=[(90, 90), (120, 90), (120, 120), (90, 120)],
        )
        net_node = sch_io.find_child(zone, "net")
        assert net_node[1] == "SIG"
        assert sch_io.find_child(zone, "net_name") is None
        assert ed.net_of(zone) == "SIG"


class TestLegacyNetTableStillWorks:
    """Boards written before KiCAD 10 keep their index-based net table."""

    @pytest.fixture
    def legacy_board(self, tmp_path):
        text = (_K10_BOARD
                .replace('(version 20260206)', '(version 20250513)')
                .replace('(net "SIG")', '(net 1 "SIG")')
                .replace('(generator "pcbnew")',
                         '(generator "pcbnew")\n\t(net 0 "")\n\t(net 1 "SIG")'))
        path = tmp_path / "legacy.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return path

    def test_table_is_read_and_indices_resolve(self, legacy_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(legacy_board)
        assert ed.has_net_table(tree) is True
        assert ed.list_nets(tree) == [{"index": 1, "name": "SIG"}]
        assert ed.find_net_index(tree, "SIG") == 1

    def test_track_by_name_is_written_as_an_index(self, legacy_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(legacy_board)
        node = ed.add_track(tree, 100, 100, 110, 100, net="SIG")
        assert sch_io.find_child(node, "net")[1] == 1
        assert pn.list_unrouted(tree)["count"] == 0

    def test_zone_on_a_new_net_allocates_a_table_entry(self, legacy_board):
        from kicad_claude.adapters import pcb_editor as ed

        tree = sch_io.parse_file(legacy_board)
        zone = ed.add_zone(
            tree, net_name="GND", layer="B.Cu",
            polygon_mcp=[(90, 90), (120, 90), (120, 120), (90, 120)],
        )
        assert ed.find_net_index(tree, "GND") == 2
        assert sch_io.find_child(zone, "net")[1] == 2
        assert sch_io.find_child(zone, "net_name")[1] == "GND"


# ===== Result size control (defects report 2026-09-20, #7) ================= #


def _fake_ratsnest(_tree):
    """Three missing links on two nets, in the shape `list_unrouted` returns."""
    def link(net, ref, dist):
        return {
            "net": net, "net_number": 1,
            "from": {"ref": ref, "pad": "1", "position_mm": [0.0, 0.0]},
            "to": {"ref": ref, "pad": "2", "position_mm": [float(dist), 0.0]},
            "distance_mm": float(dist),
        }

    return {
        "count": 3,
        "unrouted": [link("GND", "U1", 30), link("GND", "U2", 20), link("VBUS", "U3", 10)],
        "zones_filled": True,
        "unfilled_zones": 0,
    }


class TestUnroutedSummary:
    @pytest.fixture(autouse=True)
    def _fake(self, monkeypatch, blank_project):
        monkeypatch.setattr(pcb_tools.pcb_netlist, "list_unrouted", _fake_ratsnest)

    def test_summary_drops_the_list_but_keeps_the_counts(self):
        res = _call(_make_mcp(), "list_unrouted", summary=True)
        assert res["count"] == 3
        assert res["unrouted"] == []
        assert res["omitted"] == 3
        assert res["by_net"] == [
            {"net": "GND", "missing_links": 2},
            {"net": "VBUS", "missing_links": 1},
        ]

    def test_max_items_caps_the_list_longest_first(self):
        res = _call(_make_mcp(), "list_unrouted", max_items=1)
        assert [i["distance_mm"] for i in res["unrouted"]] == [30.0]
        assert res["omitted"] == 2

    def test_net_filter_restricts_the_result(self):
        res = _call(_make_mcp(), "list_unrouted", net="VBUS")
        assert res["count"] == 1
        assert [i["net"] for i in res["unrouted"]] == ["VBUS"]

    def test_default_call_is_unchanged(self):
        res = _call(_make_mcp(), "list_unrouted")
        assert len(res["unrouted"]) == 3
        assert "omitted" not in res


# ----- escaped net names survive writes ------------------------------------ #

_ESCAPED_BOARD = """
(kicad_pcb
 (footprint "R" (layer "F.Cu") (at 10 10)
  (property "Reference" "U5")
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "Net-(U5-NR{slash}SS)")))
)
"""


def test_writes_keep_the_stored_escaped_net_name():
    import sexpdata
    from kicad_claude.adapters import pcb_editor as ped

    tree = sexpdata.loads(_ESCAPED_BOARD)
    assert ped.stored_net_name(tree, "Net-(U5-NR/SS)") == "Net-(U5-NR{slash}SS)"
    assert ped.stored_net_name(tree, "Net-(U5-NR{slash}SS)") == "Net-(U5-NR{slash}SS)"
    assert ped.stored_net_name(tree, "nope") is None

    # A caller typing the decoded name must still produce the stored spelling.
    seg = ped.add_track(tree, 10, 10, 20, 10, net="Net-(U5-NR/SS)")
    assert sch_io.find_child(seg, "net")[1] == "Net-(U5-NR{slash}SS)"
    via = ped.add_via(tree, 20, 10, net="Net-(U5-NR/SS)")
    assert sch_io.find_child(via, "net")[1] == "Net-(U5-NR{slash}SS)"
    zone = ped.add_zone(tree, net_name="Net-(U5-NR/SS)", layer="F.Cu",
                        polygon_mcp=[(0, 0), (5, 0), (5, 5)])
    assert sch_io.find_child(zone, "net")[1] == "Net-(U5-NR{slash}SS)"
    # Reading back still decodes for display.
    assert ped.net_of(seg) == "Net-(U5-NR/SS)"


def test_netlist_pad_map_keeps_escaped_names(tmp_path):
    from kicad_claude.adapters import kicad_python

    net = tmp_path / "x.net"
    net.write_text('''(export (version "E")
  (nets
    (net (code "1") (name "Net-(U5-NR{slash}SS)") (class "Default")
      (node (ref "U5") (pin "3") (pintype "passive"))
      (node (ref "C29") (pin "1") (pintype "passive")))
    (net (code "2") (name "/400_symetric_analog/+20V")
      (node (ref "U5") (pin "1")))))''', encoding="utf-8")
    m = kicad_python.netlist_pad_map(net)
    assert m["nets"][0] == {"name": "Net-(U5-NR{slash}SS)",
                            "nodes": [["U5", "3"], ["C29", "1"]]}
    assert m["nets"][1]["name"] == "/400_symetric_analog/+20V"


@pytest.mark.slow
def test_update_pcb_keeps_escaped_net_and_fields_scope(tmp_path, monkeypatch):
    """Q7 + Q8 on a real project: a net whose name needs `{slash}`."""
    if find_kicad_cli() is None:
        pytest.skip("kicad-cli not available")
    from kicad_claude.adapters import kicad_python
    if kicad_python.find_kicad_python() is None:
        pytest.skip("KiCAD Python not available")
    cached = lib_tools.load_cache()
    if cached is None:
        pytest.skip("library index not built")
    from mcp.server.fastmcp import FastMCP
    from kicad_claude.tools.sch import schematic as sch_tools
    from kicad_claude.tools.sch import sync as sync_tools

    state.clear_active()
    files = write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")
    monkeypatch.setattr(lib_tools, "_index", cached)
    mcp = FastMCP("t")
    for m in (sch_tools, lib_tools, pcb_tools, sync_tools):
        m.register(mcp)

    def call(n, **k):
        return mcp._tool_manager.get_tool(n).fn(**k)

    call("add_symbol", lib_id="Device:R", reference="R1", value="10k",
         x_mm=100.33, y_mm=80.01, footprint="Resistor_SMD:R_0603_1608Metric")
    call("add_symbol", lib_id="Device:R", reference="R2", value="1k",
         x_mm=120.65, y_mm=80.01, footprint="Resistor_SMD:R_0603_1608Metric")
    a = call("get_pin_position", reference="R1", pin="2")["position_mm"]
    b = call("get_pin_position", reference="R2", pin="1")["position_mm"]
    call("add_wire", x1_mm=a[0], y1_mm=a[1], x2_mm=a[0], y2_mm=a[1] + 5.08)
    call("add_wire", x1_mm=a[0], y1_mm=a[1] + 5.08, x2_mm=b[0], y2_mm=a[1] + 5.08)
    call("add_wire", x1_mm=b[0], y1_mm=a[1] + 5.08, x2_mm=b[0], y2_mm=b[1])
    call("add_label", net="NR/SS", x_mm=a[0], y_mm=a[1] + 5.08)
    call("set_board_outline", width_mm=40, height_mm=30)

    res = call("update_pcb_from_schematic")
    assert res["pad_assignments_made"] == 4 and not res["timed_out"]
    text = files["pcb"].read_text(encoding="utf-8")
    # A local label on the root sheet becomes `/<name>`; KiCAD escapes the
    # name's own slash, the sheet-path slash stays bare.
    assert text.count('(net "/NR{slash}SS")') == 2
    assert '(net "/NR/SS")' not in text

    # Second run changes nothing and does not rewrite the board.
    res = call("update_pcb_from_schematic")
    assert res["pad_nets_changed"] == 0 and res["board_saved"] is False

    # Field-only sync: no netlist stage.
    call("set_symbol_property", reference="R1", name="Value", value="22k")
    res = call("update_pcb_from_schematic", scope="fields")
    assert res["scope"] == "fields" and "netlist_path" not in res
    assert res["fields_synced"]["parts"] == 1 and res["fields_synced"]["fields"]["Value"] == 1
    assert '"22k"' in files["pcb"].read_text(encoding="utf-8")
    state.clear_active()


# ===== OP-20: pour islands, pad outlines, pad-less copper ================== #

_TWO_ISLANDS = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (footprint "T:A" (layer "F.Cu") (at 10 10)
    (property "Reference" "A1" (at 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net "VIN")))
  (footprint "T:B" (layer "F.Cu") (at 30 10)
    (property "Reference" "B1" (at 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net "VIN")))
  (zone (net "VIN") (layer "F.Cu") (name "VIN")
    (polygon (pts (xy 5 5) (xy 35 5) (xy 35 15) (xy 5 15)))
    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))
    (filled_polygon (layer "F.Cu") (pts (xy 25 5) (xy 35 5) (xy 35 15) (xy 25 15))))
  (segment (start 50 50) (end 55 50) (width 0.25) (layer "F.Cu") (net "VIN") (uuid "s1"))
)"""


def test_split_pour_is_two_islands_and_stub_is_reported():
    tree = sexpdata.loads(_TWO_ISLANDS)
    res = pn.list_unrouted(tree)
    assert res["count"] == 1
    assert {res["unrouted"][0]["from"]["ref"], res["unrouted"][0]["to"]["ref"]} == {"A1", "B1"}
    assert [i["items"] for i in res["islands"]] == [{"track": 1}]


_STARVED = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (footprint "T:Q" (layer "F.Cu") (at 20 20)
    (property "Reference" "Q1" (at 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 5.6 4.5) (layers "F.Cu") (net "D")))
  (footprint "T:C" (layer "F.Cu") (at 40 20)
    (property "Reference" "C1" (at 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "D")))
  (zone (net "D") (layer "F.Cu") (name "D")
    (polygon (pts (xy 10 10) (xy 45 10) (xy 45 30) (xy 10 30)))
    (filled_polygon (layer "F.Cu") (pts
      (xy 10 10) (xy 45 10) (xy 45 30) (xy 10 30) (xy 10 10)
      (xy 16.7 16.75) (xy 16.7 23.25) (xy 23.3 23.25) (xy 23.3 16.75) (xy 16.7 16.75))))
)"""


def test_relief_without_spokes_does_not_connect_a_large_pad():
    """The hole edge is 0.5 mm off the pad but inside its bounding circle."""
    tree = sexpdata.loads(_STARVED)
    res = pn.list_unrouted(tree)
    assert res["count"] == 1
    assert {res["unrouted"][0]["from"]["ref"], res["unrouted"][0]["to"]["ref"]} == {"Q1", "C1"}


# ===== Joints that are not on a shared point =============================== #

_JOINT_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (footprint "T:R" (layer "F.Cu") (uuid "f1") (at 10 10 0)
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "A") (uuid "p1")))
  (footprint "T:R" (layer "{0}") (uuid "f2") (at 20 20 0)
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "{0}") (net "A") (uuid "p2")))
  {1})"""


def _seg(x1, y1, x2, y2, layer="F.Cu"):
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.2) (layer "{layer}") (net "A"))'


@pytest.mark.parametrize("flip", [False, True])
def test_a_t_joint_counts_in_either_file_order(flip):
    tracks = [_seg(10, 10, 20, 10), _seg(15, 10, 20, 20)]      # the second ends on the first
    tree = sexpdata.loads(_JOINT_BOARD.format("F.Cu", " ".join(tracks[::-1] if flip else tracks)))
    assert pn.list_unrouted(tree)["count"] == 0


@pytest.mark.parametrize("gap, missing", [(0.2, 0), (0.35, 1)])
def test_a_track_ending_off_centre_in_a_via_is_joined(gap, missing):
    tree = sexpdata.loads(_JOINT_BOARD.format("B.Cu", " ".join([
        _seg(10, 10, 15 - gap, 10),
        '(via (at 15 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "A"))',
        _seg(15, 10, 20, 20, "B.Cu")])))
    assert pn.list_unrouted(tree)["count"] == missing

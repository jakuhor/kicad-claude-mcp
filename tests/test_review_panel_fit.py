"""`check_panel_fit`: parts at a board edge against a wall (OP-77 step 1)."""

from __future__ import annotations

import pytest

from kicad_claude import state
from kicad_claude.adapters import kicad_cli, panel_fit
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.review import release
from kicad_claude.utils.kicad_paths import find_kicad_cli


def _fp(ref, x, y, lib="Lib:Conn", rot=0, layer="F.Cu", extra=""):
    side = layer[0]
    return (f'(footprint "{lib}" (layer "{layer}") (at {x} {y} {rot}) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "{side}.SilkS")) '
            f'(fp_rect (start -2 -3) (end 2 1) (stroke (width 0.1) (type solid)) (layer "{side}.Fab")) '
            f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}")) {extra})')


# 60 x 30 board with a cutout at the lower right corner (x 45 to 60, y from 20)
CORNERS = [(0, 0), (60, 0), (60, 20), (45, 20), (45, 30), (0, 30)]
OUTLINE = " ".join(
    f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))'
    for a, b in zip(CORNERS, CORNERS[1:] + CORNERS[:1]))


def _board(*items):
    return (f'(kicad_pcb (version 20260206) (generator "pcbnew") (general (thickness 1.6)) '
            f'(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (5 "F.SilkS" user) (25 "Edge.Cuts" user) '
            f'(35 "F.Fab" user)) {OUTLINE} {" ".join(items)})')


@pytest.fixture
def fit(tmp_path):
    from mcp.server.fastmcp import FastMCP
    write_blank_project(tmp_path / "demo", "demo")
    proj = state.set_active(tmp_path / "demo", "demo")
    mcp = FastMCP("t")
    release.register(mcp)

    def run(items, **kw):
        proj.pcb_path.write_text(_board(*items), encoding="utf-8")
        before = proj.pcb_path.read_bytes()
        r = mcp._tool_manager.get_tool("check_panel_fit").fn(**kw)
        assert proj.pcb_path.read_bytes() == before
        return r
    yield run
    state.clear_active()


@pytest.fixture
def bodies(monkeypatch):
    """3D bodies without KiCAD: {ref: (x0, y0, x1, y1, z0, z1)}, z from the board bottom."""
    found = {}
    monkeypatch.setattr(panel_fit, "_bodies", lambda pcb, tree, refs, timeout: (
        {r: b for r, b in found.items() if r in refs}, 1.6))
    return found


def _row(r, ref):
    return next(p for p in r["parts"] if p["ref"] == ref)


def test_reach_height_spacing_and_the_cutout(fit, bodies):
    bodies.update(J1=(5, 22, 15, 34, -1, 11.6), J2=(18, 25, 24, 30, 1.6, 4.6), J3=(48, 12, 56, 20.5, 1.6, 5),
                  R1=(30, 10, 31, 11, 1.6, 2))
    r = fit([_fp("J1", 10, 26), _fp("J2", 21, 27), _fp("J3", 52, 15), _fp("R1", 30, 10)],
            edge="bottom", wall_mm=2, wall_gap_mm=1.5)
    assert (r["along_axis"], r["board_edge_mm"], r["wall_mm"]) == ("x", 30, {"inside": 31.5, "outside": 33.5})
    assert [p["ref"] for p in r["parts"]] == ["J1", "J2", "J3"]           # R1 is far from the edge
    assert _row(r, "J1") == {
        "ref": "J1", "along_mm": 10, "source": "3D model", "past_board_edge_mm": 4, "past_wall_inside_mm": 2.5,
        "past_wall_outside_mm": 0.5, "body_along_mm": [5, 15], "above_board_mm": 10, "below_board_mm": 1}
    # J3 sits at the cutout: past its own edge, far behind the wall
    assert (_row(r, "J3")["past_board_edge_mm"], _row(r, "J3")["past_wall_inside_mm"]) == (0.5, -11)
    assert r["spacing"] == [{"between": ["J1", "J2"], "pitch_mm": 11, "body_gap_mm": 3},
                            {"between": ["J2", "J3"], "pitch_mm": 31, "body_gap_mm": 24}]
    assert r["findings"] == []


@pytest.mark.parametrize("edge, at, body, wall", [
    ("top", (30, 2), (28, -3, 32, 4, 1.6, 5), [-1, -3]), ("left", (2, 10), (-3, 8, 4, 12, 1.6, 5), [-1, -3]),
    ("right", (58, 10), (56, 8, 63, 12, 1.6, 5), [61, 63]), ("bottom", (30, 28), (28, 26, 32, 33, 1.6, 5), [31, 33])])
def test_every_edge(fit, bodies, edge, at, body, wall):
    bodies["J1"] = body
    r = fit([_fp("J1", *at)], edge=edge, wall_mm=2, wall_gap_mm=1)
    assert list(r["wall_mm"].values()) == wall
    row = r["parts"][0]
    assert (row["past_board_edge_mm"], row["past_wall_inside_mm"], row["past_wall_outside_mm"]) == (3, 2, 0)
    assert row["along_mm"] == at[r["along_axis"] == "y"] and row["body_along_mm"][1] - row["body_along_mm"][0] == 4


def test_flange_of_a_housing_covers_an_led_and_meets_its_neighbour(fit, bodies):
    """The MADI board: an LED under the flange of a housing that is no footprint."""
    bodies.update(J1=(20, 24, 30, 32, 1.6, 5), J2=(36, 24, 42, 32, 1.6, 5))
    led = dict(lib="LED_SMD:LED_0603")
    items = [_fp("J1", 25, 27), _fp("J2", 39, 27), _fp("D1", 15, 28, **led), _fp("D2", 5, 28, **led),
             _fp("D3", 25, 26, **led), _fp("D4", 15, 5, lib="Diode_SMD:D_SOD-123", extra='(property "MPN" "NE8-LED1")')]
    housing = {"on": "J1", "front_mm": 6, "width_mm": 16, "height_mm": 9, "axis_mm": 1.7,
               "flange_mm": [24, 16], "source": "drawing"}
    r = fit(items, edge="bottom", wall_mm=2, parts={"H": housing})
    assert {x["ref"]: x["covered_by"] for x in r["leds"]} == {
        "D1": {"H": "flange"}, "D2": {}, "D3": {"J1": "body", "H": "flange"}}
    assert next(x for x in r["leds"] if x["ref"] == "D1")["behind_wall_mm"] == 2
    pair = next(s for s in r["spacing"] if s["between"] == ["H", "J2"])
    assert pair == {"between": ["H", "J2"], "pitch_mm": 14, "body_gap_mm": 3, "flange_gap_mm": -1}
    assert {f["kind"] for f in r["findings"]} == {"led_covered", "overlap"}
    # a flange that sits above the LED leaves it free
    r = fit(items, edge="bottom", wall_mm=2, parts={"H": {**housing, "axis_mm": 12}})
    assert r["leds"][1]["covered_by"] == {}


def test_label_under_a_body_and_a_part_without_a_model(fit, bodies):
    bodies["J1"] = (5, 22, 15, 34, 1.6, 11.6)
    text = '(gr_text "{}" (at {} 26) (layer "{}"))'
    r = fit([_fp("J1", 10, 26), _fp("J2", 30, 31, rot=180), text.format("IN", 10, "F.SilkS"),
             text.format("BACK", 10, "B.SilkS"), text.format("OUT", 20, "F.SilkS")], edge="bottom", wall_mm=2)
    assert [f["message"] for f in r["findings"] if f["kind"] == "label_covered"] == [
        "silkscreen text 'IN' is under the body of J1"]
    assert _row(r, "J2")["source"] == "footprint drawing" and _row(r, "J2")["missing"] == ["height_mm"]
    assert _row(r, "J2")["past_board_edge_mm"] == 4                       # the drawing, turned by 180 degrees
    r = fit([_fp("J2", 30, 31)], edge="bottom", wall_mm=2,
            parts={"J2": {"height_mm": 7, "front_mm": 5, "source": "drawing"}})
    assert _row(r, "J2")["above_board_mm"] == 7 and _row(r, "J2")["past_board_edge_mm"] == 6
    assert "missing" not in _row(r, "J2")


@pytest.mark.parametrize("parts, error", [
    ({"J1": {"front_mm": 3}}, "source"), ({"J1": {"front": 3, "source": "x"}}, "allowed keys"),
    ({"X": {"front_mm": 3, "source": "x"}}, "not on the board"), ({"X": {"on": "J9"}}, "not on the board"),
    ({"J1": {"flange_mm": 3, "source": "x"}}, "width along the wall"), ({"J1": {"width_mm": 0, "source": "x"}}, "positive"),
    ({"J1": {"front_mm": "3", "source": "x"}}, "numbers in mm")])
def test_wrong_dimensions_are_refused(fit, bodies, parts, error):
    with pytest.raises(ValueError, match=error):
        fit([_fp("J1", 10, 26)], edge="bottom", wall_mm=2, parts=parts)


@pytest.mark.slow
def test_bodies_from_kicads_own_models(fit):
    """An 0603 resistor (1.6 x 0.8 mm), straight, turned, and on the back."""
    if not find_kicad_cli():
        pytest.skip("needs KiCAD")
    model = ('(attr smd) (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step" '
             '(offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))')
    try:
        r = fit([_fp("R1", 10, 29.8, extra=model), _fp("R2", 20, 29.8, rot=90, extra=model),
                 _fp("R3", 30, 29.8, layer="B.Cu", extra=model)], edge="bottom", wall_mm=2)
    except kicad_cli.KicadCliError as e:
        pytest.skip(str(e))
    r1, r2, r3 = (_row(r, f"R{i}") for i in (1, 2, 3))
    if r1["source"] != "3D model":
        pytest.skip("KiCAD's 3D models are not installed")
    assert r1["body_along_mm"] == pytest.approx([9.2, 10.8], abs=0.05) and r1["past_board_edge_mm"] == pytest.approx(0.2, abs=0.05)
    assert r2["body_along_mm"] == pytest.approx([19.6, 20.4], abs=0.05) and r2["past_board_edge_mm"] == pytest.approx(0.6, abs=0.05)
    assert 0.3 < r1["above_board_mm"] < 0.7 and r1["below_board_mm"] == pytest.approx(0, abs=0.05)
    assert r3["above_board_mm"] < -1.5 and 0.3 < r3["below_board_mm"] < 0.7

"""`check_voltage_spacing`: copper spacing against net voltages (OP-45)."""

from __future__ import annotations

import pytest

from kicad_claude import state
from kicad_claude.adapters import voltage_spacing as vs
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.review import release
from kicad_claude.utils.kicad_paths import find_kicad_cli


@pytest.mark.parametrize("volts, column, need, row", [
    (15, "B4", 0.05, "0-15 V"), (15.1, "B4", 0.05, "16-30 V"), (30, "A6", 0.25, "16-30 V"), (48, "B2", 0.6, "31-50 V"),
    (100, "B3", 1.5, "51-100 V"), (325, "B1", 0.25, "301-500 V"), (600, "B1", 0.5, "> 500 V"),
    (1000, "B2", 5.0, "> 500 V")])
def test_table(volts, column, need, row):
    assert vs.required_mm(volts, column) == (pytest.approx(need), row)


def test_table_never_shrinks_with_the_voltage():
    for column in zip(*vs.TABLE.values()):
        assert list(column) == sorted(column)


def test_ranges():
    power = {"rail_voltages": {"+12V": {"volts": 12, "source": "U1 output"}, "VIN": {"volts": 48, "source": "caller"},
                               "-5V": {"volts": -5, "source": "x"}, "OFF_BOARD": {"volts": 3, "source": "x"}},
             "net_voltages": {"FB": {"volts": 0.8, "source": "dc"}},
             "regulators": [{"name": "U1", "input_net": "VIN", "output_net": "+12V", "switch_net": "SW"},
                            {"name": "U2", "input_net": "VIN", "output_net": "?", "switch_net": "SW2"}]}
    r = vs.ranges(power, {"GND", "+12V", "VIN", "-5V", "SW", "SW2", "FB", "AC"}, {"AC": [325, -325], "VIN": 60})
    assert {n: v[:2] for n, v in r.items()} == {
        "GND": (0, 0), "+12V": (0, 12), "VIN": (0, 60), "-5V": (-5, 0), "SW": (0, 48), "FB": (0, 0.8), "AC": (-325, 325)}
    with pytest.raises(ValueError, match="lowest V"):
        vs.ranges(power, {"AC"}, {"AC": [1, 2, 3]})


_N = iter(range(1, 10 ** 6))


def _uid():
    return f'(uuid "00000000-0000-4000-8000-{next(_N):012d}")'


def _track(net, y, layer="F.Cu", x=(110, 130)):
    return (f'(segment (start {x[0]} {y}) (end {x[1]} {y}) (width 0.2) (layer "{layer}") (net "{net}") {_uid()})')


def _fp(ref, x, y, nets, pitch=1.35):
    pads = " ".join(f'(pad "{i + 1}" smd rect (at {i * pitch} 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "{n}") '
                    f'(clearance 0.01) {_uid()})' for i, n in enumerate(nets))
    return (f'(footprint "Lib:R" (layer "F.Cu") {_uid()} (at {x} {y}) (clearance 0.01) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) {pads})')


def _zone(net, y0, y1, filled=True):
    pts = f"(pts (xy 110 {y0}) (xy 130 {y0}) (xy 130 {y1}) (xy 110 {y1}))"
    return (f'(zone (net "{net}") (layer "F.Cu") {_uid()} (hatch edge 0.5) (connect_pads (clearance 0.9)) '
            f'(min_thickness 0.1) (fill yes) (polygon {pts})'
            + (f' (filled_polygon (layer "F.Cu") {pts})' if filled else "") + ")")


@pytest.fixture
def spacing(tmp_path):
    if not find_kicad_cli():
        pytest.skip("needs kicad-cli")
    from mcp.server.fastmcp import FastMCP
    write_blank_project(tmp_path / "demo", "demo")
    proj = state.set_active(tmp_path / "demo", "demo")
    mcp = FastMCP("t")
    release.register(mcp)

    def run(items, **kw):
        proj.pcb_path.write_text(
            '(kicad_pcb (version 20260206) (generator "pcbnew") (general (thickness 1.6)) (layers (0 "F.Cu" signal) '
            '(4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (1 "F.Mask" user) (5 "F.SilkS" user) '
            '(25 "Edge.Cuts" user)) (gr_rect (start 100 100) (end 160 160) (stroke (width 0.1) (type solid)) '
            '(layer "Edge.Cuts")) ' + " ".join(items) + ")", encoding="utf-8")
        before = proj.pcb_path.read_bytes()
        r = mcp._tool_manager.get_tool("check_voltage_spacing").fn(**kw)
        assert proj.pcb_path.read_bytes() == before
        return r
    yield run
    state.clear_active()


def _found(r):
    return {(*f["nets"], f["severity"]): (f["gap_mm"], f["required_mm"]) for f in r["findings"]}


@pytest.mark.slow
def test_each_layer_and_kind_of_copper(spacing):
    near = pytest.approx
    items = [_track("/it's HV", 105), _track("GND", 105.31),                            # mask: 0.11 < 0.13
             _track("A", 110, "In1.Cu"), _track("GND", 110.29, "In1.Cu"),              # inner: 0.09 < 0.1
             _track("B", 115, "In1.Cu"), _track("GND", 115.31, "In1.Cu"),              # inner: 0.11 is enough
             _fp("R1", 110, 120, ["C", "GND"]),                                         # 0.35 in one part
             _fp("R2", 110, 125, ["D"]), _fp("R3", 111.3, 125, ["GND"]),                # 0.3 < 0.4 between parts
             _track("E", 130), _zone("GND", 130.2, 133),                                # a filled zone at 0.1
             _track("LV", 140), _track("GND", 140.26),                                  # 5 V: 0.06 is enough
             _track("F", 145), _track("DATA", 145.3),                                   # 0.1, voltage not known
             _track("G", 150), _track("H", 150.3)]                                      # 48 V to 40 V
    volts = {**{n: 48 for n in ("/it's HV", "A", "B", "C", "D", "E", "F", "G")}, "H": [40, 40], "LV": 5}
    r = spacing(items, rail_voltages=volts)
    assert _found(r) == {("/it's HV", "GND", "warning"): (near(0.11), 0.13), ("A", "GND", "warning"): (near(0.09), 0.1),
                         ("C", "GND", "info"): (near(0.35), 0.4), ("D", "GND", "warning"): (near(0.3), 0.4),
                         ("E", "GND", "warning"): (near(0.1), 0.13), ("G", "H", "warning"): (near(0.1), 0.13)}
    assert next(f for f in r["findings"] if "D" in f["nets"])["message"].startswith(
        "D to GND, up to 48 V: 0.3 mm, R2.1 to R3.1 on F.Cu at (")
    assert [(n["nets"], n["gap_mm"]) for n in r["near_unknown"]] == [(["DATA", "F"], near(0.1))]
    assert r["nets_without_voltage"] == ["DATA"] and r["notes"] == [] and r["max_volts"] == 48


@pytest.mark.slow
def test_coating_altitude_and_what_cannot_be_checked(spacing):
    items = [_track("HV", 105), _track("GND", 106.2),                                   # 1.0
             _fp("R2", 110, 125, ["HV"]), _fp("R3", 111.45, 125, ["GND"]), _zone("GND", 130, 133, filled=False)]
    r = spacing(items, rail_voltages={"HV": 90})
    assert _found(r) == {("GND", "HV", "warning"): (pytest.approx(0.45), 0.5)} and "1 zone(s)" in r["notes"][0]
    assert _found(spacing(items, rail_voltages={"HV": 90}, coating="conformal")) == {}
    r = spacing(items, rail_voltages={"HV": 90}, coating="none", above_3050m=True)
    assert r["findings"][0]["required_mm"] == 1.5 and "B3" in r["findings"][0]["message"] and r["findings"][0]["places"] == 2
    with pytest.raises(ValueError, match="no such net"):
        spacing(items, rail_voltages={"HV2": 90})

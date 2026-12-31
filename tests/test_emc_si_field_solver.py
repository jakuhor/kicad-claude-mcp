"""`calc_impedance(method="field")`: reference values, grid, stackup (OP-76)."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import field_solver, pcb_layers
from kicad_claude.adapters.field_solver import Section
from kicad_claude.templates.blank import write_blank_project

THIN = 1e-9                                  # the references below are for thin copper


def _k_ratio(k: float) -> float:
    """K(k') / K(k), complete elliptic integrals by the arithmetic-geometric mean."""
    def agm(a, b):
        while abs(a - b) > 1e-14 * a:
            a, b = (a + b) / 2, math.sqrt(a * b)
        return a
    return agm(1, math.sqrt(1 - k * k)) / agm(1, k)


def _hammerstad_jensen(u: float, er: float) -> float:
    """Microstrip, u = w/h (Hammerstad and Jensen, 1980; within 0.2 %)."""
    f = 6 + (2 * math.pi - 6) * math.exp(-((30.666 / u) ** 0.7528))
    z = 376.73 / (2 * math.pi) * math.log(f / u + math.sqrt(1 + 4 / u ** 2))
    a = (1 + math.log((u ** 4 + (u / 52) ** 2) / (u ** 4 + 0.432)) / 49
         + math.log(1 + (u / 18.1) ** 3) / 18.7)
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return z / math.sqrt((er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b))


@pytest.mark.parametrize("w_over_h", [0.3, 1.0, 4.0])
def test_microstrip_against_hammerstad_jensen(w_over_h):
    got = field_solver.impedance(Section(0.2 * w_over_h, 0.2, 4.4, THIN))
    assert got["ohms"] == pytest.approx(_hammerstad_jensen(w_over_h, 4.4), rel=0.004)


@pytest.mark.parametrize("gap", [None, 0.1, 0.3])
def test_stripline_and_edge_coupled_pair_against_cohn(gap):
    """Exact for thin copper (Cohn, 1954 and 1955)."""
    w, b, er = 0.15, 0.4, 4.4
    k = math.tanh(math.pi * w / 2 / b)
    if gap:
        k /= math.tanh(math.pi * (w + gap) / 2 / b)
    exact = 29.979 * math.pi / math.sqrt(er) * _k_ratio(k) * (2 if gap else 1)
    got = field_solver.impedance(Section(w, b / 2, er, THIN, pair_gap=gap, top_height=b / 2))
    assert got["ohms"] == pytest.approx(exact, rel=0.003)
    assert abs(got["ohms"] - exact) < got["error_ohms"]


def test_result_settles_as_the_grid_gets_finer():
    s = Section(0.2, 0.2104, 4.4, 0.035)
    got = field_solver.impedance(s)
    grid = field_solver._grid(s)
    finest = field_solver._ohms(s, *(field_solver._halved(field_solver._halved(g)) for g in grid))
    first, second = got["fine_ohms"] - got["coarse_ohms"], finest - got["fine_ohms"]
    assert 0 < second < first / 2.5
    assert abs(got["ohms"] - finest) < got["error_ohms"]


def test_pair_with_mask_and_pour_against_another_solver():
    """The MADI board's own solver: 98.3 ohm on a 0.01 mm grid. This one gives
    98.33 on that same grid, and 100.5 with cells below 1 um at the corners."""
    s = Section(0.2, 0.2104, 4.4, 0.035, pair_gap=0.18, pour_gap=0.4, mask=0.02)
    assert field_solver.impedance(s)["ohms"] == pytest.approx(100.5, abs=0.3)


def test_mask_pour_and_pair_act_in_the_right_direction():
    z = field_solver.coarse_ohms
    bare = Section(0.2, 0.2, 4.4, 0.035, pair_gap=0.2)
    assert z(replace(bare, mask=0.03)) < z(replace(bare, mask=0.01)) < z(bare)
    assert z(replace(bare, pour_gap=0.15)) < z(replace(bare, pour_gap=0.4)) < z(bare)
    assert z(replace(bare, pour_gap=4)) == pytest.approx(z(bare), rel=0.005)
    assert z(replace(bare, pair_gap=5)) == pytest.approx(2 * z(replace(bare, pair_gap=None)), rel=0.005)
    # a gap that the mask fills completely
    assert z(replace(bare, pair_gap=0.05, mask=0.03)) < z(replace(bare, pair_gap=0.05))


STACKUP = """(kicad_pcb (setup (stackup
 (layer "F.Mask" (type "Top Solder Mask") (thickness 0.03))
 (layer "F.Cu" (type "copper") (thickness 0.035))
 (layer "dielectric 1" (type "prepreg") (thickness 0.1) (material "FR4") (epsilon_r 4)
   addsublayer (thickness 0.1) (material "FR4") (epsilon_r 5))
 (layer "In1.Cu" (type "copper") (thickness 0.0152))
 (layer "dielectric 2" (type "core") (thickness 1.065) (epsilon_r 4.6))
 (layer "In2.Cu" (type "copper") (thickness 0.0152))
 (layer "dielectric 3" (type "prepreg") (thickness 0.3) (epsilon_r 4.4))
 (layer "B.Cu" (type "copper") (thickness 0.07))
 (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.02) (epsilon_r 3.5)))))"""


def test_trace_stackup():
    tree = sexpdata.loads(STACKUP)
    top = pcb_layers.trace_stackup(tree, "F.Cu")
    assert top["below"] == {"layer": "In1.Cu", "height_mm": 0.2, "er": pytest.approx(0.2 / (0.1 / 4 + 0.1 / 5))}
    assert top["copper_mm"] == 0.035 and top["above"] is None
    assert top["mask"] == {"thickness_mm": 0.03, "er": None}
    back = pcb_layers.trace_stackup(tree, "B.Cu")
    assert back["below"]["layer"] == "In2.Cu" and back["below"]["height_mm"] == 0.3
    assert back["mask"] == {"thickness_mm": 0.02, "er": 3.5}
    inner = pcb_layers.trace_stackup(tree, "In1.Cu")
    assert [inner[s]["layer"] for s in ("below", "above")] == ["In2.Cu", "F.Cu"] and inner["mask"] is None
    with pytest.raises(ValueError, match="not a copper layer"):
        pcb_layers.trace_stackup(tree, "In7.Cu")
    with pytest.raises(ValueError, match="no thickness or no epsilon_r"):
        pcb_layers.trace_stackup(sexpdata.loads(STACKUP.replace("(epsilon_r 4.6)", "")), "In1.Cu")
    with pytest.raises(ValueError, match="no stackup"):
        pcb_layers.trace_stackup(sexpdata.loads("(kicad_pcb (setup))"), "F.Cu")


@pytest.fixture
def calc():
    from mcp.server.fastmcp import FastMCP

    from kicad_claude.tools.emc_si import signal_integrity
    mcp = FastMCP("t")
    signal_integrity.register(mcp)
    yield mcp._tool_manager.get_tool("calc_impedance").fn
    state.clear_active()


def test_tool_takes_the_stackup_and_says_what_it_used(calc, tmp_path):
    write_blank_project(tmp_path / "demo", "demo")
    proj = state.set_active(tmp_path / "demo", "demo")
    proj.pcb_path.write_text(STACKUP, encoding="utf-8")
    r = calc(kind="cpwg", width_mm=0.3, gap_mm=0.3, layer="B.Cu", method="field")
    assert r["geometry"] == {
        "dielectric_height_mm": 0.3, "gap_mm": 0.3, "dielectric_constant": 4.4, "copper_thickness_mm": 0.07,
        "layer": "B.Cu", "reference": ["In2.Cu"], "pour_gap_mm": 0.3, "mask_thickness_mm": 0.02,
        "mask_constant": 3.5}
    assert r["field"]["coarse_grid_ohms"] < r["field"]["fine_grid_ohms"] < r["impedance_ohms"]
    same = calc(kind="cpwg", width_mm=0.3, gap_mm=0.3, dielectric_height_mm=0.3, dielectric_constant=4.4,
                copper_thickness_mm=0.07, mask_thickness_mm=0.02, mask_constant=3.5, method="field")
    assert same["impedance_ohms"] == r["impedance_ohms"]
    r = calc(kind="stripline", layer="In1.Cu", target_ohms=50, method="field")
    assert r["geometry"]["reference"] == ["In2.Cu", "F.Cu"] and abs(r["error_ohms"]) <= 0.1
    formula = calc(kind="microstrip", width_mm=0.3, layer="B.Cu")
    assert formula["geometry"]["dielectric_height_mm"] == 0.3 and "field" not in formula
    with pytest.raises(ValueError, match="not centred"):
        calc(kind="stripline", layer="In1.Cu", width_mm=0.2)
    with pytest.raises(ValueError, match="inner layer"):
        calc(kind="microstrip", layer="In1.Cu", width_mm=0.2)


def test_tool_solves_a_pair_between_pours(calc):
    r = calc(kind="differential", target_ohms=100, gap_mm=0.18, pour_gap_mm=0.4, method="field",
             dielectric_height_mm=0.2104, dielectric_constant=4.4)
    assert abs(r["error_ohms"]) <= 0.1 and r["width_mm"] == pytest.approx(0.2025, abs=0.003)
    assert r["geometry"]["mask_thickness_mm"] == 0.02 and r["geometry"]["mask_constant"] == 3.8
    with pytest.raises(ValueError, match="width outside"):
        calc(kind="microstrip", dielectric_height_mm=0.2, target_ohms=500, method="field")


@pytest.mark.parametrize("kw, error", [
    ({"kind": "microstrip", "mask_thickness_mm": 0.02}, "need method='field'"),
    ({"kind": "microstrip", "pour_gap_mm": 0.2, "method": "field"}, "kind='cpwg'"),
    ({"kind": "stripline", "mask_thickness_mm": 0.02, "method": "field"}, "no solder mask"),
    ({"kind": "differential", "method": "field"}, "positive gap_mm"),
    ({"kind": "microstrip", "layer": "F.Cu"}, "not both"),
    ({"kind": "microstrip", "dielectric_constant": 0}, "er must be positive"),
    ({"kind": "microstrip", "dielectric_constant": 0, "method": "field"}, "must be positive"),
    ({"kind": "microstrip", "mask_thickness_mm": -1, "method": "field"}, "must be positive"),
])
def test_tool_refuses(calc, kw, error):
    with pytest.raises(ValueError, match=error):
        calc(**{"dielectric_height_mm": 0.2, "width_mm": 0.2, **kw})

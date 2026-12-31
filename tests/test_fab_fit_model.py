"""`export_fit_model`: 3D-print files for a trial fit (OP-77)."""

from __future__ import annotations

import math
import struct
from collections import Counter
from pathlib import Path

import pytest

from kicad_claude import state
from kicad_claude.adapters import fit_model, kicad_python
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.fab import fit_model as tool
from kicad_claude.utils.kicad_paths import find_kicad_cli


def _tris(path):
    data = Path(path).read_bytes()
    n = struct.unpack("<I", data[80:84])[0]
    assert len(data) == 84 + 50 * n
    rows = [struct.unpack("<12f", data[84 + 50 * i:132 + 50 * i])[3:] for i in range(n)]
    return [(r[:3], r[3:6], r[6:]) for r in rows]


def _closed(tris):
    """Every edge is used once in each direction."""
    edges = Counter()
    for t in tris:
        p = [tuple(round(v, 3) for v in q) for q in t]
        edges.update((a, b) for a, b in ((p[0], p[1]), (p[1], p[2]), (p[2], p[0])) if a != b)
    return all(edges[b, a] == n for (a, b), n in edges.items())


@pytest.mark.parametrize("points, area", [
    ([(0, 0), (4, 0), (4, 4), (0, 4)], 16), ([(0, 4), (4, 4), (4, 0), (0, 0)], 16),
    ([(0, 0), (6, 0), (6, 6), (4, 6), (4, 2), (2, 2), (2, 6), (0, 6)], 28),          # U
    ([(0, 0), (2, 0), (4, 0), (4, 4), (2, 1), (0, 4)], 10),                          # collinear corner
    (fit_model._circle(3, 5, 2), math.pi * 4)])
def test_prism_is_closed_and_has_its_volume(points, area):
    for place in (lambda p, q, level: (p, q, level), lambda p, q, level: (level, p, q), lambda p, q, level: (p, -q, level)):
        tris = fit_model._prism(points, 1, 3, place)
        assert _closed(tris) and fit_model._volume(tris) == pytest.approx(2 * area, rel=0.01)
        assert len(tris) == 4 * len(points) - 4


def _fp(ref, x, y, rot=0, lib="Lib:Jack", layer="F.Cu"):
    return (f'(footprint "{lib}" (layer "{layer}") (at {x} {y} {rot}) (property "Reference" "{ref}" (at 0 0) '
            '(layer "F.SilkS")) (fp_rect (start -4 -3) (end 4 5) (stroke (width 0.1) (type solid)) (layer "F.Fab")) '
            '(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu")) '
            '(pad "2" thru_hole circle (at 2 0) (size 0.6 0.6) (drill 0.3) (layers "*.Cu")))')


@pytest.fixture
def make(tmp_path):
    if not (find_kicad_cli() and kicad_python.find_kicad_python()):
        pytest.skip("needs KiCAD")
    from mcp.server.fastmcp import FastMCP
    write_blank_project(tmp_path / "demo", "demo")
    proj = state.set_active(tmp_path / "demo", "demo")
    mcp = FastMCP("t")
    tool.register(mcp)

    def run(items, **kw):
        proj.pcb_path.write_text(
            '(kicad_pcb (version 20260206) (generator "pcbnew") (general (thickness 1.6)) (layers (0 "F.Cu" signal) '
            '(2 "B.Cu" signal) (5 "F.SilkS" user) (25 "Edge.Cuts" user) (35 "F.Fab" user)) '
            '(gr_rect (start 100 100) (end 160 140) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts")) '
            + " ".join(items) + ")", encoding="utf-8")
        before = proj.pcb_path.read_bytes()
        r = mcp._tool_manager.get_tool("export_fit_model").fn(**{"wall_mm": 2, **kw})
        assert proj.pcb_path.read_bytes() == before
        return r
    yield run
    state.clear_active()


# a jack: 8 x 8 x 6 mm body, and a 4 mm tube that goes 8 mm past the origin, 3 mm up
JACK = {"Jack": [{"box": [-4, 4, -3, 5, 0, 6]}, {"cyl": [2, 5, 8], "at": [0, 3]}]}


@pytest.mark.slow
def test_board_connector_and_panel(make):
    r = make([_fp("J1", 110, 134), _fp("J2", 145, 134), _fp("J3", 128, 134, lib="Lib:Other")],
             edge="bottom", shapes=JACK, openings={"J2": [{"round": [0, 3, 3]}, {"rect": [8, 3, 2, 4]}]})
    assert r["parts"] == ["J1", "J2"] and r["holes"] == 3                       # the 0.3 mm holes are left out
    assert sorted(f["kind"] for f in r["findings"]) == ["blocked", "left_out"]
    assert next(f for f in r["findings"] if f["kind"] == "blocked")["refs"] == ["J2"]
    assert r["openings_mm"]["J1"] == pytest.approx([107.8, 112.2, 0.8, 5.2], abs=0.03)
    assert r["panel_mm"] == pytest.approx([97, 163, -4.6, 8.2], abs=0.03)

    tris = {n: _tris(f["file"]) for n, f in r["files"].items()}
    assert all(map(_closed, tris.values()))
    assert all(min(p[k] for t in ts for p in t) == 0 for ts in tris.values() for k in range(3))
    volume = {n: fit_model._volume(t) for n, t in tris.items()}
    assert volume["board"] == pytest.approx(1.6 * (60 * 40 - 3 * math.pi * 0.36), rel=0.001)
    assert r["files"]["board"]["size_mm"] == [60, 40, 1.6]
    # J1 whole; J2's tube cut down to its 3 mm hole less the clearance
    jacks = 2 * 8 * 8 * 6 + math.pi * 4 * 3 + math.pi * 4 * 1 + math.pi * 1.3 ** 2 * 2
    jacks += 2 * 16 * 2 * fit_model.OVERLAP_MM * 8 * 6                           # slabs overlap
    assert volume["board_with_parts"] - 1.6 * 2400 == pytest.approx(jacks, rel=0.015)
    assert r["files"]["board_with_parts"]["size_mm"] == pytest.approx([60, 42, 7.6], abs=0.05)
    opening = math.pi * 2.2 ** 2 + math.pi * 1.5 ** 2 + 8
    assert volume["front_panel"] == pytest.approx(2 * (66 * 12.8 - opening), rel=0.002)
    # seen from outside, J1 is on the left: material is missing around x = 110 - 97
    xs = [p[0] for t in tris["front_panel"] for p in t if 0.1 < p[0] < 30]
    assert min(xs) == pytest.approx(10.8, abs=0.05) and max(xs) == pytest.approx(15.2, abs=0.05)


@pytest.mark.slow
@pytest.mark.parametrize("edge, at, rot, first", [
    ("top", (110, 106), 180, 53), ("left", (106, 110), 270, 13), ("right", (154, 110), 90, 33)])
def test_panel_is_not_mirrored_at_the_other_edges(make, edge, at, rot, first):
    """Where the opening is, from the panel's left end as seen from outside."""
    r = make([_fp("J1", *at, rot)], edge=edge, shapes=JACK)
    xs = [p[0] for t in _tris(r["files"]["front_panel"]["file"]) for p in t]
    inside = [x for x in xs if 0.1 < x < max(xs) - 0.1]
    assert (min(inside) + max(inside)) / 2 == pytest.approx(first, abs=0.05)
    size = r["files"]["board_with_parts"]["size_mm"]
    assert size == pytest.approx([60, 42, 7.6] if edge == "top" else [62, 40, 7.6], abs=0.05)


@pytest.mark.slow
def test_an_opening_at_the_border_and_a_lost_cutout_stop_the_export(make, monkeypatch, tmp_path):
    items = [_fp("J1", 110, 134)]
    with pytest.raises(ValueError, match="larger panel_mm"):
        make(items, edge="bottom", shapes=JACK, panel_mm=[100, 160, 3, 20])
    real = fit_model._plate
    monkeypatch.setattr(fit_model, "_plate", lambda outlines, t: real(outlines[:1], t))
    with pytest.raises(RuntimeError, match="cutout or hole is missing"):
        make(items, edge="bottom", shapes=JACK)
    assert not (tmp_path / "demo" / "fab").exists()


@pytest.mark.parametrize("given, error", [
    ({"J9": [{"round": [0, 0, 1]}]}, "no such part"), ({"J1": []}, "must be a list"),
    ({"J1": [{"round": [0, 0]}]}, "is not"), ({"J1": [{"rect": [0, 0, 1, 0]}]}, "is not"),
    ({"J1": [{"round": [0, 0, "2"]}]}, "is not")])
def test_wrong_openings_are_refused(given, error):
    with pytest.raises(ValueError, match=error):
        fit_model._openings(given, {"J1": (1, 2)}, 0)

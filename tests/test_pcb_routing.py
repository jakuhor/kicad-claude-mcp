"""Autorouting with KiCadRoutingTools (`autoroute_pcb`).

Fast tests run on a fake router; the slow ones need kicad-cli, and the last one
the installed router too (skipped without it).
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import kicad_python, krt, sch_io, spice_backends
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.pcb import layout as pcb_tools
from kicad_claude.tools.pcb import routing as routing_tools


def test_find_kicad_python_returns_existing_path():
    p = kicad_python.find_kicad_python()
    if p is None:
        pytest.skip("KiCAD bundled Python not present on this system")
    assert p.is_file()


_POUR_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (footprint "T:R" (layer "F.Cu") (uuid "f1") (at 10 10 0)
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (uuid "r1"))
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net "GND") (uuid "p1"))
    (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net "GND") (uuid "p2")))
  (footprint "T:R" (layer "F.Cu") (uuid "f2") (at 40 10 0)
    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS") (uuid "r2"))
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net "GND") (uuid "p3")))
  (zone (net "GND") (layer "B.Cu") (uuid "z1") (hatch edge 0.5)
    (fill yes) (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (zone (net "") (layer "F.Cu") (uuid "z2") (hatch edge 0.5)
    (keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
    (polygon (pts (xy 30 0) (xy 50 0) (xy 50 20) (xy 30 20))))
)"""


_TRACK = ('(segment (start 1 1) (end 2 1) (width 0.2) {}(layer "F.Cu") (net "GND") (uuid "s1"))')
_NEW_ZONE = ('(zone (net "+5V") (layer "F.Cu") (uuid "z9") (hatch edge 0.5) (fill yes) '
             '(polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))')


def _board(*extra: str, text: str = _POUR_BOARD) -> list:
    tree = sexpdata.loads(text)
    return tree + [sexpdata.loads(x) for x in extra]


def test_krt_result_may_differ_in_tracks_and_added_zones_only():
    res = krt.compare(_board(_TRACK.format("")), _board(
        _TRACK.format("").replace("s1", "s2"), _TRACK.format("").replace("s1", "s3"), _NEW_ZONE))
    assert res == {"zones_added": ["+5V on F.Cu"], "zone_priority_changed": [],
                   "tracks_and_vias_added": 2,
                   "tracks_and_vias_removed": 1}
    # a refilled zone is the same zone
    filled = _POUR_BOARD.replace('(fill yes) (polygon', '(fill yes) (filled_polygon (layer "B.Cu") '
                                 '(pts (xy 0 0) (xy 1 0) (xy 1 1))) (polygon')
    assert krt.compare(_board(), _board(text=filled))["zones_added"] == []
    # a zone raised above an added one is reported, not refused
    raised = _POUR_BOARD.replace('(uuid "z1")', '(uuid "z1") (priority 1)')
    res = krt.compare(_board(), _board(text=raised))
    assert res["zone_priority_changed"] == ["GND on B.Cu"] and res["zones_added"] == []


@pytest.mark.parametrize("old, new, named", [
    ("(at 40 10 0)", "(at 41 10 0)", "footprint"),
    ("(hatch edge 0.5)\n    (fill yes)", "(hatch edge 0.4)\n    (fill yes)", "GND on B.Cu"),
])
def test_krt_result_that_moves_a_part_or_edits_a_zone_is_refused(old, new, named):
    assert old in _POUR_BOARD
    with pytest.raises(krt.KrtError, match=named):
        krt.compare(_board(), _board(text=_POUR_BOARD.replace(old, new)))


def test_krt_result_without_a_locked_track_is_refused():
    with pytest.raises(krt.KrtError, match="segment"):
        krt.compare(_board(_TRACK.format("(locked yes) ")), _board())


def _pour_board_file(tmp_path: Path) -> Path:
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_POUR_BOARD, encoding="utf-8")
    pcb.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
    return pcb


def test_krt_routes_a_copy_with_the_project_rules(tmp_path, monkeypatch):
    def fake_run(board, out, timeout):
        assert board.parent != tmp_path and board.with_suffix(".kicad_pro").is_file()
        sch_io.write_file(out, _board(_TRACK.format("")))
        return {"summary": {"open": 0, "seconds": 1.5}}, "tail"
    monkeypatch.setattr(krt, "_run", fake_run)
    pcb = _pour_board_file(tmp_path)
    res = krt.route(pcb)
    assert res["changes"]["tracks_and_vias_added"] == 1 and res["stats"]["open"] == 0
    assert pcb.read_text(encoding="utf-8") == _POUR_BOARD      # only the copy is touched


def test_krt_needs_the_project_rules_and_the_tested_version(tmp_path, monkeypatch):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_POUR_BOARD, encoding="utf-8")
    with pytest.raises(krt.KrtError, match="kicad_pro not found"):
        krt.route(pcb)
    monkeypatch.setenv("KRT_DIR", str(tmp_path / "krt"))
    with pytest.raises(krt.KrtError, match="README"):
        krt.find_krt()
    python = ".venv/Scripts/python.exe" if krt.os.name == "nt" else ".venv/bin/python"
    for name, text in (("py_router/autoroute.py", ""), (python, ""), ("VERSION", "0.1.0\n")):
        (tmp_path / "krt" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "krt" / name).write_text(text, encoding="utf-8")
    with pytest.raises(krt.KrtError, match="0.1.0"):
        krt.find_krt()


def test_run_tree_logs_output_and_kills_children_on_timeout(tmp_path):
    log, alive = tmp_path / "l.txt", tmp_path / "alive"
    child = f"import time,pathlib; time.sleep(4); pathlib.Path({str(alive)!r}).touch()"
    parent = (f"import subprocess,sys; print('up', flush=True); "
              f"subprocess.run([sys.executable, '-c', {child!r}])")
    with pytest.raises(subprocess.TimeoutExpired):
        spice_backends.run_tree([sys.executable, "-c", parent], tmp_path, 2, log=log)
    assert log.read_text().strip() == "up"
    time.sleep(3)
    assert not alive.exists()


def _tools(project_dir: Path, name: str):
    from mcp.server.fastmcp import FastMCP
    write_blank_project(project_dir, name)
    proj = state.set_active(project_dir, name)
    mcp = FastMCP("t")
    pcb_tools.register(mcp)
    routing_tools.register(mcp)
    return proj, lambda tool, **kw: mcp._tool_manager.get_tool(tool).fn(**kw)


def test_krt_result_is_not_written_over_a_board_edited_meanwhile(tmp_path, monkeypatch):
    proj, call = _tools(tmp_path / "k", "k")

    def fake_route(pcb, **kw):
        tree = sch_io.parse_file(pcb)
        pcb.write_text(pcb.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return {"tree": tree + [sexpdata.loads(_TRACK.format(""))], "changes": {}, "stats": {},
                "stdout_tail": ""}
    monkeypatch.setattr(routing_tools.krt, "route", fake_route)
    with pytest.raises(RuntimeError, match="changed while"):
        call("autoroute_pcb", check_after=False)
    assert "segment" not in proj.pcb_path.read_text(encoding="utf-8")
    state.clear_active()


@pytest.mark.slow
def test_autoroute_names_the_drc_errors(tmp_path, monkeypatch):
    """OP-70: the router is a fake that lays two tracks too narrow; the DRC is the real one."""
    proj, call = _tools(tmp_path / "w", "w")
    call("set_board_outline", width_mm=50, height_mm=30)
    empty = proj.pcb_path.read_bytes()

    def fake_route(pcb, **kw):
        tree = sch_io.parse_file(pcb)
        for y, width in ((10, 0.15), (15, 0.15), (20, 0.3)):
            tree.append(sexpdata.loads(
                f'(segment (start 10 {y}) (end 20 {y}) (width {width}) (layer "F.Cu") '
                f'(net "") (uuid "00000000-0000-0000-0000-0000000000{y}"))'))
        return {"tree": tree, "changes": {}, "stats": {}, "stdout_tail": ""}
    monkeypatch.setattr(routing_tools.krt, "route", fake_route)
    res = call("autoroute_pcb")
    after = res["after_import"]
    assert after["errors_by_type"]["track_width"]["count"] == 2, after
    assert "0.15" in after["errors_by_type"]["track_width"]["examples"][0]["description"]
    assert Path(res["backup"]).read_bytes() == empty
    state.clear_active()


@pytest.mark.slow
def test_krt_routes_a_real_board(tmp_path):
    """Three resistors in parallel, a locked track, and a GND plane that covers less
    than half of the board: it must stay as drawn."""
    try:
        krt.find_krt()
    except krt.KrtError as exc:
        pytest.skip(str(exc))
    proj, call = _tools(tmp_path / "r", "r")
    call("set_board_outline", width_mm=50, height_mm=30)
    tree = sch_io.parse_file(proj.pcb_path)
    for i, x in enumerate((20, 30, 40), 1):
        pads = "".join(
            f'(pad "{n}" smd rect (at {dx} 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") '
            f'(net "{net}") (uuid "00000000-0000-0000-0000-00000000{i}{n}00"))'
            for n, dx, net in ((1, -0.8, "A"), (2, 0.8, "GND")))
        tree.append(sexpdata.loads(
            f'(footprint "T:R" (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000{i}000") '
            f'(at {x} 15) (property "Reference" "R{i}" (at 0 -2) (layer "F.SilkS") '
            f'(uuid "00000000-0000-0000-0000-00000000{i}900")) (attr smd) {pads})'))
    tree.append(sexpdata.loads(
        '(segment (start 19.2 15) (end 19.2 12) (width 0.25) (locked yes) (layer "F.Cu") '
        '(net "A") (uuid "00000000-0000-0000-0000-00000000aaaa"))'))
    x0, y0 = sch_io.find_child(tree[-1], "start")[1:3]
    tree.append(sexpdata.loads(
        f'(zone (net "GND") (layer "B.Cu") (uuid "00000000-0000-0000-0000-00000000bbbb") '
        f'(hatch edge 0.5) (connect_pads (clearance 0.3)) (min_thickness 0.25) '
        f'(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) (polygon (pts '
        f'(xy {x0 - 3} {y0 - 5}) (xy {x0 + 5} {y0 - 5}) (xy {x0 + 5} {y0 + 5}) (xy {x0 - 3} {y0 + 5}))))'))
    sch_io.write_file(proj.pcb_path, tree)
    pro = proj.pro_path.read_bytes()

    res = call("autoroute_pcb", timeout_seconds=170)
    after = res["after_import"]
    assert "error" not in after and after["drc_unconnected"] == 0, after
    assert after["drc_errors"] == 0, after["errors_by_type"]
    text = proj.pcb_path.read_text(encoding="utf-8")
    assert "00000000aaaa" in text and "00000000bbbb" in text and res["changes"]["tracks_and_vias_added"] >= 2
    assert proj.pro_path.read_bytes() == pro and Path(res["backup"]).is_file()
    state.clear_active()

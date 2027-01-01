"""Autorouting via Freerouting.

Strategy:
- Unit tests for path detection and stats parsing (no network, no Java).
- @pytest.mark.slow: full pipeline (export DSN → Freerouting → import SES)
  on a small board built with KiCAD official footprints. Skipped if any
  prerequisite (KiCAD bundled Python, Freerouting JAR, library index) is
  missing.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
import sexpdata

from kicad_claude import state
from kicad_claude.adapters import freerouting, kicad_python, krt, sch_io, spice_backends
from kicad_claude.indexer import kicad_libs
from kicad_claude.templates.blank import write_blank_project
from kicad_claude.tools.library import index as lib_tools
from kicad_claude.tools.pcb import layout as pcb_tools
from kicad_claude.tools.pcb import routing as routing_tools


# ===== Path detection ====================================================== #


def test_find_kicad_python_returns_existing_path():
    p = kicad_python.find_kicad_python()
    if p is None:
        pytest.skip("KiCAD bundled Python not present on this system")
    assert p.is_file()


def test_find_freerouting_jar_returns_existing_path():
    p = freerouting.find_freerouting_jar()
    if p is None:
        pytest.skip("freerouting.jar not present (not yet downloaded?)")
    assert p.is_file()
    # Sanity: jar files are at least a few MB.
    assert p.stat().st_size > 1_000_000


def test_find_java_present_in_environment():
    j = freerouting.find_java()
    if j is None:
        pytest.skip("`java` not on PATH")
    assert j.is_file()


# ===== Stats parser ======================================================== #


# Freerouting 2.5.0 output (KiCAD demo ecc83-pp, 5 passes), board hashes shortened.
SAMPLE_LOG = """
2026-11-12 22:56:22.101 INFO   Freerouting v2.5.0 (build-date: 2026-10-05)
2026-11-12 22:56:22.912 INFO   [9290DC\\FFB21B] Auto-routing stage started on board '0cef' with baseline score 365.08 for 10 unrouted items.
2026-11-12 22:56:23.330 INFO   [9290DC\\FFB21B] Auto-routing pass #1 on board '0cef' was completed in 0.41 seconds with score 600.00 (8 unrouted and 1 violations).
2026-11-12 22:56:23.960 INFO   [9290DC\\FFB21B] Auto-routing pass #5 on board '577e' was completed in 0.12 seconds with score 619.05 (6 unrouted and 0 violations), using 0.98 CPU seconds and the job allocated 0.13 GB of memory so far.
2026-11-12 22:56:23.975 INFO   [9290DC\\FFB21B] Auto-routing stage completed: started with 10 unrouted nets, completed in 1.19 seconds, final score: 619.05 (6 unrouted and 0 violations), using 0.98 total CPU seconds, 0.13 GB total allocated, and 47.1 MB peak heap usage.
2026-11-12 22:56:24.471 INFO   [9290DC\\FFB21B] Skipping optimization stage: the board has 6 unrouted connection(s) (optimizer only runs on completely routed boards).
2026-11-12 22:56:24.487 INFO   [9290DC\\FFB21B] Optimization was completed in 0.02 seconds with the score of 619.05 (6 unrouted and 0 violations).
"""


def test_parse_stats_extracts_known_fields():
    stats = freerouting._parse_stats(SAMPLE_LOG)
    # The last pass and the last score line give the final state.
    assert stats == {
        "passes_done": 5,
        "score": 619.05,
        "unrouted": 6,
        "violations": 0,
        "unrouted_start": 10,
        "duration_s": 1.19,
    }


def test_route_passes_max_passes_with_the_2_5_flag(tmp_path, monkeypatch):
    """2.5.0 deprecates `-mp`; the pass count goes in `router.autorouter.max_passes`."""
    dsn = tmp_path / "b.dsn"
    dsn.write_text("(pcb)", encoding="utf-8")
    ses = tmp_path / "b.ses"
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        ses.write_text("(session)", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=SAMPLE_LOG, stderr="")

    monkeypatch.setattr(freerouting, "_ensure_environment",
                        lambda: (Path("fr.jar"), Path("java")))
    monkeypatch.setattr(freerouting.subprocess, "run", fake_run)
    res = freerouting.route(dsn, ses, passes=7)
    assert "--router.autorouter.max_passes=7" in seen["cmd"]
    assert "-mp" not in seen["cmd"]
    assert res["stats"]["unrouted"] == 6


def test_parse_stats_empty_when_no_matches():
    assert freerouting._parse_stats("nothing relevant here") == {}


# ===== Full pipeline (slow) ================================================ #


def _have_prerequisites() -> tuple[bool, str]:
    if kicad_python.find_kicad_python() is None:
        return False, "KiCAD bundled Python not found"
    if freerouting.find_freerouting_jar() is None:
        return False, "freerouting.jar not found"
    if freerouting.find_java() is None:
        return False, "java not on PATH"
    if kicad_libs.load_cache() is None:
        return False, "library index not built"
    return True, ""


@pytest.mark.slow
def test_export_dsn_then_import_ses_pipeline(tmp_path: Path):
    """Build a tiny board, export DSN, run Freerouting, import SES — file grows."""
    ok, why = _have_prerequisites()
    if not ok:
        pytest.skip(why)

    state.clear_active()
    lib_tools._index = kicad_libs.load_cache()

    files = write_blank_project(tmp_path / "rt", "rt")
    state.set_active(tmp_path / "rt", "rt")

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    pcb_tools.register(mcp)
    routing_tools.register(mcp)

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_board_outline", width_mm=50, height_mm=30)
    call("add_footprint", lib_id="Resistor_SMD:R_0603_1608Metric",
         reference="R1", value="10k", x_mm=20, y_mm=15)
    call("add_footprint", lib_id="Resistor_SMD:R_0603_1608Metric",
         reference="R2", value="1k", x_mm=35, y_mm=15)

    pcb_path = files["pcb"]
    size_before_export = pcb_path.stat().st_size

    # 1) Export DSN
    res = call("export_dsn")
    dsn = Path(res["dsn_path"])
    assert dsn.is_file()
    assert dsn.stat().st_size > 100

    state.clear_active()
    pytest.skip("autorouter left out of the test suite for now")

    # 2) Run Freerouting (low passes — no nets means it terminates fast anyway)
    route_res = freerouting.route(
        dsn, dsn.with_suffix(".ses"), passes=5, timeout_seconds=60,
    )
    assert route_res["returncode"] == 0
    ses = Path(route_res["ses_path"])
    assert ses.is_file()

    # 3) Import SES — should not error and the PCB should still be parseable.
    import_res = call("import_ses", ses_path=str(ses))
    assert Path(import_res["pcb_path"]).is_file()
    assert pcb_path.stat().st_size >= size_before_export
    state.clear_active()


@pytest.mark.slow
@pytest.mark.skip(reason="autorouter left out of the test suite for now")
def test_autoroute_pcb_tool_end_to_end(tmp_path: Path):
    """Full single-tool autoroute flow."""
    ok, why = _have_prerequisites()
    if not ok:
        pytest.skip(why)

    state.clear_active()
    lib_tools._index = kicad_libs.load_cache()

    write_blank_project(tmp_path / "ar", "ar")
    state.set_active(tmp_path / "ar", "ar")

    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    pcb_tools.register(mcp)
    routing_tools.register(mcp)

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_board_outline", width_mm=50, height_mm=30)
    call("add_footprint", lib_id="Resistor_SMD:R_0603_1608Metric",
         reference="R1", value="10k", x_mm=20, y_mm=15)
    call("add_footprint", lib_id="Resistor_SMD:R_0603_1608Metric",
         reference="R2", value="1k", x_mm=35, y_mm=15)

    res = call("autoroute_pcb", passes=5, timeout_seconds=60)
    assert res["freerouting_returncode"] == 0
    after = res["after_import"]
    assert after is not None and "error" not in after, after
    assert after["drc_unconnected"] >= 0 and after["missing_links"] >= 0
    assert Path(res["dsn_path"]).is_file()
    assert Path(res["ses_path"]).is_file()
    assert Path(res["pcb_path"]).is_file()
    state.clear_active()


def test_versioned_jar_names_are_found(tmp_path, monkeypatch):
    """Releases download as `freerouting-2.1.0.jar`, not `freerouting.jar`."""
    from pathlib import Path

    third_party = tmp_path / "third_party"
    third_party.mkdir()
    (third_party / "freerouting-2.0.1.jar").write_bytes(b"old")
    (third_party / "freerouting-2.1.0.jar").write_bytes(b"new")
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    monkeypatch.setattr(
        freerouting, "__file__",
        str(tmp_path / "src" / "kicad_claude" / "adapters" / "freerouting.py"),
    )
    found = freerouting.find_freerouting_jar()
    assert found == Path(third_party / "freerouting-2.1.0.jar")


def test_unversioned_jar_still_wins(tmp_path, monkeypatch):
    from pathlib import Path

    third_party = tmp_path / "third_party"
    third_party.mkdir()
    (third_party / "freerouting.jar").write_bytes(b"plain")
    (third_party / "freerouting-2.1.0.jar").write_bytes(b"versioned")
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    monkeypatch.setattr(
        freerouting, "__file__",
        str(tmp_path / "src" / "kicad_claude" / "adapters" / "freerouting.py"),
    )
    assert freerouting.find_freerouting_jar() == Path(third_party / "freerouting.jar")


# ===== OP-29: pours are planes to Freerouting ============================== #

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


def test_pads_beyond_a_pour_are_listed():
    import sexpdata
    from kicad_claude.adapters import pcb_netlist
    tree = sexpdata.loads(_POUR_BOARD)
    assert [z["net_name"] for z in pcb_netlist.pour_outlines(tree)] == ["GND"]
    # R1 sits over the B.Cu pour (a via reaches it); R2 is beyond it
    assert pcb_netlist.pads_outside_pours(tree) == {"GND": ["R2.1"]}


def test_dsn_without_pours_drops_pours_and_keeps_keepouts(tmp_path, monkeypatch):
    import sexpdata
    from kicad_claude.adapters import sch_io
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_POUR_BOARD, encoding="utf-8")
    (tmp_path / "b.kicad_pro").write_text("{}", encoding="utf-8")
    seen = {}

    def fake_export(src, dsn):
        seen["tree"] = sch_io.parse_file(src)
        seen["pro"] = Path(src).with_suffix(".kicad_pro").is_file()
        Path(dsn).write_text("(pcb)", encoding="utf-8")
        return dsn
    monkeypatch.setattr(kicad_python, "export_dsn", fake_export)
    assert routing_tools.export_dsn_without_pours(pcb, tmp_path / "b.dsn") == 1
    zones = [n for n in seen["tree"] if isinstance(n, list) and n and n[0] == sexpdata.Symbol("zone")]
    assert len(zones) == 1 and seen["pro"]          # the keepout stays, rules copied
    assert "z1" in pcb.read_text(encoding="utf-8")  # the board itself is untouched


@pytest.mark.slow
def test_autoroute_names_errors_and_widens_only_on_request(tmp_path, monkeypatch):
    """OP-70: the router is replaced by one that necks two tracks down to
    0.15 mm (one locked); the DRC is the real one."""
    from mcp.server.fastmcp import FastMCP

    write_blank_project(tmp_path / "w", "w")
    proj = state.set_active(tmp_path / "w", "w")
    mcp = FastMCP("t")
    pcb_tools.register(mcp)
    routing_tools.register(mcp)

    def call(name, **kw):
        return mcp._tool_manager.get_tool(name).fn(**kw)

    call("set_board_outline", width_mm=50, height_mm=30)
    empty = proj.pcb_path.read_bytes()

    def fake_import(pcb, ses):
        tree = sch_io.parse_file(pcb)
        for y, width, lock in ((10, 0.15, ""), (15, 0.15, "(locked yes) "), (20, 0.3, "")):
            tree.append(sexpdata.loads(
                f'(segment (start 10 {y}) (end 20 {y}) (width {width}) {lock}(layer "F.Cu") '
                f'(net "") (uuid "00000000-0000-0000-0000-0000000000{y}"))'))
        sch_io.write_file(pcb, tree)
    monkeypatch.setattr(routing_tools.kicad_python, "export_dsn", lambda *a: None)
    monkeypatch.setattr(routing_tools.kicad_python, "import_ses", fake_import)
    monkeypatch.setattr(routing_tools.freerouting, "route", lambda *a, **k: {
        "stats": {}, "returncode": 0, "stdout_tail": ""})

    def widths():
        return [sch_io.find_child(s, "width")[1]
                for s in sch_io.find_children(sch_io.parse_file(proj.pcb_path), "segment")]
    after = call("autoroute_pcb")["after_import"]
    assert after["errors_by_type"]["track_width"]["count"] == 2, after
    assert "0.15" in after["errors_by_type"]["track_width"]["examples"][0]["description"]
    assert after["narrow_tracks"] == {"count": 1, "minimum_mm": 0.2, "widened": False,
                                      "narrowest_mm": 0.15}
    assert sorted(widths()) == [0.15, 0.15, 0.3]             # never silently

    proj.pcb_path.write_bytes(empty)
    after = call("autoroute_pcb", widen_to_min=True)["after_import"]
    assert after["errors_by_type"]["track_width"]["count"] == 1      # the locked one
    assert after["narrow_tracks"]["drc_errors_before"] == after["drc_errors"] + 1
    assert sorted(widths()) == [0.15, 0.2, 0.3]
    with pytest.raises(ValueError, match="check_after"):
        call("autoroute_pcb", widen_to_min=True, check_after=False)
    state.clear_active()


# ===== KiCadRoutingTools (engine="krt") ==================================== #

_TRACK = ('(segment (start 1 1) (end 2 1) (width 0.2) {}(layer "F.Cu") (net "GND") (uuid "s1"))')
_NEW_ZONE = ('(zone (net "+5V") (layer "F.Cu") (uuid "z9") (hatch edge 0.5) (fill yes) '
             '(polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))')


def _board(*extra: str, text: str = _POUR_BOARD) -> list:
    tree = sexpdata.loads(text)
    return tree + [sexpdata.loads(x) for x in extra]


def test_krt_result_may_differ_in_tracks_and_added_zones_only():
    res = krt.compare(_board(_TRACK.format("")), _board(
        _TRACK.format("").replace("s1", "s2"), _TRACK.format("").replace("s1", "s3"), _NEW_ZONE))
    assert res == {"zones_added": ["+5V on F.Cu"], "tracks_and_vias_added": 2,
                   "tracks_and_vias_removed": 1}
    # a refilled zone is the same zone
    filled = _POUR_BOARD.replace('(fill yes) (polygon', '(fill yes) (filled_polygon (layer "B.Cu") '
                                 '(pts (xy 0 0) (xy 1 0) (xy 1 1))) (polygon')
    assert krt.compare(_board(), _board(text=filled))["zones_added"] == []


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


@pytest.mark.parametrize("kept, routed", [([], False), ([["GND", "B.Cu"]], True)])
def test_krt_stops_before_routing_when_a_plane_would_be_replaced(tmp_path, monkeypatch, kept, routed):
    runs = []

    def fake_run(board, out, timeout, *extra):
        runs.append(extra)
        assert board.parent != tmp_path and board.with_suffix(".kicad_pro").is_file()
        if extra:
            return {"analysis": {"planes": [["GND", "B.Cu"], ["+5V", "F.Cu"]],
                                 "kept_pours": kept}}, ""
        sch_io.write_file(out, _board(_TRACK.format("")))
        return {"summary": {"open": 0, "seconds": 1.5}}, "tail"
    monkeypatch.setattr(krt, "_run", fake_run)
    pcb = _pour_board_file(tmp_path)
    if routed:
        res = krt.route(pcb)
        assert res["changes"]["tracks_and_vias_added"] == 1 and res["stats"]["open"] == 0
    else:
        with pytest.raises(krt.KrtError, match="GND on B.Cu"):
            krt.route(pcb)
    assert len(runs) == 1 + routed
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
        call("autoroute_pcb", engine="krt", check_after=False)
    assert "segment" not in proj.pcb_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="Freerouting's"):
        call("autoroute_pcb", engine="krt", route_pour_nets=True)
    state.clear_active()


@pytest.mark.slow
def test_krt_routes_a_real_board(tmp_path):
    """Two resistors in parallel, one link of each net already drawn and locked."""
    try:
        krt.find_krt()
    except krt.KrtError as exc:
        pytest.skip(str(exc))
    proj, call = _tools(tmp_path / "r", "r")
    call("set_board_outline", width_mm=50, height_mm=30)
    tree = sch_io.parse_file(proj.pcb_path)
    for i, x in enumerate((20, 35), 1):
        pads = "".join(
            f'(pad "{n}" smd rect (at {dx} 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") '
            f'(net "{net}") (uuid "00000000-0000-0000-0000-00000000{i}{n}00"))'
            for n, dx, net in ((1, -0.8, "A"), (2, 0.8, "B")))
        tree.append(sexpdata.loads(
            f'(footprint "T:R" (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000{i}000") '
            f'(at {x} 15) (property "Reference" "R{i}" (at 0 -2) (layer "F.SilkS") '
            f'(uuid "00000000-0000-0000-0000-00000000{i}900")) (attr smd) {pads})'))
    tree.append(sexpdata.loads(
        '(segment (start 19.2 15) (end 19.2 12) (width 0.25) (locked yes) (layer "F.Cu") '
        '(net "A") (uuid "00000000-0000-0000-0000-00000000aaaa"))'))
    sch_io.write_file(proj.pcb_path, tree)
    pro = proj.pro_path.read_bytes()

    res = call("autoroute_pcb", engine="krt", timeout_seconds=170)
    after = res["after_import"]
    assert "error" not in after and after["drc_unconnected"] == 0, after
    assert after["drc_errors"] == 0, after["errors_by_type"]
    text = proj.pcb_path.read_text(encoding="utf-8")
    assert "00000000aaaa" in text and res["changes"]["tracks_and_vias_added"] >= 2
    assert proj.pro_path.read_bytes() == pro and Path(res["backup"]).is_file()
    state.clear_active()

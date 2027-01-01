"""Autorouting tools.

Tools:
    autoroute_pcb     — full pipeline: export DSN → run Freerouting → import SES,
                        or KiCadRoutingTools on the board itself (engine="krt")
    export_dsn        — export-only (use the GUI of Freerouting if you want)
    import_ses        — import an existing .ses back into the active PCB

The DSN export and SES import shell out to KiCAD's bundled Python 3.9 because
`kicad-cli` v10 doesn't expose Specctra interchange. Freerouting itself is
invoked as a JAR via `java`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from kicad_claude import state
from kicad_claude.tools.common import on_board
from kicad_claude.adapters import (
    freerouting, kicad_cli, kicad_python, krt, pcb_netlist, project_settings, safe_write, sch_io)

logger = logging.getLogger("kicad-claude.tools.pcb.routing")


def export_dsn_without_pours(pcb_path: Path, dsn_path: Path) -> int:
    """Export the DSN from a copy of the board with its copper pours removed,
    so Freerouting routes pour nets as signals. The copy sits next to a copy
    of the project file (net classes, rules). Returns the pours left out."""
    import shutil
    import tempfile

    tree = sch_io.parse_file(pcb_path)
    keep = [n for n in tree if not pcb_netlist.is_pour(n, tree)]
    dropped = len(tree) - len(keep)
    with tempfile.TemporaryDirectory(prefix="kc-dsn-") as tmp:
        copy = Path(tmp) / pcb_path.name
        sch_io.write_file(copy, keep)
        pro = pcb_path.with_suffix(".kicad_pro")
        if pro.is_file():
            shutil.copy2(pro, copy.with_suffix(".kicad_pro"))
        kicad_python.export_dsn(copy, dsn_path)
    return dropped


def errors_by_type(violations: list[dict], examples: int = 3) -> dict:
    """{type: {count, examples}} of a DRC result's errors, most frequent first."""
    out: dict[str, dict] = {}
    for v in violations:
        if v["severity"] != "error":
            continue
        entry = out.setdefault(v["type"], {"count": 0, "examples": []})
        entry["count"] += 1
        if len(entry["examples"]) < examples:
            entry["examples"].append({
                "description": v["description"],
                "items": [i["description"] for i in v["items"]],
                "at_mm": next((i["position"] for i in v["items"] if i["position"]), None)})
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["count"]))


def narrow_tracks(tree: list, minimum_mm: float) -> list[list]:
    """The `(width ...)` nodes of unlocked tracks and arcs below `minimum_mm`."""
    out = []
    for node in tree[1:]:
        if sch_io.head_of(node) not in ("segment", "arc"):
            continue
        width, locked = sch_io.find_child(node, "width"), sch_io.find_child(node, "locked")
        if width and float(width[1]) < minimum_mm - 1e-6 and not (
                locked and str(locked[1]) == "yes"):
            out.append(width)
    return out


def _min_track_width(pcb_path: Path) -> float:
    """The board's minimum track width; KiCAD's own default is 0.2 mm."""
    pro = state.get_active().pro_path if pcb_path == state.get_active().pcb_path \
        else pcb_path.with_suffix(".kicad_pro")
    rules = project_settings.get_design_rules(project_settings.load_pro(pro)) \
        if pro.is_file() else {}
    return float(rules.get("min_track_width", 0.2))


def register(mcp) -> None:
    """Register the tools."""

    @mcp.tool()

    @on_board
    def export_dsn(output_path: str | None = None) -> dict:
        """Export the active PCB to Specctra DSN.

        Details:

        If `output_path` is None, writes alongside the active .kicad_pcb with
        the same stem and `.dsn` extension.
        """
        pcb_path = state.get_active_board_path()
        out = (
            Path(output_path).expanduser()
            if output_path
            else pcb_path.with_suffix(".dsn")
        )
        kicad_python.export_dsn(pcb_path, out)
        return {"dsn_path": str(out), "size_bytes": out.stat().st_size}

    @mcp.tool()

    @on_board
    def import_ses(ses_path: str) -> dict:
        """Apply a Freerouting `.ses` session into the active `.kicad_pcb` (in-place).

        Details:

        A backup of the PCB is saved under `<project>/.backups/` before the import.
        """
        pcb_path = state.get_active_board_path()
        ses = Path(ses_path).expanduser()
        _, backup = safe_write.guard_external(
            pcb_path, lambda: kicad_python.import_ses(pcb_path, ses))
        return {
            "pcb_path": str(pcb_path),
            "ses_path": str(ses),
            "backup": str(backup) if backup else None,
        }

    @mcp.tool()

    @on_board
    def autoroute_pcb(
        passes: int = 100,
        timeout_seconds: float | None = None,
        threads: int | None = None,
        check_after: bool = True,
        route_pour_nets: bool = False,
        widen_to_min: bool = False,
        engine: Literal["freerouting", "krt"] = "freerouting",
    ) -> dict:
        """Autoroute. `engine="krt"` (KiCadRoutingTools): slower, keeps board
        rules, may add power zones. Trust `after_import`: what stays open after
        a zone refill (`check_after`). Freerouting leaves pads beyond their
        net's pour unrouted (`pour_guard`); `route_pour_nets` routes pour nets
        as signals. `widen_to_min` widens tracks below the minimum.

        Details:

        `engine="krt"` routes a copy of the board with the project's own net
        classes and minimums, parts kept in place, and writes the result only
        when nothing but unlocked tracks and added zones differs (`changes`).
        It stops before routing when it would redraw an existing plane, and it
        may reroute unlocked tracks: lock the ones to keep. `passes`, `threads`
        and `route_pour_nets` are Freerouting's. `timeout_seconds` defaults to
        300 (Freerouting) or 900 (krt).

        `passes` is Freerouting's `router.autorouter.max_passes` (higher =
        better routes, slower); `timeout_seconds` hard-kills it; `threads`
        sets `-mt`. Freerouting counts only the connections it was given:
        routed tracks can cut a pour into islands, and it does not route a
        pad to a pour of its own net it cannot reach ("-> conductionarea" in
        its log). `pour_guard`: per pour net, the pads outside every outline
        of that net, checked before routing (a pad above a pour on another
        layer is fine: Freerouting drops a via). `route_pour_nets=True`
        exports the DSN from a copy without the pours, so every net is
        routed with tracks; the pours stay on the board and are refilled
        after the import. `after_import` runs `kicad-cli pcb drc --refill-zones`
        (the board is saved with fresh fills, inside the same backup) and
        `list_unrouted` on the result; `errors_by_type` counts its errors with
        three examples each.

        Freerouting may neck tracks down below the board's minimum width.
        `narrow_tracks` counts them; `widen_to_min=True` sets the unlocked
        ones to the minimum (min_track_width of the project) and runs DRC
        again: `drc_errors_before` / `drc_errors` tell whether the wider
        tracks cost clearance elsewhere. Nothing is undone then; `backup`
        holds the board from before the routing.
        """
        if widen_to_min and not check_after:
            raise ValueError("widen_to_min needs check_after=True: the wider tracks "
                             "must be checked by DRC")
        pcb_path = state.get_active_board_path()
        if engine == "krt":
            if route_pour_nets or threads is not None or passes != 100:
                raise ValueError("passes, threads and route_pour_nets are Freerouting's; "
                                 "engine='krt' does not use them")
            safe_write.check_not_locked(pcb_path)       # before minutes of routing
            original = pcb_path.read_bytes()
            route_result = krt.route(pcb_path, timeout_seconds=timeout_seconds or 900.0)

            def _import():
                if pcb_path.read_bytes() != original:
                    raise RuntimeError(f"{pcb_path} changed while it was being routed; "
                                       "the routing was not written")
                sch_io.write_file(pcb_path, route_result["tree"])
            report = {"changes": route_result["changes"], "stats": route_result["stats"],
                      "krt_stdout_tail": route_result["stdout_tail"]}
        else:
            dsn_path = pcb_path.with_suffix(".dsn")
            ses_path = pcb_path.with_suffix(".ses")

            # 1) Export DSN (pour nets: guard, or route them as signals)
            guard = pcb_netlist.pads_outside_pours(sch_io.parse_file(pcb_path))
            if route_pour_nets:
                pours_left_out = export_dsn_without_pours(pcb_path, dsn_path)
            else:
                pours_left_out = 0
                kicad_python.export_dsn(pcb_path, dsn_path)

            # 2) Run Freerouting
            route_result = freerouting.route(
                dsn_path,
                ses_path,
                passes=passes,
                threads=threads,
                timeout_seconds=timeout_seconds or 300.0,
            )

            def _import():
                kicad_python.import_ses(pcb_path, ses_path)
            report = {
                "dsn_path": str(dsn_path),
                "ses_path": str(ses_path),
                "passes": passes,
                "pour_guard": {
                    "pads_outside_pours": guard,
                    "route_pour_nets": route_pour_nets,
                    "pours_left_out_of_dsn": pours_left_out,
                    **({"warning": "Freerouting treats a pour as a plane: these pads "
                        "stay unrouted. Extend the pour, or rerun with route_pour_nets=True."}
                       if guard and not route_pour_nets else {}),
                },
                "stats": route_result["stats"],
                "freerouting_returncode": route_result["returncode"],
                "freerouting_stdout_tail": route_result["stdout_tail"],
            }

        narrow: dict = {}

        # 3) Backup, bring the routing into the PCB, refill zones
        def _import_and_check():
            _import()
            if not check_after:
                return None
            try:
                drc = kicad_cli.run_drc(pcb_path, schematic_parity=False, refill_zones=True)
                minimum = _min_track_width(pcb_path)
                tree = sch_io.parse_file(pcb_path)
                widths = narrow_tracks(tree, minimum)
                if widths:
                    narrow.update(count=len(widths), minimum_mm=minimum, widened=widen_to_min,
                                  narrowest_mm=min(float(w[1]) for w in widths))
                if widths and widen_to_min:
                    narrow["drc_errors_before"] = drc["errors"]
                    for w in widths:
                        w[1] = minimum
                    sch_io.write_file(pcb_path, tree)
                    drc = kicad_cli.run_drc(pcb_path, schematic_parity=False, refill_zones=True)
                return drc
            except Exception as exc:  # the routing is in; only the check failed
                return {"error": f"{type(exc).__name__}: {exc}"}

        drc, backup = safe_write.guard_external(pcb_path, _import_and_check)

        after = None
        if drc is not None and "error" in drc:
            after = {"error": drc["error"], **({"narrow_tracks": narrow} if narrow else {})}
        elif drc is not None:
            unrouted = pcb_netlist.list_unrouted(sch_io.parse_file(pcb_path))
            by_net: dict[str, int] = {}
            for item in unrouted["unrouted"]:
                by_net[item["net"]] = by_net.get(item["net"], 0) + 1
            for isl in unrouted["islands"]:
                by_net[isl["net"]] = by_net.get(isl["net"], 0) + 1
            after = {
                "drc_unconnected": drc["unconnected_items_count"],
                "drc_errors": drc["errors"],
                "errors_by_type": errors_by_type(drc["violations"]),
                **({"narrow_tracks": narrow} if narrow else {}),
                "missing_links": unrouted["count"],
                "copper_islands": len(unrouted["islands"]),
                "by_net": dict(sorted(by_net.items(), key=lambda kv: -kv[1])),
                "drc_raw_path": drc["raw_path"],
            }

        return {
            "pcb_path": str(pcb_path),
            "engine": engine,
            **report,
            "after_import": after,
            "backup": str(backup) if backup else None,
        }

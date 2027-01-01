"""Autorouting: `autoroute_pcb` runs KiCadRoutingTools on a copy of the board."""

from __future__ import annotations

from kicad_claude import state
from kicad_claude.adapters import kicad_cli, krt, pcb_netlist, safe_write, sch_io
from kicad_claude.tools.common import on_board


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


def register(mcp) -> None:
    """Register the tools."""

    @mcp.tool()

    @on_board
    def autoroute_pcb(timeout_seconds: float = 900.0, check_after: bool = True) -> dict:
        """Autoroute the board (KiCadRoutingTools; takes minutes). Keeps the
        project's net classes, minimums, parts and existing zones; may add power
        zones and reroute unlocked tracks, so lock those to keep. Trust
        `after_import`: what stays open after a zone refill and DRC
        (`check_after`).

        Details:

        Routes a copy and writes the result only when nothing but unlocked
        tracks, added zones and zone priorities differs, and the board was not
        edited meanwhile. `changes`: the zones added, the zones whose priority
        was raised above an added one, and the tracks and vias added and removed.
        `stats` is the router's own count. `timeout_seconds` hard-kills the
        router; the board is then unchanged.

        `after_import` runs `kicad-cli pcb drc --refill-zones` (the board is
        saved with fresh fills, inside the same backup) and `list_unrouted` on
        the result; `errors_by_type` counts its errors with three examples
        each. Nothing is undone on errors; `backup` holds the board from before
        the routing.
        """
        pcb_path = state.get_active_board_path()
        safe_write.check_not_locked(pcb_path)       # before minutes of routing
        original = pcb_path.read_bytes()
        routed = krt.route(pcb_path, timeout_seconds=timeout_seconds)

        def _write_and_check():
            if pcb_path.read_bytes() != original:
                raise RuntimeError(f"{pcb_path} changed while it was being routed; "
                                   "the routing was not written")
            sch_io.write_file(pcb_path, routed["tree"])
            if not check_after:
                return None
            try:
                return kicad_cli.run_drc(pcb_path, schematic_parity=False, refill_zones=True)
            except Exception as exc:  # the routing is in; only the check failed
                return {"error": f"{type(exc).__name__}: {exc}"}

        drc, backup = safe_write.guard_external(pcb_path, _write_and_check)

        after = None
        if drc is not None and "error" in drc:
            after = {"error": drc["error"]}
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
                "missing_links": unrouted["count"],
                "copper_islands": len(unrouted["islands"]),
                "by_net": dict(sorted(by_net.items(), key=lambda kv: -kv[1])),
                "drc_raw_path": drc["raw_path"],
            }

        return {
            "pcb_path": str(pcb_path),
            "changes": routed["changes"],
            "stats": routed["stats"],
            "after_import": after,
            "krt_stdout_tail": routed["stdout_tail"],
            "backup": str(backup) if backup else None,
        }

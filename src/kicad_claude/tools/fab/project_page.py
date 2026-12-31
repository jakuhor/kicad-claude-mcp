"""Interactive HTML page of a project: see `adapters/project_page.py`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from kicad_claude import state
from kicad_claude.adapters import project_page
from kicad_claude.tools.common import on_board


def register(mcp) -> None:
    """Register the tools."""

    @mcp.tool()
    @on_board
    def export_project_page(
        out_dir: str = "",
        sections: list[Literal["layout", "schematic", "3d"]] | None = None,
        shapes: dict[str, list[dict[str, Any]]] | None = None,
        check_only: bool = False,
    ) -> dict:
        """Export an interactive HTML page of the project: zoomable schematic,
        layout viewer (layers, net highlight, part search) and 3D view. Later
        runs replace only the data in `viewer/`, never the edited `index.html`.
        `check_only=True` reports which sections are out of date and writes
        nothing. Default folder `<project>/page/`.

        Details:

        `sections`: layout, schematic, 3d (default all). Writes
        `viewer/board.js` (outline, tracks, vias, pads, filled zones, parts,
        silkscreen), `viewer/schematic.pdf` (all sheets),
        `viewer/parts3d.js` (part bodies) and `viewer/page.js`
        (dates and a hash of the source of each section); `index.html` only
        when there is none. The page has light and dark colours and opens from
        disk or a server. On a server the schematic is drawn by pdf.js, loaded
        from cdnjs.cloudflare.com; from disk the browser's PDF viewer shows it.
        The 3D view loads three.js from cdnjs and cdn.jsdelivr.net. Exporting
        3d exports the layout too: the board faces are painted from it.

        `shapes` replaces parts that have no 3D model: {reference or start of
        the footprint name: [primitive, ...]}, in mm, x right and y down as in
        the footprint at 0 degrees, z up from the board:
          - {"box": [x0, x1, y0, y1, z0, z1], "c": "#b9b6ac"}
          - {"up": [radius, z0, z1], "at": [x, y]}: upright cylinder
          - {"cyl": [radius, y0, y1], "at": [x, z]}: cylinder along y;
            "clip": mm cuts flats on it at that half-width
        They are remembered in the page folder for later runs. A part with
        neither model nor shape is a 1 mm high box over its F.Fab outline,
        listed in `counts["3d"]["plain_box"]`. DNP parts, holes, fiducials,
        test points and parts excluded from position files get none.

        `status` per section: up to date | out of date | not exported. It
        compares the schematic sheets and the board file with the last export
        (line endings do not count; a plain re-save by KiCAD may).

        The part, pad, track and via counts are compared with the board file;
        a difference stops the export with nothing written. `warnings` names
        zones without a fill, whose copper the page cannot show.

        Before publishing the page anywhere: `part_fields` lists the fields it
        shows. The schematic PDF is every sheet as drawn, with its notes and
        title block. `own_models` lists 3D models that are not KiCAD's own: a
        vendor's model may not allow redistribution. KiCAD's embedded JavaScript, links and metadata are
        removed. No file paths are written.
        """
        proj = state.get_active()
        pcb = state.get_active_board_path()
        out = Path(out_dir).expanduser().resolve() if out_dir else proj.path / "page"
        if check_only:
            found = project_page.status(out, proj.sch_path, pcb)
            return {"out_dir": str(out), "status": found,
                    "out_of_date": [s for s, v in found.items() if v == "out of date"]}
        wanted = [s for s in project_page.SECTIONS if s in (sections or project_page.SECTIONS)]
        result = project_page.export_sections(out, proj.sch_path, pcb, proj.name, wanted, shapes)
        old_page = result.pop("index_without_3d")
        warnings = []
        unfilled = result["counts"].get("layout", {}).pop("unfilled_zones", 0)
        if unfilled:
            warnings.append(f"{unfilled} zones have no fill: refill them in KiCAD (or run "
                            "run_drc with refill) and export again")
        if old_page:
            warnings.append("index.html has no 3D view (an older or own page): rename it and "
                            "export again for a new starter page, then move your sections over")
        return {
            "out_dir": str(out),
            "index": str(out / "index.html"),
            **result,
            **({"part_fields": list(project_page.PART_FIELDS)} if "layout" in result["counts"] else {}),
            "status": project_page.status(out, proj.sch_path, pcb),
            **({"warnings": warnings} if warnings else {}),
        }

"""3D-print files for a trial fit: see `adapters/fit_model.py`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from kicad_claude import state
from kicad_claude.adapters import fit_model
from kicad_claude.tools.common import on_board


def register(mcp) -> None:
    """Register the tools."""

    @mcp.tool()
    @on_board
    def export_fit_model(
        edge: Literal["left", "right", "top", "bottom"],
        wall_mm: float,
        wall_gap_mm: float = 0.0,
        shapes: dict[str, list[dict[str, Any]]] | None = None,
        openings: dict[str, list[dict[str, Any]]] | None = None,
        panel_mm: list[float] | None = None,
        clearance_mm: float = 0.2,
        hole_extra_mm: float = 0.2,
        out_dir: str = "",
    ) -> dict:
        """3D-print files (STL) for a trial fit: the board, the board with the
        simplified connectors of one edge, and a front panel with openings.
        `wall_mm`, `wall_gap_mm`: as in `check_panel_fit`, run that first.
        `openings`: cutouts from the drawing; a part without one gets its own
        outline plus `clearance_mm`. Default folder `<project>/fab/fit/`.

        Details:

        Writes board.stl, board_with_parts.stl and front_panel.stl, each flat on
        the print bed, in mm. The panel lies with its outside up.

        `openings`: {reference: [cutout, ...]}, in mm from the footprint's
        origin, `along` the wall (+ is + x or + y of the board) and `up` from the
        board's upper face, as seen in `check_panel_fit`:
          - {"round": [along, up, diameter]}
          - {"rect": [along, up, width, height]}, both by their centre
        Use it for screw holes, for a housing around a part (under that part's
        reference), and for a connector whose latch or nut is larger than its
        cutout. What does not pass its cutout from the inside is cut off in the
        print and reported as `blocked`.

        `shapes`: bodies of parts without a 3D model, as in
        `export_project_page`; a part with neither is reported as `left_out`.

        `panel_mm`: [along from, along to, up from, up to], along in board
        coordinates; default 3 mm around the board and the openings.
        `hole_extra_mm` widens the board's holes, because printed holes come out
        small. Holes under 0.5 mm are left out, and in board_with_parts all under
        3 mm: the pins close them.

        Bodies are the filled outline of the 3D model in slabs of 0.5 mm, cut off
        at the board's underside. A cavity such as a jack is solid, so no plug
        goes in. The bodies overlap: slicers join them, some CAD programs do not.
        A print shows size and position, not the fit of the real parts.
        """
        proj = state.get_active()
        out = Path(out_dir).expanduser().resolve() if out_dir else proj.path / "fab" / "fit"
        return fit_model.export(state.get_active_board_path(), out, edge, wall_mm, wall_gap_mm, shapes or {},
                                openings or {}, panel_mm, clearance_mm, hole_extra_mm)

"""Component-level part of "Update PCB from Schematic".

`sync.update_pcb_from_schematic` used to do the netlist alone: it assigned
nets to pads that were already on the board and listed everything else as
`missing_in_pcb`, leaving the caller to place each footprint by hand and to
retype the lib_id the symbol already carried.

This module does the component side of the same job, the way KiCAD's own
dialog does it:

  - place a footprint for every schematic symbol that has none on the board,
    using the symbol's own `Footprint` property;
  - copy `Value` and the symbol's extra fields (`MPN`, `Manufacturer`, …) onto
    the footprint, which is what DRC's schematic-parity check compares;
  - optionally delete footprints whose symbol is gone.

Deleting is off by default. A board legitimately carries footprints that no
symbol knows about — mounting holes, fiducials, logos — and losing those to a
sync would be worse than leaving a stale part behind.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from kicad_claude.adapters import pcb_editor as ped
from kicad_claude.adapters import sch_editor as sed
from kicad_claude.adapters import sch_io

logger = logging.getLogger("kicad-claude.adapters.sch_sync")

# Fields worth carrying to the footprint. `Reference` and `Value` are handled
# separately; `Footprint` is the identity of the footprint itself.
_SKIP_FIELDS = {"Reference", "Value", "Footprint", "ki_description", "ki_keywords"}

# First board format with a footprint `exclude_from_sim` attr (KiCAD 11
# development, pcb_io_kicad_sexpr.h: "Exclude-from-simulation footprint
# attribute"). KiCAD 10.0 writes 20260206, has no such token, and refuses to
# load a board whose footprint carries it.
FP_EXCLUDE_FROM_SIM_VERSION = 20260828


def collect_schematic_components(sch_paths: list[Path]) -> dict[str, dict]:
    """Every real symbol of the hierarchy, by reference.

    Power symbols (`#PWR`), net ties and other `#`-prefixed references are not
    parts and never reach the board, so they are left out, as are symbols
    marked `(on_board no)`.
    """
    out: dict[str, dict] = {}
    sheets = _sheet_instances(sch_paths[0]) if sch_paths else {}
    for path in sch_paths:
        tree = sch_io.parse_file(path)
        for symbol in sed.iter_instance_symbols(tree):
            ref = sed.get_symbol_property(symbol, "Reference") or ""
            if not ref or ref.startswith("#") or ref.endswith("?"):
                continue
            if not _flag(symbol, "on_board", True):  # KiCAD leaves it off the board
                continue
            props: dict[str, str] = {}
            for prop in sch_io.find_children(symbol, "property"):
                i = sch_io.property_name_index(prop)
                if len(prop) <= i + 1:
                    continue
                name = str(prop[i])
                if name in _SKIP_FIELDS:
                    continue
                props[name] = str(prop[i + 1])
            out[ref] = {
                "reference": ref,
                # KiCAD's netlist spells an empty Value `~`; its update writes
                # that onto the footprint and DRC's schematic parity compares
                # against it, so "" would read as a mismatch.
                "value": sed.get_symbol_property(symbol, "Value") or "~",
                "footprint": sed.get_symbol_property(symbol, "Footprint") or "",
                "properties": props,
                "attrs": _symbol_attrs(symbol),
                "sheet": path.name,
                "link": _footprint_link(symbol, ref, sheets),
            }
    return out


def _sheet_instances(root: Path) -> dict[str, tuple[str, str]]:
    """Every sheet instance of the hierarchy: its instance path as a symbol's
    `(instances (path ...))` spells it (`/<root uuid>/<sheet uuid>...`) ->
    (KiCAD's human sheet path `/A/B/`, sheet file name)."""
    root = Path(root)
    tree = sch_io.parse_file(root)
    u = sch_io.find_child(tree, "uuid")
    if not u or len(u) < 2:
        return {}
    out: dict[str, tuple[str, str]] = {}
    stack = [(root, tree, f"/{u[1]}", "/")]
    while stack:
        path, node, inst, human = stack.pop()
        if inst in out:
            continue
        out[inst] = (human, path.name)
        for sheet in sch_io.find_children(node, "sheet"):
            fname = sed.get_sheet_filename(sheet) or ""
            child = path.parent / fname
            if not fname or not child.is_file():
                continue
            try:
                stack.append((child, sch_io.parse_file(child),
                              f"{inst}/{sed.get_sheet_uuid(sheet)}",
                              f"{human}{sed.get_property(sheet, 'Sheetname') or ''}/"))
            except Exception:  # noqa: BLE001 — an unreadable sheet links nothing
                continue
    return out


def _footprint_link(symbol: list, ref: str, sheets: dict) -> dict | None:
    """The footprint's `path` / `sheetname` / `sheetfile` that tie it to this
    symbol, as KiCAD's own update writes them. The footprint path drops the
    root uuid: `/<sheet uuids...>/<symbol uuid>`. A reused sheet has one
    instance per use; the one carrying `ref` wins."""
    u = sch_io.find_child(symbol, "uuid")
    if not u or len(u) < 2:
        return None
    found = []
    for project in sch_io.find_children(sch_io.find_child(symbol, "instances") or [], "project"):
        for p in sch_io.find_children(project, "path"):
            r = sch_io.find_child(p, "reference")
            found.append((str(p[1]), str(r[1]) if r and len(r) > 1 else ""))
    match = next((p for p, r in found if r == ref), None)
    if match is None or match not in sheets:
        return None
    human, sheetfile = sheets[match]
    sheet_part = match.split("/", 2)[2] if match.count("/") > 1 else ""
    return {"path": f"/{sheet_part}/{u[1]}" if sheet_part else f"/{u[1]}",
            "sheetname": human, "sheetfile": sheetfile}


def _flag(symbol: list, name: str, default: bool) -> bool:
    node = sch_io.find_child(symbol, name)
    if not node or len(node) < 2:
        return default
    return str(node[1]) == "yes"


def _symbol_attrs(symbol: list) -> dict[str, bool]:
    """The footprint flags KiCAD's update derives from the symbol: `in_bom no`
    -> `exclude_from_bom`, `dnp yes` -> `dnp` (both compared by DRC's schematic
    parity), and `exclude_from_sim yes` -> `exclude_from_sim`, which only
    boards of format `FP_EXCLUDE_FROM_SIM_VERSION` or later can carry (see
    `sync_footprint_fields`)."""
    return {
        "exclude_from_bom": not _flag(symbol, "in_bom", True),
        "dnp": _flag(symbol, "dnp", False),
        "exclude_from_sim": _flag(symbol, "exclude_from_sim", False),
    }


def _placement_origin(tree: list) -> tuple[float, float]:
    """Where to drop newly placed footprints: just below the board outline.

    KiCAD drops them wherever the cursor is; there is no cursor here. Below the
    outline keeps them off the board and out of each other's way, ready for
    `move_footprint` or `place_footprints_grid`.
    """
    poly = ped.get_board_outline_polygon_kicad(tree)
    if not poly:
        return 50.0, 50.0
    min_x = min(p[0] for p in poly)
    max_y = max(p[1] for p in poly)
    return float(min_x), float(max_y) + 10.0


def place_missing_footprints(
    tree: list,
    components: dict[str, dict],
    resolve_footprint,
    *,
    spacing_mm: float = 10.0,
    per_row: int = 10,
) -> dict[str, Any]:
    """Add a footprint for every component that has none on the board.

    `resolve_footprint(lib_id) -> Path` maps a footprint lib_id to its
    `.kicad_mod`; it is passed in so this module does not depend on the
    library index.

    Returns what was placed, what could not be (no `Footprint` property, or a
    lib_id the index does not know), and nothing is raised for either — a
    board with one unresolvable part should still get the other parts.
    """
    on_board = set(ped.all_footprint_references(tree))
    ox, oy = _placement_origin(tree)

    placed: list[dict] = []
    no_footprint: list[str] = []
    unresolved: list[dict] = []

    index = 0
    for ref in sorted(components):
        if ref in on_board:
            continue
        lib_id = components[ref]["footprint"]
        if not lib_id:
            no_footprint.append(ref)
            continue
        try:
            mod_path = resolve_footprint(lib_id)
            fp_def = ped.fetch_footprint_def(mod_path)
        except Exception as e:  # noqa: BLE001 — reported per part, not fatal
            unresolved.append({"reference": ref, "footprint": lib_id, "error": str(e)})
            continue

        x = ox + (index % per_row) * spacing_mm
        y = oy + (index // per_row) * spacing_mm
        ped.add_footprint(
            tree,
            qualified_lib_id=lib_id,
            reference=ref,
            value=components[ref]["value"],
            x_mm=x,
            y_mm=y,
            fp_def_node=fp_def,
        )
        placed.append({"reference": ref, "footprint": lib_id, "position_mm": [x, y]})
        index += 1

    return {"placed": placed, "no_footprint": no_footprint, "unresolved": unresolved}


def sync_footprint_fields(tree: list, components: dict[str, dict]) -> list[dict]:
    """Copy `Value`, the symbol's extra fields and its BOM / DNP / simulation
    flags onto the matching footprint.

    Without this, `kicad-cli pcb drc --schematic-parity` reports one
    `footprint_symbol_field_mismatch` per field per part, and an assembly BOM
    taken from the board has no part numbers on it.

    The simulation flag goes onto the footprint only on a board format that
    has it (`FP_EXCLUDE_FROM_SIM_VERSION`, KiCAD 11). On an older board it is
    cleared instead: KiCAD 10 cannot load a board with that attr, so one that
    an earlier sync wrote is removed again (reported as `attr:exclude_from_sim`).
    """
    sim_attr = _board_format_version(tree) >= FP_EXCLUDE_FROM_SIM_VERSION
    changed: list[dict] = []
    for fp in ped.iter_footprints(tree):
        ref = ped.get_footprint_reference(fp)
        comp = components.get(ref or "")
        if comp is None:
            continue
        fields: list[str] = []
        if ped.set_footprint_property(fp, "Value", comp["value"]):
            fields.append("Value")
        for name, value in sorted(comp["properties"].items()):
            if ped.set_footprint_property(fp, name, value):
                fields.append(name)
        if comp.get("attrs"):
            attrs = comp["attrs"]
            if not sim_attr:
                attrs = {**attrs, "exclude_from_sim": False}
            fields += [f"attr:{a}" for a in ped.set_footprint_attr_flags(fp, attrs)]
        if comp.get("link") and ped.set_footprint_link(fp, comp["link"]):
            fields.append("link")
        if fields:
            changed.append({"reference": ref, "fields": fields})
    return changed


def clear_unsupported_sim_attr(tree: list) -> list[dict]:
    """Remove `exclude_from_sim` from every footprint of a board whose format
    lacks it, with or without a symbol: one is enough to keep KiCAD 10 from
    loading the board. Returns changes as `sync_footprint_fields` does."""
    if _board_format_version(tree) >= FP_EXCLUDE_FROM_SIM_VERSION:
        return []
    return [
        {"reference": ped.get_footprint_reference(fp), "fields": ["attr:exclude_from_sim"]}
        for fp in ped.iter_footprints(tree)
        if ped.set_footprint_attr_flags(fp, {"exclude_from_sim": False})
    ]


def _board_format_version(tree: list) -> int:
    """The board's `(version N)`, the format KiCAD wrote; 0 when missing."""
    node = sch_io.find_child(tree, "version")
    try:
        return int(node[1]) if node is not None and len(node) > 1 else 0
    except (TypeError, ValueError):
        return 0


def swap_changed_footprints(tree: list, components: dict[str, dict],
                            resolve_footprint) -> dict[str, list[dict]]:
    """Swap every board footprint whose lib_id differs from its symbol's
    `Footprint`, as KiCAD's "Replace footprints with those specified in the
    schematic". Returns `swapped` and `skipped` (with the reason); a part that
    cannot be swapped does not stop the others."""
    swapped: list[dict] = []
    skipped: list[dict] = []
    for fp in list(ped.iter_footprints(tree)):
        ref = ped.get_footprint_reference(fp)
        comp = components.get(ref or "")
        want = comp["footprint"] if comp else ""
        have = str(fp[1]) if len(fp) > 1 and isinstance(fp[1], str) else ""
        if not want or want == have:
            continue
        entry = {"reference": ref, "from": have, "to": want}
        try:
            fp_def = ped.fetch_footprint_def(resolve_footprint(want))
            ped.swap_footprint(tree, ref, qualified_lib_id=want, fp_def_node=fp_def)
        except Exception as e:  # noqa: BLE001 — reported per part, not fatal
            skipped.append({**entry, "error": str(e)})
            continue
        swapped.append(entry)
    return {"swapped": swapped, "skipped": skipped}


# Libraries of parts that live on the board only (no symbol): never orphans.
_BOARD_ONLY_LIBS = ("MountingHole:", "Fiducial:")


def _keep_without_symbol(fp: list) -> bool:
    """A footprint `remove_extra` must not delete although no symbol has it:
    `board_only` or locked (pcbnew's own rules), a MountingHole / Fiducial
    library part, or one with no pad on a net (logo, unconnected hole)."""
    attr = ped.find_child(fp, "attr")
    if attr and "board_only" in [str(t) for t in attr[1:]]:
        return True
    locked = ped.find_child(fp, "locked")
    if locked is not None and (len(locked) < 2 or str(locked[1]) == "yes"):
        return True
    if len(fp) > 1 and str(fp[1]).startswith(_BOARD_ONLY_LIBS):
        return True
    return not any(ped.net_of(pad, tree=None) for pad in ped.find_children(fp, "pad"))


def list_orphan_footprints(tree: list, components: dict[str, dict]) -> list[str]:
    """Footprints on the board that no schematic symbol accounts for, except
    the ones `_keep_without_symbol` protects."""
    return [
        ref for fp in ped.iter_footprints(tree)
        if (ref := ped.get_footprint_reference(fp)) and ref not in components
        and not _keep_without_symbol(fp)
    ]


def remove_orphan_footprints(tree: list, components: dict[str, dict]) -> list[str]:
    """Delete the footprints `list_orphan_footprints` names. Returns the refs."""
    orphans = list_orphan_footprints(tree, components)
    for ref in orphans:
        ped.remove_footprint(tree, ref)
    return orphans

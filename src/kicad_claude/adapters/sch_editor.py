"""High-level mutations on a parsed `.kicad_sch` tree.

Operates on raw sexpdata trees — `parse_file` from `sch_io.py` returns the
top-level list, and these helpers mutate it in place. Use `write_file` to
serialize back.

Coordinate convention: all `x_mm`/`y_mm` parameters are **KiCAD-native**
(millimetres, Y down, origin at the page's top-left) — the same numbers the
KiCAD GUI shows. `sch_to_file_xy` marks that boundary; it is the identity.
Callers snap to the 1.27 mm grid before calling (see `tools/schematic.py`).
"""

from __future__ import annotations

import copy
import fnmatch
import re
import uuid
from pathlib import Path
from typing import Any

import sexpdata

from kicad_claude.adapters import sch_io
from kicad_claude.adapters.sch_io import (
    find_child,
    find_children,
    get_property,
    head_of,
    is_call,
    property_name_index,
    sym,
)
from kicad_claude.utils.kicad_strings import normalize_name
from kicad_claude.utils.geometry import (
    DEFAULT_PAGE_HEIGHT_MM,
    file_to_sch_xy,
    sch_to_file_xy,
    normalize_rotation,
    rotate_xy,
    round_mm,
)

# --------------------------------------------------------------------------- #
# Backup
# --------------------------------------------------------------------------- #


def backup_file(path: Path) -> Path | None:
    """Copy `path` to `<project>/.backups/<timestamp>_<filename>`.

    Kept as the adapter-level entry point; the retention limit and the rest of
    the guarded write live in `adapters/safe_write.py`.
    """
    from kicad_claude.adapters import safe_write

    return safe_write.backup_file(path)


# --------------------------------------------------------------------------- #
# Page height (Y-flip parameter)
# --------------------------------------------------------------------------- #


def page_height_mm(tree: list) -> float:
    """Detect the schematic page height. Defaults to A4 landscape (210mm)."""
    paper = find_child(tree, "paper")
    if paper and len(paper) >= 2 and isinstance(paper[1], str):
        # KiCAD paper sizes (height in mm, landscape orientation by default):
        sizes = {
            "A0": 841.0,
            "A1": 594.0,
            "A2": 420.0,
            "A3": 297.0,
            "A4": 210.0,
            "A5": 148.0,
            "USLetter": 215.9,
            "USLegal": 215.9,
            "USLedger": 279.4,
        }
        return sizes.get(paper[1], DEFAULT_PAGE_HEIGHT_MM)
    return DEFAULT_PAGE_HEIGHT_MM


# --------------------------------------------------------------------------- #
# Symbol instance lookup
# --------------------------------------------------------------------------- #


def iter_instance_symbols(tree: list):
    """Yield top-level (symbol ...) nodes that are instances (skip lib_symbols container)."""
    for child in tree[1:]:
        if is_call(child, "symbol") and find_child(child, "lib_id"):
            yield child


def get_symbol_property(symbol_node: list, name: str) -> str | None:
    return get_property(symbol_node, name)


def set_symbol_property(symbol_node: list, name: str, value: str) -> None:
    for prop in find_children(symbol_node, "property"):
        i = property_name_index(prop)
        if len(prop) > i + 1 and prop[i] == name:
            prop[i + 1] = value
            return
    raise KeyError(f"property {name!r} not found on symbol")


def add_symbol_property(symbol_node: list, name: str, value: str) -> list:
    """Append a new hidden `(property name value)` to a placed symbol.

    Position and font are copied from the symbol's `Value` property, so the new
    field lands where KiCAD would put it. It is hidden, like the Footprint and
    Datasheet fields KiCAD itself adds — a new MPN or LCSC field is metadata,
    not something to draw on the sheet.
    """
    if get_property(symbol_node, name) is not None:
        raise ValueError(f"property {name!r} already exists on this symbol")

    anchor = None
    for prop in find_children(symbol_node, "property"):
        i = property_name_index(prop)
        if len(prop) > i and prop[i] == "Value":
            anchor = prop
            break

    at_node = find_child(anchor, "at") if anchor else None
    if at_node and len(at_node) >= 4:
        at = [sym("at"), at_node[1], at_node[2], at_node[3]]
    else:
        sym_at = find_child(symbol_node, "at")
        x = sym_at[1] if sym_at and len(sym_at) > 1 else 0
        y = sym_at[2] if sym_at and len(sym_at) > 2 else 0
        at = [sym("at"), x, y, 0]

    node = [
        sym("property"),
        name,
        value,
        at,
        [
            sym("effects"),
            [sym("font"), [sym("size"), 1.27, 1.27]],
            [sym("hide"), sym("yes")],
        ],
    ]
    # Keep it with the other properties: after the last one.
    last_prop_idx = max(
        (i for i, c in enumerate(symbol_node) if is_call(c, "property")),
        default=len(symbol_node) - 1,
    )
    symbol_node.insert(last_prop_idx + 1, node)
    return node


def remove_symbol_property(symbol_node: list, name: str) -> bool:
    """Drop a `(property name ...)` from a placed symbol. True if one went."""
    for idx, child in enumerate(symbol_node):
        if not is_call(child, "property"):
            continue
        i = property_name_index(child)
        if len(child) > i and child[i] == name:
            del symbol_node[idx]
            return True
    return False


# The boolean nodes KiCAD writes on every placed symbol. They are nodes, not
# properties: `(dnp yes)`, not `(property "dnp" "yes")`.
SYMBOL_FLAGS = ("dnp", "in_bom", "on_board", "exclude_from_sim")


def get_symbol_flag(symbol_node: list, flag: str) -> bool:
    """Read one of `SYMBOL_FLAGS`. A flag KiCAD omitted reads as False."""
    if flag not in SYMBOL_FLAGS:
        raise ValueError(f"unknown symbol flag {flag!r}; expected one of {SYMBOL_FLAGS}")
    return sch_io.has_flag(symbol_node, flag)


def set_symbol_flag(symbol_node: list, flag: str, value: bool) -> None:
    """Set `(flag yes|no)` on a placed symbol, adding the node if it is absent."""
    if flag not in SYMBOL_FLAGS:
        raise ValueError(f"unknown symbol flag {flag!r}; expected one of {SYMBOL_FLAGS}")
    token = sym("yes" if value else "no")

    node = find_child(symbol_node, flag)
    if node is not None:
        if len(node) >= 2:
            node[1] = token
        else:
            node.append(token)
        return

    # Absent: insert in KiCAD's own order, just before `(uuid ...)`.
    new_node = [sym(flag), token]
    for idx, child in enumerate(symbol_node):
        if is_call(child, "uuid"):
            symbol_node.insert(idx, new_node)
            return
    symbol_node.append(new_node)


def find_symbol_by_reference(tree: list, reference: str) -> list | None:
    wanted = normalize_name(reference)
    for s_node in iter_instance_symbols(tree):
        stored = get_symbol_property(s_node, "Reference")
        if stored is not None and normalize_name(stored) == wanted:
            return s_node
    return None


def all_references(tree: list) -> list[str]:
    return [get_symbol_property(s, "Reference") or "?" for s in iter_instance_symbols(tree)]


# --------------------------------------------------------------------------- #
# lib_symbols injection
# --------------------------------------------------------------------------- #


def get_or_create_lib_symbols(tree: list) -> list:
    block = find_child(tree, "lib_symbols")
    if block is not None:
        return block
    # Insert after (paper ...) for natural ordering.
    new = [sym("lib_symbols")]
    insert_at = 1
    for i, child in enumerate(tree[1:], start=1):
        if is_call(child, "paper"):
            insert_at = i + 1
            break
    tree.insert(insert_at, new)
    return new


def lib_symbols_has(tree: list, qualified_lib_id: str) -> bool:
    block = find_child(tree, "lib_symbols")
    if not block:
        return False
    for child in block[1:]:
        if is_call(child, "symbol") and len(child) >= 2 and child[1] == qualified_lib_id:
            return True
    return False


def inject_lib_symbol(tree: list, symbol_def_node: list) -> None:
    """Append a fully-qualified lib_symbols entry. Idempotent on lib_id."""
    block = get_or_create_lib_symbols(tree)
    qualified = symbol_def_node[1] if len(symbol_def_node) >= 2 else None
    if qualified and lib_symbols_has(tree, qualified):
        return
    block.append(symbol_def_node)


# --------------------------------------------------------------------------- #
# Symbol creation (from a lib def + placement parameters)
# --------------------------------------------------------------------------- #


def fetch_symbol_def(lib_path: Path, symbol_name: str) -> list:
    """Open a `.kicad_sym`, return a deep copy of the named (symbol ...) node.

    The returned node is renamed-ready for lib_symbols: the caller should
    set its name to "LibName:SymbolName" before injecting.
    """
    from kicad_claude.indexer.kicad_libs import flatten_symbol

    text = Path(lib_path).read_text(encoding="utf-8", errors="replace")
    data = sexpdata.loads(text)
    if not is_call(data, "kicad_symbol_lib"):
        raise ValueError(f"not a kicad_symbol_lib: {lib_path}")
    # A derived symbol (`extends`) is flattened onto its base, as KiCAD embeds
    # it in a schematic's lib_symbols: pins and graphics come from the base.
    try:
        return flatten_symbol(data, symbol_name)
    except KeyError:
        raise KeyError(f"symbol {symbol_name!r} not found in {lib_path}") from None


def make_lib_symbol_entry(symbol_def_node: list, qualified_lib_id: str) -> list:
    """Rename the symbol def's name to `Lib:Name` for lib_symbols use."""
    symbol_def_node[1] = qualified_lib_id
    return symbol_def_node


def collect_pin_numbers(symbol_def_node: list) -> list[str]:
    """Return pin number strings from a lib symbol definition."""
    pins: list[str] = []
    for child in symbol_def_node[2:]:
        h = head_of(child)
        if h == "pin":
            for sub in child[1:]:
                if is_call(sub, "number") and len(sub) >= 2 and isinstance(sub[1], str):
                    pins.append(sub[1])
        elif h == "symbol":
            pins.extend(collect_pin_numbers(child))
    return pins


def _sub_unit(sub_symbol: list) -> int | None:
    """Unit number in a lib sub-symbol name, `NAME_<unit>_<style>`."""
    m = re.search(r"_(\d+)_(\d+)$", str(sub_symbol[1])) if len(sub_symbol) > 1 else None
    return int(m.group(1)) if m else None


def unit_count(symbol_def_node: list) -> int:
    """How many units a lib symbol has (1 for a single-unit part)."""
    return max((_sub_unit(c) or 0 for c in find_children(symbol_def_node, "symbol")),
               default=1) or 1


def unit_pin_numbers(symbol_def_node: list, unit: int) -> list[str]:
    """Pin numbers a placed `unit` carries: its own and unit 0's (common to
    all units). KiCAD writes only these on a unit's placement."""
    out: list[str] = []
    for pin, parent in _iter_pins(symbol_def_node):
        u = _sub_unit(parent) if parent is not None else None
        number = find_child(pin, "number")
        if (u is None or u in (0, unit)) and number and len(number) > 1:
            out.append(str(number[1]))
    return out


def symbols_by_reference(tree: list, reference: str) -> list[list]:
    """Every placed unit of `reference` on this sheet (one node per unit)."""
    wanted = normalize_name(reference)
    return [s for s in iter_instance_symbols(tree)
            if normalize_name(get_symbol_property(s, "Reference") or "") == wanted]


def symbol_unit(symbol_node: list) -> int:
    u = find_child(symbol_node, "unit")
    return int(u[1]) if u and len(u) > 1 else 1


# Fields KiCAD positions on placement. The rest are metadata and stay hidden
# at the origin, which is where KiCAD puts them too.
AUTOPLACED_FIELDS = ("Reference", "Value")


def library_field_offsets(sym_def_node: list) -> dict[str, dict]:
    """Read a library symbol's own field placements.

    Returns `{name: {"dx", "dy", "angle", "justify"}}` in library coordinates,
    relative to the symbol origin. A part that places nothing returns nothing,
    and the caller falls back to the origin.
    """
    out: dict[str, dict] = {}
    for prop in find_children(sym_def_node, "property"):
        i = property_name_index(prop)
        if len(prop) <= i or not isinstance(prop[i], str):
            continue
        name = prop[i]
        if name not in AUTOPLACED_FIELDS:
            continue
        at = find_child(prop, "at")
        if not at or len(at) < 3:
            continue
        effects = find_child(prop, "effects")
        justify_node = find_child(effects, "justify") if effects else None
        out[name] = {
            "dx": float(at[1]),
            "dy": float(at[2]),
            "angle": float(at[3]) if len(at) > 3 else 0.0,
            "justify": [str(x) for x in justify_node[1:]] if justify_node else None,
            # KiCAD copies field visibility from the library part on placement:
            # power ports hide their `#PWR` Reference.
            "hidden": _field_hidden(prop),
        }
    return out


def place_library_offset(
    x_k: float, y_k: float, rotation_deg: float, dx: float, dy: float
) -> tuple[float, float]:
    """Put a library-local offset on the sheet, rotated with the instance.

    Same transform the pins use: library Y runs the same way as sheet Y, and
    `rotate_xy` works in the maths sense, so the Y term is subtracted.
    """
    rx, ry = rotate_xy(dx, dy, rotation_deg)
    return round_mm(x_k + rx), round_mm(y_k - ry)


def text_angle(library_angle: float, rotation_deg: float) -> int:
    """Field text reads at 0 or 90 degrees only — KiCAD writes nothing else."""
    return int((library_angle + rotation_deg) % 180)


def build_symbol_instance(
    qualified_lib_id: str,
    reference: str,
    value: str,
    x_mcp: float,
    y_mcp: float,
    rotation_deg: int,
    pin_numbers: list[str],
    project_name: str,
    instance_path: str,
    footprint: str = "",
    datasheet: str = "~",
    description: str = "",
    field_offsets: dict[str, dict] | None = None,
    unit: int = 1,
) -> list:
    """Construct a new (symbol ...) instance node ready to inject into the schematic.

    `field_offsets` comes from `library_field_offsets(sym_def)`. Given it, the
    Reference and Value text is placed where the library part says it belongs,
    rotated with the instance. Without it every field lands on the symbol
    origin, which is what produced `#PWR0001` sitting on top of the GND
    graphic (issue 7).

    `(fields_autoplaced yes)` is deliberately NOT written. KiCAD's autoplace is
    its own algorithm over pin sides and bounding boxes, not a rotation of the
    library offsets: across KiCAD 10's demo schematics, 29 rotated symbols land
    exactly on the rotated library offset and 535 do not. Claiming the flag
    would assert something that was not done. The offsets are a large
    improvement on stacking every field at the origin, and "Autoplace Fields"
    in the GUI still does the real thing.
    """
    x_k, y_k = sch_to_file_xy(x_mcp, y_mcp)
    x_k, y_k = round_mm(x_k), round_mm(y_k)

    inst_uuid = str(uuid.uuid4())
    offsets = field_offsets or {}

    def _prop(name: str, val: str, hide: bool) -> list:
        spec = offsets.get(name)
        if spec is not None and spec.get("hidden"):
            hide = True
        if name == "Reference" and val.startswith("#"):
            hide = True  # virtual parts (#PWR, #FLG) never show a designator
        if spec is None:
            at = [sym("at"), x_k, y_k, 0]
            justify = None
        else:
            fx, fy = place_library_offset(
                x_k, y_k, rotation_deg, spec["dx"], spec["dy"]
            )
            at = [sym("at"), fx, fy, text_angle(spec["angle"], rotation_deg)]
            justify = spec.get("justify")

        node: list[Any] = [sym("property"), name, val, at]
        effects: list[Any] = [sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]]]
        if justify:
            effects.append([sym("justify"), *(sym(j) for j in justify)])
        if hide:
            effects.append([sym("hide"), sym("yes")])
        node.append(effects)
        return node

    pin_nodes = [
        [sym("pin"), num, [sym("uuid"), str(uuid.uuid4())]]
        for num in pin_numbers
    ]

    instances_node = [
        sym("instances"),
        [
            sym("project"),
            project_name,
            [
                sym("path"),
                instance_path,
                [sym("reference"), reference],
                [sym("unit"), unit],
            ],
        ],
    ]

    return [
        sym("symbol"),
        [sym("lib_id"), qualified_lib_id],
        [sym("at"), x_k, y_k, rotation_deg],
        [sym("unit"), unit],
        [sym("exclude_from_sim"), sym("no")],
        [sym("in_bom"), sym("yes")],
        [sym("on_board"), sym("yes")],
        [sym("dnp"), sym("no")],
        [sym("uuid"), inst_uuid],
        _prop("Reference", reference, hide=False),
        _prop("Value", value, hide=False),
        _prop("Footprint", footprint, hide=True),
        _prop("Datasheet", datasheet, hide=True),
        _prop("Description", description, hide=True),
        *pin_nodes,
        instances_node,
    ]


# --------------------------------------------------------------------------- #
# Public mutations
# --------------------------------------------------------------------------- #


def add_symbol(
    tree: list,
    *,
    qualified_lib_id: str,
    reference: str,
    value: str,
    x_mm: float,
    y_mm: float,
    rotation: float,
    sym_def_node: list,
    project_name: str,
    instance_path: str | None = None,
    footprint: str = "",
    datasheet: str = "~",
    description: str = "",
    unit: int = 1,
) -> list:
    """Inject a symbol into the schematic. Returns the new (symbol ...) node.

    `instance_path` is the KiCAD instance path (e.g. `/<root_uuid>` for the
    root sheet, `/<root_uuid>/<sheet_uuid>` for a child). If None, defaults
    to `/<this_file's_uuid>` — only correct for non-hierarchical use.

    Unannotated references (ending in `?`, e.g. `R?`) are explicitly allowed
    to repeat — they're meant to be resolved later by `annotate_schematic`.

    `unit` places that unit of a multi-unit part. A reference already on the
    sheet is accepted only for another unit of the same part: the new unit
    takes Value, Footprint, Datasheet, Description and the user fields from
    the placed one, since KiCAD's ERC wants them equal across units.
    """
    lib_entry_def = make_lib_symbol_entry(sym_def_node, qualified_lib_id)
    units = unit_count(lib_entry_def)
    if not 1 <= unit <= units:
        raise ValueError(f"{qualified_lib_id} has {units} unit(s); unit {unit} does not exist")
    placed = [] if reference.endswith("?") else symbols_by_reference(tree, reference)
    if placed:
        first = placed[0]
        if find_child(first, "lib_id")[1] != qualified_lib_id:
            raise ValueError(f"reference {reference!r} already exists "
                             f"(as {find_child(first, 'lib_id')[1]})")
        if unit in {symbol_unit(s) for s in placed}:
            raise ValueError(f"reference {reference!r} unit {unit} already exists")
        shared = get_symbol_property(first, "Value") or ""
        if value != shared:
            raise ValueError(f"the units of {reference} share one Value ({shared!r}), "
                             f"got {value!r}")
        placed_fp = get_symbol_property(first, "Footprint") or ""
        if footprint and placed_fp and footprint != placed_fp:
            raise ValueError(f"the units of {reference} share one Footprint "
                             f"({placed_fp!r}), got {footprint!r}")
        footprint = placed_fp or footprint
        datasheet = get_symbol_property(first, "Datasheet") or datasheet
        description = get_symbol_property(first, "Description") or description

    rot = normalize_rotation(rotation)
    if instance_path is None:
        instance_path = f"/{_schematic_uuid(tree)}"

    # Inject the lib symbol definition (idempotent on qualified id).
    inject_lib_symbol(tree, lib_entry_def)

    pins = unit_pin_numbers(lib_entry_def, unit)
    instance = build_symbol_instance(
        field_offsets=library_field_offsets(lib_entry_def),
        qualified_lib_id=qualified_lib_id,
        reference=reference,
        value=value,
        x_mcp=x_mm,
        y_mcp=y_mm,
        rotation_deg=rot,
        pin_numbers=pins,
        project_name=project_name,
        instance_path=instance_path,
        footprint=footprint,
        datasheet=datasheet,
        description=description,
        unit=unit,
    )
    if placed:
        base = {"Reference", "Value", "Footprint", "Datasheet", "Description"}
        for prop in find_children(placed[0], "property"):
            name = str(prop[property_name_index(prop)])
            if name not in base and len(prop) > property_name_index(prop) + 1:
                add_symbol_property(instance, name, str(prop[property_name_index(prop) + 1]))
    tree.append(instance)
    return instance


def remove_symbol(tree: list, reference: str) -> bool:
    """Remove the first symbol matching `reference`. Returns True if removed."""
    for i, child in enumerate(tree):
        if (
            is_call(child, "symbol")
            and find_child(child, "lib_id")
            and get_symbol_property(child, "Reference") == reference
        ):
            tree.pop(i)
            return True
    return False


def _field_hidden(prop: list) -> bool:
    """`(hide yes)` on a property, directly (KiCAD 8+) or inside `(effects)`."""
    for node in (prop, find_child(prop, "effects")):
        h = find_child(node, "hide") if node else None
        if h is not None and (len(h) < 2 or str(h[1]) == "yes"):
            return True
        if node and any(sch_io.is_symbol(x, "hide") for x in node[1:]):  # legacy bare flag
            return True
    return False


def _find_field(symbol_node: list, name: str) -> list:
    for prop in find_children(symbol_node, "property"):
        i = property_name_index(prop)
        if len(prop) > i and prop[i] == name:
            return prop
    raise KeyError(f"symbol has no field {name!r}")


def get_field_placement(symbol_node: list, name: str) -> dict:
    """`{x_mm, y_mm, angle, visible}` of one field, sheet coordinates."""
    prop = _find_field(symbol_node, name)
    at = find_child(prop, "at")
    x, y = file_to_sch_xy(float(at[1]), float(at[2])) if at and len(at) >= 3 else (None, None)
    return {
        "x_mm": x, "y_mm": y,
        "angle": at[3] if at and len(at) >= 4 else 0,
        "visible": not _field_hidden(prop),
    }


def set_field_placement(
    symbol_node: list,
    name: str,
    *,
    x_mm: float | None = None,
    y_mm: float | None = None,
    angle: float | None = None,
    visible: bool | None = None,
) -> dict:
    """Change a field's position, text angle and/or visibility in place.

    Hiding writes `(hide yes)` inside `(effects)`, the form `build_symbol_instance`
    uses; showing removes every hide marker (property-level, effects-level, or
    the legacy bare `hide` atom).
    """
    prop = _find_field(symbol_node, name)
    at = find_child(prop, "at")
    if at is None:
        at = [sym("at"), 0, 0, 0]
        prop.insert(property_name_index(prop) + 2, at)
    while len(at) < 4:
        at.append(0)
    if x_mm is not None and y_mm is not None:
        xk, yk = sch_to_file_xy(x_mm, y_mm)
        at[1], at[2] = round_mm(xk), round_mm(yk)
    if angle is not None:
        a = float(angle) % 360
        if a % 90:
            raise ValueError(f"field angle must be a multiple of 90, got {angle}")
        at[3] = int(a % 180)
    if visible is not None:
        effects = find_child(prop, "effects")
        for node in (prop, effects):
            if not node:
                continue
            node[:] = [node[0]] + [
                c for c in node[1:]
                if not is_call(c, "hide") and not sch_io.is_symbol(c, "hide")
            ]
        if not visible:
            if effects is None:
                effects = [sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]]]
                prop.append(effects)
            effects.append([sym("hide"), sym("yes")])
    return get_field_placement(symbol_node, name)


def move_symbol(
    tree: list,
    reference: str,
    x_mm: float,
    y_mm: float,
    rotation: float | None = None,
) -> None:
    """Set absolute position (and optionally rotation) of an existing symbol.

    Fields (`property` nodes) move with the body. A field's `(at x y angle)` is
    absolute on the sheet, so each one is carried along: its offset from the
    symbol origin is taken back into the library frame with the old rotation
    and placed again with the new one (`place_library_offset`, the transform
    `add_symbol` uses), and its text angle is re-derived the same way as
    `text_angle`. The result is what `add_symbol` would have written at the
    new rotation. Justification is left alone, as on placement.
    """
    s_node = find_symbol_by_reference(tree, reference)
    if s_node is None:
        raise KeyError(f"no symbol with reference {reference!r}")
    x_k, y_k = sch_to_file_xy(x_mm, y_mm)
    at = find_child(s_node, "at")
    if at is None or len(at) < 4:
        raise ValueError("symbol has malformed (at ...) node")
    old_x, old_y, old_rot = float(at[1]), float(at[2]), float(at[3])
    new_x, new_y = round_mm(x_k), round_mm(y_k)
    new_rot = normalize_rotation(rotation) if rotation is not None else old_rot
    at[1] = new_x
    at[2] = new_y
    if rotation is not None:
        at[3] = new_rot

    for prop in find_children(s_node, "property"):
        p_at = find_child(prop, "at")
        if not p_at or len(p_at) < 3:
            continue
        sx, sy = float(p_at[1]) - old_x, float(p_at[2]) - old_y
        # sheet offset (sx, sy) = (rx, -ry) with (rx, ry) = rotate(d, old_rot)
        dx, dy = rotate_xy(sx, -sy, -old_rot)
        p_at[1], p_at[2] = place_library_offset(new_x, new_y, new_rot, dx, dy)
        # Hidden metadata fields keep their angle, as `add_symbol` writes 0 for
        # them at any rotation.
        if len(p_at) >= 4 and new_rot != old_rot and not _field_hidden(prop):
            p_at[3] = int((float(p_at[3]) - old_rot + new_rot) % 180)


def add_wire(
    tree: list,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
) -> list:
    """Append a (wire ...) segment between two MCP-coord points. Returns the new node."""
    x1k, y1k = sch_to_file_xy(x1_mm, y1_mm)
    x2k, y2k = sch_to_file_xy(x2_mm, y2_mm)
    node = [
        sym("wire"),
        [
            sym("pts"),
            [sym("xy"), round_mm(x1k), round_mm(y1k)],
            [sym("xy"), round_mm(x2k), round_mm(y2k)],
        ],
        [sym("stroke"), [sym("width"), 0], [sym("type"), sym("default")]],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def add_label(
    tree: list,
    net_name: str,
    x_mm: float,
    y_mm: float,
    orientation: str = "right",
) -> list:
    """Append a (label ...) at a point. orientation ∈ {right, up, left, down}.

    The text runs away from the anchor in the `orientation` direction. KiCAD
    writes `justify left bottom` at 0 / 90 degrees and `justify right bottom`
    at 180 / 270 (all KiCAD 10 demo schematics); `left bottom` at 180 draws
    the text back over the anchor, i.e. into the symbol the label sits on.
    """
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    if orientation not in _LABEL_ORIENTATIONS:
        raise ValueError(f"orientation must be one of {list(_LABEL_ORIENTATIONS)}")
    angle = _LABEL_ORIENTATIONS[orientation]
    node = [
        sym("label"),
        net_name,
        [sym("at"), round_mm(xk), round_mm(yk), angle],
        [
            sym("effects"),
            [sym("font"), [sym("size"), 1.27, 1.27]],
            [sym("justify"), sym(_label_justify(angle)), sym("bottom")],
        ],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def _label_justify(angle: int) -> str:
    """Horizontal justify KiCAD writes for a label / port at `angle`."""
    return "right" if angle in (180, 270) else "left"


def add_global_label(
    tree: list,
    net_name: str,
    x_mm: float,
    y_mm: float,
    orientation: str = "right",
    shape: str = "bidirectional",
) -> list:
    """Append a `(global_label ...)`: a net name shared by every sheet.

    Same form as KiCAD 10 writes: shape, `fields_autoplaced`, justify by
    angle and the hidden `Intersheetrefs` property.
    """
    if orientation not in _LABEL_ORIENTATIONS:
        raise ValueError(f"orientation must be one of {list(_LABEL_ORIENTATIONS)}")
    if shape not in _VALID_LABEL_SHAPES:
        raise ValueError(f"shape must be one of {sorted(_VALID_LABEL_SHAPES)}")
    xk, yk = (round_mm(v) for v in sch_to_file_xy(x_mm, y_mm))
    angle = _LABEL_ORIENTATIONS[orientation]
    justify = _label_justify(angle)
    node = [
        sym("global_label"),
        net_name,
        [sym("shape"), sym(shape)],
        [sym("at"), xk, yk, angle],
        [sym("fields_autoplaced"), sym("yes")],
        [sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]], [sym("justify"), sym(justify)]],
        [sym("uuid"), str(uuid.uuid4())],
        [
            sym("property"), "Intersheetrefs", "${INTERSHEET_REFS}",
            [sym("at"), xk, yk, angle % 180],
            [sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]],
             [sym("justify"), sym(justify)], [sym("hide"), sym("yes")]],
        ],
    ]
    tree.append(node)
    return node


def add_no_connect(tree: list, x_mm: float, y_mm: float) -> list:
    """Append a (no_connect ...) marker at a point."""
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    node = [
        sym("no_connect"),
        [sym("at"), round_mm(xk), round_mm(yk)],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


# --------------------------------------------------------------------------- #
# Buses (visual grouping of multiple nets)
# --------------------------------------------------------------------------- #


def add_bus_segment(
    tree: list,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
) -> list:
    """Append a `(bus ...)` line — visually identical to a wire but thicker."""
    x1k, y1k = sch_to_file_xy(x1_mm, y1_mm)
    x2k, y2k = sch_to_file_xy(x2_mm, y2_mm)
    node = [
        sym("bus"),
        [
            sym("pts"),
            [sym("xy"), round_mm(x1k), round_mm(y1k)],
            [sym("xy"), round_mm(x2k), round_mm(y2k)],
        ],
        [sym("stroke"), [sym("width"), 0], [sym("type"), sym("default")]],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def add_bus_entry(
    tree: list,
    x_mm: float,
    y_mm: float,
    direction: str = "right_down",
) -> list:
    """Append a `(bus_entry ...)` — the diagonal line connecting a bus to a wire.

    `direction` controls the size vector (the offset from `at` to the wire side):
        "right_down" → (+2.54, +2.54)  (default; bus above-left, wire below-right)
        "right_up"   → (+2.54, -2.54)
        "left_down"  → (-2.54, +2.54)
        "left_up"    → (-2.54, -2.54)
    """
    deltas = {
        "right_down": (2.54, 2.54),
        "right_up": (2.54, -2.54),
        "left_down": (-2.54, 2.54),
        "left_up": (-2.54, -2.54),
    }
    if direction not in deltas:
        raise ValueError(
            f"direction must be one of {list(deltas)} (got {direction!r})"
        )
    dx, dy = deltas[direction]
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    node = [
        sym("bus_entry"),
        [sym("at"), round_mm(xk), round_mm(yk)],
        [sym("size"), dx, dy],
        [sym("stroke"), [sym("width"), 0], [sym("type"), sym("default")]],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def add_bus_alias(tree: list, alias_name: str, members: list[str]) -> list:
    """Declare `(bus_alias "NAME" (members "M0" "M1" ...))`.

    Aliases let you label a bus with a short name on the wire (e.g. "MEM")
    instead of writing out `MEM[0..7]`. Members must be exact net names.
    """
    if not alias_name:
        raise ValueError("alias_name must be non-empty")
    if not members:
        raise ValueError("alias needs at least one member net")
    members_node: list = [sym("members")]
    for m in members:
        members_node.append(str(m))
    node = [sym("bus_alias"), alias_name, members_node]
    tree.append(node)
    return node


# --------------------------------------------------------------------------- #
# Hierarchical sheets
# --------------------------------------------------------------------------- #


_LABEL_ORIENTATIONS = {"right": 0, "up": 90, "left": 180, "down": 270}
_VALID_LABEL_SHAPES = {"input", "output", "bidirectional", "tri_state", "passive"}


def add_sheet_node(
    parent_tree: list,
    *,
    sheet_name: str,
    sheet_filename: str,
    x_mm: float,
    y_mm: float,
    width_mm: float,
    height_mm: float,
    project_name: str,
) -> list:
    """Append a `(sheet ...)` placeholder to the parent (root) schematic.

    The placeholder references `sheet_filename` (relative path) and is sized
    `width_mm × height_mm`. Returns the new node.

    The top-left corner of the sheet sits at (`x_mm`, `y_mm`).
    """
    if find_sheet_by_filename(parent_tree, sheet_filename) is not None:
        raise ValueError(f"sheet {sheet_filename!r} already registered")
    if find_sheet_by_name(parent_tree, sheet_name) is not None:
        raise ValueError(f"sheet name {sheet_name!r} already in use")

    # KiCAD's sheet block uses the TOP-LEFT corner as its (at ...) origin,
    # and so does this call.
    top_left_kicad = sch_to_file_xy(x_mm, y_mm)
    root_uuid = _schematic_uuid(parent_tree)
    sheet_uuid = str(uuid.uuid4())

    def _prop(name: str, value: str, dy: float, hide: bool) -> list:
        node: list = [
            sym("property"),
            name,
            value,
            [sym("at"), round_mm(top_left_kicad[0]), round_mm(top_left_kicad[1] + dy), 0],
        ]
        effects: list = [sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]],
                         [sym("justify"), sym("left"), sym("bottom")]]
        if hide:
            effects.append([sym("hide"), sym("yes")])
        node.append(effects)
        return node

    sheet_node = [
        sym("sheet"),
        [sym("at"), round_mm(top_left_kicad[0]), round_mm(top_left_kicad[1])],
        [sym("size"), round_mm(width_mm), round_mm(height_mm)],
        [sym("fields_autoplaced"), sym("yes")],
        [sym("stroke"), [sym("width"), 0.1524], [sym("type"), sym("solid")]],
        [sym("fill"), [sym("color"), 0, 0, 0, 0.0]],
        [sym("uuid"), sheet_uuid],
        _prop("Sheetname", sheet_name, -2.54, hide=False),
        _prop("Sheetfile", sheet_filename, height_mm + 1.27, hide=False),
        [
            sym("instances"),
            [
                sym("project"),
                project_name,
                [sym("path"), f"/{root_uuid}", [sym("page"), "2"]],
            ],
        ],
    ]
    parent_tree.append(sheet_node)
    return sheet_node


def find_sheet_by_filename(tree: list, filename: str) -> list | None:
    """Find a `(sheet ...)` node by its Sheetfile property."""
    wanted = normalize_name(filename)
    for node in tree[1:]:
        if not is_call(node, "sheet"):
            continue
        stored = get_property(node, "Sheetfile")
        if stored is not None and normalize_name(stored) == wanted:
            return node
    return None


def find_sheet_by_name(tree: list, sheet_name: str) -> list | None:
    """Find a `(sheet ...)` node by its Sheetname property."""
    wanted = normalize_name(sheet_name)
    for node in tree[1:]:
        if not is_call(node, "sheet"):
            continue
        stored = get_property(node, "Sheetname")
        if stored is not None and normalize_name(stored) == wanted:
            return node
    return None


def get_sheet_uuid(sheet_node: list) -> str:
    u = find_child(sheet_node, "uuid")
    if not u or len(u) < 2 or not isinstance(u[1], str):
        raise ValueError("sheet has no uuid")
    return u[1]


def get_sheet_filename(sheet_node: list) -> str | None:
    return get_property(sheet_node, "Sheetfile")


def hierarchy_sch_paths(root_sch: Path) -> list[Path]:
    """Root schematic plus every sub-sheet file it reaches, depth-first, deduped.

    Missing or unreadable sub-sheet files are skipped; a sheet loop terminates
    because each resolved path is visited once.
    """
    root_sch = Path(root_sch).resolve()
    out: list[Path] = []
    seen: set[Path] = set()
    stack = [root_sch]
    while stack:
        current = stack.pop(0)
        if current in seen or not current.is_file():
            continue
        seen.add(current)
        out.append(current)
        try:
            tree = sch_io.parse_file(current)
        except Exception:
            continue
        children = [
            current.parent / entry["filename"]
            for entry in list_sheets(tree)
            if entry.get("filename")
        ]
        stack.extend(p.resolve() for p in children)
    return out


def all_references_in_hierarchy(root_sch: Path) -> list[str]:
    """Every symbol reference across the root schematic and all its sub-sheets."""
    refs: list[str] = []
    for path in hierarchy_sch_paths(root_sch):
        try:
            refs.extend(all_references(sch_io.parse_file(path)))
        except Exception:
            continue
    return refs


def list_sheets(tree: list) -> list[dict]:
    """Return summaries of every (sheet ...) node in `tree`."""
    out = []
    for node in tree[1:]:
        if not is_call(node, "sheet"):
            continue
        # Names are shown to the caller, so decode KiCAD's `{brace}` escapes.
        name = normalize_name(get_property(node, "Sheetname") or "")
        filename = get_property(node, "Sheetfile") or ""
        u = find_child(node, "uuid")
        sheet_uuid = u[1] if u and len(u) >= 2 else ""
        out.append({"name": name, "filename": filename, "uuid": sheet_uuid})
    return out


def add_hierarchical_label(
    tree: list,
    *,
    net_name: str,
    x_mm: float,
    y_mm: float,
    shape: str = "input",
    orientation: str = "right",
) -> list:
    """Append a `(hierarchical_label ...)` to the active sheet's tree."""
    if shape not in _VALID_LABEL_SHAPES:
        raise ValueError(f"shape must be one of {sorted(_VALID_LABEL_SHAPES)}")
    if orientation not in _LABEL_ORIENTATIONS:
        raise ValueError(
            f"orientation must be one of {list(_LABEL_ORIENTATIONS)}"
        )
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    node = [
        sym("hierarchical_label"),
        net_name,
        [sym("shape"), sym(shape)],
        [sym("at"), round_mm(xk), round_mm(yk), _LABEL_ORIENTATIONS[orientation]],
        [
            sym("effects"),
            [sym("font"), [sym("size"), 1.27, 1.27]],
            [sym("justify"), sym(_label_justify(_LABEL_ORIENTATIONS[orientation]))],
        ],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def add_sheet_pin(
    sheet_node: list,
    *,
    pin_name: str,
    shape: str,
    x_mm: float,
    y_mm: float,
    orientation: str = "right",
) -> list:
    """Append a `(pin ...)` to a parent's `(sheet ...)` block.

    The pin's name must match a `(hierarchical_label ...)` of the same name
    inside the child schematic — that's how KiCAD wires the parent net into
    the child.
    """
    if shape not in _VALID_LABEL_SHAPES:
        raise ValueError(f"shape must be one of {sorted(_VALID_LABEL_SHAPES)}")
    if orientation not in _LABEL_ORIENTATIONS:
        raise ValueError(
            f"orientation must be one of {list(_LABEL_ORIENTATIONS)}"
        )
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    pin_node = [
        sym("pin"),
        pin_name,
        sym(shape),
        [sym("at"), round_mm(xk), round_mm(yk), _LABEL_ORIENTATIONS[orientation]],
        [
            sym("effects"),
            [sym("font"), [sym("size"), 1.27, 1.27]],
            # A sheet pin's text runs into the sheet box: the reverse of a label.
            [sym("justify"), sym("left" if _label_justify(
                _LABEL_ORIENTATIONS[orientation]) == "right" else "right")],
        ],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    sheet_node.append(pin_node)
    return pin_node


# --------------------------------------------------------------------------- #
# Pin position math
# --------------------------------------------------------------------------- #


def find_lib_symbol_def(tree: list, qualified_lib_id: str) -> list | None:
    """Look up the lib_symbols entry for a qualified id within the schematic."""
    block = find_child(tree, "lib_symbols")
    if not block:
        return None
    for child in block[1:]:
        if is_call(child, "symbol") and len(child) >= 2 and child[1] == qualified_lib_id:
            return child
    return None


def _iter_pins(symbol_def_node: list):
    """Yield (pin_node, parent_unit_node_or_None) for every pin in a lib symbol def."""
    for child in symbol_def_node[2:]:
        h = head_of(child)
        if h == "pin":
            yield child, None
        elif h == "symbol":
            for sub in child[2:]:
                if head_of(sub) == "pin":
                    yield sub, child


def _pin_local_at(pin_node: list) -> tuple[float, float, float]:
    """Return (x, y, angle) from `(pin ... (at x y angle) ...)` in lib coords (Y down)."""
    at = find_child(pin_node, "at")
    if not at or len(at) < 4:
        return 0.0, 0.0, 0.0
    return float(at[1]), float(at[2]), float(at[3])


def _pin_id(pin_node: list) -> tuple[str, str]:
    """Return (number, name) for a pin node."""
    number = ""
    name = ""
    for sub in pin_node[1:]:
        if is_call(sub, "number") and len(sub) >= 2 and isinstance(sub[1], str):
            number = sub[1]
        elif is_call(sub, "name") and len(sub) >= 2 and isinstance(sub[1], str):
            name = sub[1]
    return number, name


def list_pins_for_symbol(tree: list, reference: str) -> list[dict]:
    """List pins of a placed symbol with their absolute positions in MCP coords."""
    s_node = find_symbol_by_reference(tree, reference)
    if s_node is None:
        raise KeyError(f"no symbol with reference {reference!r}")
    lib_id_node = find_child(s_node, "lib_id")
    if not lib_id_node or len(lib_id_node) < 2:
        raise ValueError(f"symbol {reference!r} has no lib_id")
    qualified = lib_id_node[1]
    sym_def = find_lib_symbol_def(tree, qualified)
    if sym_def is None:
        raise KeyError(
            f"lib_symbols entry {qualified!r} missing — was the schematic written by us?"
        )

    at = find_child(s_node, "at")
    if not at or len(at) < 4:
        raise ValueError(f"symbol {reference!r} has malformed (at ...)")
    sx, sy, srot = float(at[1]), float(at[2]), float(at[3])
    mirror = find_child(s_node, "mirror")
    mirror_axis = str(mirror[1]) if mirror and len(mirror) > 1 else ""

    out = []
    for pin_node, _unit in _iter_pins(sym_def):
        lx, ly, lrot = _pin_local_at(pin_node)
        # KiCAD rotation is CCW. Library coords have Y down; instance rotation
        # is also applied in those coords.
        rx, ry = rotate_xy(lx, ly, srot)
        angle = (lrot + srot) % 360
        # Rotate first, then mirror the result: KiCAD composes the mirror
        # after the rotation (as `sch_netlist.pins_of_instance`).
        if mirror_axis == "y":
            rx, angle = -rx, (180 - angle) % 360
        elif mirror_axis == "x":
            ry, angle = -ry, (-angle) % 360
        # In KiCAD, pin local Y has the same orientation as schematic Y (both
        # "down"), but rotate_xy uses math convention (Y up). Since both
        # systems are consistent, rotate_xy + add gives the right result.
        wx_kicad = sx + rx
        wy_kicad = sy - ry  # flip because KiCAD Y is down vs math Y up
        mcp_x, mcp_y = file_to_sch_xy(wx_kicad, wy_kicad)
        number, name = _pin_id(pin_node)
        out.append(
            {
                "number": number,
                # Displayed, so decode KiCAD's `{brace}` escapes.
                "name": normalize_name(name),
                "position_mm": [round_mm(mcp_x), round_mm(mcp_y)],
                "angle": angle,
            }
        )
    return out


def set_symbol_mirror(s_node: list, axis: str) -> bool:
    """Mirror a placed symbol about its `x` or `y` axis; "" removes the mirror.

    KiCAD writes `(mirror x|y)` right after `(at ...)`; pins and graphics are
    mirrored after the rotation (about the sheet's x / y axis). Returns True when the node changed."""
    if axis not in ("", "x", "y"):
        raise ValueError(f"mirror must be 'x', 'y' or '' (got {axis!r})")
    node = find_child(s_node, "mirror")
    current = str(node[1]) if node and len(node) > 1 else ""
    if current == axis:
        return False
    if node is not None:
        s_node.remove(node)
    if axis:
        at = find_child(s_node, "at")
        idx = s_node.index(at) + 1 if at is not None else 2
        s_node.insert(idx, [sym("mirror"), sym(axis)])
    return True


def get_pin_position(tree: list, reference: str, pin_number: str) -> tuple[float, float]:
    """Return (x, y) in MCP coords for a specific pin of a placed symbol."""
    pins = list_pins_for_symbol(tree, reference)
    for p in pins:
        if p["number"] == pin_number:
            return tuple(p["position_mm"])  # type: ignore[return-value]
    raise KeyError(
        f"pin {pin_number!r} not found on {reference!r}; available: {[p['number'] for p in pins]}"
    )


# --------------------------------------------------------------------------- #
# Internal helpers
# --------------------------------------------------------------------------- #


def _schematic_uuid(tree: list) -> str:
    u = find_child(tree, "uuid")
    if u and len(u) >= 2 and isinstance(u[1], str):
        return u[1]
    new = str(uuid.uuid4())
    tree.insert(1, [sym("uuid"), new])
    return new


# --------------------------------------------------------------------------- #
# Deletion primitives (issue 6)
# --------------------------------------------------------------------------- #

POINT_TOLERANCE_MM = 0.01

# Node kinds addressable by `remove_items_in_box`, mapped to how they carry
# their coordinates: "at" for a single point, "pts" for a two-point segment.
_BOX_KINDS = {
    "wire": "pts",
    "bus": "pts",
    "junction": "at",
    "no_connect": "at",
    "label": "at",
    "global_label": "at",
    "hierarchical_label": "at",
    "bus_entry": "at",
    "text": "at",
    "symbol": "at",
}


def _same_point(a: tuple[float, float], b: tuple[float, float], tol: float) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def node_points(node: list) -> list[tuple[float, float]]:
    """Coordinates a node occupies, in file coords: 2 for a segment, 1 otherwise."""
    pts = find_child(node, "pts")
    if pts is not None:
        out = []
        for xy in find_children(pts, "xy"):
            if len(xy) >= 3:
                out.append((float(xy[1]), float(xy[2])))
        return out
    at = find_child(node, "at")
    if at is not None and len(at) >= 3:
        return [(float(at[1]), float(at[2]))]
    return []


def find_wire(
    tree: list,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    *,
    kind: str = "wire",
    tolerance_mm: float = POINT_TOLERANCE_MM,
) -> list | None:
    """Return the `(wire ...)`/`(bus ...)` between two points, either direction."""
    a = sch_to_file_xy(x1_mm, y1_mm)
    b = sch_to_file_xy(x2_mm, y2_mm)
    for node in tree[1:]:
        if not is_call(node, kind):
            continue
        pts = node_points(node)
        if len(pts) != 2:
            continue
        if (
            _same_point(pts[0], a, tolerance_mm) and _same_point(pts[1], b, tolerance_mm)
        ) or (
            _same_point(pts[0], b, tolerance_mm) and _same_point(pts[1], a, tolerance_mm)
        ):
            return node
    return None


def remove_wire(
    tree: list,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    *,
    kind: str = "wire",
    tolerance_mm: float = POINT_TOLERANCE_MM,
) -> bool:
    """Remove one wire (or bus) segment between two points. True if removed."""
    node = find_wire(
        tree, x1_mm, y1_mm, x2_mm, y2_mm, kind=kind, tolerance_mm=tolerance_mm
    )
    if node is None:
        return False
    tree.remove(node)
    return True


def find_point_item(
    tree: list,
    kind: str,
    x_mm: float,
    y_mm: float,
    *,
    tolerance_mm: float = POINT_TOLERANCE_MM,
) -> list | None:
    """Return the first `(kind ...)` node sitting at a point, or None."""
    target = sch_to_file_xy(x_mm, y_mm)
    for node in tree[1:]:
        if not is_call(node, kind):
            continue
        pts = node_points(node)
        if len(pts) == 1 and _same_point(pts[0], target, tolerance_mm):
            return node
    return None


def add_junction(tree: list, x_mm: float, y_mm: float) -> list:
    """Append a `(junction ...)` at a point. Idempotent: returns the existing one."""
    existing = find_point_item(tree, "junction", x_mm, y_mm)
    if existing is not None:
        return existing
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    node = [
        sym("junction"),
        [sym("at"), round_mm(xk), round_mm(yk)],
        [sym("diameter"), 0],
        [sym("color"), 0, 0, 0, 0],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def remove_junction(
    tree: list, x_mm: float, y_mm: float, *, tolerance_mm: float = POINT_TOLERANCE_MM
) -> bool:
    """Remove the junction at a point. True if one was removed."""
    node = find_point_item(tree, "junction", x_mm, y_mm, tolerance_mm=tolerance_mm)
    if node is None:
        return False
    tree.remove(node)
    return True


def remove_no_connect(
    tree: list, x_mm: float, y_mm: float, *, tolerance_mm: float = POINT_TOLERANCE_MM
) -> bool:
    """Remove the no-connect marker at a point. True if one was removed."""
    node = find_point_item(tree, "no_connect", x_mm, y_mm, tolerance_mm=tolerance_mm)
    if node is None:
        return False
    tree.remove(node)
    return True


def remove_items_in_box(
    tree: list,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    kinds: list[str] | None = None,
    crossing: str = "keep",
) -> dict[str, int]:
    """Remove every item of `kinds` fully inside the box. Returns counts per kind.

    The box is given by two opposite corners in KiCAD coords. A segment is
    removed only when BOTH endpoints are inside. A wire or bus crossing the
    box edge survives (`crossing="keep"`), loses its part inside the box
    (`"clip"`: the new end lies on the box edge; a segment passing right
    through becomes two) or goes entirely (`"remove"`). Clipped segments
    count as `<kind>_clipped`. `kinds` defaults to every kind but `symbol` —
    removing symbols by area is easy to do by accident.
    """
    if crossing not in ("keep", "clip", "remove"):
        raise ValueError(f"crossing must be keep, clip or remove, got {crossing!r}")
    if kinds is None:
        kinds = [k for k in _BOX_KINDS if k != "symbol"]
    unknown = [k for k in kinds if k not in _BOX_KINDS]
    if unknown:
        raise ValueError(f"unknown kinds {unknown}; valid: {sorted(_BOX_KINDS)}")

    ax, ay = sch_to_file_xy(x1_mm, y1_mm)
    bx, by = sch_to_file_xy(x2_mm, y2_mm)
    x_lo, x_hi = min(ax, bx), max(ax, bx)
    y_lo, y_hi = min(ay, by), max(ay, by)

    def inside(p: tuple[float, float]) -> bool:
        return x_lo <= p[0] <= x_hi and y_lo <= p[1] <= y_hi

    removed: dict[str, int] = {}
    for node in list(tree[1:]):
        head = head_of(node)
        if head not in kinds:
            continue
        if head == "symbol" and find_child(node, "lib_id") is None:
            continue  # lib_symbols container, never an instance
        pts = node_points(node)
        if not pts:
            continue
        if not all(inside(p) for p in pts):
            span = (_clip_span(pts[0], pts[-1], x_lo, x_hi, y_lo, y_hi)
                    if crossing != "keep" and head in ("wire", "bus") and len(pts) == 2
                    else None)
            if span is None:
                continue
            if crossing == "clip":
                _clip_segment(tree, node, pts[0], pts[-1], *span)
                removed[f"{head}_clipped"] = removed.get(f"{head}_clipped", 0) + 1
                continue
        tree.remove(node)
        removed[head] = removed.get(head, 0) + 1
    return removed


def _clip_span(a, c, x_lo, x_hi, y_lo, y_hi) -> tuple[float, float] | None:
    """The part of segment a-c inside the box as (t0, t1), Liang-Barsky;
    None when it misses the box or only touches it."""
    t0, t1 = 0.0, 1.0
    dx, dy = c[0] - a[0], c[1] - a[1]
    for p, q in ((-dx, a[0] - x_lo), (dx, x_hi - a[0]), (-dy, a[1] - y_lo), (dy, y_hi - a[1])):
        if p == 0:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
    return (t0, t1) if t1 - t0 > 1e-9 else None


def _clip_segment(tree: list, node: list, a, c, t0: float, t1: float) -> None:
    """Keep the parts of `node` (segment a-c) outside [t0, t1]."""
    def at(t: float) -> tuple[float, float]:
        return round_mm(a[0] + (c[0] - a[0]) * t), round_mm(a[1] + (c[1] - a[1]) * t)

    xys = find_children(find_child(node, "pts"), "xy")
    pieces = [(a, at(t0))] if t0 > 1e-9 else []
    if t1 < 1 - 1e-9:
        pieces.append((at(t1), c))
    (p, q), rest = pieces[0], pieces[1:]
    xys[0][1:3], xys[-1][1:3] = [p[0], p[1]], [q[0], q[1]]
    for p, q in rest:
        twin = copy.deepcopy(node)
        txy = find_children(find_child(twin, "pts"), "xy")
        txy[0][1:3], txy[-1][1:3] = [p[0], p[1]], [q[0], q[1]]
        find_child(twin, "uuid")[1] = str(uuid.uuid4())
        tree.insert(tree.index(node) + 1, twin)


def _connection_points(tree: list, *, skip: list | None = None) -> list[tuple[float, float]]:
    """Every point at which some item other than `skip` can make a connection."""
    out: list[tuple[float, float]] = []
    for node in tree[1:]:
        if skip is not None and node is skip:
            continue
        head = head_of(node)
        if head in ("wire", "bus", "junction", "label", "global_label",
                    "hierarchical_label", "bus_entry", "no_connect"):
            out.extend(node_points(node))
        elif head == "symbol" and find_child(node, "lib_id") is not None:
            reference = get_symbol_property(node, "Reference")
            if not reference:
                continue
            try:
                pins = list_pins_for_symbol(tree, reference)
            except (KeyError, ValueError):
                continue
            out.extend((p["position_mm"][0], p["position_mm"][1]) for p in pins)
    return out


def remove_dangling_wires_at(
    tree: list,
    points: list[tuple[float, float]],
    *,
    tolerance_mm: float = POINT_TOLERANCE_MM,
) -> int:
    """Remove wires that touch `points` and whose other end connects to nothing.

    Used by `remove_symbol(remove_connected_wires=True)` to clean up the stubs
    that used to end on the removed symbol's pins.
    """
    removed = 0
    for node in list(tree[1:]):
        if not is_call(node, "wire"):
            continue
        pts = node_points(node)
        if len(pts) != 2:
            continue
        touching = [p for p in points if any(_same_point(p, q, tolerance_mm) for q in pts)]
        if not touching:
            continue
        far_ends = [
            q for q in pts
            if not any(_same_point(p, q, tolerance_mm) for p in touching)
        ]
        others = _connection_points(tree, skip=node)
        if any(
            any(_same_point(far, o, tolerance_mm) for o in others) for far in far_ends
        ):
            continue  # still wired to something else — keep it
        tree.remove(node)
        removed += 1
    return removed


def _pin_points(tree: list) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for node in tree[1:]:
        if head_of(node) == "symbol" and find_child(node, "lib_id") is not None:
            reference = get_symbol_property(node, "Reference")
            if not reference:
                continue
            try:
                out.extend((p["position_mm"][0], p["position_mm"][1])
                           for p in list_pins_for_symbol(tree, reference))
            except (KeyError, ValueError):
                continue
    return out


def remove_stub_chains(
    tree: list,
    points: list[tuple[float, float]],
    *,
    tolerance_mm: float = POINT_TOLERANCE_MM,
    keep_pin_links: bool = True,
) -> int:
    """Remove the wire stubs that led only to `points` (pins just removed).

    From each point, a wire is followed while the point it leaves has nothing
    else on it: no other wire end, pin, label or no-connect, and no wire
    passing through. A stub bent into an L by a drag is two segments; both
    go, and the junction at the corner too. The walk stops where the stub
    meets the rest of the net, so a stub that ended on a real wire leaves
    that wire alone; a wire that runs on to another pin or a label is a
    connection and stays. A junction left at that point with fewer than three
    connections is removed. With `keep_pin_links=False` (a power port or
    flag removed) a wire whose far end is a lone pin is that pin's stub to
    the port and goes too. Returns the wires removed.
    """
    from kicad_claude.adapters.sch_netlist import _on_segment  # imports this module

    def has_endpoint_item(pt) -> bool:
        """A pin, label, sheet pin or no-connect sits at `pt` (wires aside)."""
        for node in tree[1:]:
            head = head_of(node)
            if head in ("label", "global_label", "hierarchical_label", "no_connect"):
                if any(_same_point(pt, q, tolerance_mm) for q in node_points(node)):
                    return True
        return any(_same_point(pt, q, tolerance_mm) for q in _pin_points(tree))

    def wires_at(pt):
        return [w for w in tree[1:] if is_call(w, "wire") and len(node_points(w)) == 2
                and any(_same_point(pt, q, tolerance_mm) for q in node_points(w))]

    def other_items_at(pt, skip_wires) -> int:
        n = 0
        for node in tree[1:]:
            if any(node is w for w in skip_wires) or head_of(node) == "junction":
                continue
            if is_call(node, "wire") and len(node_points(node)) == 2:
                a, b = node_points(node)
                if not (_same_point(pt, a, tolerance_mm) or _same_point(pt, b, tolerance_mm))                         and _on_segment(pt, a, b):
                    n += 1  # a wire runs through: this is a tee
                    continue
        n += sum(1 for q in _connection_points(tree) if _same_point(pt, q, tolerance_mm))
        n -= sum(1 for w in skip_wires for q in node_points(w) if _same_point(pt, q, tolerance_mm))
        n -= sum(1 for j in find_children(tree, "junction")
                 if any(_same_point(pt, q, tolerance_mm) for q in node_points(j)))
        return n

    removed = 0
    for start in points:
        current = start
        while True:
            ws = wires_at(current)
            if len(ws) != 1 or other_items_at(current, ws) > 0:
                break
            wire = ws[0]
            far = next(q for q in node_points(wire) if not _same_point(q, current, tolerance_mm))
            if has_endpoint_item(far) and len(wires_at(far)) == 1:
                if not keep_pin_links and other_items_at(far, [wire]) == 1 and any(
                        _same_point(far, q, tolerance_mm) for q in _pin_points(tree)):
                    tree.remove(wire)  # the pin's own stub to the removed port
                    removed += 1
                break  # the only wire to another pin or a label: keep that link
            tree.remove(wire)
            remove_junction(tree, current[0], current[1], tolerance_mm=tolerance_mm)
            removed += 1
            current = far
        if removed and find_point_item(tree, "junction", current[0], current[1]) is not None:
            ends = len(wires_at(current)) + other_items_at(current, [])
            if ends < 3:
                remove_junction(tree, current[0], current[1], tolerance_mm=tolerance_mm)
    return removed


def remove_symbol_with_wires(
    tree: list,
    reference: str,
    *,
    remove_connected_wires: bool = False,
    tolerance_mm: float = POINT_TOLERANCE_MM,
) -> dict:
    """Remove a symbol, optionally cleaning up what was attached to its pins.

    With `remove_connected_wires=True`, no-connect markers and junctions on the
    symbol's pins go too, plus the wire stubs that led only to those pins
    (`remove_stub_chains`: followed through bends to the rest of the net).

    Returns {"removed": bool, "wires": int, "junctions": int, "no_connects": int}.
    """
    pin_points: list[tuple[float, float]] = []
    if remove_connected_wires:
        try:
            pin_points = [
                (p["position_mm"][0], p["position_mm"][1])
                for p in list_pins_for_symbol(tree, reference)
            ]
        except (KeyError, ValueError):
            pin_points = []

    if not remove_symbol(tree, reference):
        return {"removed": False, "wires": 0, "junctions": 0, "no_connects": 0}

    counts = {"removed": True, "wires": 0, "junctions": 0, "no_connects": 0}
    if not remove_connected_wires:
        return counts

    for x, y in pin_points:
        if remove_no_connect(tree, x, y, tolerance_mm=tolerance_mm):
            counts["no_connects"] += 1
        if remove_junction(tree, x, y, tolerance_mm=tolerance_mm):
            counts["junctions"] += 1
    counts["wires"] = remove_stub_chains(tree, pin_points, tolerance_mm=tolerance_mm,
                                         keep_pin_links=not reference.startswith("#"))
    return counts


# --------------------------------------------------------------------------- #
# Text notes, label renaming and generic moves
# --------------------------------------------------------------------------- #


def add_text(
    tree: list,
    text: str,
    x_mm: float,
    y_mm: float,
    size_mm: float = 1.27,
    rotation: float = 0,
) -> list:
    """Append a free `(text ...)` note to the sheet.

    A note carries no connectivity — it is documentation. Newlines are allowed;
    `sch_io` escapes them on write.
    """
    if size_mm <= 0:
        raise ValueError(f"size_mm must be > 0 (got {size_mm})")
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    node = [
        sym("text"),
        text,
        [sym("exclude_from_sim"), sym("no")],
        [sym("at"), round_mm(xk), round_mm(yk), normalize_rotation(rotation)],
        [
            sym("effects"),
            [sym("font"), [sym("size"), round_mm(size_mm), round_mm(size_mm)]],
            [sym("justify"), sym("left"), sym("bottom")],
        ],
        [sym("uuid"), str(uuid.uuid4())],
    ]
    tree.append(node)
    return node


def find_by_uuid(tree: list, item_uuid: str) -> list | None:
    """Return the top-level node whose `(uuid ...)` matches, or None."""
    for node in tree[1:]:
        if not isinstance(node, list):
            continue
        u = find_child(node, "uuid")
        if u and len(u) >= 2 and str(u[1]) == item_uuid:
            return node
    return None


def get_uuid(node: list) -> str | None:
    u = find_child(node, "uuid")
    return str(u[1]) if u and len(u) >= 2 else None


def set_text(tree: list, item_uuid: str, text: str) -> str:
    """Replace a `(text ...)` note's content. Returns the previous text."""
    node = find_by_uuid(tree, item_uuid)
    if node is None or not is_call(node, "text"):
        raise KeyError(f"no text item with uuid {item_uuid!r} on this sheet")
    if len(node) < 2 or not isinstance(node[1], str):
        raise ValueError(f"text item {item_uuid!r} is malformed")
    previous = node[1]
    node[1] = text
    return previous


def remove_text(tree: list, item_uuid: str) -> str:
    """Delete a `(text ...)` note. Returns the removed text."""
    node = find_by_uuid(tree, item_uuid)
    if node is None or not is_call(node, "text"):
        raise KeyError(f"no text item with uuid {item_uuid!r} on this sheet")
    previous = node[1] if len(node) > 1 and isinstance(node[1], str) else ""
    tree.remove(node)
    return previous


# Removed through their own tools: a symbol drags wiring and instance data
# along, a sheet a whole sub-schematic.
_NOT_REMOVABLE_BY_UUID = {"symbol": "remove_symbol", "sheet": "edit_schematic remove with sheet"}


def remove_by_uuid(tree: list, item_uuid: str) -> dict:
    """Delete one top-level item by uuid. Returns its kind (and text, if any)."""
    node = find_by_uuid(tree, item_uuid)
    if node is None:
        raise KeyError(f"no item with uuid {item_uuid!r} on this sheet")
    head = head_of(node)
    if head in _NOT_REMOVABLE_BY_UUID:
        raise ValueError(f"a {head} is not removed by uuid; use "
                         f"{_NOT_REMOVABLE_BY_UUID[head]}")
    for i, n in enumerate(tree):
        if n is node:
            del tree[i]
            break
    out: dict = {"kind": head}
    if len(node) > 1 and isinstance(node[1], str):
        out["text"] = node[1]
    return out


def list_texts(tree: list) -> list[dict]:
    """Every free text note on the sheet, with uuid and position."""
    out = []
    for node in tree[1:]:
        if not is_call(node, "text"):
            continue
        at = find_child(node, "at")
        out.append(
            {
                "uuid": get_uuid(node) or "",
                "text": node[1] if len(node) > 1 and isinstance(node[1], str) else "",
                "position_mm": [
                    round_mm(float(at[1])) if at and len(at) > 1 else 0.0,
                    round_mm(float(at[2])) if at and len(at) > 2 else 0.0,
                ],
                "rotation": float(at[3]) if at and len(at) > 3 else 0.0,
            }
        )
    return out


# Every node kind whose first atom is a net name that must rename together.
_LABEL_KINDS = ("label", "global_label", "hierarchical_label")
_ORIENT = {0: "right", 90: "up", 180: "left", 270: "down"}


def list_labels(tree: list, net: str = "") -> list[dict]:
    """Every net label on the sheet (local, global, hierarchical) with net,
    kind, position, orientation and uuid; `net` keeps only that net."""
    out = []
    for node in tree[1:]:
        head = head_of(node)
        if head not in _LABEL_KINDS or len(node) < 2 or not isinstance(node[1], str):
            continue
        if net and node[1] != net and normalize_name(node[1]) != net:
            continue
        at = find_child(node, "at")
        angle = int(float(at[3])) % 360 if at and len(at) > 3 else 0
        out.append({"net": node[1], "kind": head,
                    "position_mm": [round_mm(float(at[1])), round_mm(float(at[2]))],
                    "orientation": _ORIENT.get(angle, angle), "uuid": get_uuid(node) or ""})
    return out


def remove_labels(tree: list, net: str, point: tuple[float, float] | None = None,
                  tolerance_mm: float = POINT_TOLERANCE_MM) -> list[tuple[float, float]]:
    """Remove the labels of `net` on the sheet (only the one at `point` when
    given). Returns the anchor point of each label removed."""
    gone = []
    for node in list(tree[1:]):
        if head_of(node) not in _LABEL_KINDS or len(node) < 2 or not isinstance(node[1], str):
            continue
        if node[1] != net and normalize_name(node[1]) != net:
            continue
        if point is not None and not any(_same_point(point, q, tolerance_mm)
                                         for q in node_points(node)):
            continue
        tree.remove(node)
        gone.append(node_points(node)[0])
    return gone


def rename_label_in_tree(tree: list, old_name: str, new_name: str) -> dict[str, int]:
    """Rename every label on one sheet. Returns counts per kind.

    Covers `label`, `global_label`, `hierarchical_label` and the `(pin ...)`
    entries of every `(sheet ...)`. Missing a `sheet_pin` or a `global_label`
    splits one net into two, silently, so they all move together.
    """
    wanted = normalize_name(old_name)
    counts = {k: 0 for k in _LABEL_KINDS}
    counts["sheet_pin"] = 0

    for node in tree[1:]:
        if not isinstance(node, list):
            continue
        head = head_of(node)
        if head in _LABEL_KINDS:
            if len(node) > 1 and isinstance(node[1], str) and normalize_name(node[1]) == wanted:
                node[1] = new_name
                counts[head] += 1
        elif head == "sheet":
            for pin in find_children(node, "pin"):
                if len(pin) > 1 and isinstance(pin[1], str) and normalize_name(pin[1]) == wanted:
                    pin[1] = new_name
                    counts["sheet_pin"] += 1
    return counts


# Item kinds `move_item` understands, and where each keeps its coordinates.
#   "at"  -> a single `(at x y [angle])`
#   "pts" -> a `(pts (xy ..) (xy ..))`, moved as a whole by the delta
_MOVABLE_AT = (
    "label", "global_label", "hierarchical_label", "junction", "no_connect",
    "text", "symbol", "sheet",
)
_MOVABLE_PTS = ("wire", "bus", "polyline")


def move_item(
    tree: list, item_uuid: str, x_mm: float, y_mm: float
) -> dict:
    """Move any top-level item to an absolute position.

    For a wire or bus the first point lands on the target and the rest follow
    by the same delta, so the segment keeps its length and direction.
    """
    node = find_by_uuid(tree, item_uuid)
    if node is None:
        raise KeyError(f"no item with uuid {item_uuid!r} on this sheet")
    head = head_of(node)
    xk, yk = sch_to_file_xy(x_mm, y_mm)
    xk, yk = round_mm(xk), round_mm(yk)

    if head in _MOVABLE_AT:
        at = find_child(node, "at")
        if not at or len(at) < 3:
            raise ValueError(f"{head} {item_uuid!r} has no usable (at ...)")
        previous = [float(at[1]), float(at[2])]
        at[1], at[2] = xk, yk
        # A symbol's property fields carry their own (at); shift them too, or
        # the reference text stays behind.
        if head == "symbol":
            dx, dy = xk - previous[0], yk - previous[1]
            for prop in find_children(node, "property"):
                pat = find_child(prop, "at")
                if pat and len(pat) >= 3:
                    pat[1] = round_mm(float(pat[1]) + dx)
                    pat[2] = round_mm(float(pat[2]) + dy)
        return {"kind": head, "previous_mm": previous, "position_mm": [xk, yk]}

    if head in _MOVABLE_PTS:
        pts = find_child(node, "pts")
        xys = find_children(pts, "xy") if pts else []
        if not xys:
            raise ValueError(f"{head} {item_uuid!r} has no (pts ...)")
        previous = [float(xys[0][1]), float(xys[0][2])]
        dx, dy = xk - previous[0], yk - previous[1]
        for xy in xys:
            xy[1] = round_mm(float(xy[1]) + dx)
            xy[2] = round_mm(float(xy[2]) + dy)
        return {"kind": head, "previous_mm": previous, "position_mm": [xk, yk]}

    raise ValueError(
        f"cannot move a {head!r} item; movable kinds: "
        f"{sorted(_MOVABLE_AT + _MOVABLE_PTS)}"
    )


# --------------------------------------------------------------------------- #
# Symbol replacement
# --------------------------------------------------------------------------- #


def _items_at_point(tree: list, point: tuple[float, float], tol: float = 1e-4) -> list[dict]:
    """Every wire end, junction, no-connect and label sitting on `point`."""
    from kicad_claude.adapters import sch_netlist

    found: list[dict] = []
    px, py = point
    for node in tree[1:]:
        if not isinstance(node, list):
            continue
        head = head_of(node)
        if head in ("wire", "bus"):
            pts = find_child(node, "pts")
            for xy in find_children(pts, "xy") if pts else []:
                if abs(float(xy[1]) - px) <= tol and abs(float(xy[2]) - py) <= tol:
                    found.append({"kind": head, "node": node, "xy": xy})
        elif head in ("junction", "no_connect") + sch_netlist.LABEL_KINDS:
            at = find_child(node, "at")
            if (
                at
                and len(at) >= 3
                and abs(float(at[1]) - px) <= tol
                and abs(float(at[2]) - py) <= tol
            ):
                found.append({"kind": head, "node": node, "at": at})
    return found


def _symbol_pin_points(tree: list, skip: list) -> list[tuple[list, tuple[float, float]]]:
    """(symbol node, pin point) for every placed symbol except `skip`."""
    from kicad_claude.adapters import sch_netlist

    return [(s, p["point"]) for s in iter_instance_symbols(tree) if s is not skip
            for p in sch_netlist.pins_of_instance(tree, s)]


def _shift_symbol(node: list, dx: float, dy: float) -> None:
    """Move a placed symbol and its fields by (dx, dy)."""
    ats = [find_child(node, "at")] + [find_child(p, "at") for p in find_children(node, "property")]
    for at in ats:
        if at and len(at) >= 3:
            at[1], at[2] = round_mm(float(at[1]) + dx), round_mm(float(at[2]) + dy)


def _on_segment(p, a, b, tol: float = 1e-4) -> bool:
    """`p` on the axis-aligned segment a-b, ends excluded."""
    if _same_point(p, a, tol) or _same_point(p, b, tol):
        return False
    if abs(a[0] - b[0]) <= tol:
        return abs(p[0] - a[0]) <= tol and min(a[1], b[1]) - tol <= p[1] <= max(a[1], b[1]) + tol
    if abs(a[1] - b[1]) <= tol:
        return abs(p[1] - a[1]) <= tol and min(a[0], b[0]) - tol <= p[0] <= max(a[0], b[0]) + tol
    return False


def _jog_wire(tree: list, wire: list, moved_xy: list, horizontal: bool,
              points: list, segments: list) -> bool:
    """Turn a wire that a pin move made diagonal into an L. The segment at the
    pin keeps its old direction when that corner is free. Returns False when
    both corners would touch another connection (the wire stays diagonal)."""
    xys = find_children(find_child(wire, "pts"), "xy")
    far = next(xy for xy in xys if xy is not moved_xy)
    f = (float(far[1]), float(far[2]))
    n = (float(moved_xy[1]), float(moved_xy[2]))
    if abs(f[0] - n[0]) < 1e-4 or abs(f[1] - n[1]) < 1e-4:
        return True
    corners = [(f[0], n[1]), (n[0], f[1])]
    if not horizontal:
        corners.reverse()
    for c in corners:
        if any(_same_point(c, q, 1e-4) or _on_segment(q, f, c) or _on_segment(q, c, n)
               for q in points):
            continue
        if any(_on_segment(c, a, b) for w, a, b in segments if w is not wire):
            continue
        moved_xy[1], moved_xy[2] = round_mm(c[0]), round_mm(c[1])
        tail = copy.deepcopy(wire)
        t_xys = find_children(find_child(tail, "pts"), "xy")
        t_xys[0][1], t_xys[0][2] = round_mm(c[0]), round_mm(c[1])
        t_xys[1][1], t_xys[1][2] = round_mm(n[0]), round_mm(n[1])
        find_child(tail, "uuid")[1] = str(uuid.uuid4())
        tree.insert(tree.index(wire) + 1, tail)
        return True
    return False


def _footprint_warning(footprint: str, lib_def: list) -> str | None:
    """Say when the kept Footprint does not fit the new part's own footprint
    or its footprint filters."""
    if not footprint:
        return None
    default = get_property(lib_def, "Footprint") or ""
    filters = (get_property(lib_def, "ki_fp_filters") or "").split()
    name = footprint.split(":", 1)[-1]
    if default and default != footprint:
        return (f"Footprint {footprint!r} was kept; the new part's own footprint is "
                f"{default!r}. Set Footprint if the package changed.")
    if filters and not any(fnmatch.fnmatchcase(footprint if ":" in f else name, f)
                           for f in filters):
        return (f"Footprint {footprint!r} was kept but matches none of the new part's "
                f"footprint filters {filters}. Set Footprint if the package changed.")
    return None


def replace_symbol(
    tree: list,
    reference: str,
    *,
    qualified_lib_id: str,
    sym_def_node: list,
    pin_map: dict[str, str] | None = None,
    value: str | None = None,
) -> dict:
    """Swap the library part of every placed unit of `reference` on this sheet.

    Each unit is swapped by `_replace_symbol_unit`, keeping its unit number;
    `pin_map` entries apply to the unit that has the old pin. The per-pin
    lists carry a `unit` key when the part has more than one unit placed, and
    `units_replaced` names the units. A failure leaves the tree as it was.
    """
    from kicad_claude.adapters import sch_netlist

    nodes = symbols_by_reference(tree, reference)
    if not nodes:
        raise KeyError(f"no symbol with reference {reference!r}")
    old_pins = {u: {p["number"] for p in sch_netlist.pins_of_instance(tree, n)}
                for u, n in ((symbol_unit(n), n) for n in nodes)}
    unknown = sorted(set(pin_map or {}) - set().union(*old_pins.values()))
    if unknown:
        old_lib_id = find_child(nodes[0], "lib_id")[1]
        raise KeyError(f"pin_map names pins {unknown} that {old_lib_id!r} does not have")
    units = unit_count(make_lib_symbol_entry(sym_def_node, qualified_lib_id))
    too_high = sorted(u for u in old_pins if u > units)
    if too_high:
        raise ValueError(f"{qualified_lib_id} has {units} unit(s); "
                         f"{reference} has unit(s) {too_high} placed")

    snapshot = copy.deepcopy(tree)
    results = []
    try:
        for node in nodes:
            sub = None if pin_map is None else {
                o: n for o, n in pin_map.items() if o in old_pins[symbol_unit(node)]}
            results.append(_replace_symbol_unit(
                tree, node, reference, qualified_lib_id=qualified_lib_id,
                sym_def_node=sym_def_node, pin_map=sub, value=value))
    except Exception:
        tree[:] = snapshot
        raise
    if len(results) == 1:
        return results[0]
    out = dict(results[-1])  # cache notes and footprint warning: the last unit's
    out["from_lib_id"] = results[0]["from_lib_id"]
    out["units_replaced"] = [symbol_unit(n) for n in nodes]
    for key in ("reconnected", "left_dangling"):
        out[key] = [{**e, "unit": symbol_unit(n)} for n, r in zip(nodes, results)
                    for e in r[key]]
    out["new_pins_unconnected"] = sorted({p for r in results for p in r["new_pins_unconnected"]})
    diagonal = [w for r in results for w in r.get("diagonal_wires", [])]
    if diagonal:
        out["diagonal_wires"] = diagonal
    return out


def _replace_symbol_unit(
    tree: list,
    node: list,
    reference: str,
    *,
    qualified_lib_id: str,
    sym_def_node: list,
    pin_map: dict[str, str] | None = None,
    value: str | None = None,
) -> dict:
    """Swap one placed unit's library part, keeping what identifies it.

    The placement node is edited in place: only `lib_id`, the pin entries,
    Datasheet and Description (taken from the new part) change, plus Value
    when given. Reference, position, rotation, mirror, unit, uuid,
    `(instances ...)`, flags, every user field (MPN, Manufacturer, ...),
    Footprint and the KiCAD node layout stay as they were. A Footprint that
    does not fit the new part is reported (`footprint_warning`), not changed.

    `pin_map` maps old pin number to new pin number. What sat on each mapped
    old pin (wire ends, junctions, no-connects, labels, power ports) is
    collected for every pin first and then moved once, so two mappings never
    move the same item twice. A wire made diagonal by the move gets an L jog
    (`diagonal_wires` lists any that could not be jogged). An unmapped old pin
    keeps its items where they are (`left_dangling`). Omitting `pin_map` maps
    every pin number that exists on both parts.

    Where two pins of the old part sat on the same point — which KiCAD allows —
    only the first mapping (pin-number order) moves what was there.
    """
    from kicad_claude.adapters import sch_netlist

    lib_id_node = find_child(node, "lib_id")
    old_lib_id = lib_id_node[1] if lib_id_node and len(lib_id_node) > 1 else ""
    old_lib_name = find_child(node, "lib_name")
    old_key = old_lib_name[1] if old_lib_name else old_lib_id
    old_pins = {p["number"]: p["point"] for p in sch_netlist.pins_of_instance(tree, node)}
    snapshot = copy.deepcopy(node)

    lib_entry_def = make_lib_symbol_entry(sym_def_node, qualified_lib_id)
    cache_note = None
    if lib_symbols_has(tree, qualified_lib_id):
        # Already cached (same part, or another placement uses it): a change
        # that moves no pin is safe for every placement and is taken; a pin
        # move is left to refresh_lib_symbols, which reports what it strands.
        d = diff_lib_symbol(tree, qualified_lib_id, lib_entry_def)
        if d["changed"] and not (d["pins_added"] or d["pins_removed"] or d["pins_moved"]):
            replace_lib_symbol(tree, lib_entry_def)
            cache_note = {"lib_symbol_refreshed":
                          (["pins"] if d["pins_changed"] else []) + d["other_changes"]}
        elif d["changed"]:
            cache_note = {"lib_symbol_stale": "the library moves, adds or removes pins; "
                          "run refresh_lib_symbols (dry_run first)"}
            lib_entry_def = find_lib_symbol_def(tree, qualified_lib_id)
    else:
        inject_lib_symbol(tree, lib_entry_def)
    new_pin_numbers = unit_pin_numbers(lib_entry_def, symbol_unit(node))

    lib_id_node[1] = qualified_lib_id
    if old_lib_name is not None:
        node.remove(old_lib_name)  # it named the old part's cache entry
    new_pins = {p["number"]: p["point"] for p in sch_netlist.pins_of_instance(tree, node)}

    if pin_map is None:
        pin_map = {num: num for num in old_pins if num in new_pins}
    unknown_old = sorted(set(pin_map) - set(old_pins))
    unknown_new = sorted(set(pin_map.values()) - set(new_pins))
    if unknown_old or unknown_new:
        # Put the original back before complaining — a rejected call must not
        # leave a half-swapped symbol behind.
        tree[tree.index(node)] = snapshot
        if unknown_old:
            raise KeyError(
                f"pin_map names pins {unknown_old} that {old_lib_id!r} does not have")
        raise KeyError(
            f"pin_map names pins {unknown_new} that {qualified_lib_id!r} does not have")

    # Pin entries: keep the uuid of a pin number both parts have.
    old_pin_nodes = find_children(node, "pin")
    keep = {n[1]: n for n in old_pin_nodes if len(n) > 1}
    at_index = node.index(old_pin_nodes[0]) if old_pin_nodes else len(node) - 1
    for n in old_pin_nodes:
        node.remove(n)
    for i, num in enumerate(dict.fromkeys(new_pin_numbers)):
        node.insert(at_index + i,
                    keep.get(num) or [sym("pin"), num, [sym("uuid"), str(uuid.uuid4())]])

    for name in ("Datasheet", "Description"):
        lib_val = get_property(lib_entry_def, name)
        if lib_val is not None and get_property(node, name) is not None:
            set_symbol_property(node, name, lib_val)
    if value is not None:
        set_symbol_property(node, "Value", value)

    # Collect what sits on every mapped pin before anything moves.
    others = _symbol_pin_points(tree, node)
    claimed: set[int] = set()
    plan = []
    for old_num, new_num in sorted(pin_map.items()):
        point = old_pins[old_num]
        items = [i for i in _items_at_point(tree, point)
                 if id(i.get("xy") or i["node"]) not in claimed]
        ports = [s for s, q in others if _same_point(point, q, 1e-4) and id(s) not in claimed
                 and (get_symbol_property(s, "Reference") or "").startswith("#")]
        had = bool(items) or any(_same_point(point, q, 1e-4) for _s, q in others)
        claimed.update(id(i.get("xy") or i["node"]) for i in items)
        claimed.update(id(s) for s in ports)
        plan.append((old_num, new_num, point, new_pins[new_num], items, ports, had))

    jogs = []
    for _o, _n, old, new, items, ports, _h in plan:
        for item in items:
            target = item.get("xy") or item["at"]
            target[1], target[2] = round_mm(new[0]), round_mm(new[1])
            if "xy" in item:
                xys = find_children(find_child(item["node"], "pts"), "xy")
                other = next((xy for xy in xys if xy is not item["xy"]), None)
                horizontal = other is not None and abs(float(other[2]) - old[1]) < 1e-4
                jogs.append((item["node"], item["xy"], horizontal))
        for s in ports:
            _shift_symbol(s, new[0] - old[0], new[1] - old[1])

    points = [q for _s, q in _symbol_pin_points(tree, node)] + list(new_pins.values())
    segments = []
    for n in tree[1:]:
        head = head_of(n)
        if head in ("wire", "bus", "junction", "no_connect") + sch_netlist.LABEL_KINDS:
            pts = node_points(n)
            points.extend(pts)
            if head in ("wire", "bus") and len(pts) == 2:
                segments.append((n, pts[0], pts[1]))
    diagonal = [get_uuid(w) for w, xy, horizontal in jogs
                if len(find_children(find_child(w, "pts"), "xy")) == 2
                and not _jog_wire(tree, w, xy, horizontal, points, segments)]

    others = _symbol_pin_points(tree, node)
    reconnected: list[dict] = []
    lost: set[str] = set()
    for old_num, new_num, old, new, items, ports, had in plan:
        entry = {"from_pin": old_num, "to_pin": new_num,
                 "items_moved": len(items) + len(ports),
                 "from_mm": list(old), "to_mm": list(new)}
        reached = bool(_items_at_point(tree, new)) or any(
            _same_point(new, q, 1e-4) for _s, q in others)
        if had and not reached:
            # e.g. a part placed pin-to-pin stays where it was.
            entry["not_reached"] = True
            lost.add(new_num)
        reconnected.append(entry)

    left_behind: list[dict] = []
    for old_num, old_point in sorted(old_pins.items()):
        if old_num in pin_map:
            continue
        attached = _items_at_point(tree, old_point)
        if attached:
            left_behind.append({"pin": old_num, "position_mm": list(old_point),
                                "items": sorted({i["kind"] for i in attached})})

    mapped_targets = set(pin_map.values())
    unconnected_new = sorted(num for num in new_pins
                             if num not in mapped_targets or num in lost)

    # Drop the old part's cache entry when nothing on this sheet uses it.
    if old_key != qualified_lib_id and not any(
        (find_child(s, "lib_name") or find_child(s, "lib_id"))[1] == old_key
        for s in iter_instance_symbols(tree)
    ):
        stale = find_lib_symbol_def(tree, old_key)
        if stale is not None:
            find_child(tree, "lib_symbols").remove(stale)

    result = {
        "reference": reference,
        "from_lib_id": old_lib_id,
        "to_lib_id": qualified_lib_id,
        "reconnected": reconnected,
        "left_dangling": left_behind,
        "new_pins_unconnected": unconnected_new,
    }
    if diagonal:
        result["diagonal_wires"] = diagonal
    if cache_note:
        result.update(cache_note)
    warning = _footprint_warning(get_property(node, "Footprint") or "", lib_entry_def)
    if warning:
        result["footprint_warning"] = warning
    return result


# --------------------------------------------------------------------------- #
# Refreshing the sheet's cached library definitions
# --------------------------------------------------------------------------- #

# Fields a placement owns, not the library. `Reference` is the designator,
# `Value` is what the user typed, and `Footprint` is usually chosen per board.
# KiCAD's own "Update Symbols from Library" dialog defaults to leaving these
# alone too, which is why refreshing defaults to geometry only.
INSTANCE_OWNED_FIELDS = ("Reference", "Value", "Footprint")


def replace_lib_symbol(tree: list, symbol_def_node: list) -> bool:
    """Overwrite a `lib_symbols` entry in place. True if one was replaced.

    Unlike `inject_lib_symbol`, which returns early when the id is already
    cached, this swaps the cached definition for a newer one and keeps its
    position in the block, so the file's ordering does not churn.
    """
    block = find_child(tree, "lib_symbols")
    if block is None:
        return False
    qualified = symbol_def_node[1] if len(symbol_def_node) >= 2 else None
    for idx, child in enumerate(block):
        if is_call(child, "symbol") and len(child) >= 2 and child[1] == qualified:
            block[idx] = symbol_def_node
            return True
    return False


def lib_symbol_ids(tree: list) -> list[str]:
    """Every `lib_id` the sheet has cached, in file order."""
    block = find_child(tree, "lib_symbols")
    if block is None:
        return []
    return [
        child[1]
        for child in block[1:]
        if is_call(child, "symbol") and len(child) >= 2 and isinstance(child[1], str)
    ]


def _pin_map_of(tree: list, s_node: list) -> dict[str, tuple[float, float]]:
    """Pin number to absolute position for one placed symbol."""
    from kicad_claude.adapters import sch_netlist

    return {p["number"]: p["point"] for p in sch_netlist.pins_of_instance(tree, s_node)}


# Top-level symbol flags at KiCAD's default: the sheet cache writes them out,
# an older library file leaves them away. Neither is a change.
_DEFAULT_FLAGS = {"(pin_numbers (hide no))", "(pin_names (hide no))", "(in_pos_files yes)",
                  "(duplicate_pin_numbers_are_jumpers no)", "(embedded_fonts no)",
                  "(exclude_from_sim no)", "(in_bom yes)", "(on_board yes)"}


def _norm_hide(node: Any) -> Any:
    """Older files write a bare `hide` token; KiCAD 10 writes `(hide yes)`."""
    if not isinstance(node, list):
        return node
    return [[sexpdata.Symbol("hide"), sexpdata.Symbol("yes")]
            if i and isinstance(x, sexpdata.Symbol) and str(x) == "hide" else _norm_hide(x)
            for i, x in enumerate(node)]


def _def_parts(def_node: list) -> tuple[dict, dict, list, set]:
    """(properties, pins, graphics, flags) of a symbol definition, in a form
    that compares equal across KiCAD's cache layout and a library file's:
    properties by value and hidden state, pins and graphics by their
    normalised text, flags without the defaults."""
    props, pins, gfx, flags = {}, {}, [], set()
    for ch in def_node[2:]:
        h = head_of(ch)
        if h == "property" and len(ch) >= 3:
            props[ch[1]] = (ch[2], "(hide yes)" in sch_io.dumps_flat(_norm_hide(ch)))
        elif h == "symbol":
            for sub in ch[2:]:
                text = sch_io.dumps_flat(_norm_hide(sub))
                if head_of(sub) == "pin":
                    number, _name = _pin_id(sub)
                    pins.setdefault(number, []).append(text)
                else:
                    gfx.append(f"{ch[1]}|{text}")
        else:
            text = sch_io.dumps_flat(_norm_hide(ch))
            if text not in _DEFAULT_FLAGS:
                flags.add(text)
    return props, pins, sorted(gfx), flags


def diff_lib_symbol(tree: list, qualified_lib_id: str, fresh_def: list) -> dict:
    """What would change if the cached definition were replaced by `fresh_def`.

    Compares pin numbers and their library-local positions, and reports the
    placements affected — including, for each, the pins that currently carry
    something and would move or disappear. Changes that move no pin count
    too: `pins_changed` (a pin's flags, type, name or length, e.g. a pin now
    hidden) and `other_changes` (`properties`, `graphics`, `flags`).
    """
    cached = find_lib_symbol_def(tree, qualified_lib_id)
    if cached is None:
        raise KeyError(f"{qualified_lib_id!r} is not cached on this sheet")

    def _pins(def_node: list) -> dict[str, tuple[float, float, float]]:
        out: dict[str, tuple[float, float, float]] = {}
        for pin_node, _parent in _iter_pins(def_node):
            number, _name = _pin_id(pin_node)
            out[number] = _pin_local_at(pin_node)
        return out

    old_pins, new_pins = _pins(cached), _pins(fresh_def)
    added = sorted(set(new_pins) - set(old_pins))
    removed = sorted(set(old_pins) - set(new_pins))
    moved = sorted(
        num for num in set(old_pins) & set(new_pins) if old_pins[num] != new_pins[num]
    )
    (p_old, pin_old, g_old, f_old), (p_new, pin_new, g_new, f_new) = (
        _def_parts(cached), _def_parts(fresh_def))
    pins_changed = sorted(n for n in set(pin_old) & set(pin_new)
                          if n not in moved and pin_old[n] != pin_new[n])
    other = [name for name, a, b in (("properties", p_old, p_new), ("graphics", g_old, g_new),
                                     ("flags", f_old, f_new)) if a != b]

    instances = []
    for s_node in iter_instance_symbols(tree):
        lib_id_node = find_child(s_node, "lib_id")
        if not lib_id_node or len(lib_id_node) < 2 or lib_id_node[1] != qualified_lib_id:
            continue
        reference = get_symbol_property(s_node, "Reference") or "?"
        before = _pin_map_of(tree, s_node)
        at_risk = []
        for number in removed + moved:
            point = before.get(number)
            if point and _items_at_point(tree, point):
                at_risk.append(
                    {
                        "pin": number,
                        "position_mm": list(point),
                        "items": sorted({i["kind"] for i in _items_at_point(tree, point)}),
                        "reason": "removed" if number in removed else "moved",
                    }
                )
        instances.append({"reference": reference, "connections_at_risk": at_risk})

    return {
        "lib_id": qualified_lib_id,
        "pins_added": added,
        "pins_removed": removed,
        "pins_moved": moved,
        "pins_changed": pins_changed,
        "other_changes": other,
        "changed": bool(added or removed or moved or pins_changed or other),
        "instances": instances,
    }


def refresh_lib_symbol(
    tree: list,
    qualified_lib_id: str,
    fresh_def: list,
    *,
    update_fields: list[str] | None = None,
) -> dict:
    """Replace one cached definition and optionally push its fields onto placements.

    `update_fields` names the properties to copy from the library onto every
    placement of this part. Nothing is copied by default: `Reference`, `Value`
    and `Footprint` belong to the placement, and overwriting them is how a
    library refresh silently undoes a board's part choices. Naming one of
    `INSTANCE_OWNED_FIELDS` is allowed but has to be explicit.
    """
    report = diff_lib_symbol(tree, qualified_lib_id, fresh_def)

    if not replace_lib_symbol(tree, make_lib_symbol_entry(fresh_def, qualified_lib_id)):
        raise KeyError(f"{qualified_lib_id!r} is not cached on this sheet")

    fields_written: list[dict] = []
    for name in update_fields or []:
        value = get_property(fresh_def, name)
        if value is None:
            continue
        for s_node in iter_instance_symbols(tree):
            lib_id_node = find_child(s_node, "lib_id")
            if (
                not lib_id_node
                or len(lib_id_node) < 2
                or lib_id_node[1] != qualified_lib_id
            ):
                continue
            reference = get_symbol_property(s_node, "Reference") or "?"
            previous = get_symbol_property(s_node, name)
            if previous == value:
                continue
            if previous is None:
                add_symbol_property(s_node, name, value)
            else:
                set_symbol_property(s_node, name, value)
            fields_written.append(
                {
                    "reference": reference,
                    "field": name,
                    "from": previous,
                    "to": value,
                }
            )

    report["fields_written"] = fields_written
    return report


# --------------------------------------------------------------------------- #
# Placement helpers used by add_symbol / add_power_symbol
# --------------------------------------------------------------------------- #


def junction_mid_wire_pins(tree: list, s_node: list) -> list[dict]:
    """Add a junction under every pin of `s_node` that sits mid-wire.

    KiCAD leaves such a pin unconnected; a pin placed on a wire is meant to
    join it. Returns `[{pin, position_mm}]` for the report.
    """
    from kicad_claude.adapters import sch_netlist  # sch_netlist imports this module

    added = []
    for hit in sch_netlist.pins_on_wire_interior(tree, s_node):
        x, y = hit["point"]
        add_junction(tree, x, y)
        added.append({"pin": hit["number"], "position_mm": [x, y]})
    return added


def library_reference_prefix(sym_def_node: list, default: str = "#PWR") -> str:
    """The reference prefix a library symbol asks for — `#PWR`, `#FLG`, …

    KiCAD's `power:PWR_FLAG` carries `#FLG`, while `power:GND` and the rails
    carry `#PWR`. Assuming `#PWR` for everything in the power library gives a
    flag the wrong designator, which KiCAD's own annotation then renumbers.
    """
    prefix = get_symbol_property(sym_def_node, "Reference")
    return prefix if prefix else default


def next_virtual_reference(references, prefix: str = "#PWR") -> str:
    """Smallest `<prefix>####` not in `references`, e.g. `#PWR0003`.

    These references must be unique across all sheets or KiCAD reports
    annotation errors, so pass the whole hierarchy's. Each prefix is numbered
    independently, the way KiCAD numbers them.
    """
    pattern = re.compile(rf"{re.escape(prefix)}0*(\d+)")
    used = {int(m.group(1)) for r in references if r and (m := pattern.fullmatch(r))}
    n = 1
    while n in used:
        n += 1
    return f"{prefix}{n:04d}"

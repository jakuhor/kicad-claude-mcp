"""Copper spacing against the voltage between nets, IPC-2221B Table 6-1.

KiCAD knows clearances but no voltages. `ranges` gives each net the span of
voltages it can have, `check` writes the spacing each pair of nets needs as
custom DRC rules for a temporary copy of the board, and KiCAD's own DRC then
measures the copper: tracks, pads of any shape, vias and filled zones.
"""

from __future__ import annotations

import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations_with_replacement
from pathlib import Path

from kicad_claude.adapters import kicad_cli, pcb_editor, sch_io
from kicad_claude.adapters.power_review import is_ground
from kicad_claude.adapters.sch_io import find_child, find_children, is_call

# IPC-2221B Table 6-1, minimum spacing in mm up to each voltage (DC or AC peak).
# Compared with a published copy (Altair PollEx, "IPC Material").
COLUMNS = {
    "B1": "internal conductors",
    "B2": "external conductors, uncoated, up to 3050 m",
    "B3": "external conductors, uncoated, above 3050 m",
    "B4": "external conductors, permanent polymer coating",
    "A5": "external conductors, conformal coating over the assembly",
    "A6": "external component lead or termination, uncoated",
    "A7": "external component lead or termination, conformal coating",
}
TABLE = {  # up to V: B1, B2, B3, B4, A5, A6, A7
    15: (0.05, 0.1, 0.1, 0.05, 0.13, 0.13, 0.13),
    30: (0.05, 0.1, 0.1, 0.05, 0.13, 0.25, 0.13),
    50: (0.1, 0.6, 0.6, 0.13, 0.13, 0.4, 0.13),
    100: (0.1, 0.6, 1.5, 0.13, 0.13, 0.5, 0.13),
    150: (0.2, 0.6, 3.2, 0.4, 0.4, 0.8, 0.4),
    170: (0.2, 1.25, 3.2, 0.4, 0.4, 0.8, 0.4),
    250: (0.2, 1.25, 6.4, 0.4, 0.4, 0.8, 0.4),
    300: (0.2, 1.25, 12.5, 0.4, 0.4, 0.8, 0.8),
    500: (0.25, 2.5, 12.5, 0.8, 0.8, 1.5, 0.8),
}
PER_VOLT = (0.0025, 0.005, 0.025, 0.00305, 0.00305, 0.00305, 0.00305)   # above 500 V
# columns for two conductors on an outer layer, and for two pads there
OUTER = {"solder_mask": ("B4", "A6"), "conformal": ("A5", "A7"), "none": ("B2", "A6")}
DRC_LIMIT = 499     # KiCAD stops reporting clearance violations there
UNKNOWN_FROM_V = 15.0


def required_mm(volts: float, column: str) -> tuple[float, str]:
    """(spacing, table row)."""
    i = list(COLUMNS).index(column)
    low = 0
    for top, row in TABLE.items():
        if volts <= top + 1e-9:
            return row[i], f"{low}-{top} V"
        low = top + 1
    return round(TABLE[500][i] + PER_VOLT[i] * (volts - 500), 4), "> 500 V"


def ranges(power: dict, nets: set[str], given: dict) -> dict[str, tuple[float, float, str]]:
    """{net: (lowest V, highest V, source)} against ground. A rail counts from
    0 V, because it can be off while another one is up; `given` is taken as is."""
    def span(*volts):
        return min(0.0, *volts), max(0.0, *volts)

    out = {n: (0.0, 0.0, "ground") for n in nets if is_ground(n)}
    for src in (power.get("net_voltages") or {}, power["rail_voltages"]):
        out.update({n: (*span(v["volts"]), v["source"]) for n, v in src.items()})
    for r in power["regulators"]:
        ends = [out[n] for n in (r["input_net"], r["output_net"]) if n in out]
        if r["switch_net"] and len(ends) == 2:
            out[r["switch_net"]] = (*span(*(v for e in ends for v in e[:2])), f"{r['name']} switch node")
    for n, v in given.items():
        if isinstance(v, (list, tuple)) and len(v) != 2:
            raise ValueError(f"{n}: a range is [lowest V, highest V], got {v}")
        lo, hi = (min(v), max(v)) if isinstance(v, (list, tuple)) else span(float(v))
        out[n] = (float(lo), float(hi), "caller")
    return {n: v for n, v in out.items() if n in nets}


def _any(side: str, nets: list[str]) -> str:
    names = (n.replace("\\", "\\\\").replace("'", "\\'") for n in nets)
    return "(" + " || ".join(f"{side}.NetName == '{n}'" for n in names) + ")"


def _rules(known: dict, coating: str, high: bool, unknown: bool) -> tuple[str, list[dict]]:
    """Custom rules, and what each one stands for. A later rule wins."""
    groups: dict[tuple, list[str]] = {}
    for n, (lo, hi, _) in sorted(known.items()):
        groups.setdefault((lo, hi), []).append(n)
    text, meaning = ['(version 1)', '(rule "base" (constraint clearance (min 0mm)))'], []

    def add(volts, condition):
        wire, pad = OUTER[coating]
        for where, column, extra in (("outer", wire, ""), ("outer", pad, " && A.Type == 'Pad' && B.Type == 'Pad'"),
                                     ("inner", "B1", "")):
            need, row = required_mm(volts, column)
            if high and coating == "none" and where == "outer":   # B3 has no smaller twin for pads
                need, row, column = max((need, row, column), (*required_mm(volts, "B3"), "B3"))
            text.append(f'(rule "vs-{len(meaning)}" (layer {where}) (constraint clearance (min {need}mm)) '
                        f'(condition "{condition}{extra}"))')
            meaning.append({"volts": volts, "required_mm": need, "column": column, "row": row, "layer": where})

    if unknown:
        everything = _any("B", sorted(known))
        for (lo, hi), nets in groups.items():
            if max(abs(lo), abs(hi)) > UNKNOWN_FROM_V:
                add(max(abs(lo), abs(hi)), f"{_any('A', nets)} && B.NetName != '' && !{everything}")
    else:
        pairs = [(max(a[1] - b[0], b[1] - a[0]), a, b) for a, b in combinations_with_replacement(groups, 2)]
        for volts, a, b in sorted(pairs):
            if volts > 0:
                add(volts, f"{_any('A', groups[a])} && {_any('B', groups[b])}")
    return "\n".join(text) + "\n", meaning


def _plain(tree: list) -> tuple[list, dict[str, dict]]:
    """The board without the clearances set on pads, footprints and zones (they
    would win over the rules), and {uuid: net, part, layer, name} of its copper."""
    items: dict[str, dict] = {}

    def note(node, name, ref=""):
        uid, layer = find_child(node, "uuid"), find_child(node, "layer")
        if ref:
            copper = [x for x in find_child(node, "layers") or [] if str(x).endswith(".Cu") and "*" not in str(x)]
            layer = ["layer", *copper] if len(copper) == 1 else None
        if uid:
            items[str(uid[1])] = {"net": pcb_editor.net_of(node, tree) or "", "ref": ref, "name": name,
                                  "layer": str(layer[1]) if layer else ""}
    out = [tree[0]]
    for node in tree[1:]:
        if is_call(node, "footprint"):
            ref = pcb_editor.get_footprint_reference(node) or ""
            new = []
            for c in node:
                if is_call(c, "clearance"):
                    continue
                if is_call(c, "pad"):
                    note(c, f"{ref}.{c[1]}", ref)
                    c = [x for x in c if not is_call(x, "clearance")]
                new.append(c)
            node = new
        elif is_call(node, "zone"):
            note(node, "zone")
            node = [[x if not is_call(x, "clearance") else [x[0], 0] for x in c] if is_call(c, "connect_pads") else c
                    for c in node]
        elif isinstance(node, list) and node:
            note(node, {"segment": "track", "arc": "track"}.get(str(node[0]), str(node[0])))
        out.append(node)
    return out, items


def _measure(board: str, rules: str, folder: Path, timeout: float) -> list[dict]:
    folder.mkdir()
    pcb = folder / "board.kicad_pcb"
    pcb.write_text(board, encoding="utf-8", newline="\n")
    pcb.with_suffix(".kicad_dru").write_text(rules, encoding="utf-8", newline="\n")
    raw = folder / "drc.json"
    kicad_cli.run_drc(pcb, output_json=raw, schematic_parity=False, all_track_errors=True, timeout=timeout)
    return [v for v in json.loads(raw.read_text(encoding="utf-8"))["violations"] if v["type"] == "clearance"]


def _pairs(violations: list[dict], meaning: list[dict], items: dict) -> list[dict]:
    """The worst place of each net pair, table column and same-part flag."""
    out: dict[tuple, dict] = {}
    for v in violations:
        rule = re.search(r"\bvs-(\d+)\b", v["description"])
        gaps = re.findall(r"(-?\d+(?:[.,]\d+)?)\s*mm", v["description"])
        ends = [items.get(i["uuid"]) for i in v["items"]]
        if not rule or not gaps or len(ends) != 2 or None in ends:
            continue
        m, gap = meaning[int(rule[1])], max(0.0, float(gaps[-1].replace(",", ".")))
        ends.sort(key=lambda e: e["net"])
        a, b = ends
        same = bool(a["ref"]) and a["ref"] == b["ref"]
        row = out.setdefault((a["net"], b["net"], m["column"], same),
                             {"nets": [a["net"], b["net"]], **m, "gap_mm": 1e9, "places": 0, "same_part": same})
        row["places"] += 1
        if gap < row["gap_mm"]:
            pos = v["items"][0]["pos"]
            row.update(gap_mm=gap, between=[a["name"], b["name"]], at_mm=[round(pos["x"], 2), round(pos["y"], 2)],
                       layer=next((e["layer"] for e in ends if e["layer"].endswith(".Cu")),
                                  f"an {m['layer']} layer"))
    return sorted(out.values(), key=lambda r: (r["same_part"], r["gap_mm"] / r["required_mm"], r["nets"]))


def board_nets(tree: list) -> set[str]:
    """Nets with copper on the board."""
    return {i["net"] for i in _plain(tree)[1].values()} - {""}


def check(tree: list, known: dict, coating: str = "solder_mask", above_3050m: bool = False,
          timeout: float = 120.0) -> dict:
    """`known`: {net: (lowest V, highest V, source)}, see `ranges`."""
    plain, items = _plain(tree)
    board, nets = sch_io.dumps(plain), {i["net"] for i in items.values()} - {""}
    jobs = [_rules(known, coating, above_3050m, unknown) for unknown in (False, True)]
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(2) as pool:
        runs = [pool.submit(_measure, board, rules, Path(tmp) / str(i), timeout) if meaning else None
                for i, (rules, meaning) in enumerate(jobs)]
        found = [r.result() if r else [] for r in runs]
    close, near_unknown = (_pairs(v, m, items) for v, (_, m) in zip(found, jobs))

    findings = []
    for r in close:
        a, b = r["nets"]
        where = (f"{r['between'][0]} to {r['between'][1]} on {r['layer']} at ({r['at_mm'][0]:g}, {r['at_mm'][1]:g})"
                 + (f", {r['places']} places" if r["places"] > 1 else ""))
        findings.append({
            "severity": "info" if r["same_part"] else "warning", "rule": "HV-SPACING", "ref": r["between"][0],
            "message": f"{a} to {b}, up to {r['volts']:g} V: {r['gap_mm']:g} mm, {where}. IPC-2221B Table 6-1 {r['column']} "
                       f"({COLUMNS[r['column']]}), row {r['row']}: {r['required_mm']:g} mm."
                       + (" Both pads belong to one part: its footprint sets the gap." if r["same_part"] else ""),
            **{k: r[k] for k in ("nets", "gap_mm", "required_mm", "places")}})
    unfilled = sum(1 for z in find_children(tree, "zone") if not find_child(z, "keepout")
                   and not find_children(z, "filled_polygon"))
    notes = []
    if unfilled:
        notes.append(f"{unfilled} zone(s) without a fill were not checked: fill the zones first.")
    if any(len(v) >= DRC_LIMIT for v in found):
        notes.append(f"KiCAD stops at {DRC_LIMIT} places, so this list is not complete.")
    voltages = {n: {"volts": [lo, hi], "source": s} for n, (lo, hi, s) in sorted(known.items()) if s != "ground"}
    return {"findings": findings, "counts": {s: sum(f["severity"] == s for f in findings) for s in ("warning", "info")},
            "max_volts": max((hi - lo for lo, hi, _ in known.values()), default=0.0),
            "net_voltages": voltages, "nets_without_voltage": sorted(nets - set(known)),
            "near_unknown": [{k: r[k] for k in ("nets", "gap_mm", "required_mm", "between", "layer", "at_mm", "places")}
                             for r in near_unknown if not r["same_part"]],
            "notes": notes}

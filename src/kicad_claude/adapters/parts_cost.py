"""`viewer/bom.js` of a project page: the priced parts list, checked against
the parts fitted on the board.

The input is the CSV of `enrich_bom_with_sourcing`, or a hand-written one with
the same columns (`REQUIRED`, plus Value, MPN, Manufacturer, Qty, Note and the
other `best_*` ones). `off_board` marks a part that is bought but not on the
board; such a line needs a Qty per board.
"""

from __future__ import annotations

import csv
import json
import math
import re
from datetime import date
from pathlib import Path

from kicad_claude.adapters import assembly_review
from kicad_claude.adapters.bom_tools import _nat, is_part

REF_COLUMNS = ("Reference", "Refs", "Designator")
REQUIRED = ("best_source", "best_buy_qty", "best_line_total", "best_currency", "boards", "quoted")
SHOPS = {"digikey": "DigiKey", "mouser": "Mouser", "tme": "TME", "farnell": "Farnell",
         "jlcpcb": "JLCPCB", "lcsc": "LCSC"}


class PriceListError(ValueError):
    pass


def fitted(tree: list) -> tuple[dict[str, list[str]], set[str]]:
    """({reference: [value, MPN]} of the parts to buy, all other references)."""
    parts, others = {}, set()
    for f in assembly_review.footprints(tree):
        if is_part(f["ref"]) and not {"dnp", "exclude_from_bom"} & set(f["attrs"]):
            parts[f["ref"]] = [f["props"].get("Value", ""), f["props"].get("MPN", "")]
        else:
            others.add(f["ref"])
    return parts, others


def split_refs(text: str) -> list[str]:
    """"R1,R3-R5" -> R1 R3 R4 R5."""
    out: list[str] = []
    for item in re.split(r"[,\s]+", text.strip()):
        m = re.fullmatch(r"([A-Za-z_]+)(\d+)-(?:\1)?(\d+)", item)
        out += [f"{m[1]}{n}" for n in range(int(m[2]), int(m[3]) + 1)] if m else [item] if item else []
    return out


def _number(row: dict, column: str, where: str) -> float | None:
    text = (row.get(column) or "").strip()
    if not text:
        return None
    try:
        v = float(text)
    except ValueError:
        v = math.nan
    if not math.isfinite(v) or v < 0:
        raise PriceListError(f"{where}: {column} is {text!r}, not a number")
    return v


def build(prices: Path, tree: list) -> tuple[dict, dict]:
    """(content of bom.js, summary for the caller)."""
    with prices.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows, columns = list(reader), reader.fieldnames or []
    missing = [c for c in REQUIRED if c not in columns]
    if not any(c in columns for c in REF_COLUMNS):
        missing.insert(0, "Reference")
    if missing:
        raise PriceListError(f"{prices.name} has no column {', '.join(missing)}: run "
                             "enrich_bom_with_sourcing again, or add them by hand")
    boards = {(r["boards"] or "").strip() for r in rows} - {""}
    if len(boards) != 1 or not (n := next(iter(boards))).isdigit() or int(n) < 1:
        raise PriceListError(f"{prices.name}: 'boards' must be one number, found {sorted(boards)}")
    try:
        quoted = min(date.fromisoformat(r["quoted"].strip()) for r in rows if (r["quoted"] or "").strip())
    except ValueError:
        raise PriceListError(f"{prices.name}: 'quoted' must be a date like 2026-12-31") from None

    parts, others = fitted(tree)
    count, lines, seen, skipped, wrong = int(n), [], set(), [], []
    for r in rows:
        refs = split_refs(next((r[c] for c in REF_COLUMNS if r.get(c)), ""))
        mpn, off = (r.get("MPN") or r.get("best_mpn") or "").strip(), (r.get("off_board") or "").strip()
        name = ", ".join(refs) or mpn or r.get("Value") or "a line without a reference"
        off = off.lower() not in ("", "0", "no", "false")
        if not off and refs and all(x in others for x in refs):
            skipped += refs                                 # DNP, test points, not in the BOM
            continue
        if off:
            each = _number(r, "Qty", name)
            if not each:
                raise PriceListError(f"{name}: an off_board line needs its Qty per board")
        else:
            each = len(refs)
            wrong += [f"{x} is not fitted on the board" for x in refs if x not in parts]
            wrong += [f"{x} is listed twice" for x in refs if x in seen]
            wrong += [f"{x} is {parts[x][1]} on the board, {mpn} in the price list" for x in refs
                      if x in parts and mpn and parts[x][1] and parts[x][1].strip().upper() != mpn.upper()]
            if not refs:
                wrong.append(f"{name} has no reference (off_board is empty)")
            seen.update(refs)
        need = math.ceil(each * count)
        line = {"refs": sorted(refs, key=_nat), "v": r.get("Value") or "", "mpn": mpn,
                "mfr": r.get("Manufacturer") or r.get("best_manufacturer") or "",
                "need": need, "off": int(off), "note": r.get("Note") or ""}
        total = _number(r, "best_line_total", name)
        if total is not None:
            buy = _number(r, "best_buy_qty", name)
            if buy is None or buy < need:
                wrong.append(f"{name}: {need} needed for {count} boards, {r['best_buy_qty'] or 'no quantity'} priced")
            unit = _number(r, "best_unit_price", name)
            url = (r.get("best_url") or "").strip()
            shop = (r["best_source"] or "").strip()
            line |= {"shop": SHOPS.get(shop.lower(), shop), "sku": r.get("best_sku") or "",
                     "url": url if url.startswith("https://") else "", "buy": buy,
                     "unit": total / buy if unit is None and buy else unit,
                     "sum": total, "cur": r["best_currency"].strip().upper(),
                     "conv": _number(r, "best_total", name),
                     "convcur": (r.get("best_total_currency") or "").strip().upper()}
        lines.append(line)
    gone = sorted(set(parts) - seen, key=_nat)
    if gone:
        wrong.append("not in the price list: " + ", ".join(gone))
    if wrong:
        more = f"; and {len(wrong) - 12} more" if len(wrong) > 12 else ""
        raise PriceListError(f"{prices.name} does not match the board: " + "; ".join(wrong[:12]) + more)

    priced = [x for x in lines if "sum" in x]
    # one currency for every total: the converted column, else the quotes' own
    if priced and all(x["conv"] is not None for x in priced) and len({x["convcur"] for x in priced}) == 1:
        for x in priced:
            x["sum"], x["cur"], x["own"] = x["conv"], x["convcur"], [x["sum"], x["cur"]]
    totals: dict[str, float] = {}
    shops: dict[tuple, list] = {}
    for x in priced:
        del x["conv"], x["convcur"]
        totals[x["cur"]] = totals.get(x["cur"], 0) + x["sum"]
        s = shops.setdefault((x["shop"], x["cur"]), [0, 0.0])
        s[0] += 1
        s[1] += x["sum"]
    totals = {c: round(v, 2) for c, v in totals.items()}
    unpriced = [", ".join(x["refs"]) or x["mpn"] or x["v"] for x in lines if "sum" not in x]
    lines.sort(key=lambda x: -x.get("sum", 0))
    bom = {"boards": count, "quoted": quoted.isoformat(), "totals": totals, "lines": lines,
           "shops": [[s, c, n, round(v, 2)] for (s, c), (n, v) in
                     sorted(shops.items(), key=lambda i: -i[1][1])]}
    return bom, {"lines": len(lines), "boards": count, "quoted": bom["quoted"], "totals": totals,
                 **({"unpriced": unpriced} if unpriced else {}),
                 **({"not_fitted_skipped": skipped} if skipped else {})}


def export(prices: Path, tree: list, out: Path) -> dict:
    bom, summary = build(prices, tree)
    out.write_text("const BOM = " + json.dumps(bom, separators=(",", ":"), ensure_ascii=False)
                   + ";\n", encoding="utf-8", newline="\n")
    return summary

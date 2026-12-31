"""External sourcing tools.

Tools:
    check_availability        — distributor stock/price lookup by MPN
    search_distributors       — keyword / parametric search (no MPN yet)
    find_or_fetch_symbol      — local index → KiCAD official → manual SnapEDA fallback
    import_vendor_zip         — extract a vendor ZIP into the active project's lib/
    list_vendor_parts         — list ZIPs available under ./vendor_parts/
    enrich_bom_with_sourcing  — augment a KiCAD BOM CSV with distributor data

Supported sources: mouser (default), digikey, tme, farnell, jlcpcb (keyless,
JLCPCB assembly library: LCSC number, Basic/Preferred/Extended, USD prices),
lcsc (keyless, LCSC shop prices for loose parts). Every tool that
talks to a distributor takes a `sources` string, e.g. "mouser,tme".
"""

from __future__ import annotations

import csv
import logging
import re
from datetime import date
from pathlib import Path

from kicad_claude import state
from kicad_claude.arg_types import Source, clean
# farnell / mouser / tme are reached through `_adapter()` by name, so ruff
# cannot see the use — hence the noqa.
from kicad_claude.adapters import (
    digikey,
    farnell,  # noqa: F401
    jlcpcb,  # noqa: F401
    kicad_cli,
    lcsc,  # noqa: F401
    makers,
    mouser,  # noqa: F401
    sch_editor,
    sch_io,
    snapeda,
    tme,  # noqa: F401
    vendor_import,
)
from kicad_claude.tools.library import index as lib_tools

logger = logging.getLogger("kicad-claude.tools.sourcing.distributors")

VENDOR_PARTS_DIR_NAME = "vendor_parts"

#: Every distributor the sourcing tools can query, in report order.
SOURCE_NAMES = ("digikey", "mouser", "tme", "farnell", "jlcpcb", "lcsc")

#: Default when the caller does not name any source. Mouser needs only a
#: single API key, so it is the one source that works out of the box.
DEFAULT_SOURCES = ("mouser",)

#: Datasheet lookups: Mouser last, it blocks automated downloads.
DATASHEET_SOURCES = ("digikey", "farnell", "jlcpcb", "mouser")

#: Column prefix used by `enrich_bom_with_sourcing`.
SOURCE_PREFIX = {"digikey": "dk", "mouser": "mo", "tme": "tme", "farnell": "fn",
                 "jlcpcb": "jlc", "lcsc": "lcsc"}

#: Extra per-source BOM columns beyond the common six: (column suffix, hit key).
EXTRA_COLUMNS = {"jlcpcb": (("lcsc", "lcsc"), ("type", "library_type"))}

_ERROR_ATTR = {
    "digikey": "DigiKeyError",
    "mouser": "MouserError",
    "tme": "TMEError",
    "farnell": "FarnellError",
    "jlcpcb": "JLCPCBError",
    "lcsc": "LCSCError",
}


#: The cheapest offer per BOM line; `export_project_page` reads them.
BEST_COLUMNS = ("best_source", "best_sku", "best_mpn", "best_manufacturer", "best_buy_qty",
                "best_unit_price", "best_line_total", "best_currency", "best_total",
                "best_total_currency", "best_url")

# Hits fetched per MPN, so the cheapest in-stock SKU can be picked.
PICK_LIMIT = 10


def _adapter(name: str):
    """Return the adapter module by source name.

    Looked up through `globals()` rather than captured at import time so
    tests can monkeypatch a single adapter.
    """
    return globals()[name]


def source_error(name: str) -> type[Exception]:
    return getattr(_adapter(name), _ERROR_ATTR[name])


def price_at(hit: dict, qty: int) -> float | None:
    """Unit price at `qty`: the largest price break not above it. Below the
    first break (a minimum order) the first break applies; with no breaks,
    the hit's `unit_price`."""
    breaks = hit.get("price_breaks") or []
    if not breaks:
        return hit.get("unit_price")
    fit = [b for b in breaks if b["qty"] <= qty]
    return (fit[-1] if fit else breaks[0])["unit_price"]


def buy_qty(hit: dict, need: int) -> int:
    """Pieces to order for `need`: at least the SKU's minimum order (else its
    first price break), rounded up to its order multiple; more when buying up
    to a later price break, within stock, costs less in total."""
    breaks = hit.get("price_breaks") or []
    minimum = hit.get("min_qty") or (breaks[0]["qty"] if breaks else 1)
    mult = hit.get("order_multiple") or 1

    def whole(q: int) -> int:
        return -(-q // mult) * mult
    least = whole(max(need, minimum))
    stock = hit.get("stock")
    up = {whole(b["qty"]) for b in breaks if b["qty"] > least}
    options = [least, *sorted(q for q in up if stock is None or q <= stock)]
    return min(options, key=lambda q: ((price_at(hit, q) or 0) * q, q))


def _cost_key(hit: dict, need: int) -> tuple:
    """Sort key: in stock for the order first, then priced, then cheapest line."""
    q = buy_qty(hit, need)
    unit = price_at(hit, q)
    return ((hit.get("stock") or 0) < q, unit is None, (unit or 0) * q)


def _is_exact(hit: dict, mpn: str) -> bool:
    return (hit.get("mpn") or "").upper() == mpn.upper()


def _cheapest(hits: list[dict], need: int) -> dict | None:
    """Best SKU at `need` pieces by `_cost_key`, over every packaging variant
    (DigiKey lists reel, cut tape and Digi-Reel under one product)."""
    skus = [{**{k: x for k, x in h.items() if k != "variants"}, **v}
            for h in hits for v in h.get("variants") or [{}]]
    return min(skus, key=lambda h: _cost_key(h, need)) if skus else None


def pick_hit(hits: list[dict], mpn: str, need: int,
             maker: str = "") -> tuple[dict | None, dict | None]:
    """(best SKU, best SKU of another maker) for `mpn` at `need` pieces. A
    distributor lists one MPN under several SKUs (reel, cut tape, re-reel):
    exact MPN matches first, then `_cost_key`. A hit whose manufacturer is
    known not to be `maker` is a different part under the same number."""
    pool = [h for h in hits if _is_exact(h, mpn)] or hits
    other = [h for h in pool if makers.same_maker(maker, h.get("manufacturer", "")) is False]
    return _cheapest([h for h in pool if h not in other], need), _cheapest(other, need)


def _with_qty(hit: dict | None, qty: int) -> dict | None:
    if hit:
        q = buy_qty(hit, qty)
        unit = price_at(hit, q)
        hit = {**hit, "qty": qty, "buy_qty": q, "unit_price_at_qty": unit,
               "line_total": None if unit is None else round(unit * q, 4)}
    return hit


def _why_unpriced(hits: list[dict] | None, hit: dict | None, other: dict | None) -> str:
    """Why a line has no usable offer at one source; "" when it has one."""
    if hits is None:
        return "not checked (query failed)"
    if hit is None:
        return "only from another maker" if other else "not found"
    if hit["line_total"] is None:
        return "no price"
    if hit.get("stock") is not None and hit["stock"] < hit["buy_qty"]:
        return "not enough stock"
    return ""


def _check_rates(rates: dict[str, float] | None) -> tuple[dict[str, float], str]:
    """({currency: value in the target currency}, target currency)."""
    rates = {k.upper(): float(v) for k, v in (rates or {}).items()}
    base = [k for k, v in rates.items() if v == 1]
    if rates and (len(base) != 1 or min(rates.values()) <= 0):
        raise ValueError("exchange_rates: value of 1 unit of each currency in the target "
                         "currency, which itself has rate 1, e.g. {'CZK': 1, 'EUR': 24.5}")
    return rates, base[0] if base else ""


class _Total:
    """Sum of line totals with its currency, and the lines it leaves out."""

    def __init__(self, rates: dict[str, float], base: str):
        self.rates, self.base = rates, base
        self.lines, self.sums, self.unpriced = 0, {}, {}

    def add(self, amount: float, currency: str) -> None:
        self.lines += 1
        self.sums[currency] = self.sums.get(currency, 0.0) + amount

    def skip(self, line: str, why: str) -> None:
        self.unpriced.setdefault(why, []).append(line)

    def result(self) -> dict:
        out: dict = {"total": None, "currency": "", "lines": self.lines}
        if self.sums and all(c in self.rates for c in self.sums):
            out["total"] = round(sum(v * self.rates[c] for c, v in self.sums.items()), 2)
            out["currency"] = self.base
        elif len(self.sums) <= 1:
            out["currency"], out["total"] = next(
                ((c, round(v, 2)) for c, v in self.sums.items()), ("", 0.0))
        else:
            out["by_currency"] = {c: round(v, 2) for c, v in self.sums.items()}
        if self.unpriced:
            out["unpriced"] = self.unpriced
        return out


def _symbol_makers(root_sch: Path) -> dict[str, str]:
    """{reference: Manufacturer field} of every symbol in the project."""
    out = {}
    for path in sch_editor.hierarchy_sch_paths(root_sch):
        for s in sch_editor.iter_instance_symbols(sch_io.parse_file(path)):
            maker = sch_editor.get_symbol_property(s, "Manufacturer")
            if maker:
                out[sch_editor.get_symbol_property(s, "Reference") or ""] = maker
    return out


def _line_refs(row: dict) -> str:
    return next((row[c] for c in ("Reference", "Refs", "Designator") if row.get(c)), "")


def _line_qty(row: dict) -> int:
    """Parts on one BOM line: a quantity column, else the reference count."""
    for col in ("Qty", "Quantity", "QUANTITY", "${QUANTITY}"):
        try:
            return int(float(row[col]))
        except (KeyError, TypeError, ValueError):
            continue
    for col in ("Reference", "Refs", "Designator"):
        if row.get(col):
            return len([r for r in row[col].split(",") if r.strip()])
    return 1


def search_source(name: str, query: str, limit: int = 3) -> list[dict]:
    """Query one distributor. DigiKey has no part-number endpoint in V4."""
    mod = _adapter(name)
    if name == "digikey":
        return mod.search_keyword(query, limit=limit)
    if name == "mouser":
        return mod.search_part(query)[:limit]
    return mod.search_part(query, limit=limit)[:limit]



def datasheet_candidates(mpn: str, sources, url: str = "") -> tuple[list[dict], dict]:
    """Datasheet URLs for `mpn`: `url` first, then each source's
    `datasheet_url` in the caller's order. Returns (candidates, lookup_errors)."""
    names = [s.lower() for s in clean(sources)]
    unknown = [n for n in names if n not in SOURCE_NAMES]
    if unknown:
        raise ValueError(f"Unknown source(s) {unknown}. Pick from {', '.join(SOURCE_NAMES)}.")
    candidates: list[dict] = []
    if url:
        candidates.append({"source": "url", "url": url})
    lookup_errors: dict[str, str] = {}
    for name in names:  # caller's order, not SOURCE_NAMES order
        try:
            hits = search_source(name, mpn, limit=3)
        except source_error(name) as e:
            lookup_errors[name] = str(e)
            continue
        exact = [h for h in hits if (h.get("mpn") or "").upper() == mpn.upper()]
        for h in exact or hits[:1]:
            if h.get("datasheet_url"):
                candidates.append({"source": name, "url": h["datasheet_url"]})
    return candidates, lookup_errors

def _parse_sources(sources) -> list[str]:
    """Validate a source list."""
    names = [s.lower() for s in clean(sources)]
    if not names:
        raise ValueError(
            f"No sources given. Pick from {', '.join(SOURCE_NAMES)}."
        )
    unknown = [n for n in names if n not in SOURCE_NAMES]
    if unknown:
        raise ValueError(
            f"Unknown source(s) {unknown}. Pick from {', '.join(SOURCE_NAMES)}."
        )
    # Keep SOURCE_NAMES order so output columns are stable.
    return [n for n in SOURCE_NAMES if n in names]


def _project_root_for_vendor_parts() -> Path:
    """Return the directory where vendor ZIPs live.

    Resolution order:
    1. Active project's `vendor_parts/` (if a project is set)
    2. Repo-root's `vendor_parts/` (server.py's parent)
    """
    proj = state.get_active_or_none()
    if proj and (proj.path / VENDOR_PARTS_DIR_NAME).exists():
        return proj.path / VENDOR_PARTS_DIR_NAME

    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / VENDOR_PARTS_DIR_NAME


def register(mcp) -> None:
    """Register the tools."""

    @mcp.tool()
    def check_availability(mpn: str, sources: list[Source] | None = None,
                           qty: int = 1, manufacturer: str = "") -> dict:
        """Stock, price breaks, `unit_price_at_qty` and order number (`sku`) for
        `mpn` at each source (default mouser). `jlcpcb` / `lcsc` need no key
        and accept an LCSC number. `manufacturer` keeps other makers' parts of
        that number out. Per-source failures are reported, not raised.

        Details:

        `sku` is the number to order by: Mouser part number, DigiKey product
        number, TME symbol, Farnell order code, LCSC number. `price_breaks`
        is `[{qty, unit_price}]`; `unit_price` stays the first break.

        A distributor may list the MPN under several SKUs (reel, cut tape,
        re-reel). The one returned is the exact-MPN SKU in stock for the
        order with the lowest line cost (`packaging` for DigiKey). `buy_qty` is
        what to order for `qty`: at least the SKU's minimum order (`min_qty`,
        else its first price break), rounded up to `order_multiple`, and more
        when buying up to a later price break costs less in total.
        `unit_price_at_qty` and `line_total` are priced at `buy_qty`. Prices
        are without VAT (TME's are converted).

        With `manufacturer`, a source that has the number only from another
        maker stays `None`, and `other_makers` shows that offer. Spelling
        variants ("TI", "Texas Instruments") count as the same maker.

        `sources` is a list of: digikey, mouser, tme, farnell,
        jlcpcb, lcsc. The default is "mouser"; the others are opt-in. `lcsc` is
        the LCSC shop (loose parts, USD), read from an undocumented endpoint
        that may change; `jlcpcb` gives assembly prices. `jlcpcb` needs
        no key and adds `lcsc` (C-number), `library_type`
        (basic / preferred / extended — Basic parts carry no JLCPCB feeder
        fee), `package` and `price_breaks` (USD); it also accepts an LCSC
        number as `mpn`.

        Any source may fail (auth, network, no match) — failures are captured
        per-source so the caller still sees what worked. A source that was not
        requested stays `None`.
        """
        names = _parse_sources(clean(sources, DEFAULT_SOURCES))
        out: dict = {"mpn": mpn, "sources": names, "errors": {}}
        for name in SOURCE_NAMES:
            out[name] = None

        for name in names:
            try:
                hits = search_source(name, mpn, limit=PICK_LIMIT)
            except source_error(name) as e:
                out["errors"][name] = str(e)
                continue
            hit, other = pick_hit(hits, mpn, qty, manufacturer)
            out[name] = _with_qty(hit, qty)
            if other:
                out.setdefault("other_makers", {})[name] = _with_qty(other, qty)

        return out

    @mcp.tool()
    def search_distributors(query: str, sources: list[Source] | None = None,
                            limit: int = 5, qty: int = 1) -> dict:
        """Keyword search for a part without an MPN ("22uF 10V 0805 X7R"):
        `limit` hits per source (default mouser), cheapest at `qty` first,
        each with `sku`, stock and price breaks. `sent_query`: the phrase a
        source got when its length limit shortened yours (TME: 40)."""
        names = _parse_sources(clean(sources, DEFAULT_SOURCES))
        out: dict = {"query": query, "qty": qty, "errors": {}}
        for name in names:
            mod = _adapter(name)
            try:
                if name == "mouser":
                    hits = mod.search_keyword(query, records=limit)
                else:
                    hits = mod.search_keyword(query, limit=limit)
            except source_error(name) as e:
                out["errors"][name] = str(e)
                continue
            finally:
                if name == "tme" and (sent := mod.short_phrase(query)) != query.strip():
                    out["sent_query"] = {name: sent}
            hits = sorted((_cheapest([h], qty) for h in hits[:limit]),
                          key=lambda h: _cost_key(h, qty))
            out[name] = [_with_qty(h, qty) for h in hits]
        return out

    @mcp.tool()
    def find_or_fetch_symbol(query: str, mpn: str | None = None) -> dict:
        """Locate a KiCAD lib_id for `query`. Cascade:

        1. Local + KiCAD official libs (via the indexer's fuzzy search)
        2. If `mpn` is given and not found locally, surface manufacturer info
           from DigiKey (so the caller knows what to download from SnapEDA)
        3. Returns a clear manual-import message if all else fails.

        Details:

        This tool does NOT auto-download from SnapEDA (their public site
        requires login). The caller drops a ZIP into `vendor_parts/` and
        calls `import_vendor_zip`.
        """
        # 1. Local index search
        try:
            results = lib_tools._ensure_index()
        except RuntimeError:
            return {
                "found": False,
                "hint": "Library index not built. Call `index_libraries` first.",
            }

        from kicad_claude.indexer.search import search_symbols

        hits = search_symbols(query, results, max_results=5)
        if hits and hits[0]["_score"] >= 70:
            best = hits[0]
            return {
                "found": True,
                "source": "local_index",
                "lib_id": best["lib_id"],
                "description": best["description"],
                "pin_count": best["pin_count"],
                "default_footprint": best["default_footprint"],
                "alternatives": [h["lib_id"] for h in hits[1:]],
            }

        # 2. Try to enrich with manufacturer info from DigiKey
        manufacturer = None
        if mpn:
            try:
                dk = digikey.search_keyword(mpn, limit=1)
                if dk:
                    manufacturer = dk[0].get("manufacturer")
            except digikey.DigiKeyError as e:
                logger.info("DigiKey enrichment skipped: %s", e)

        # 3. Manual fallback
        return {
            "found": False,
            "query": query,
            "mpn": mpn,
            "best_local_match": (
                {"lib_id": hits[0]["lib_id"], "score": hits[0]["_score"]}
                if hits
                else None
            ),
            "manufacturer": manufacturer,
            "instructions": snapeda.manual_fallback_message(
                mpn or query,
                manufacturer,
                vendor_parts_dir=str(_project_root_for_vendor_parts()),
            ),
            "snapeda_url": snapeda.part_page_url(mpn or query, manufacturer),
        }

    @mcp.tool()
    def fetch_datasheet(
        mpn: str,
        sources: list[Source] | None = None,
        url: str = "",
        dest_dir: str = "",
        overwrite: bool = False,
    ) -> dict:
        """Download the datasheet PDF for `mpn`: `url` first, then each source's
        datasheet URL in `sources` order. Only `%PDF` bodies count; TLS is
        always verified. Saved to `dest_dir` (default `<project>/datasheets/`);
        an existing file is kept unless `overwrite=True`. `attempts` lists each
        failure.

        Details:

        Candidates, in order: `url` (if given), then each source's
        `datasheet_url` in `sources` order. Mouser is last by default because
        it blocks automated downloads. A candidate counts only when the body
        starts with `%PDF` — bot-protection HTML (Littelfuse) is rejected —
        and TLS verification is never turned off: an expired certificate
        (onsemi) is reported and the next candidate is tried.

        Saved to `dest_dir`, default `<project>/datasheets/`, under the
        vendor's file name when the URL ends in `.pdf`, else `<MPN>.pdf`. An
        existing file is kept unless `overwrite=True`. `attempts` lists every
        candidate with the reason it failed.
        """
        from kicad_claude.adapters import datasheet_fetch

        candidates, lookup_errors = datasheet_candidates(
            mpn, clean(sources, DATASHEET_SOURCES), url)

        if dest_dir:
            dest = Path(dest_dir).expanduser().resolve()
        else:
            proj = state.get_active_or_none()
            if proj is None:
                raise RuntimeError("no active project; pass dest_dir")
            dest = proj.path / "datasheets"
        result = datasheet_fetch.fetch_first_pdf(candidates, mpn, dest, overwrite=overwrite)
        result["mpn"] = mpn
        result["lookup_errors"] = lookup_errors
        if not result["path"]:
            result["hint"] = ("No candidate served a PDF. Download it by hand into "
                              f"{dest} or pass url= with a direct PDF link.")
        return result

    @mcp.tool()
    def import_vendor_zip(zip_path: str, target_lib: str = "vendor") -> dict:
        """Extract a vendor ZIP into `<active-project>/lib/{target_lib}.*`.

        Updates the project's `sym-lib-table` and `fp-lib-table` so KiCAD sees
        the new library. After import, call `index_libraries(force=True)` to
        refresh the searchable index (the local libs aren't auto-watched).
        """
        proj = state.get_active()
        result = vendor_import.import_zip(
            Path(zip_path), proj.path, target_lib=target_lib
        )
        # Hint the caller to refresh the index so search_symbol can find the new entries.
        result["next_step"] = "Call index_libraries(force=True) to make new lib_ids searchable."
        return result

    @mcp.tool()
    def enrich_bom_with_sourcing(
        bom_path: str | None = None,
        output_path: str | None = None,
        sourcing_field: str = "Value",
        sources: list[Source] | None = None,
        max_rows: int = 200,
        boards: int = 1,
        exchange_rates: dict[str, float] | None = None,
    ) -> dict:
        """Add distributor columns to a BOM CSV (`bom_path`, else a fresh
        export): each unique `sourcing_field` value ("MPN" when present) at
        `sources` (default mouser), priced at line quantity × `boards`. Returns
        `totals` per source and the `cheapest` mix, each naming the lines it
        misses. Mixed currencies need `exchange_rates` ({"CZK": 1, "EUR": 24.5}).

        Details:

        Per source, besides the six columns below: `<prefix>_sku` (the
        distributor's part number), `<prefix>_buy_qty` (line quantity ×
        `boards`, raised to the SKU's minimum order and order multiple),
        `<prefix>_qty_price` (unit price at `buy_qty`, from the price breaks)
        and `<prefix>_line_total`. Per MPN the SKU is picked as in
        `check_availability`: exact match, in stock, cheapest line, and not
        from another maker than the line's Manufacturer (BOM column, else the
        symbol's field); such offers are listed in `other_makers`.
        The line quantity comes from a Qty / Quantity column, else from the
        count of references.

        `totals[source]`: `total`, `currency`, `lines` priced, and `unpriced`
        {reason: [references]}: not found, only from another maker, no price,
        not enough stock, not checked (the query failed or was refused).
        `not_exact` lists lines priced from a hit with another part number.
        `cheapest`: the cheapest usable offer per line over all sources, exact
        part numbers only, also as columns `best_source`, `best_sku`,
        `best_buy_qty`, `best_unit_price`, `best_line_total`, `best_currency`,
        `best_url`, and `best_total` in the target currency; with `by_source`
        and `maker_unchecked` (chosen lines with no Manufacturer to compare).
        `exchange_rates` gives the value of 1 unit of each currency in the
        target currency, which has rate 1; totals are then converted. Without
        them a line quoted in two currencies is not decided, and no rate is
        ever assumed. Prices exclude VAT and shipping. `jlcpcb` quotes assembly
        prices: leave it out of `sources` when buying loose parts. `no_query`: lines with
        an empty `sourcing_field`; `rows_skipped`: rows past `max_rows`.
        Columns `boards` and `quoted` (today) let `export_project_page` show
        the file as a parts and cost list.

        `sources` is a list of: digikey, mouser, tme, farnell,
        jlcpcb, lcsc. The default is "mouser"; the others are opt-in. `jlcpcb` adds
        two columns, `jlc_lcsc` and `jlc_type` (basic / preferred / extended).

        For each unique value in `sourcing_field` (default "Value", but pass
        "MPN" if your schematic carries that custom field), this queries every
        requested source and appends six columns per source, prefixed
        dk_ (digikey), mo_ (mouser), tme_ (tme), fn_ (farnell), jlc_ (jlcpcb)
        or lcsc_ (lcsc):

            <prefix>_mpn, <prefix>_manufacturer, <prefix>_stock,
            <prefix>_price, <prefix>_currency, <prefix>_url

        Empty values for components that aren't real parts (e.g. "10k") are
        normal — the API returns no match and the columns stay blank.

        If `bom_path` is None, exports a fresh BOM with `kicad-cli sch export
        bom` first into `<project>/fab/`. `max_rows` caps API calls (DigiKey
        rate-limits free tier).
        """
        proj = state.get_active()
        rates, base = _check_rates(exchange_rates)

        # Resolve / generate BOM
        if bom_path is None:
            bom = proj.path / "fab" / f"{proj.name}-bom.csv"
            bom.parent.mkdir(parents=True, exist_ok=True)
            kicad_cli.export_bom(proj.sch_path, bom)
        else:
            bom = Path(bom_path).expanduser().resolve()
            if not bom.is_file():
                raise FileNotFoundError(bom)

        out = (
            Path(output_path).expanduser()
            if output_path
            else proj.path / "fab" / f"{proj.name}-bom-enriched.csv"
        )
        out.parent.mkdir(parents=True, exist_ok=True)

        names = _parse_sources(clean(sources, DEFAULT_SOURCES))

        # Read BOM (KiCAD writes UTF-8 with default delimiter ',')
        with bom.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            fieldnames = list(reader.fieldnames or [])

        if sourcing_field not in fieldnames:
            raise ValueError(
                f"BOM has no field {sourcing_field!r}. Columns: {fieldnames}. "
                f"Re-run export(kind='bom') with a `fields` option including the field, or pass "
                f"sourcing_field with one of the existing columns."
            )

        # Cache lookups by query so we don't hit the API multiple times for
        # the same value. One cache per source.
        caches: dict[str, dict[str, list[dict] | None]] = {name: {} for name in names}
        errors: dict[str, str] = {}

        for name in names:
            prefix = SOURCE_PREFIX[name]
            suffixes = ["mpn", "manufacturer", "stock", "price", "currency", "url",
                        "sku", "buy_qty", "qty_price", "line_total"]
            suffixes += [c for c, _k in EXTRA_COLUMNS.get(name, ())]
            for suffix in suffixes:
                col = f"{prefix}_{suffix}"
                if col not in fieldnames:
                    fieldnames.append(col)

        fieldnames += [c for c in (*BEST_COLUMNS, "boards", "quoted") if c not in fieldnames]
        for row in rows:     # a BOM priced before must not keep its old offers
            row.update(dict.fromkeys(BEST_COLUMNS, ""), boards=boards,
                       quoted=date.today().isoformat())

        api_calls = 0
        totals = {name: _Total(rates, base) for name in names}
        best = _Total(rates, base)
        by_source: dict[str, int] = {}
        not_exact: dict[str, list[str]] = {}
        other_makers: list[dict] = []
        maker_unchecked: list[str] = []
        no_query: list[str] = []
        symbol_makers = None if "Manufacturer" in fieldnames else _symbol_makers(proj.sch_path)
        for row in rows[:max_rows]:
            query = (row.get(sourcing_field) or "").strip().strip('"')
            refs = _line_refs(row)
            line = refs or query
            if not query:
                no_query.append(line)
                continue
            need = _line_qty(row) * boards
            if symbol_makers is None:
                maker = (row.get("Manufacturer") or "").strip()
            else:   # "R1,R2" or a range "R1-R3": the first reference
                first = re.match(r"[^\s,\-]+", refs)
                maker = symbol_makers.get(first.group(), "") if first else ""
            offers: list[tuple[str, dict]] = []
            reasons: dict[str, list[str]] = {}

            for name in names:
                cache = caches[name]
                if query not in cache:
                    try:
                        cache[query] = search_source(name, query, limit=PICK_LIMIT)
                        api_calls += 1
                    except source_error(name) as e:
                        errors.setdefault(name, str(e))
                        cache[query] = None

                picked, other = pick_hit(cache[query] or [], query, need, maker)
                picked, other = _with_qty(picked, need), _with_qty(other, need)
                why = _why_unpriced(cache[query], picked, other)
                hit = picked or {}
                if other:
                    other_makers.append({"line": line, "source": name, **{
                        k: other.get(k) for k in ("mpn", "manufacturer", "sku", "stock",
                                                  "line_total", "currency")}})
                if why:
                    totals[name].skip(line, why)
                else:
                    totals[name].add(hit["line_total"], hit.get("currency") or "")
                    if _is_exact(hit, query):
                        offers.append((name, hit))
                    else:
                        why = "no exact part number"
                        not_exact.setdefault(name, []).append(line)
                if why:
                    reasons.setdefault(why, []).append(name)
                prefix = SOURCE_PREFIX[name]
                row[f"{prefix}_mpn"] = hit.get("mpn", "")
                row[f"{prefix}_manufacturer"] = hit.get("manufacturer", "")
                row[f"{prefix}_stock"] = hit.get("stock", "")
                row[f"{prefix}_price"] = hit.get("unit_price", "")
                row[f"{prefix}_currency"] = hit.get("currency", "")
                row[f"{prefix}_url"] = hit.get("product_url", "")
                row[f"{prefix}_sku"] = hit.get("sku", "")
                for col, key in (("buy_qty", "buy_qty"), ("qty_price", "unit_price_at_qty"),
                                 ("line_total", "line_total")):
                    row[f"{prefix}_{col}"] = "" if hit.get(key) is None else hit[key]
                for col, key in EXTRA_COLUMNS.get(name, ()):
                    row[f"{prefix}_{col}"] = hit.get(key, "")

            currencies = {h.get("currency") or "" for _n, h in offers}
            if not offers:
                best.skip(line, "; ".join(f"{why}: {', '.join(n)}" for why, n in reasons.items()))
            elif len(currencies) > 1 and not currencies <= set(rates):
                best.skip(line, "quoted in " + ", ".join(sorted(currencies))
                          + ": pass exchange_rates")
            else:
                name, hit = min(offers, key=lambda o: o[1]["line_total"] * (
                    rates[o[1].get("currency") or ""] if len(currencies) > 1 else 1))
                best.add(hit["line_total"], hit.get("currency") or "")
                by_source[name] = by_source.get(name, 0) + 1
                if not makers.same_maker(maker, hit.get("manufacturer", "")):
                    maker_unchecked.append(line)
                currency = hit.get("currency") or ""
                row.update(best_source=name, best_sku=hit.get("sku", ""),
                           best_mpn=hit.get("mpn", ""),
                           best_manufacturer=hit.get("manufacturer", ""),
                           best_buy_qty=hit["buy_qty"], best_unit_price=hit["unit_price_at_qty"],
                           best_line_total=hit["line_total"], best_currency=currency,
                           best_url=hit.get("product_url", ""))
                if currency in rates:
                    row.update(best_total=round(hit["line_total"] * rates[currency], 4),
                               best_total_currency=base)

        # Write the enriched CSV
        with out.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

        # Summary stats
        result: dict = {
            "input_bom": str(bom),
            "output_path": str(out),
            "row_count": len(rows),
            "sources": names,
            "unique_queries": max((len(c) for c in caches.values()), default=0),
            "api_calls": api_calls,
            "errors": errors,
            "boards": boards,
            "totals": {n: {**t.result(), **({"not_exact": not_exact[n]} if n in not_exact else {})}
                       for n, t in totals.items()},
            "cheapest": {**best.result(), "by_source": by_source,
                         **({"maker_unchecked": maker_unchecked} if maker_unchecked else {})},
        }
        if other_makers:
            result["other_makers"] = other_makers
        if no_query:
            result["no_query"] = no_query
        if len(rows) > max_rows:
            result["rows_skipped"] = len(rows) - max_rows
        for name in SOURCE_NAMES:
            cache = caches.get(name)
            result[f"{name}_hits"] = (
                sum(1 for v in cache.values() if v) if cache is not None else None
            )
        return result

    @mcp.tool()
    def list_vendor_parts() -> dict:
        """List ZIP files available under the `vendor_parts/` drop directory."""
        d = _project_root_for_vendor_parts()
        if not d.is_dir():
            return {"directory": str(d), "count": 0, "zips": []}
        zips = sorted(
            (
                {
                    "name": z.name,
                    "path": str(z),
                    "size_kb": round(z.stat().st_size / 1024, 1),
                }
                for z in d.glob("*.zip")
            ),
            key=lambda x: x["name"],
        )
        return {"directory": str(d), "count": len(zips), "zips": zips}

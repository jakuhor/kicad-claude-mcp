"""LCSC shop prices (loose parts), as opposed to the `jlcpcb` source, which
gives the prices JLCPCB charges when it assembles the board.

`GET https://wmsc.lcsc.com/ftps/wm/product/detail?productCode=C51118`, the
back end of LCSC's product page: undocumented, keyless, may change. It knows
only C-numbers, so an MPN is looked up through the JLCPCB search first; a part
JLCPCB's library does not list is not found here either.
"""

from __future__ import annotations

import logging
import os
import re
import time

import httpx

from kicad_claude.adapters import jlcpcb
from kicad_claude.utils.logging import quiet_http
from kicad_claude.utils.tls import ssl_context

logger = logging.getLogger("kicad-claude.adapters.lcsc")
quiet_http()

DEFAULT_BASE = "https://wmsc.lcsc.com"
_DETAIL_PATH = "/ftps/wm/product/detail"
MAX_DETAILS = 5          # products read per search: one request each
PAUSE_S = 0.3


class LCSCError(RuntimeError):
    """Lookup failed (network, refused, or a changed response)."""


def _detail(code: str) -> dict | None:
    base = os.environ.get("LCSC_API_BASE", DEFAULT_BASE).rstrip("/")
    try:
        r = httpx.get(
            base + _DETAIL_PATH, params={"productCode": code},
            headers={"User-Agent": "Mozilla/5.0 (compatible; kicad-claude)",
                     "Accept": "application/json"},
            timeout=20.0, verify=ssl_context(),
        )
    except httpx.HTTPError as e:
        raise LCSCError(f"LCSC request failed: {e}") from e
    if r.status_code != 200:
        raise LCSCError(f"LCSC HTTP {r.status_code}")
    try:
        data = r.json()
        if data.get("code") != 200:
            raise LCSCError(f"LCSC error {data.get('code')}: {data.get('msg')}")
        p = data.get("result")
        return _summarize_part(p) if p else None
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise LCSCError(f"LCSC format changed: {type(e).__name__} {e}") from e


def _summarize_part(p: dict) -> dict:
    breaks = sorted(({"qty": int(b["ladder"]), "unit_price": float(b["usdPrice"])}
                     for b in p["productPriceList"] or []), key=lambda b: b["qty"])
    code = p["productCode"]
    return {
        "source": "lcsc",
        "mpn": p["productModel"],
        "manufacturer": p["brandNameEn"] or "",
        "description": p.get("productNameEn") or "",
        "package": p.get("encapStandard") or "",
        "stock": int(p["stockNumber"] or 0),
        "unit_price": breaks[0]["unit_price"] if breaks else None,
        "currency": "USD",
        "price_breaks": breaks,
        "min_qty": p.get("minBuyNumber") or None,
        "order_multiple": p.get("split") or None,
        "datasheet_url": p.get("pdfUrl") or "",
        "product_url": f"https://www.lcsc.com/product-detail/{code}.html",
        "sku": code,
    }


def search_part(query: str, limit: int = 5) -> list[dict]:
    """By MPN (every maker selling under it) or LCSC number."""
    q = query.strip()
    if re.fullmatch(r"C\d+", q, re.I):
        codes = [q.upper()]
    else:
        try:
            rows = jlcpcb.search_part(q, limit=20)
        except jlcpcb.JLCPCBError as e:
            raise LCSCError(f"C-number lookup: {e}") from e
        exact = [r for r in rows if r["mpn"].upper() == q.upper()]
        codes = [r["lcsc"] for r in exact or rows if r["lcsc"]]
    out = []
    for i, code in enumerate(codes[:min(limit, MAX_DETAILS)]):
        if i:
            time.sleep(PAUSE_S)
        hit = _detail(code)
        if hit:
            out.append(hit)
    return out


def search_keyword(query: str, limit: int = 5) -> list[dict]:
    return search_part(query, limit)

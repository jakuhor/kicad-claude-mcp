"""Do two manufacturer names mean the same maker?

A part number is not unique: LCSC sells `TPD1E01B04DPYR` from Texas
Instruments, Leiditech and TECH PUBLIC, and `SMF6.0A` is made by a dozen
companies. Distributors also spell one maker in many ways ("TI", "TEXAS
INSTRUMENTS", "Littelfuse Inc.", "DIODES").
"""

from __future__ import annotations

import re
import unicodedata

# Words that do not tell makers apart.
_NOISE = set("""inc incorporated corp corporation co company ltd limited llc gmbh ag kg sa nv bv plc
 kk oy ab spa srl the and group holding holdings international global usa america europe
 electronics electronic electronica elektronik eisos components component products
 semiconductor semiconductors semi technology technologies tech solutions industries
 brand""".split())

# Same maker under another name (brand, acquisition), after normalising.
_ALIASES = {
    "ti": "texas instruments", "st": "stmicroelectronics", "st microelectronics": "stmicroelectronics",
    "on": "onsemi", "fairchild": "onsemi", "adi": "analog devices", "linear": "analog devices", "lt": "analog devices",
    "maxim": "analog devices", "maxim integrated": "analog devices", "atmel": "microchip", "micrel": "microchip",
    "microsemi": "microchip", "freescale": "nxp", "cypress": "infineon", "ir": "infineon",
    "international rectifier": "infineon", "rectifier": "infineon", "intersil": "renesas",
    "idt": "renesas", "dialog": "renesas", "zetex": "diodes", "pericom": "diodes",
    "avx": "kyocera avx", "kyocera": "kyocera avx", "semco": "samsung",
    "samsung electro mechanics": "samsung", "we": "wurth", "amp": "te connectivity",
    "tyco": "te connectivity", "te": "te connectivity", "silicon labs": "silicon laboratories",
    "silabs": "silicon laboratories", "mps": "monolithic power systems", "liteon": "lite on",
    "aos": "alpha omega", "mcc": "micro commercial", "fci": "amphenol", "amphenol icc": "amphenol",
}


def normalize(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"\(.*?\)", " ", text)              # "MDD(Microdiode Semiconductor)"
    words = re.findall(r"[a-z0-9]+", text)
    kept = [w for w in words if w not in _NOISE] or words
    if "vishay" in kept:                              # Dale, Siliconix, Beyschlag, ...
        return "vishay"
    short = " ".join(kept)
    return _ALIASES.get(short, short)


def same_maker(a: str, b: str) -> bool | None:
    """True / False, or None when a name is missing."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return None
    wa, wb = set(na.split()), set(nb.split())
    return wa <= wb or wb <= wa

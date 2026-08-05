"""
carrier_lookup.py
==================

Identifies the ocean carrier that issued a Bill of Lading from its number.

A B/L number's first 3-4 letters are the carrier's SCAC (Standard Carrier
Alpha Code) — an industry-standard, publicly documented convention, not a
guess. This is pure string matching: no network call, nothing invented, and
nothing that can silently go stale the way a scraped page could.
"""

from __future__ import annotations

import re

# SCAC prefixes for widely-used ocean carriers. Not exhaustive — a B/L whose
# prefix isn't listed here simply resolves to None; it never blocks anything
# downstream, it's purely an informational label.
CARRIER_PREFIXES: dict[str, str] = {
    "MAEU": "Maersk",
    "MRKU": "Maersk",
    "MSKU": "Maersk",
    "SEAU": "Sealand (Maersk)",
    "HLCU": "Hapag-Lloyd",
    "HLXU": "Hapag-Lloyd",
    "MSCU": "MSC",
    "MEDU": "MSC",
    "CMAU": "CMA CGM",
    "CMDU": "CMA CGM",
    "APLU": "APL (CMA CGM)",
    "ANNU": "ANL (CMA CGM)",
    "COSU": "COSCO",
    "CBHU": "COSCO",
    "ONEY": "ONE",
    "ONEU": "ONE",
    "EGLV": "Evergreen",
    "EISU": "Evergreen",
    "YMLU": "Yang Ming",
    "OOLU": "OOCL",
    "ZIMU": "ZIM",
    "WHLC": "Wan Hai",
    "PABV": "PIL",
    "PCIU": "PIL",
    "HDMU": "HMM",
    "NYKS": "NYK Line",
    "SITC": "SITC",
    "TSLU": "TS Lines",
    "IRSU": "Interasia Lines",
}

def detect_carrier(bl_number: str | None) -> str | None:
    """Best-effort carrier name from a B/L number's SCAC prefix, or None."""
    if not bl_number:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", bl_number).upper()
    if len(cleaned) < 4:
        return None
    return CARRIER_PREFIXES.get(cleaned[:4])

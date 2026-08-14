"""
Tolerant date reading for columns that hold human-typed text.

Several tables in this system store dates as free text rather than DATE. The
export tracker is the clearest case: its ETD field is a plain input whose
placeholder is "e.g., 12 Jan 2026", and invoice dates arrive from OCR, so a
single column can legitimately contain "12 Jan 2026", "12/01/2026",
"2026-01-12" and "12.1.26". The IMS in/out sheets store DD/MM/YYYY.

That makes SQL date comparison unusable on those columns, so anything that needs
to reason about time reads them through here instead: parse what we can, and
report what we could not. A dashboard that silently drops unreadable rows is
worse than one that says "42 records excluded — unreadable date", because the
first quietly under-reports and the second tells you to go and fix the data.

DAY COMES FIRST in ambiguous numeric dates: 01/02/2026 is 1 February, not
2 January. This is an Indian business and that is what people here type. It is
also the format the IMS sheets already use.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Optional

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

# 2026-01-12 / 2026.01.12
_ISO_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
# 12/01/2026, 12-1-26, 12.01.2026 — day first.
_NUM_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
# 12 Jan 2026, 12-Jan-2026, 12 January 26
_DMY_RE = re.compile(r"^(\d{1,2})[\s\-/]*([A-Za-z]{3,9})[\s\-/,]*(\d{2}|\d{4})$")
# Jan 12 2026, January 12, 2026
_MDY_RE = re.compile(r"^([A-Za-z]{3,9})[\s\-/]*(\d{1,2})[\s\-/,]*(\d{2}|\d{4})$")


def _year(raw: str) -> int:
    value = int(raw)
    if value >= 100:
        return value
    # A two-digit year in a business document is this century.
    return 2000 + value


def parse(value) -> Optional[_dt.date]:
    """Best-effort date from anything. None when it cannot be read."""
    if value in (None, ""):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value

    text = str(value).strip()
    if not text:
        return None
    # Strip a trailing time, and any ordinal suffix ("12th Jan").
    text = re.sub(r"[T ]\d{1,2}:\d{2}.*$", "", text).strip()
    text = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text, flags=re.I).strip()
    text = text.strip(",. ")

    for regex, order in ((_ISO_RE, "ymd"), (_NUM_RE, "dmy"),
                         (_DMY_RE, "dMy"), (_MDY_RE, "Mdy")):
        match = regex.match(text)
        if not match:
            continue
        try:
            if order == "ymd":
                year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
            elif order == "dmy":
                day, month, year = int(match.group(1)), int(match.group(2)), _year(match.group(3))
            elif order == "dMy":
                day = int(match.group(1))
                month = _MONTHS.get(match.group(2).lower())
                year = _year(match.group(3))
            else:
                month = _MONTHS.get(match.group(1).lower())
                day = int(match.group(2))
                year = _year(match.group(3))
            if not month:
                continue
            return _dt.date(year, month, day)
        except (ValueError, TypeError):
            # A real value in an impossible combination (31/02) — not readable.
            continue
    return None


def parse_all(rows: list, *fields: str) -> tuple[list, int]:
    """
    Parse the named text-date fields on each row in place.

    Returns (rows, unreadable) where `unreadable` counts rows that carried a
    non-empty value in at least one field that could not be read — the number a
    dashboard should show rather than hide.
    """
    unreadable = 0
    for row in rows:
        bad = False
        for field in fields:
            raw = row.get(field)
            parsed = parse(raw)
            row[f"{field}_d"] = parsed
            if parsed is None and raw not in (None, ""):
                bad = True
        if bad:
            unreadable += 1
    return rows, unreadable


# SQL to create erp_safe_date(). A regex guard is not enough on its own:
# "31/02/2026" is the right SHAPE, so it passes any pattern check, and then
# TO_DATE raises "date/time field value out of range" and takes the whole query
# down with it. Only an exception handler can catch an impossible date, so this
# is a function rather than an inline CASE.
SAFE_DATE_FUNCTION = """
CREATE OR REPLACE FUNCTION erp_safe_date(raw TEXT)
RETURNS date
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
BEGIN
  IF raw IS NULL OR btrim(raw) = '' THEN
    RETURN NULL;
  END IF;
  BEGIN
    RETURN TO_DATE(btrim(raw), 'DD/MM/YYYY');
  EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
  END;
END;
$fn$
"""


def ims_date_sql(column: str) -> str:
    """
    Read an IMS DD/MM/YYYY text column as a date, yielding NULL for anything
    unreadable. Requires erp_safe_date(); dashboards.ensure_schema() creates it.
    """
    return f"erp_safe_date({column})"


def numeric_sql(column: str) -> str:
    """
    Tolerant numeric cast for columns that may be TEXT, NUMERIC, or TEXT holding
    "1,234.50 kg". Strips everything that is not a digit, sign or point.

    The IMS tables are TEXT in Postgres (they were loaded from CSV), so
    aggregating them requires this; applying it to a real NUMERIC column is
    harmless.
    """
    return (f"NULLIF(regexp_replace(COALESCE({column}::text, ''), "
            f"'[^0-9.\\-]', '', 'g'), '')::numeric")

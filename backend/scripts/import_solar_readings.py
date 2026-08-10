#!/usr/bin/env python3
"""
One-time import of the historical solar / main power supply workbook.

Source: "Solar Unit Generation & Main Power Supply Data For Software.xlsx",
which is NOT in this repository — pass its path on the command line.

Workbook layout (the columns this reads):

    A  Date
    B  RSEB KWH        C  RSEB KVAH        D  PF
    E  Solar 1 KWH     F  Solar 1 KVAH     G  Solar 1 Per Day Unit
    H  Solar 2 KWH     I  Solar 2 KVAH     J  Solar 2 Per Day Unit
    K  Total Unit

Columns D, G, J and K are READ BUT NOT IMPORTED. They are Excel formula
results; the software recomputes them from its own logic once the whole series
is loaded, so the ERP is authoritative and no runtime dependency on the
spreadsheet is created. Pass --compare to have the script report any cell where
the workbook and the software disagree — a useful one-off check that the
implementation matches the sheet, and nothing more.

Text such as SUNDAY or HOLIDAY sitting in a numeric column becomes a proper
day_type instead of being forced into a numeric field.

Idempotent: a tenant/date already present is skipped, never updated or
duplicated, so re-running is safe.

    export SUPABASE_DB_URL=...
    python3 import_solar_readings.py <workbook.xlsx>              # dry run
    python3 import_solar_readings.py <workbook.xlsx> --apply
    python3 import_solar_readings.py <workbook.xlsx> --apply --compare

Dry run is the default. Read the report before committing anything.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from decimal import Decimal, InvalidOperation

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import electricity_readings as er  # noqa: E402
import tenancy  # noqa: E402

# Text seen in the reading columns of the source sheet, mapped to a real
# day_type. Anything else non-numeric is treated as simply having no reading.
TEXT_DAY_TYPES = {
    "SUNDAY": er.DAY_SUNDAY,
    "SUN": er.DAY_SUNDAY,
    "HOLIDAY": er.DAY_HOLIDAY,
    "HOLIDAYS": er.DAY_HOLIDAY,
}


def _num(value):
    """A Decimal, or None when the cell is blank or carries text."""
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _cell_text(value) -> str:
    return "" if value is None else str(value).strip().upper()


def _as_date(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def read_workbook(path: str) -> list[dict]:
    try:
        import openpyxl
    except ImportError:
        print("openpyxl is required to read the workbook:  pip install openpyxl",
              file=sys.stderr)
        raise SystemExit(2)

    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parsed: list[dict] = []

    for row in ws.iter_rows(min_row=1, max_col=11, values_only=True):
        cells = list(row) + [None] * (11 - len(row))
        reading_date = _as_date(cells[0])
        if reading_date is None:
            continue    # header, blank or a spacer row

        meters = {
            "rseb_kwh": _num(cells[1]), "rseb_kvah": _num(cells[2]),
            "solar1_kwh": _num(cells[4]), "solar1_kvah": _num(cells[5]),
            "solar2_kwh": _num(cells[7]), "solar2_kvah": _num(cells[8]),
        }

        # A day type written into a reading column, e.g. "SUNDAY" in B.
        day_type = None
        note = None
        for index in (1, 2, 4, 7):
            text = _cell_text(cells[index])
            if text in TEXT_DAY_TYPES:
                day_type = TEXT_DAY_TYPES[text]
                break
            if text and _num(cells[index]) is None:
                day_type = er.DAY_HOLIDAY if "HOLIDAY" in text else er.DAY_NO_READING
                note = str(cells[index]).strip()[:500]
                break
        if day_type is None:
            has_any = any(v is not None for v in meters.values())
            day_type = er.DAY_NORMAL if has_any else er.DAY_NO_READING
            if not has_any and reading_date.weekday() == 6:
                day_type = er.DAY_SUNDAY

        parsed.append({
            "reading_date": reading_date,
            "day_type": day_type,
            "meters": meters,
            "note": note,
            # Kept only for --compare; never written.
            "sheet_pf": _num(cells[3]),
            "sheet_solar1": _num(cells[6]),
            "sheet_solar2": _num(cells[9]),
            "sheet_total": _num(cells[10]),
        })
    return parsed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("workbook", help="path to the .xlsx")
    ap.add_argument("--apply", action="store_true", help="commit (default is a dry run)")
    ap.add_argument("--compare", action="store_true",
                    help="report cells where the workbook and the software differ")
    ap.add_argument("--company", default=tenancy.SATYAM_COMPANY_SLUG,
                    help="tenant slug (default: satyam)")
    args = ap.parse_args()

    if not os.path.isfile(args.workbook):
        print(f"not found: {args.workbook}", file=sys.stderr)
        return 2

    # Checked up front so a missing connection string is one readable line
    # rather than a KeyError traceback after the parse report.
    if not os.environ.get("SUPABASE_DB_URL"):
        print(
            "SUPABASE_DB_URL is not set.\n\n"
            "  Copy it from the Render dashboard (the ERP service -> Environment)\n"
            "  and run:\n\n"
            "    export SUPABASE_DB_URL='postgresql://...'\n",
            file=sys.stderr,
        )
        return 2

    parsed = read_workbook(args.workbook)
    if not parsed:
        print("No dated rows found — check that the sheet layout matches A..K.")
        return 1

    by_type: dict[str, int] = {}
    for row in parsed:
        by_type[row["day_type"]] = by_type.get(row["day_type"], 0) + 1
    print(f"Parsed {len(parsed)} dated rows "
          f"({parsed[0]['reading_date']} .. {parsed[-1]['reading_date']})")
    print("  by day type: " + ", ".join(f"{k}={v}" for k, v in sorted(by_type.items())))

    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        er.ensure_schema(con)

        cur.execute("SELECT id FROM erp_companies WHERE slug = %s", (args.company,))
        found = cur.fetchone()
        if not found:
            print(f"unknown tenant slug: {args.company}", file=sys.stderr)
            return 2
        company_id = int(found["id"])

        inserted = skipped = 0
        for row in parsed:
            if er.upsert_imported_reading(cur, company_id, row["reading_date"],
                                          row["day_type"], row["meters"], row["note"]):
                inserted += 1
            else:
                skipped += 1
        print(f"  {inserted} new row(s), {skipped} already present (left untouched)")

        # Derived figures come from this codebase, in date order, never from the
        # workbook's formulas.
        recalculated = er.recalculate_all(cur, company_id)
        print(f"  recalculated derived figures for {recalculated} row(s)")

        if args.compare:
            print("\nWorkbook vs software (differences only):")
            cur.execute(
                "SELECT reading_date, rseb_pf, solar1_per_day_unit, solar2_per_day_unit, "
                "total_unit FROM electricity_daily_readings WHERE company_id = %s",
                (company_id,),
            )
            ours = {r["reading_date"]: r for r in (cur.fetchall() or [])}
            differences = 0
            for row in parsed:
                mine = ours.get(row["reading_date"])
                if not mine:
                    continue
                for label, sheet_key, col in (
                    ("PF", "sheet_pf", "rseb_pf"),
                    ("Solar1", "sheet_solar1", "solar1_per_day_unit"),
                    ("Solar2", "sheet_solar2", "solar2_per_day_unit"),
                    ("Total", "sheet_total", "total_unit"),
                ):
                    expected, got = row[sheet_key], mine[col]
                    if expected is None or got is None:
                        continue
                    if abs(Decimal(got) - expected) > Decimal("0.01"):
                        differences += 1
                        print(f"  {row['reading_date']}  {label:7} sheet={expected} software={got}")
            print(f"  {differences} difference(s) beyond 0.01")

        if args.apply:
            con.commit()
            print("\nAPPLIED and committed.")
        else:
            con.rollback()
            print("\nDRY RUN — rolled back, nothing changed. Re-run with --apply to commit.")
        return 0
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())

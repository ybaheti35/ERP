#!/usr/bin/env python3
"""
One-time import of "SATYAM GROUP INSURANCE  PORTFOLIO.xlsx" (Sheet1).

Sheet1 layout:

    A SR.NO.   B NAME      C ADDRESS   D TYPE OF INSURANCE   E SUM ASSURED
    F VEHICLE NO.         G EXPIRY DATE          H PREMIUM   I CURRENT NCB
    J COMPANY NAME        K POLICY NO.           L POLICY PDF LINK
    M (unlabelled)

Three things the sheet does that a naive read gets wrong:

* Month headings. Rows reading JANAURY / FEBRUARY / ... are layout, not
  policies, and are skipped. Month is derived from the expiry date instead.

* Continuation rows. A FIRE policy is followed by lines with no SR.NO. that
  carry only a type and a sum — BUILDING 5.75 CRORE, STOCK 10 CRORE. Those
  belong to the policy above and become coverage rows, never standalone
  policies.

* Excel date serials. Column G holds numbers like 46422. openpyxl converts
  them, and the result is asserted below to be a real date in a sane range so a
  serial can never reach Postgres as text.

The unlabelled column M carries "Aquatic Insurance" on a few rows. No header
says what that means, so it is preserved in legacy_extra and nothing is
inferred from it.

Idempotent on tenant + policy number: a policy already present is skipped
entirely, never updated, so re-running cannot duplicate and cannot overwrite an
edit made in the ERP.

    export SUPABASE_DB_URL=...
    python3 import_insurance_portfolio.py "SATYAM GROUP INSURANCE  PORTFOLIO.xlsx"
    python3 import_insurance_portfolio.py "<file>" --apply

Dry run is the default. Read the report before committing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from decimal import Decimal, InvalidOperation

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import insurance  # noqa: E402
import tenancy  # noqa: E402

MONTH_HEADINGS = {
    "JANUARY", "JANAURY", "FEBRUARY", "FEBURARY", "MARCH", "APRIL", "MAY", "JUNE",
    "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
}

# Anything outside this is not a date the sheet could plausibly mean, and is the
# signature of an unconverted Excel serial reaching us as a number.
MIN_YEAR, MAX_YEAR = 1990, 2100


def clean(value) -> str | None:
    """
    Trim only. Names and insurer spellings are left exactly as written —
    "SATYAM PLASTFAB LTD" and "Satyam Plastfab Ltd" stay distinct because they
    may be different entities, and rewriting them would alter the record.

    Numbers that Excel stored as floats are rendered without the trailing ".0",
    so policy number 63038476640000.0 lands as "63038476640000".
    """
    if value is None:
        return None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    return text or None


def as_date(value, row_no: int):
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        value = value.date()
    if isinstance(value, dt.date):
        if not (MIN_YEAR <= value.year <= MAX_YEAR):
            raise SystemExit(f"row {row_no}: implausible expiry year {value.year}")
        return value
    # A bare number here means the serial was never converted — refuse rather
    # than write 46422 into a DATE column.
    raise SystemExit(
        f"row {row_no}: expiry date came through as {value!r} "
        f"({type(value).__name__}), not a date. Excel serial left unconverted."
    )


def as_decimal(value, field: str, row_no: int):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        print(f"  ! row {row_no}: {field} {value!r} is not numeric — left blank", flush=True)
        return None


def read_workbook(path: str):
    try:
        import openpyxl
    except ImportError:
        print("openpyxl is required:  pip install openpyxl", file=sys.stderr)
        raise SystemExit(2)

    ws = openpyxl.load_workbook(path, data_only=True)["Sheet1"]
    policies: list[dict] = []
    skipped_headings, orphan_coverages = [], []

    for r in range(2, ws.max_row + 1):
        cells = [ws.cell(r, c).value for c in range(1, 14)]
        if all(v is None for v in cells):
            continue
        sr = cells[0]

        if isinstance(sr, str) and sr.strip().upper() in MONTH_HEADINGS:
            skipped_headings.append(sr.strip())
            continue

        if sr is not None and str(sr).strip():
            policies.append({
                "row": r,
                "values": {
                    "name": clean(cells[1]),
                    "address": clean(cells[2]),
                    "insurance_type": clean(cells[3]),
                    "sum_assured": clean(cells[4]),
                    "vehicle_no": clean(cells[5]),
                    "expiry_date": as_date(cells[6], r),
                    "premium": as_decimal(cells[7], "premium", r),
                    "current_ncb": as_decimal(cells[8], "current NCB", r),
                    "company_name": clean(cells[9]),
                    "policy_no": clean(cells[10]),
                    "policy_pdf_link": clean(cells[11]),
                },
                "legacy_extra": clean(cells[12]),
                "coverages": [],
            })
            continue

        # No SR.NO. but a type or a sum — a continuation line for the policy above.
        if cells[3] or cells[4]:
            if not policies:
                orphan_coverages.append(r)
                continue
            policies[-1]["coverages"].append({
                "coverage_type": clean(cells[3]),
                "sum_assured": clean(cells[4]),
            })

    return policies, skipped_headings, orphan_coverages


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("workbook")
    ap.add_argument("--apply", action="store_true", help="commit (default is a dry run)")
    ap.add_argument("--company", default=tenancy.SATYAM_COMPANY_SLUG)
    args = ap.parse_args()

    if not os.path.isfile(args.workbook):
        print(f"not found: {args.workbook}", file=sys.stderr)
        return 2

    # Checked before the workbook is parsed, so a missing connection string is
    # one readable line instead of a KeyError traceback after a page of report.
    if not os.environ.get("SUPABASE_DB_URL"):
        print(
            "SUPABASE_DB_URL is not set.\n\n"
            "  Copy it from the Render dashboard (the ERP service -> Environment)\n"
            "  and run:\n\n"
            "    export SUPABASE_DB_URL='postgresql://...'\n",
            file=sys.stderr,
        )
        return 2

    policies, headings, orphans = read_workbook(args.workbook)
    coverage_count = sum(len(p["coverages"]) for p in policies)
    names = sorted({p["values"]["name"] for p in policies if p["values"]["name"]})

    print(f"Parsed {len(policies)} policies and {coverage_count} coverage lines")
    print(f"  skipped {len(headings)} month headings: {', '.join(headings)}")
    print(f"  {len(names)} distinct names (preserved as written)")
    if orphans:
        print(f"  !! coverage lines with no policy above them, rows {orphans}")
    missing = [p["row"] for p in policies if not p["values"]["policy_no"]]
    if missing:
        print(f"  !! rows without a policy number (cannot be de-duplicated): {missing}")

    print("\nPolicies carrying a coverage breakdown:")
    for p in policies:
        if p["coverages"]:
            print(f"  row {p['row']:3} {str(p['values']['insurance_type']):10} "
                  f"{p['values']['policy_no']}")
            for c in p["coverages"]:
                print(f"       - {c['coverage_type']}: {c['sum_assured']}")

    extras = [(p["row"], p["legacy_extra"]) for p in policies if p["legacy_extra"]]
    if extras:
        print(f"\nUnlabelled column preserved in legacy_extra on {len(extras)} rows: "
              f"{sorted({e[1] for e in extras})}")

    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        insurance.ensure_schema(con)

        cur.execute("SELECT id FROM erp_companies WHERE slug = %s", (args.company,))
        found = cur.fetchone()
        if not found:
            print(f"unknown tenant slug: {args.company}", file=sys.stderr)
            return 2
        company_id = int(found["id"])

        inserted = skipped = 0
        for p in policies:
            if insurance.import_policy(cur, company_id, p["values"], p["coverages"],
                                       p["legacy_extra"]):
                inserted += 1
            else:
                skipped += 1
        print(f"\n  {inserted} policy(ies) inserted, {skipped} already present (untouched)")

        cur.execute("SELECT COUNT(*) AS n FROM insurance_name_options WHERE company_id = %s",
                    (company_id,))
        print(f"  {int(cur.fetchone()['n'])} name(s) in the dropdown")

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

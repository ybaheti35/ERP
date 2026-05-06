#!/usr/bin/env python3
"""
Local-only diagnostic: compare Production Sheet product names vs IMS Master names.

Uses SUPABASE_DB_URL from the environment (same as api_server.get_supabase_conn).

NOT imported by api_server. No HTTP endpoints.

Note: inventory_master in this codebase primarily stores product labels in item_name.
If a product_name column exists, it is preferred for IMS-side comparison; otherwise item_name is used.
"""

from __future__ import annotations

import os
import sys

import psycopg
from psycopg.rows import dict_row


def norm(s: object) -> str:
    """Lowercase, trim, collapse internal whitespace."""
    if s is None:
        return ""
    return " ".join(str(s).strip().lower().split())


def main() -> int:
    db_url = os.environ.get("SUPABASE_DB_URL")
    if not db_url:
        print("ERROR: Set SUPABASE_DB_URL in the environment.", file=sys.stderr)
        return 1

    with psycopg.connect(db_url, row_factory=dict_row) as con:
        with con.cursor() as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'inventory_master'
                      AND column_name = 'product_name'
                ) AS has_product_name_col
                """
            )
            has_pn = bool(cur.fetchone()["has_product_name_col"])

            ims_expr = (
                """COALESCE(
                  NULLIF(TRIM(COALESCE(product_name::text, '')), ''),
                  NULLIF(TRIM(COALESCE(item_name::text, '')), '')
                )"""
                if has_pn
                else "NULLIF(TRIM(COALESCE(item_name::text, '')), '')"
            )
            ims_source = (
                "COALESCE(TRIM(product_name), TRIM(item_name)) on inventory_master"
                if has_pn
                else "inventory_master.item_name"
            )

            cur.execute(
                f"""
                SELECT DISTINCT NULLIF(TRIM(COALESCE(product_name::text, '')), '') AS pname
                FROM production_sheet
                WHERE TRIM(COALESCE(product_name::text, '')) <> ''
                """
            )
            prod_rows = [r["pname"] for r in cur.fetchall() if r.get("pname")]
            prod_unique = sorted(set(prod_rows), key=lambda x: (x.lower(), x))

            cur.execute(
                f"""
                SELECT DISTINCT {ims_expr} AS ims_name
                FROM inventory_master
                WHERE {ims_expr} IS NOT NULL
                """
            )
            ims_rows = [r["ims_name"] for r in cur.fetchall() if r.get("ims_name")]
            ims_unique = sorted(set(ims_rows), key=lambda x: (x.lower(), x))

    prod_set = set(prod_unique)
    ims_set = set(ims_unique)

    exact_matches = sorted(prod_set & ims_set, key=lambda x: (x.lower(), x))
    missing_exact = sorted(prod_set - ims_set, key=lambda x: (x.lower(), x))

    ims_by_norm: dict[str, list[str]] = {}
    for i in ims_unique:
        ims_by_norm.setdefault(norm(i), []).append(i)

    ims_norm_keys = set(ims_by_norm.keys())

    normalized_matched_products = [p for p in prod_unique if norm(p) in ims_norm_keys]
    normalized_missing_products = sorted(
        [p for p in prod_unique if norm(p) not in ims_norm_keys],
        key=lambda x: (x.lower(), x),
    )
    normalized_match_count = len(normalized_matched_products)
    normalized_missing_count = len(normalized_missing_products)

    likely_matches: list[tuple[str, str, str]] = []
    for p in prod_unique:
        if p in ims_set:
            continue
        k = norm(p)
        if k and k in ims_by_norm:
            ims_repr = ims_by_norm[k][0]
            likely_matches.append((p, ims_repr, k))

    likely_matches.sort(key=lambda t: (t[2], t[0].lower()))

    print("=== Production Sheet vs IMS Master (local diagnostic) ===\n")
    print(f"IMS name column used: {ims_source}\n")

    print(f"Total unique Production Sheet products: {len(prod_unique)}")
    print(f"Total unique IMS Master products:       {len(ims_unique)}")
    print(f"Exact string matches:                   {len(exact_matches)}")
    print(f"Missing from IMS (exact):               {len(missing_exact)}")
    print()
    print(f"Normalized match count (production distinct names with IMS hit): {normalized_match_count}")
    print(f"Normalized missing count (production distinct names, no IMS hit): {normalized_missing_count}")
    print()

    print("--- Exact matched product names ---")
    for x in exact_matches:
        print(x)
    print()

    print("--- Production Sheet names missing from IMS (exact) ---")
    for x in missing_exact:
        print(x)
    print()

    print("--- Likely matches (exact failed, normalized matched) ---")
    for prod_name, ims_name, nk in likely_matches:
        print(f"  production: {prod_name!r}  ->  ims: {ims_name!r}  (normalized: {nk!r})")

    print()
    print("--- Production Sheet names still missing after normalization ---")
    for x in normalized_missing_products:
        print(x)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

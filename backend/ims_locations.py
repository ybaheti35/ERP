"""
ims_locations.py
================
Store / WIP location support for IMS.

- Idempotent schema migration for location + bag + transfer link columns
- Location-aware stock helpers
- Future permission constant hooks (not assigned to non-manager roles yet)

Existing historical stock defaults to location = store.
Invoice → IMS In approvals remain Store receipts.
"""

from __future__ import annotations

import os
from typing import Any, Optional

import psycopg
from psycopg.rows import dict_row

import schema_once

LOC_STORE = "store"
LOC_WIP = "wip"
VALID_LOCATIONS = frozenset({LOC_STORE, LOC_WIP})

# Transaction type tags on inventory_in / inventory_out (nullable / optional).
TXN_RECEIPT = "receipt"
TXN_DISPATCH = "dispatch"
TXN_TRANSFER_OUT = "transfer_out"
TXN_TRANSFER_IN = "transfer_in"
TXN_PRODUCTION = "production_consumption"
TXN_PRODUCTION_OUTPUT = "production_output"
TXN_RETURN = "return"
TXN_ADJUSTMENT = "adjustment"

# Future fine-grained location permissions (hooks only — not assigned yet).
FUTURE_LOCATION_PERMISSIONS = frozenset(
    {
        "view_store",
        "view_wip",
        "create_wip_request",
        "dispatch_store_transfer",
        "receive_wip_transfer",
        "dispatch_wip_return",
        "receive_store_return",
        "manual_wip_in",
        "manual_wip_out",
        "resolve_transfer_discrepancy",
    }
)

# Future production / formulation link placeholders on transfer lines & out rows.
# production_ref_type examples (later): formulation | production_sheet | job_card | batch
# production_ref_id: external id as text


def _get_conn():
    import tenancy
    return tenancy.get_conn()


def normalize_location(raw: Any, default: str = LOC_STORE) -> str:
    if raw is None or str(raw).strip() == "":
        return default
    loc = str(raw).strip().lower()
    if loc in ("store", "stores", "main"):
        return LOC_STORE
    if loc in ("wip", "work_in_progress", "work-in-progress"):
        return LOC_WIP
    if loc in VALID_LOCATIONS:
        return loc
    return default


@schema_once.once_per_process
def ensure_location_schema(con=None) -> None:
    """Idempotent migrations for location-aware IMS transactions + transfers."""
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        # ── inventory_in ──────────────────────────────────────────────
        for stmt in (
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS location TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS transfer_id BIGINT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS transfer_line_id BIGINT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS transfer_direction TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS bag_count DOUBLE PRECISION",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS kg_per_bag DOUBLE PRECISION",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS txn_type TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS production_ref_type TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS production_ref_id TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS notes TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS output_product TEXT",
            "ALTER TABLE inventory_in ADD COLUMN IF NOT EXISTS indent_no TEXT",
        ):
            cur.execute(stmt)
        cur.execute(
            """
            UPDATE inventory_in
            SET location = %s
            WHERE location IS NULL OR TRIM(location) = ''
            """,
            (LOC_STORE,),
        )
        cur.execute(
            """
            UPDATE inventory_in
            SET txn_type = COALESCE(NULLIF(TRIM(txn_type), ''), %s)
            WHERE txn_type IS NULL OR TRIM(txn_type) = ''
            """,
            (TXN_RECEIPT,),
        )

        # ── inventory_out ─────────────────────────────────────────────
        for stmt in (
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS location TEXT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS transfer_id BIGINT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS transfer_line_id BIGINT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS transfer_direction TEXT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS bag_count DOUBLE PRECISION",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS kg_per_bag DOUBLE PRECISION",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS txn_type TEXT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS production_ref_type TEXT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS production_ref_id TEXT",
            "ALTER TABLE inventory_out ADD COLUMN IF NOT EXISTS notes TEXT",
        ):
            cur.execute(stmt)
        cur.execute(
            """
            UPDATE inventory_out
            SET location = %s
            WHERE location IS NULL OR TRIM(location) = ''
            """,
            (LOC_STORE,),
        )
        cur.execute(
            """
            UPDATE inventory_out
            SET txn_type = COALESCE(NULLIF(TRIM(txn_type), ''), %s)
            WHERE txn_type IS NULL OR TRIM(txn_type) = ''
            """,
            (TXN_DISPATCH,),
        )

        # ── Transfer header + lines ───────────────────────────────────
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS ims_transfers (
                id                    BIGSERIAL PRIMARY KEY,
                direction             TEXT NOT NULL,
                status                TEXT NOT NULL DEFAULT 'requested',
                notes                 TEXT,
                requested_by          TEXT,
                dispatched_by         TEXT,
                received_by           TEXT,
                cancelled_by          TEXT,
                cancel_reason         TEXT,
                discrepancy           BOOLEAN NOT NULL DEFAULT FALSE,
                discrepancy_resolved  BOOLEAN NOT NULL DEFAULT FALSE,
                discrepancy_note      TEXT,
                discrepancy_resolved_by TEXT,
                requested_at          TIMESTAMPTZ,
                dispatched_at         TIMESTAMPTZ,
                received_at           TIMESTAMPTZ,
                cancelled_at          TIMESTAMPTZ,
                created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT ims_transfers_direction_chk
                    CHECK (direction IN ('store_to_wip', 'wip_to_store')),
                CONSTRAINT ims_transfers_status_chk
                    CHECK (status IN (
                        'requested', 'dispatched', 'received',
                        'cancelled', 'discrepancy'
                    ))
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS ims_transfer_lines (
                id                    BIGSERIAL PRIMARY KEY,
                transfer_id           BIGINT NOT NULL
                    REFERENCES ims_transfers(id) ON DELETE CASCADE,
                sort_order            INTEGER NOT NULL DEFAULT 0,
                master_id             INTEGER,
                product_name          TEXT NOT NULL,
                requested_qty         DOUBLE PRECISION,
                bag_count             DOUBLE PRECISION,
                kg_per_bag            DOUBLE PRECISION,
                dispatched_qty        DOUBLE PRECISION,
                dispatched_bag_count  DOUBLE PRECISION,
                dispatched_kg_per_bag DOUBLE PRECISION,
                received_qty          DOUBLE PRECISION,
                received_bag_count    DOUBLE PRECISION,
                received_kg_per_bag   DOUBLE PRECISION,
                notes                 TEXT,
                store_out_id          INTEGER,
                wip_in_id             INTEGER,
                wip_out_id            INTEGER,
                store_in_id           INTEGER,
                -- Future production / formulation / batch link (nullable).
                production_ref_type   TEXT,
                production_ref_id     TEXT,
                created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ims_transfers_direction_status_idx "
            "ON ims_transfers (direction, status)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ims_transfer_lines_transfer_id_idx "
            "ON ims_transfer_lines (transfer_id)"
        )
        for stmt in (
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS output_product TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS indent_no TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS requested_date TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS shift TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS source TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS reject_reason TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS rejected_by TEXT",
            "ALTER TABLE ims_transfers ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ",
        ):
            cur.execute(stmt)
        cur.execute(
            "ALTER TABLE ims_transfers DROP CONSTRAINT IF EXISTS ims_transfers_status_chk"
        )
        cur.execute(
            """
            ALTER TABLE ims_transfers ADD CONSTRAINT ims_transfers_status_chk
                CHECK (status IN (
                    'requested', 'dispatched', 'received',
                    'cancelled', 'discrepancy', 'rejected'
                ))
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS inventory_in_location_idx "
            "ON inventory_in (location)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS inventory_out_location_idx "
            "ON inventory_out (location)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS inventory_in_transfer_id_idx "
            "ON inventory_in (transfer_id)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS inventory_out_transfer_id_idx "
            "ON inventory_out (transfer_id)"
        )

        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


def location_stock_sql_fragments():
    """
    Return SQL snippets for store / wip / total quantity joins.

    Opening stock is attributed entirely to Store (historical default).
    """
    store_in = f"""
        LEFT JOIN (
            SELECT product_name, SUM(qty) AS total_in
            FROM inventory_in
            WHERE import_run_id = (
                SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            )
              AND COALESCE(NULLIF(TRIM(location), ''), '{LOC_STORE}') = '{LOC_STORE}'
            GROUP BY product_name
        ) store_in ON store_in.product_name = m.item_name
    """
    store_out = f"""
        LEFT JOIN (
            SELECT product_name, SUM(dispatch_qty) AS total_out
            FROM inventory_out
            WHERE import_run_id = (
                SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            )
              AND COALESCE(NULLIF(TRIM(location), ''), '{LOC_STORE}') = '{LOC_STORE}'
            GROUP BY product_name
        ) store_out ON store_out.product_name = m.item_name
    """
    wip_in = f"""
        LEFT JOIN (
            SELECT product_name, SUM(qty) AS total_in
            FROM inventory_in
            WHERE import_run_id = (
                SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            )
              AND COALESCE(NULLIF(TRIM(location), ''), '{LOC_STORE}') = '{LOC_WIP}'
            GROUP BY product_name
        ) wip_in ON wip_in.product_name = m.item_name
    """
    wip_out = f"""
        LEFT JOIN (
            SELECT product_name, SUM(dispatch_qty) AS total_out
            FROM inventory_out
            WHERE import_run_id = (
                SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            )
              AND COALESCE(NULLIF(TRIM(location), ''), '{LOC_STORE}') = '{LOC_WIP}'
            GROUP BY product_name
        ) wip_out ON wip_out.product_name = m.item_name
    """
    store_qty_expr = """
        COALESCE(o.opening_stock, 0)
        + COALESCE(store_in.total_in, 0)
        - COALESCE(store_out.total_out, 0)
    """
    wip_qty_expr = """
        COALESCE(wip_in.total_in, 0)
        - COALESCE(wip_out.total_out, 0)
    """
    total_qty_expr = f"({store_qty_expr}) + ({wip_qty_expr})"
    return {
        "store_in": store_in,
        "store_out": store_out,
        "wip_in": wip_in,
        "wip_out": wip_out,
        "store_qty_expr": store_qty_expr,
        "wip_qty_expr": wip_qty_expr,
        "total_qty_expr": total_qty_expr,
    }


def get_location_stock(cur, product_name: str, location: str = LOC_STORE) -> float:
    """Current stock for one product at one location."""
    loc = normalize_location(location)
    product = (product_name or "").strip()
    if not product:
        return 0.0

    if loc == LOC_STORE:
        cur.execute(
            """
            SELECT
                COALESCE((
                    SELECT opening_stock FROM inventory_opening_stock
                    WHERE item_name = %s LIMIT 1
                ), 0)
                + COALESCE((
                    SELECT SUM(qty) FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                      AND product_name = %s
                      AND COALESCE(NULLIF(TRIM(location), ''), %s) = %s
                ), 0)
                - COALESCE((
                    SELECT SUM(dispatch_qty) FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                      AND product_name = %s
                      AND COALESCE(NULLIF(TRIM(location), ''), %s) = %s
                ), 0) AS stock
            """,
            (product, product, LOC_STORE, LOC_STORE, product, LOC_STORE, LOC_STORE),
        )
    else:
        cur.execute(
            """
            SELECT
                COALESCE((
                    SELECT SUM(qty) FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                      AND product_name = %s
                      AND COALESCE(NULLIF(TRIM(location), ''), %s) = %s
                ), 0)
                - COALESCE((
                    SELECT SUM(dispatch_qty) FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                      AND product_name = %s
                      AND COALESCE(NULLIF(TRIM(location), ''), %s) = %s
                ), 0) AS stock
            """,
            (product, LOC_STORE, LOC_WIP, product, LOC_STORE, LOC_WIP),
        )
    row = cur.fetchone()
    return float(row["stock"] or 0) if row else 0.0


def can_use_location_action(role: Optional[str], action: str) -> bool:
    """
    Hook for future location permissions.
    Managers always allowed; other roles currently allowed for compatibility
    except actions explicitly reserved for managers in FUTURE_MANAGER_ONLY.
    """
    from permissions import normalize_role, ROLE_MANAGER, ROLE_PRODUCTION_MANAGER, ROLE_INVENTORY

    normalized = normalize_role(role)
    if normalized == ROLE_MANAGER:
        return True
    # Inventory keeps full Store+WIP functionality (unlike Production Manager,
    # which is WIP-only) — grant it every reserved action below, matching
    # manager-level operational access to Transfers/In/Out.
    if normalized == ROLE_INVENTORY:
        return True
    # Production Manager is allocated WIP In/Out specifically (allowed here), but
    # not the broader Store/transfer actions below (still manager-only for them).
    if normalized == ROLE_PRODUCTION_MANAGER and action in ("manual_wip_in", "manual_wip_out"):
        return True
    # Until roles are allocated, non-managers keep existing page access but
    # reserved WIP/transfer actions stay manager-only.
    manager_only = {
        "manual_wip_in",
        "manual_wip_out",
        "resolve_transfer_discrepancy",
        "receive_store_return",
        "dispatch_store_transfer",
        "receive_wip_transfer",
        "dispatch_wip_return",
        "create_wip_request",
    }
    if action in manager_only:
        return False
    return True

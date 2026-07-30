"""
tenancy.py
==========
Multi-tenant (company) isolation for Satyam ERP.

- erp_companies holds tenants (Satyam + ForgeOS Demo)
- company_id on users and client-owned tables; existing rows → Satyam
- Request-scoped ContextVar + Postgres GUC app.company_id from Bearer session
- FORCE ROW LEVEL SECURITY so even the table owner cannot cross tenants
- Admin/seed scripts may set app.tenant_bypass=1
- Never trust a company_id from the frontend
"""

from __future__ import annotations

import os
from contextvars import ContextVar
from typing import Optional

import psycopg
from psycopg.rows import dict_row

SATYAM_COMPANY_SLUG = "satyam"
SATYAM_COMPANY_NAME = "Satyam Plastfab"

DEMO_COMPANY_SLUG = "forgeos-demo"
DEMO_COMPANY_NAME = "Forge OS Demo"

# SQL predicate fragment (no leading AND) — defense in depth alongside RLS.
TENANT_PRED = "company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
TENANT_PRED_H = "h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"

_REQUEST_COMPANY_ID: ContextVar[Optional[int]] = ContextVar(
    "erp_request_company_id", default=None
)

# Tables that own a company_id column (not erp_users — login must stay global).
TENANT_TABLES = (
    "import_runs",
    "inventory_stock",
    "inventory_master",
    "inventory_in",
    "inventory_out",
    "inventory_opening_stock",
    "inventory_rm",
    "inventory_dropdown_values",
    "ims_summary",
    "ims_product_wise_breakdown",
    "ims_transfers",
    "po_headers",
    "po_documents",
    "po_approval_history",
    "customer_pi_uploads",
    "customer_pi_upload_history",
    "po_ship_to_details",
    "po_supplier_details",
    "invoice_headers",
    "invoice_documents",
    "invoice_in_suggestions",
    "production_wip_suggestions",
    "zone_placements",
    "pallet_records",
    "production_pi_details",
    "production_sheet",
    "production_job_cards",
)

# Child tables scoped via parent FK (no company_id column required).
CHILD_RLS = (
    (
        "po_line_items",
        "EXISTS (SELECT 1 FROM po_headers p WHERE p.id = po_line_items.po_id "
        "AND erp_tenant_ok(p.company_id))",
    ),
    (
        "customer_pi_upload_lines",
        "EXISTS (SELECT 1 FROM customer_pi_uploads p WHERE p.id = customer_pi_upload_lines.upload_id "
        "AND erp_tenant_ok(p.company_id))",
    ),
    (
        "invoice_line_items",
        "EXISTS (SELECT 1 FROM invoice_headers i WHERE i.id = invoice_line_items.invoice_id "
        "AND erp_tenant_ok(i.company_id))",
    ),
    (
        "ims_transfer_lines",
        "EXISTS (SELECT 1 FROM ims_transfers t WHERE t.id = ims_transfer_lines.transfer_id "
        "AND erp_tenant_ok(t.company_id))",
    ),
    (
        "production_job_card_items",
        "EXISTS (SELECT 1 FROM production_job_cards j WHERE j.id = production_job_card_items.job_card_id "
        "AND erp_tenant_ok(j.company_id))",
    ),
    (
        "production_job_card_entries",
        "EXISTS (SELECT 1 FROM production_job_cards j WHERE j.id = production_job_card_entries.job_card_id "
        "AND erp_tenant_ok(j.company_id))",
    ),
    (
        "production_job_card_entry_machines",
        "EXISTS ("
        "SELECT 1 FROM production_job_card_entries e "
        "JOIN production_job_cards j ON j.id = e.job_card_id "
        "WHERE e.id = production_job_card_entry_machines.entry_id "
        "AND erp_tenant_ok(j.company_id))",
    ),
    (
        "production_job_card_entry_machine_rms",
        "EXISTS ("
        "SELECT 1 FROM production_job_card_entry_machines m "
        "JOIN production_job_card_entries e ON e.id = m.entry_id "
        "JOIN production_job_cards j ON j.id = e.job_card_id "
        "WHERE m.id = production_job_card_entry_machine_rms.machine_line_id "
        "AND erp_tenant_ok(j.company_id))",
    ),
)


TENANT_DB_ROLE = "erp_tenant_app"  # reserved; Supabase postgres BYPASSRLS ignores RLS


def _raw_conn():
    # prepare_threshold=None avoids DuplicatePreparedStatement via Supabase PgBouncer.
    return psycopg.connect(
        os.environ["SUPABASE_DB_URL"],
        row_factory=dict_row,
        prepare_threshold=None,
    )


def get_conn():
    """App DB connection with request tenant GUC (INSERT triggers + TENANT_PRED).

    Supabase's postgres role has BYPASSRLS, so RLS alone cannot isolate.
    Query paths must use TENANT_PRED / require_tenant_company_id().
    """
    con = _raw_conn()
    apply_tenant_guc(con)
    return con


def get_tenant_conn(company_id: int):
    """Connection with GUC fixed to a tenant (seed / demo tools)."""
    con = _raw_conn()
    cur = con.cursor()
    cur.execute("SELECT set_config('app.tenant_bypass', '', false)")
    cur.execute(
        "SELECT set_config('app.company_id', %s, false)",
        (str(int(company_id)),),
    )
    return con


def require_tenant_company_id() -> int:
    cid = get_request_company_id()
    if not cid:
        raise PermissionError("Missing tenant context")
    return int(cid)


def set_request_company_id(company_id: Optional[int]) -> None:
    try:
        _REQUEST_COMPANY_ID.set(int(company_id) if company_id is not None else None)
    except (TypeError, ValueError):
        _REQUEST_COMPANY_ID.set(None)


def clear_request_company_id() -> None:
    _REQUEST_COMPANY_ID.set(None)


def get_request_company_id() -> Optional[int]:
    return _REQUEST_COMPANY_ID.get()


def apply_tenant_guc(con) -> None:
    """Always set both GUCs so pooled sessions cannot leak prior bypass/company."""
    cid = _REQUEST_COMPANY_ID.get()
    cur = con.cursor()
    if cid:
        cur.execute("SELECT set_config('app.tenant_bypass', '', false)")
        cur.execute(
            "SELECT set_config('app.company_id', %s, false)",
            (str(int(cid)),),
        )
    else:
        cur.execute("SELECT set_config('app.company_id', '', false)")
        cur.execute("SELECT set_config('app.tenant_bypass', '1', false)")


def enable_tenant_bypass(con) -> None:
    cur = con.cursor()
    cur.execute("SELECT set_config('app.tenant_bypass', '1', false)")


def disable_tenant_bypass(con) -> None:
    cur = con.cursor()
    cur.execute("SELECT set_config('app.tenant_bypass', '', false)")


def _table_exists(cur, table: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM information_schema.tables
         WHERE table_schema = 'public' AND table_name = %s LIMIT 1
        """,
        (table,),
    )
    return bool(cur.fetchone())


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
         LIMIT 1
        """,
        (table, column),
    )
    return bool(cur.fetchone())


def ensure_tenant_schema(con=None) -> dict:
    own = con is None
    if own:
        con = _raw_conn()
    cur = con.cursor()
    try:
        enable_tenant_bypass(con)

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS erp_companies (
                id           BIGSERIAL PRIMARY KEY,
                slug         TEXT NOT NULL UNIQUE,
                name         TEXT NOT NULL,
                is_demo      BOOLEAN NOT NULL DEFAULT FALSE,
                is_active    BOOLEAN NOT NULL DEFAULT TRUE,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            INSERT INTO erp_companies (slug, name, is_demo)
            SELECT %s, %s, FALSE
            WHERE NOT EXISTS (SELECT 1 FROM erp_companies WHERE slug = %s)
            """,
            (SATYAM_COMPANY_SLUG, SATYAM_COMPANY_NAME, SATYAM_COMPANY_SLUG),
        )
        cur.execute(
            """
            UPDATE erp_companies
               SET name = %s, updated_at = NOW()
             WHERE slug = %s AND name IS DISTINCT FROM %s
            """,
            (DEMO_COMPANY_NAME, DEMO_COMPANY_SLUG, DEMO_COMPANY_NAME),
        )
        cur.execute(
            """
            INSERT INTO erp_companies (slug, name, is_demo)
            SELECT %s, %s, TRUE
            WHERE NOT EXISTS (SELECT 1 FROM erp_companies WHERE slug = %s)
            """,
            (DEMO_COMPANY_SLUG, DEMO_COMPANY_NAME, DEMO_COMPANY_SLUG),
        )
        cur.execute(
            "SELECT id, slug FROM erp_companies WHERE slug IN (%s, %s)",
            (SATYAM_COMPANY_SLUG, DEMO_COMPANY_SLUG),
        )
        by_slug = {r["slug"]: int(r["id"]) for r in cur.fetchall()}
        satyam_id = by_slug[SATYAM_COMPANY_SLUG]
        demo_id = by_slug[DEMO_COMPANY_SLUG]

        # Fast path: schema already applied (column + policy present).
        cur.execute(
            """
            SELECT 1
              FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename = 'po_headers'
               AND policyname = 'po_headers_tenant_isolation'
             LIMIT 1
            """
        )
        already = bool(cur.fetchone())
        cur.execute(
            """
            SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='po_headers'
               AND column_name='company_id'
             LIMIT 1
            """
        )
        has_col = bool(cur.fetchone())
        if already and has_col:
            cur.execute("SELECT 1 FROM erp_users WHERE company_id IS NULL LIMIT 1")
            if cur.fetchone():
                cur.execute(
                    "UPDATE erp_users SET company_id = %s WHERE company_id IS NULL",
                    (satyam_id,),
                )
            if own:
                con.commit()
            print(f"[tenancy] schema ok (cached) satyam_id={satyam_id} demo_id={demo_id}", flush=True)
            return {"satyam_id": satyam_id, "demo_id": demo_id}

        cur.execute(
            """
            CREATE OR REPLACE FUNCTION erp_tenant_ok(row_company_id BIGINT)
            RETURNS boolean
            LANGUAGE plpgsql
            STABLE
            AS $fn$
            BEGIN
              IF current_setting('app.tenant_bypass', true) = '1' THEN
                RETURN TRUE;
              END IF;
              RETURN row_company_id IS NOT DISTINCT FROM
                     NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT;
            END;
            $fn$
            """
        )
        cur.execute(
            """
            CREATE OR REPLACE FUNCTION erp_bi_set_company_id()
            RETURNS trigger AS $fn$
            BEGIN
              IF NEW.company_id IS NULL THEN
                BEGIN
                  NEW.company_id := NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT;
                EXCEPTION WHEN OTHERS THEN
                  NEW.company_id := NULL;
                END;
              END IF;
              RETURN NEW;
            END;
            $fn$ LANGUAGE plpgsql
            """
        )

        cur.execute("ALTER TABLE erp_users ADD COLUMN IF NOT EXISTS company_id BIGINT")
        cur.execute("SELECT 1 FROM erp_users WHERE company_id IS NULL LIMIT 1")
        if cur.fetchone():
            cur.execute(
                "UPDATE erp_users SET company_id = %s WHERE company_id IS NULL",
                (satyam_id,),
            )

        for table in TENANT_TABLES:
            if not _table_exists(cur, table):
                continue
            cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS company_id BIGINT")
            cur.execute(
                f"SELECT 1 FROM {table} WHERE company_id IS NULL LIMIT 1"
            )
            if cur.fetchone():
                cur.execute(
                    f"UPDATE {table} SET company_id = %s WHERE company_id IS NULL",
                    (satyam_id,),
                )
            trig = f"trg_{table}_company_id"
            cur.execute(f"DROP TRIGGER IF EXISTS {trig} ON {table}")
            cur.execute(
                f"""
                CREATE TRIGGER {trig}
                BEFORE INSERT ON {table}
                FOR EACH ROW EXECUTE FUNCTION erp_bi_set_company_id()
                """
            )
            # FORCE so postgres role (typical Supabase owner) cannot bypass.
            cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            pol = f"{table}_tenant_isolation"
            cur.execute(f"DROP POLICY IF EXISTS {pol} ON {table}")
            cur.execute(
                f"""
                CREATE POLICY {pol} ON {table}
                FOR ALL
                USING (erp_tenant_ok(company_id))
                WITH CHECK (erp_tenant_ok(company_id))
                """
            )

        for table, using_sql in CHILD_RLS:
            if not _table_exists(cur, table):
                continue
            cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            pol = f"{table}_tenant_isolation"
            cur.execute(f"DROP POLICY IF EXISTS {pol} ON {table}")
            cur.execute(
                f"""
                CREATE POLICY {pol} ON {table}
                FOR ALL
                USING ({using_sql})
                WITH CHECK ({using_sql})
                """
            )

        if _table_exists(cur, "po_headers"):
            try:
                cur.execute(
                    "ALTER TABLE po_headers DROP CONSTRAINT IF EXISTS po_headers_voucher_no_uq"
                )
            except Exception:
                pass
            try:
                cur.execute("DROP INDEX IF EXISTS po_headers_voucher_no_uq")
            except Exception:
                pass
            try:
                cur.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS po_headers_company_voucher_uq
                        ON po_headers (company_id, voucher_no)
                    """
                )
            except Exception as exc:
                print(f"[tenancy] voucher unique index: {exc}", flush=True)

        if own:
            con.commit()
        print(f"[tenancy] schema ok satyam_id={satyam_id} demo_id={demo_id}", flush=True)
        return {"satyam_id": satyam_id, "demo_id": demo_id}
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            try:
                disable_tenant_bypass(con)
            except Exception:
                pass
            con.close()


def get_company_by_slug(slug: str, con=None) -> Optional[dict]:
    own = con is None
    if own:
        con = _raw_conn()
    try:
        enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            "SELECT id, slug, name, is_demo, is_active FROM erp_companies WHERE slug = %s",
            (slug,),
        )
        return cur.fetchone()
    finally:
        if own:
            con.close()


def get_company_by_id(company_id: int, con=None) -> Optional[dict]:
    own = con is None
    if own:
        con = _raw_conn()
    try:
        enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            "SELECT id, slug, name, is_demo, is_active FROM erp_companies WHERE id = %s",
            (int(company_id),),
        )
        return cur.fetchone()
    finally:
        if own:
            con.close()


def session_company_id(session_user: Optional[dict]) -> Optional[int]:
    if not session_user:
        return None
    try:
        return int(session_user["company_id"]) if session_user.get("company_id") is not None else None
    except (TypeError, ValueError):
        return None


def session_is_demo(session_user: Optional[dict]) -> bool:
    return bool(session_user and session_user.get("is_demo"))


def require_company_id(session_user: Optional[dict]) -> int:
    cid = session_company_id(session_user)
    if not cid:
        raise PermissionError("Not authenticated or missing tenant")
    return cid


def bind_session_tenant(session_user: Optional[dict]) -> None:
    """Derive tenant from Bearer session only — never from request body/query."""
    set_request_company_id(session_company_id(session_user))


def enrich_session_user(row: dict) -> dict:
    company_id = row.get("company_id")
    company = get_company_by_id(int(company_id)) if company_id else None
    return {
        "user_id": row.get("id") or row.get("user_id"),
        "username": row.get("username"),
        "full_name": row.get("full_name"),
        "role": row.get("role"),
        "company_id": int(company_id) if company_id else None,
        "company_slug": (company or {}).get("slug"),
        "company_name": (company or {}).get("name"),
        "is_demo": bool((company or {}).get("is_demo")),
    }


def assert_row_company(row: Optional[dict], company_id: int, *, label: str = "Record"):
    if not row:
        raise LookupError(f"{label} not found")
    rid = row.get("company_id")
    if rid is None or int(rid) != int(company_id):
        raise LookupError(f"{label} not found")


def block_demo_external_action(session_user: Optional[dict], action: str = "external action"):
    if session_is_demo(session_user):
        raise PermissionError(
            f"Demo environment — {action} is simulated and not sent externally."
        )


def delete_demo_tenant_data(con=None) -> int:
    """Delete only ForgeOS demo operational rows. Preserves demo company + demo user."""
    own = con is None
    if own:
        con = _raw_conn()
    cur = con.cursor()
    deleted = 0
    try:
        enable_tenant_bypass(con)
        cur.execute(
            "SELECT id FROM erp_companies WHERE slug = %s",
            (DEMO_COMPANY_SLUG,),
        )
        row = cur.fetchone()
        if not row:
            return 0
        demo_id = int(row["id"])
        ordered = [
            "production_wip_suggestions",
            "production_job_card_entry_machine_rms",
            "production_job_card_entry_machines",
            "production_job_card_entries",
            "production_job_card_items",
            "production_job_cards",
            "production_sheet",
            "production_pi_details",
            "ims_transfer_lines",
            "ims_transfers",
            "invoice_in_suggestions",
            "invoice_line_items",
            "invoice_headers",
            "invoice_documents",
            "customer_pi_upload_history",
            "customer_pi_upload_lines",
            "customer_pi_uploads",
            "po_approval_history",
            "po_line_items",
            "po_headers",
            "po_documents",
            "po_supplier_details",
            "po_ship_to_details",
            "zone_placements",
            "pallet_records",
            "ims_product_wise_breakdown",
            "ims_summary",
            "inventory_in",
            "inventory_out",
            "inventory_stock",
            "inventory_master",
            "inventory_opening_stock",
            "inventory_rm",
            "inventory_dropdown_values",
            "import_runs",
        ]
        for table in ordered:
            if not _table_exists(cur, table):
                continue
            if _column_exists(cur, table, "company_id"):
                cur.execute(f"DELETE FROM {table} WHERE company_id = %s", (demo_id,))
                deleted += cur.rowcount or 0
            elif table == "po_line_items":
                cur.execute(
                    "DELETE FROM po_line_items WHERE po_id IN "
                    "(SELECT id FROM po_headers WHERE company_id=%s)",
                    (demo_id,),
                )
                deleted += cur.rowcount or 0
            elif table == "invoice_line_items":
                cur.execute(
                    "DELETE FROM invoice_line_items WHERE invoice_id IN "
                    "(SELECT id FROM invoice_headers WHERE company_id=%s)",
                    (demo_id,),
                )
                deleted += cur.rowcount or 0
            elif table == "ims_transfer_lines":
                cur.execute(
                    "DELETE FROM ims_transfer_lines WHERE transfer_id IN "
                    "(SELECT id FROM ims_transfers WHERE company_id=%s)",
                    (demo_id,),
                )
                deleted += cur.rowcount or 0
            elif table.startswith("production_job_card_") and table != "production_job_cards":
                parent_col = "job_card_id"
                if table == "production_job_card_entry_machine_rms":
                    cur.execute(
                        """
                        DELETE FROM production_job_card_entry_machine_rms
                        WHERE machine_line_id IN (
                          SELECT m.id FROM production_job_card_entry_machines m
                          JOIN production_job_card_entries e ON e.id = m.entry_id
                          JOIN production_job_cards j ON j.id = e.job_card_id
                          WHERE j.company_id = %s
                        )
                        """,
                        (demo_id,),
                    )
                elif table == "production_job_card_entry_machines":
                    cur.execute(
                        f"""
                        DELETE FROM {table} WHERE entry_id IN (
                          SELECT e.id FROM production_job_card_entries e
                          JOIN production_job_cards j ON j.id = e.job_card_id
                          WHERE j.company_id = %s
                        )
                        """,
                        (demo_id,),
                    )
                else:
                    cur.execute(
                        f"DELETE FROM {table} WHERE {parent_col} IN "
                        f"(SELECT id FROM production_job_cards WHERE company_id=%s)",
                        (demo_id,),
                    )
                deleted += cur.rowcount or 0
        if own:
            con.commit()
        return deleted
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()

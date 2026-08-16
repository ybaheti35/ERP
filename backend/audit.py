"""
audit.py
========
Who did it, and can we get it back.

On 14 August 2026 two signed-in people spent an hour clicking Delete and took
out 283 purchase orders, 136 electricity readings, 77 export entries, 28 PI
uploads and 16 invoices. The database recorded the loss perfectly and recorded
nothing at all about who caused it: delete_po() wrote no audit row, erp_users
had no last_login, sessions lived in a dict in memory, and behind Render's proxy
every request logs as 127.0.0.1. This module closes both holes.

TWO TABLES

  deleted_records — every deleted row, archived whole before it goes, together
                    with its children, the person who did it and where from.
                    Restorable.
  login_events    — every sign-in attempt, successful or not, with the username
                    as typed. Three failed attempts followed by a success is
                    the exact pattern that preceded the incident and nothing
                    recorded it.

WHY ARCHIVE-AND-DELETE RATHER THAN A deleted_at COLUMN

A `deleted_at` flag is the textbook answer and it is the wrong one here:

  * 69 DELETE statements live across 25 modules, and the reads that would each
    need a new `AND deleted_at IS NULL` number in the hundreds across an
    8,600-line api_server. One missed filter and deleted rows quietly reappear
    inside a total on a report — a worse failure than the one being fixed.
  * po_headers carries a unique index on (company_id, voucher_no). A
    soft-deleted PO keeps occupying its voucher number, so re-issuing
    SD/PO/26-27/0003 after deleting it would fail. Every natural key in the
    system has the same problem.
  * Foreign keys still point at soft-deleted parents, so children need the same
    filter, transitively, forever.
  * Every RLS policy would need rewriting.

Capturing the row to JSONB and then deleting it for real keeps all of that
intact: reads are untouched, constraints behave, referential integrity holds,
and nothing is lost. to_jsonb() and jsonb_populate_record() are exact inverses
over a table's own row type, so a restore reconstructs the row with its original
types — dates as dates, numerics as numerics — not a string approximation.

STRICT BY DEFAULT
capture() raises if it cannot archive. A delete that cannot be recorded should
not happen; that is the entire point. AUDIT_STRICT=0 downgrades it to a warning
if this ever needs to be bypassed in a hurry.
"""

from __future__ import annotations

import json
import os
import re
from contextvars import ContextVar
from typing import Any, Iterable, Optional

import schema_once
import tenancy

# ── Request-scoped actor ──────────────────────────────────────────────────
# Set once per request in permissions._bind_tenant, alongside the tenant. A
# ContextVar rather than a parameter because the alternative is threading an
# `actor` argument through 25 modules and ~40 function signatures, and any one
# of them forgotten is an unattributed deletion — the failure being fixed.
# Same reasoning, and the same mechanism, as tenancy._REQUEST_COMPANY_ID.
_REQUEST_ACTOR: ContextVar[Optional[dict]] = ContextVar("erp_request_actor", default=None)
_REQUEST_META: ContextVar[dict] = ContextVar("erp_request_meta", default={})


def set_request_actor(user: Optional[dict], meta: Optional[dict] = None) -> None:
    _REQUEST_ACTOR.set(user or None)
    _REQUEST_META.set(meta or {})


def get_request_actor() -> Optional[dict]:
    return _REQUEST_ACTOR.get()


def get_request_meta() -> dict:
    return _REQUEST_META.get() or {}


def client_ip(handler) -> Optional[str]:
    """
    The caller's real address.

    handler.client_address is Render's internal router on every single request,
    which is why the incident log shows 127.0.0.1 for all 540 deletions and the
    IP was worthless. The forwarded header is the only place the real client
    appears; take the leftmost entry, which is the originating client.
    """
    try:
        fwd = handler.headers.get("X-Forwarded-For") or ""
        if fwd.strip():
            return fwd.split(",")[0].strip()[:60]
        real = handler.headers.get("X-Real-IP")
        if real:
            return real.strip()[:60]
        return str(handler.client_address[0])[:60]
    except Exception:
        return None


def user_agent(handler) -> Optional[str]:
    try:
        return (handler.headers.get("User-Agent") or "")[:300] or None
    except Exception:
        return None


# ── What gets archived, and what comes with it ────────────────────────────
# table -> ((child_table, foreign_key_column), ...)
#
# Children are captured in the same snapshot because they are deleted in the
# same transaction and are meaningless apart from the parent. A PO without its
# line items is not a restored PO. Order matters on the way back: the parent is
# re-inserted first, then children, so foreign keys resolve.
CHILD_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    # po_approval_history is deliberately NOT a child: delete_po leaves it
    # standing, so archiving it would try to re-insert rows that never went
    # away. Only tables that actually get deleted belong here.
    "po_headers": (
        ("po_line_items", "po_id"),
    ),
    "invoice_headers": (
        ("invoice_line_items", "invoice_id"),
    ),
    # The dispatch rows raised against a PI are NOT listed here even though
    # delete_upload removes them: export_entries.delete_for_pi archives them
    # itself, because reject_upload clears them too and they would otherwise go
    # unrecorded down that path. Each row is archived exactly once, by whichever
    # function actually deletes it.
    "customer_pi_uploads": (
        ("customer_pi_upload_lines", "upload_id"),
        ("customer_pi_upload_history", "upload_id"),
    ),
    "ims_transfers": (
        ("ims_transfer_lines", "transfer_id"),
        ("inventory_out", "transfer_id"),
        ("inventory_in", "transfer_id"),
    ),
    "pi_documents": (
        ("pi_document_lines", "pi_document_id"),
    ),
    "insurance_policies": (
        ("insurance_policy_coverages", "policy_id"),
    ),
    "tasks": (
        ("task_subtasks", "task_id"),
        ("task_comments", "task_id"),
        ("task_activity", "task_id"),
    ),
    "production_job_cards": (
        ("production_job_card_items", "job_card_id"),
        ("production_job_card_entries", "job_card_id"),
    ),
    "buyer_po_uploads": (
        ("buyer_po_upload_lines", "po_upload_id"),
    ),
    "final_invoice_uploads": (
        ("final_invoice_upload_lines", "invoice_upload_id"),
    ),
}

# Which column reads best as a name in the recycle bin. First non-empty wins.
# Without this the log is a wall of row ids and nobody can tell which PO they
# are about to restore.
LABEL_COLUMNS: dict[str, tuple[str, ...]] = {
    "po_headers": ("voucher_no", "party_name"),
    "invoice_headers": ("invoice_no", "party_name"),
    "customer_pi_uploads": ("pi_number", "buyer_name", "file_name"),
    "pi_documents": ("pi_number", "buyer_name"),
    "export_entries": ("invoice", "party"),
    "electricity_daily_readings": ("reading_date",),
    "advance_licenses": ("license_no",),
    "insurance_policies": ("policy_no", "insurance_name"),
    "ims_transfers": ("transfer_no", "reference_no"),
    "production_job_cards": ("job_card_no",),
    "production_sheet": ("order_no", "product_name"),
    "production_pi_details": ("pi_number", "buyer_name"),
    "inventory_stock": ("item_name", "grade"),
    "inventory_master": ("item_name", "sku_code"),
    "inventory_in": ("item_name",),
    "inventory_out": ("item_name",),
    "inventory_rm": ("item_name",),
    "inventory_dropdown_values": ("value", "dropdown_type"),
    "erp_users": ("username", "full_name"),
    "tasks": ("title",),
    "rai_approved_products": ("product_name",),
    "rai_product_development": ("product_name",),
    "po_supplier_details": ("party_name",),
    "po_ship_to_details": ("unit_name",),
    "accounts_inward_entries": ("party_name",),
    "accounts_forward_report": ("bank_name",),
    "accounts_payment_due_dates": ("party_name",),
}

# Which permission module each archived table belongs to, so the recycle bin can
# be filtered the way the app is organised rather than by raw table name.
TABLE_MODULE: dict[str, str] = {
    "po_headers": "receiving_processing",
    "po_supplier_details": "receiving_processing",
    "po_ship_to_details": "receiving_processing",
    "invoice_headers": "invoices",
    "customer_pi_uploads": "production_pi",
    "pi_documents": "production_pi",
    "production_pi_details": "production_pi",
    "production_sheet": "orders",
    "production_job_cards": "job_card",
    "export_entries": "exports",
    "advance_licenses": "exports",
    "electricity_daily_readings": "electricity",
    "insurance_policies": "accounts",
    "accounts_inward_entries": "accounts",
    "accounts_forward_report": "accounts",
    "accounts_payment_due_dates": "accounts",
    "rai_approved_products": "crm",
    "rai_product_development": "crm",
    "ims_transfers": "ims_transfers",
    "inventory_stock": "ims_inventory",
    "inventory_master": "ims_master",
    "inventory_in": "ims_in",
    "inventory_out": "ims_out",
    "inventory_rm": "ims_rm",
    "inventory_dropdown_values": "ims_dropdown",
    "tasks": "tasks",
    "erp_users": "users",
}

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _ident(name: str) -> str:
    """
    Guard every identifier that reaches an f-string.

    Table names here come from this module's own registries, never from a
    request. This is belt and braces so that stays true if someone later wires
    capture() to something dynamic.
    """
    n = str(name or "").strip().lower()
    if not _IDENT_RE.match(n):
        raise ValueError(f"unsafe identifier: {name!r}")
    return n


def _strict() -> bool:
    return str(os.environ.get("AUDIT_STRICT") or "1").strip().lower() \
        not in ("0", "false", "no", "off")


# ── Schema ────────────────────────────────────────────────────────────────

@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = tenancy._raw_conn()
    cur = con.cursor()
    try:
        tenancy.enable_tenant_bypass(con)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS deleted_records (
                id             BIGSERIAL PRIMARY KEY,
                company_id     BIGINT,
                table_name     TEXT NOT NULL,
                record_id      BIGINT NOT NULL,
                module         TEXT,
                label          TEXT,
                payload        JSONB NOT NULL,
                children       JSONB NOT NULL DEFAULT '{}'::jsonb,
                child_count    INTEGER NOT NULL DEFAULT 0,
                actor_user_id  BIGINT,
                actor_username TEXT,
                actor_role     TEXT,
                actor_ip       TEXT,
                endpoint       TEXT,
                deleted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                restored_at    TIMESTAMPTZ,
                restored_by    TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS login_events (
                id          BIGSERIAL PRIMARY KEY,
                company_id  BIGINT,
                username    TEXT NOT NULL,
                user_id     BIGINT,
                full_name   TEXT,
                role        TEXT,
                success     BOOLEAN NOT NULL,
                reason      TEXT,
                ip          TEXT,
                user_agent  TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "CREATE INDEX IF NOT EXISTS deleted_records_when_idx "
            "  ON deleted_records (company_id, deleted_at DESC)",
            "CREATE INDEX IF NOT EXISTS deleted_records_table_idx "
            "  ON deleted_records (company_id, table_name, record_id)",
            "CREATE INDEX IF NOT EXISTS deleted_records_open_idx "
            "  ON deleted_records (company_id, deleted_at DESC) WHERE restored_at IS NULL",
            "CREATE INDEX IF NOT EXISTS login_events_when_idx "
            "  ON login_events (created_at DESC)",
            "CREATE INDEX IF NOT EXISTS login_events_user_idx "
            "  ON login_events (username, created_at DESC)",
            # last_login_at on the user itself, so "who is actually using this
            # system" is one query rather than an aggregate over the event log.
            "ALTER TABLE erp_users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ",
            "ALTER TABLE erp_users ADD COLUMN IF NOT EXISTS last_login_ip TEXT",
        ):
            try:
                cur.execute(ddl)
            except Exception as exc:
                print(f"[audit] schema step skipped: {exc}", flush=True)

        # ensure_tenant_schema() returns early on any migrated database, so a
        # table added to TENANT_TABLES afterwards never gets its trigger or its
        # policy from there. Register both explicitly — see the long note on
        # tenancy.ensure_table_isolation().
        for table in ("deleted_records", "login_events"):
            tenancy.ensure_table_isolation(cur, table)

        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


# ── Capture ───────────────────────────────────────────────────────────────

def _label_for(cur, table: str, record_id: Any) -> Optional[str]:
    cols = LABEL_COLUMNS.get(table)
    if not cols:
        return None
    for col in cols:
        try:
            cur.execute(
                f"SELECT {_ident(col)}::text AS v FROM {_ident(table)} WHERE id = %s",
                (record_id,),
            )
            row = cur.fetchone()
        except Exception:
            # A label column that does not exist on this database must never
            # cost us the archive itself.
            continue
        value = (row or {}).get("v") if isinstance(row, dict) else (row[0] if row else None)
        if value not in (None, ""):
            return str(value)[:200]
    return None


def capture(
    cur,
    table: str,
    record_id: Any,
    *,
    children: Optional[Iterable[tuple[str, str]]] = None,
    label: Optional[str] = None,
    module: Optional[str] = None,
) -> bool:
    """
    Archive a row and its children immediately before it is deleted.

    MUST be called on the caller's own cursor, inside the same transaction as
    the DELETE. If the delete rolls back, so does the archive; the two can never
    disagree.

    Returns True if something was archived, False if the row did not exist
    (a delete of nothing needs no record). Raises when strict.
    """
    try:
        table = _ident(table)
        specs = tuple(children) if children is not None else CHILD_TABLES.get(table, ())

        # Snapshot the children first: after the parent is captured we still
        # have not deleted anything, but reading them here keeps the whole
        # snapshot to one point in time.
        kids: dict[str, list] = {}
        child_total = 0
        for child_table, fk in specs:
            ct, fkc = _ident(child_table), _ident(fk)
            try:
                cur.execute(
                    f"SELECT COALESCE(jsonb_agg(to_jsonb(c) ORDER BY c.id), '[]'::jsonb) AS rows "
                    f"FROM {ct} c WHERE c.{fkc} = %s",
                    (record_id,),
                )
                row = cur.fetchone()
                rows = (row or {}).get("rows") or []
                if rows:
                    kids[ct] = rows
                    child_total += len(rows)
            except Exception as exc:
                # A child table that does not exist on this database is not a
                # reason to abandon the parent's archive.
                print(f"[audit] {table}: child {child_table} skipped: {exc}", flush=True)

        actor = get_request_actor() or {}
        meta = get_request_meta()
        if label is None:
            label = _label_for(cur, table, record_id)

        cur.execute(
            f"""
            INSERT INTO deleted_records
                (company_id, table_name, record_id, module, label, payload, children,
                 child_count, actor_user_id, actor_username, actor_role, actor_ip, endpoint)
            SELECT t.company_id, %s, %s, %s, %s, to_jsonb(t), %s::jsonb,
                   %s, %s, %s, %s, %s, %s
              FROM {table} t
             WHERE t.id = %s
            """,
            (
                table, record_id, module or TABLE_MODULE.get(table), label,
                json.dumps(kids), child_total,
                actor.get("user_id"), actor.get("username"), actor.get("role"),
                meta.get("ip"), meta.get("endpoint"),
                record_id,
            ),
        )
        return (cur.rowcount or 0) > 0
    except Exception as exc:
        if _strict():
            raise
        print(f"[audit] CAPTURE FAILED for {table}#{record_id}: {exc}", flush=True)
        return False


def capture_many(cur, table: str, record_ids: Iterable[Any], **kw) -> int:
    return sum(1 for rid in record_ids if capture(cur, table, rid, **kw))


def capture_where(cur, table: str, where_sql: str, params: tuple, **kw) -> int:
    """
    Archive every row a bulk delete is about to remove.

    For the handful of deletes that are scoped by something other than the
    primary key — export_entries by pi_upload_id, for one — where the ids have
    to be resolved before the rows disappear.
    """
    tbl = _ident(table)
    cur.execute(f"SELECT id FROM {tbl} WHERE {where_sql}", params)
    ids = [r["id"] if isinstance(r, dict) else r[0] for r in (cur.fetchall() or [])]
    return capture_many(cur, tbl, ids, **kw)


# ── Restore ───────────────────────────────────────────────────────────────

def _resync_sequence(cur, table: str) -> None:
    """
    Put the identity sequence back above the restored row.

    Restoring id 331 into a table whose sequence sits at 140 would hand the next
    insert a colliding id. setval with is_called=false so the next value is
    exactly max+1.
    """
    try:
        cur.execute(
            f"SELECT pg_get_serial_sequence(%s, 'id') AS seq, "
            f"       COALESCE(MAX(id), 0) + 1 AS nxt FROM {_ident(table)}",
            (table,),
        )
        row = cur.fetchone() or {}
        if row.get("seq"):
            cur.execute("SELECT setval(%s, %s, false)", (row["seq"], int(row["nxt"])))
    except Exception as exc:
        print(f"[audit] sequence resync skipped for {table}: {exc}", flush=True)


def restore(archive_id: int, actor: Optional[dict] = None) -> dict:
    """
    Put a deleted row back, with its children.

    jsonb_populate_record() rebuilds the row against the table's own row type,
    so every column lands with its original type rather than a string. Columns
    added to the table since the deletion simply come back as their defaults.
    """
    ensure_schema()
    actor = actor or get_request_actor() or {}
    company_id = tenancy.get_request_company_id()
    con = tenancy._raw_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM deleted_records WHERE id = %s AND company_id = %s",
            (int(archive_id), company_id),
        )
        rec = cur.fetchone()
        if not rec:
            raise LookupError("Deleted record not found.")
        if rec.get("restored_at"):
            raise ValueError("That record has already been restored.")

        table = _ident(rec["table_name"])
        record_id = rec["record_id"]

        cur.execute(f"SELECT 1 FROM {table} WHERE id = %s", (record_id,))
        if cur.fetchone():
            raise ValueError(
                f"A row with id {record_id} already exists in {table} — "
                f"it was recreated after the deletion, so restoring would collide."
            )

        # The payload is re-read from the archive inside SQL rather than passed
        # back down from Python. psycopg turns a JSONB number into a float on
        # the way out, and a float cannot hold every NUMERIC(18,2) or every
        # BIGINT above 2^53 — so a value could come back subtly changed from
        # the one that was deleted. Keeping the JSONB inside Postgres end to end
        # makes the restore exact by construction rather than by luck.
        cur.execute(
            f"""
            INSERT INTO {table}
            SELECT * FROM jsonb_populate_record(
                NULL::{table},
                (SELECT payload FROM deleted_records WHERE id = %s))
            """,
            (int(archive_id),),
        )
        restored_children = 0
        for child_table in (rec.get("children") or {}):
            ct = _ident(child_table)
            # ON CONFLICT DO NOTHING because a child is not guaranteed to have
            # gone with its parent — some go by ON DELETE CASCADE, some by an
            # explicit statement, and a couple survive. Skipping one that is
            # already there is right; failing the whole restore over it is not.
            cur.execute(
                f"""
                INSERT INTO {ct}
                SELECT * FROM jsonb_populate_recordset(
                    NULL::{ct},
                    (SELECT children -> %s FROM deleted_records WHERE id = %s))
                ON CONFLICT DO NOTHING
                """,
                (ct, int(archive_id)),
            )
            restored_children += cur.rowcount or 0
            _resync_sequence(cur, ct)
        _resync_sequence(cur, table)

        cur.execute(
            "UPDATE deleted_records SET restored_at = NOW(), restored_by = %s WHERE id = %s",
            (actor.get("username"), int(archive_id)),
        )
        con.commit()
        print(
            f"[audit] restored {table}#{record_id} "
            f"({restored_children} child rows) by {actor.get('username')}",
            flush=True,
        )
        return {
            "ok": True,
            "table": table,
            "record_id": record_id,
            "label": rec.get("label"),
            "children_restored": restored_children,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Reads ─────────────────────────────────────────────────────────────────

def list_deletions(*, days: int = 30, module: Optional[str] = None,
                   actor: Optional[str] = None, table: Optional[str] = None,
                   include_restored: bool = True, limit: int = 500) -> dict:
    ensure_schema()
    company_id = tenancy.get_request_company_id()
    where = ["company_id = %s", "deleted_at >= NOW() - MAKE_INTERVAL(days => %s)"]
    params: list[Any] = [company_id, max(1, min(int(days or 30), 3650))]
    if module:
        where.append("module = %s")
        params.append(module)
    if table:
        where.append("table_name = %s")
        params.append(table)
    if actor:
        where.append("actor_username = %s")
        params.append(actor)
    if not include_restored:
        where.append("restored_at IS NULL")

    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id, table_name, record_id, module, label, child_count,
                   actor_username, actor_role, actor_ip, endpoint,
                   deleted_at, restored_at, restored_by
              FROM deleted_records
             WHERE {' AND '.join(where)}
             ORDER BY deleted_at DESC
             LIMIT %s
            """,
            (*params, max(1, min(int(limit or 500), 2000))),
        )
        rows = cur.fetchall() or []
        cur.execute(
            f"""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE restored_at IS NULL) AS restorable,
                   COUNT(DISTINCT actor_username) AS people
              FROM deleted_records
             WHERE {' AND '.join(where)}
            """,
            tuple(params),
        )
        summary = cur.fetchone() or {}
        # Bursts are the signature that matters: one person removing 200 rows in
        # an hour looks nothing like twenty ordinary deletions across a month.
        cur.execute(
            f"""
            SELECT actor_username, DATE_TRUNC('hour', deleted_at) AS hour, COUNT(*) AS n
              FROM deleted_records
             WHERE {' AND '.join(where)}
             GROUP BY 1, 2
            HAVING COUNT(*) >= 10
             ORDER BY n DESC
             LIMIT 20
            """,
            tuple(params),
        )
        bursts = cur.fetchall() or []
        return {"deletions": rows, "summary": summary, "bursts": bursts}
    finally:
        con.close()


def get_deletion(archive_id: int) -> Optional[dict]:
    """The full archived payload, for the detail view."""
    ensure_schema()
    company_id = tenancy.get_request_company_id()
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            "SELECT * FROM deleted_records WHERE id = %s AND company_id = %s",
            (int(archive_id), company_id),
        )
        return cur.fetchone()
    finally:
        con.close()


def record_login(*, username: str, success: bool, reason: str,
                 user: Optional[dict] = None, ip: Optional[str] = None,
                 agent: Optional[str] = None) -> None:
    """
    Record a sign-in attempt.

    Called for failures too, and with the username exactly as typed — an
    unknown-username attempt is the one worth seeing. Never allowed to break a
    login: an audit table that can take the front door down is worse than no
    audit table.
    """
    try:
        ensure_schema()
        con = tenancy._raw_conn()
        try:
            tenancy.enable_tenant_bypass(con)
            cur = con.cursor()
            cur.execute(
                """
                INSERT INTO login_events
                    (company_id, username, user_id, full_name, role, success, reason, ip, user_agent)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    (user or {}).get("company_id"),
                    str(username or "")[:120],
                    (user or {}).get("id") or (user or {}).get("user_id"),
                    (user or {}).get("full_name"),
                    (user or {}).get("role"),
                    bool(success), reason, ip, agent,
                ),
            )
            if success and (user or {}).get("id"):
                cur.execute(
                    "UPDATE erp_users SET last_login_at = NOW(), last_login_ip = %s WHERE id = %s",
                    (ip, (user or {}).get("id")),
                )
            con.commit()
        finally:
            con.close()
    except Exception as exc:
        print(f"[audit] login event not recorded for {username!r}: {exc}", flush=True)


def list_logins(*, days: int = 30, username: Optional[str] = None,
                only_failures: bool = False, limit: int = 500) -> dict:
    ensure_schema()
    company_id = tenancy.get_request_company_id()
    # company_id IS NULL covers attempts on usernames that do not exist, which
    # have no tenant to belong to and are exactly the ones worth surfacing.
    where = ["(company_id = %s OR company_id IS NULL)",
             "created_at >= NOW() - MAKE_INTERVAL(days => %s)"]
    params: list[Any] = [company_id, max(1, min(int(days or 30), 3650))]
    if username:
        where.append("username = %s")
        params.append(username)
    if only_failures:
        where.append("success = FALSE")

    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id, username, full_name, role, success, reason, ip, user_agent, created_at
              FROM login_events
             WHERE {' AND '.join(where)}
             ORDER BY created_at DESC
             LIMIT %s
            """,
            (*params, max(1, min(int(limit or 500), 2000))),
        )
        rows = cur.fetchall() or []
        cur.execute(
            f"""
            SELECT COUNT(*) AS attempts,
                   COUNT(*) FILTER (WHERE success) AS successes,
                   COUNT(*) FILTER (WHERE NOT success) AS failures,
                   COUNT(DISTINCT username) AS accounts
              FROM login_events
             WHERE {' AND '.join(where)}
            """,
            tuple(params),
        )
        summary = cur.fetchone() or {}
        # Repeated failures followed by a success is precisely what preceded the
        # 14 August incident and nothing flagged it at the time.
        cur.execute(
            f"""
            SELECT username, DATE_TRUNC('hour', created_at) AS hour,
                   COUNT(*) FILTER (WHERE NOT success) AS failures,
                   COUNT(*) FILTER (WHERE success) AS successes
              FROM login_events
             WHERE {' AND '.join(where)}
             GROUP BY 1, 2
            HAVING COUNT(*) FILTER (WHERE NOT success) >= 3
             ORDER BY failures DESC
             LIMIT 20
            """,
            tuple(params),
        )
        suspicious = cur.fetchall() or []
        cur.execute(
            """
            SELECT username, full_name, role, is_active, last_login_at, last_login_ip
              FROM erp_users
             WHERE company_id = %s
             ORDER BY last_login_at DESC NULLS LAST
            """,
            (company_id,),
        )
        accounts = cur.fetchall() or []
        return {"logins": rows, "summary": summary,
                "suspicious": suspicious, "accounts": accounts}
    finally:
        con.close()

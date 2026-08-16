"""
po_db.py
========
Database logic for Purchase Orders.

Tables (Supabase/Postgres)
--------------------------
  po_documents  — one row per source PDF (tracks file name + import timestamp)
  po_headers    — one row per PO (voucher_no UNIQUE)
  po_line_items — one row per line item, linked to po_headers

Public API
----------
  migrate_po_schema()         → None
  ensure_po_tables()          → None          (runs migrate_po_schema)
  store_pos(pos: list) -> dict                 (parse results → DB; returns summary)
  get_all_pos() -> list
  get_po_by_id(po_id: int) -> dict | None
  peek_next_voucher_no(ship_to_detail_id, po_date=None) -> str
  create_po(data: dict) -> dict
  update_po(po_id: int, data: dict) -> None
  delete_po(po_id: int) -> None
"""

import os
import re
import traceback
import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from datetime import datetime, timezone, date

import audit
import schema_once

# Legacy manual vouchers (SS/PO/######) — kept for reading old rows only.
VOUCHER_SEQ_RE = re.compile(r'^SS/PO/(\d+)$', re.IGNORECASE)
# Unit-specific FY vouchers: SS/PO/26-27/0166, SB/PO/26-27/0033, SD/PO/26-27/60
VOUCHER_UNIT_FY_RE = re.compile(r'^(SS|SB|SD)/PO/(\d{2}-\d{2})/(\d+)$', re.IGNORECASE)

VALID_UNITS = {'Kgs', 'MT', 'Pcs', 'Ltr'}
VALID_CURRENCIES = frozenset({'INR', 'USD'})
DEFAULT_CURRENCY = 'INR'
PO_APPROVAL_PENDING = 'pending'
PO_APPROVAL_APPROVED = 'approved'
PO_APPROVAL_REJECTED = 'rejected'

# Latest already-used sequence floors when no higher number exists in DB for FY 26-27.
# Auto next = max(db_seq_above_floor, floor) + 1. Keep floors equal to the historical
# import ceiling so manual historical vouchers cannot collide with auto allocation.
VOUCHER_SEQ_FLOOR = {
    'SB': {'26-27': 31},   # Unit I — auto starts at 0032
    'SS': {'26-27': 165},  # Unit II — auto starts at 0166
    'SD': {'26-27': 58},   # Unit III — auto starts at 0059
}

# ---------------------------------------------------------------------------
# TEMPORARY: historical PO voucher import (remove later)
# ---------------------------------------------------------------------------
ALLOW_HISTORICAL_PO_VOUCHER_ENTRY = True
HISTORICAL_PO_VOUCHER_FY = '26-27'
# Inclusive max sequence allowed for manual historical entry per unit prefix.
HISTORICAL_PO_VOUCHER_MAX = {
    'SB': 31,   # Unit I: SB/PO/26-27/0001 .. 0031
    'SS': 165,  # Unit II: SS/PO/26-27/0001 .. 0165
    'SD': 58,   # Unit III: SD/PO/26-27/0001 .. 0058
}
# ---------------------------------------------------------------------------


def _actor_user_id(actor: dict | None) -> int | None:
    if not actor:
        return None
    raw = actor.get('user_id') or actor.get('id')
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _actor_username(actor: dict | None) -> str | None:
    if not actor:
        return None
    raw = (actor.get('username') or '').strip()
    return raw or None


def _actor_role(actor: dict | None) -> str:
    if not actor:
        return ''
    return str(actor.get('role') or '').strip().lower()


def _approval_snapshot_for_actor(actor: dict | None, now_iso: str) -> dict:
    """
    Central rule for initial PO approval state.

    Owners create already-approved POs. Other users create pending POs.
    Missing actor context defaults to approved to preserve legacy/system imports.
    """
    created_by_user_id = _actor_user_id(actor)
    created_by_username = _actor_username(actor)
    role = _actor_role(actor)
    if role == 'owner':
        return {
            'approval_status': PO_APPROVAL_APPROVED,
            'approved_by_user_id': created_by_user_id,
            'approved_by_username': created_by_username,
            'approved_at': now_iso,
            'created_by_user_id': created_by_user_id,
            'created_by_username': created_by_username,
        }
    if actor:
        return {
            'approval_status': PO_APPROVAL_PENDING,
            'approved_by_user_id': None,
            'approved_by_username': None,
            'approved_at': None,
            'created_by_user_id': created_by_user_id,
            'created_by_username': created_by_username,
        }
    return {
        'approval_status': PO_APPROVAL_APPROVED,
        'approved_by_user_id': None,
        'approved_by_username': None,
        'approved_at': None,
        'created_by_user_id': None,
        'created_by_username': None,
    }


def _approval_label(status: str | None) -> str:
    value = str(status or '').strip().lower()
    if value == PO_APPROVAL_PENDING:
        return PO_APPROVAL_PENDING
    if value == PO_APPROVAL_REJECTED:
        return PO_APPROVAL_REJECTED
    return PO_APPROVAL_APPROVED


def _get_conn():
    """Open a psycopg connection to Supabase. Rows are returned as dicts."""
    import tenancy
    return tenancy.get_conn()


def migrate_po_schema(con=None):
    """Apply safe additive schema changes for PO tables."""
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        # Ship-to / unit master table (snapshot source)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS po_ship_to_details (
                id           BIGSERIAL PRIMARY KEY,
                name         TEXT NOT NULL,
                address      TEXT,
                gstn         TEXT,
                contact_no   TEXT,
                email        TEXT,
                is_active    BOOLEAN NOT NULL DEFAULT TRUE,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        # Supplier extra-details table. Supplier *names* come from IMS Party Names
        # (inventory_dropdown_values where dropdown_type='party_name').
        # This table stores only PO-specific extra fields, linked by party_name_id.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS po_supplier_details (
                id            BIGSERIAL PRIMARY KEY,
                party_name_id BIGINT UNIQUE,
                address       TEXT,
                gstn          TEXT,
                contact_no    TEXT,
                email         TEXT,
                total_value   NUMERIC,
                is_active     BOOLEAN NOT NULL DEFAULT TRUE,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # If an older version of the table exists, ensure required columns exist.
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS party_name_id BIGINT')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS address TEXT')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS gstn TEXT')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS contact_no TEXT')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS email TEXT')
        cur.execute('ALTER TABLE po_supplier_details ADD COLUMN IF NOT EXISTS total_value NUMERIC')
        # Legacy compatibility: older schema had `name TEXT NOT NULL`. Supplier names now come from IMS Party Names.
        # If `name` still exists, make it nullable so inserts that only upsert extras do not fail.
        #
        # Needs a savepoint. On a database created from the current DDL the column
        # does not exist, so this ALTER raises UndefinedColumn — and in Postgres a
        # failed statement aborts the whole transaction, so merely catching it in
        # Python left every later statement in this migration failing with
        # InFailedSqlTransaction. That made a fresh install unable to start.
        cur.execute('SAVEPOINT po_supplier_name_nullable')
        try:
            cur.execute('ALTER TABLE po_supplier_details ALTER COLUMN name DROP NOT NULL')
            cur.execute('RELEASE SAVEPOINT po_supplier_name_nullable')
        except pg_errors.UndefinedColumn:
            cur.execute('ROLLBACK TO SAVEPOINT po_supplier_name_nullable')
        except Exception:
            # If the column exists but cannot be altered, we will still try to operate without relying on it.
            cur.execute('ROLLBACK TO SAVEPOINT po_supplier_name_nullable')
        # Unique index for linking (safe if created repeatedly)
        cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS po_supplier_details_party_name_id_uq ON po_supplier_details(party_name_id)')

        # Seed required active units if missing (idempotent)
        for unit_name in (
            'Satyam Plastfab Ltd. Unit I',
            'Satyam Plastfab Ltd. Unit II',
            'Satyam Plastfab Ltd. Unit III',
        ):
            cur.execute('SELECT id FROM po_ship_to_details WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND name = %s', (unit_name,))
            if not cur.fetchone():
                cur.execute(
                    'INSERT INTO po_ship_to_details (name, is_active) VALUES (%s, TRUE)',
                    (unit_name,),
                )

        # PO header snapshot fields (so PDFs remain stable even if master changes)
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS ship_to_detail_id BIGINT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS unit_name TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS unit_address TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS unit_gstn TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS unit_contact_no TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS unit_email TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS remarks TEXT')
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS approval_status TEXT")
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS approved_by_user_id BIGINT")
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS approved_by_username TEXT")
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS created_by_user_id BIGINT")
        cur.execute("ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS created_by_username TEXT")

        # Supplier snapshot fields (supplier name master is party_name_id)
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS supplier_party_name_id BIGINT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS supplier_address TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS supplier_gstn TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS supplier_contact_no TEXT')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS supplier_email TEXT')

        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS terms_of_delivery TEXT')
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS ci_name TEXT')
        # Per-line GST details (optional; default values computed if missing)
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS gst_percent NUMERIC')
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS gst_label TEXT')
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS cgst_amount NUMERIC')
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS sgst_amount NUMERIC')
        cur.execute('ALTER TABLE po_line_items ADD COLUMN IF NOT EXISTS igst_amount NUMERIC')
        cur.execute('ALTER TABLE po_headers ADD COLUMN IF NOT EXISTS currency TEXT')
        cur.execute("""
            UPDATE po_headers
               SET currency = 'INR'
             WHERE currency IS NULL OR TRIM(currency) = ''
        """)
        cur.execute(
            """
            UPDATE po_headers
               SET approval_status = %s
             WHERE approval_status IS NULL OR TRIM(approval_status) = ''
            """,
            (PO_APPROVAL_APPROVED,),
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS po_approval_history (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                po_id BIGINT NOT NULL,
                voucher_no TEXT,
                previous_status TEXT,
                new_status TEXT NOT NULL,
                approved_by_user_id BIGINT,
                approved_by_username TEXT,
                approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS company_id BIGINT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS po_id BIGINT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS voucher_no TEXT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS previous_status TEXT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS new_status TEXT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS approved_by_user_id BIGINT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS approved_by_username TEXT',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ DEFAULT NOW()',
            'ALTER TABLE po_approval_history ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()',
        ):
            cur.execute(ddl)
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_po_approval_history_po_id
            ON po_approval_history(po_id)
            """
        )
        cur.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS po_headers_voucher_no_uq ON po_headers(voucher_no)'
        )
        # Report (do not auto-fix) any duplicate voucher numbers that would
        # block a unique index if it were missing.
        try:
            cur.execute(
                """
                SELECT TRIM(voucher_no) AS voucher_no, COUNT(*) AS cnt
                FROM po_headers
                WHERE voucher_no IS NOT NULL AND TRIM(voucher_no) <> ''
                GROUP BY TRIM(voucher_no)
                HAVING COUNT(*) > 1
                ORDER BY voucher_no
                """
            )
            dups = cur.fetchall()
            if dups:
                print(
                    '[po_db] WARNING: duplicate po_headers.voucher_no rows found '
                    '(unique index may already exist; not modifying data): '
                    + ', '.join(f"{d['voucher_no']}×{d['cnt']}" for d in dups),
                    flush=True,
                )
        except Exception as dup_exc:
            print(f'[po_db] duplicate voucher check skipped: {dup_exc}', flush=True)
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


# migrate_po_schema issues ~50 DDL/seed statements; running it on every API
# request cost seconds per call over the remote Supabase link. It only needs
# to succeed once per process (api_server also runs it at startup).
@schema_once.once_per_process
def ensure_po_tables(con=None):
    """Ensure PO schema is up to date (once per process). Kept for call-site compatibility."""
    try:
        print("[po_db] ensure_po_tables: start", flush=True)
        migrate_po_schema(con)
        print("[po_db] ensure_po_tables: ok", flush=True)
    except Exception as exc:
        print("[po_db] ensure_po_tables: error", repr(exc), flush=True)
        traceback.print_exc()
        raise


def get_ship_to_details(active_only: bool = True) -> list[dict]:
    """Return available Ship To / unit options."""
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        where = 'AND is_active = TRUE' if active_only else ''
        cur.execute(f"""
            SELECT id, name, address, gstn, contact_no, email, is_active
            FROM po_ship_to_details
            WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            {where}
            ORDER BY id ASC
        """)
        rows = cur.fetchall() or []
        return [
            {
                'id': int(row['id']),
                'name': (row.get('name') or '').strip(),
                'address': (row.get('address') or '').strip(),
                'gstn': (row.get('gstn') or '').strip(),
                'contact_no': (row.get('contact_no') or '').strip(),
                'email': (row.get('email') or '').strip(),
                'is_active': bool(row.get('is_active', True)),
            }
            for row in rows
        ]
    finally:
        con.close()


def get_ship_to_detail_by_id(ship_to_detail_id: int) -> dict | None:
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT id, name, address, gstn, contact_no, email, is_active
            FROM po_ship_to_details WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND id = %s
        """, (ship_to_detail_id,))
        return cur.fetchone()
    finally:
        con.close()


def _current_dropdown_run_id(cur) -> str | None:
    cur.execute("SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_dropdown' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT")
    row = cur.fetchone()
    return row.get('run_id') if row else None


def get_party_names() -> list[dict]:
    """Source of truth supplier names (IMS Dropdown → Party Names)."""
    con = _get_conn()
    cur = con.cursor()
    try:
        run_id = _current_dropdown_run_id(cur)
        cur.execute("""
            SELECT DISTINCT ON (value) id, value
            FROM inventory_dropdown_values
            WHERE dropdown_type = 'party_name'
              AND (import_run_id IS NULL OR import_run_id = %s)
            ORDER BY value, id
        """, (run_id,))
        return cur.fetchall()
    finally:
        con.close()


def get_supplier_details() -> list[dict]:
    """Return all active Party Names joined with PO supplier extra fields."""
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        run_id = _current_dropdown_run_id(cur)
        cur.execute("""
            WITH party AS (
              SELECT DISTINCT ON (value) id, value
              FROM inventory_dropdown_values
              WHERE dropdown_type = 'party_name'
                AND (import_run_id IS NULL OR import_run_id = %s)
              ORDER BY value, id
            )
            SELECT
              p.id AS id,
              p.id AS party_name_id,
              p.value AS name,
              d.address,
              d.gstn,
              d.contact_no,
              d.email,
              d.total_value,
              COALESCE(d.is_active, TRUE) AS is_active
            FROM party p
            LEFT JOIN po_supplier_details d
              ON d.party_name_id = p.id
            ORDER BY p.value ASC
        """, (run_id,))
        return cur.fetchall()
    finally:
        con.close()


def get_supplier_detail_by_party_id(party_name_id: int) -> dict | None:
    """Look up party name + extra fields by IMS party_name row id (primary key)."""
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT
              p.id AS id,
              p.id AS party_name_id,
              p.value AS name,
              d.address,
              d.gstn,
              d.contact_no,
              d.email,
              d.total_value
            FROM inventory_dropdown_values p
            LEFT JOIN po_supplier_details d
              ON d.party_name_id = p.id
            WHERE p.id = %s
              AND p.dropdown_type = 'party_name'
        """, (party_name_id,))
        return cur.fetchone()
    finally:
        con.close()


def _upsert_supplier_extras(cur, party_name_id: int, data: dict) -> None:
    cur.execute('SELECT id FROM po_supplier_details WHERE party_name_id=%s', (party_name_id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            """INSERT INTO po_supplier_details (party_name_id, address, gstn, contact_no, email, total_value, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, NOW())""",
            (party_name_id, data.get('address'), data.get('gstn'), data.get('contact_no'), data.get('email'), data.get('total_value'))
        )
    else:
        cur.execute(
            """UPDATE po_supplier_details
               SET address=%s, gstn=%s, contact_no=%s, email=%s, total_value=%s, updated_at=NOW()
               WHERE party_name_id=%s""",
            (data.get('address'), data.get('gstn'), data.get('contact_no'), data.get('email'), data.get('total_value'), party_name_id)
        )


def create_supplier_from_party(data: dict) -> dict:
    """Create Party Name then upsert extra details."""
    name = (data.get('name') or '').strip()
    if not name:
        raise ValueError('Supplier name is required')
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_po_schema(con)
        run_id = _current_dropdown_run_id(cur)
        cur.execute(
            "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) VALUES ('party_name', %s, %s) RETURNING id",
            (name, run_id),
        )
        party_id = cur.fetchone()['id']
        _upsert_supplier_extras(cur, party_id, data)
        con.commit()
        return {'id': party_id}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def update_supplier_by_party_id(party_name_id: int, data: dict) -> dict:
    """Update Party Name (value) and extra details."""
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_po_schema(con)
        name = (data.get('name') or '').strip()
        if name:
            cur.execute(
                "UPDATE inventory_dropdown_values SET value=%s WHERE id=%s AND dropdown_type='party_name'",
                (name, party_name_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f'Party Name {party_name_id} not found')
        _upsert_supplier_extras(cur, party_name_id, data)
        con.commit()
        return {'id': party_name_id}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_supplier_by_party_id(party_name_id: int) -> None:
    """Delete Party Name row (same behavior as IMS dropdown) and linked extras."""
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "DELETE FROM inventory_dropdown_values WHERE id=%s AND dropdown_type='party_name'",
            (party_name_id,),
        )
        if cur.rowcount == 0:
            raise ValueError(f'Party Name {party_name_id} not found')
        cur.execute("DELETE FROM po_supplier_details WHERE party_name_id=%s", (party_name_id,))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def upsert_ship_to_detail(data: dict, ship_to_id: int | None = None) -> dict:
    name = (data.get('name') or '').strip()
    if not name:
        raise ValueError('Unit name is required')
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_po_schema(con)
        if ship_to_id is None:
            cur.execute(
                """INSERT INTO po_ship_to_details (name, address, gstn, contact_no, email, is_active, updated_at)
                   VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                   RETURNING id""",
                (name, data.get('address'), data.get('gstn'), data.get('contact_no'), data.get('email'))
            )
            sid = cur.fetchone()['id']
        else:
            cur.execute(
                """UPDATE po_ship_to_details
                   SET name=%s, address=%s, gstn=%s, contact_no=%s, email=%s, updated_at=NOW()
                   WHERE id=%s
                   RETURNING id""",
                (name, data.get('address'), data.get('gstn'), data.get('contact_no'), data.get('email'), ship_to_id)
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f'Unit {ship_to_id} not found')
            sid = row['id']
        con.commit()
        return {'id': sid}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def deactivate_ship_to_detail(ship_to_id: int) -> None:
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute('UPDATE po_ship_to_details SET is_active=FALSE, updated_at=NOW() WHERE id=%s', (ship_to_id,))
        if cur.rowcount == 0:
            raise ValueError(f'Unit {ship_to_id} not found')
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _normalize_unit(unit):
    """Map line unit to allowed dropdown values; default Kgs."""
    raw = (unit or '').strip()
    if not raw:
        return 'Kgs'
    low = raw.lower()
    if low in ('kgs', 'kg', 'kgs.', 'kilogram', 'kilograms'):
        return 'Kgs'
    if low in ('mt', 'm.t.', 'metric ton', 'metric tons', 'ton', 'tons'):
        return 'MT'
    if low in ('pcs', 'pc', 'piece', 'pieces', 'nos', 'no'):
        return 'Pcs'
    if low in ('ltr', 'lt', 'l', 'liter', 'litre', 'liters', 'litres'):
        return 'Ltr'
    if raw in VALID_UNITS:
        return raw
    return 'Kgs'


def _nonneg_money(value, default: float = 0.0) -> float:
    """Parse a money field and reject negatives."""
    v = _to_float(value, default=default)
    if v < 0:
        raise ValueError('GST amounts cannot be negative')
    return round(v, 2)

def _calc_line_amount(quantity, rate):
    try:
        q = float(quantity or 0)
        r = float(rate or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(q * r, 2)


def _to_float(value, default: float = 0.0) -> float:
    """Parse numbers that may arrive as strings (e.g. '₹1,234.50')."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    s = str(value).strip()
    if not s:
        return default
    s = s.replace(',', '').replace('₹', '').replace('$', '').strip()
    try:
        return float(s)
    except ValueError:
        return default


def _normalize_currency(value) -> str:
    cur = (value or DEFAULT_CURRENCY).strip().upper()
    if cur not in VALID_CURRENCIES:
        raise ValueError('currency must be INR or USD')
    return cur


def _parse_po_date(raw) -> date:
    if isinstance(raw, date):
        return raw
    s = str(raw or '').strip()
    if not s:
        return date.today()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return date.today()


def indian_fy_label(po_date) -> str:
    """Indian financial year label (Apr–Mar), e.g. July 2026 → 26-27."""
    dt = _parse_po_date(po_date)
    if dt.month >= 4:
        start_yy = dt.year % 100
        end_yy = (dt.year + 1) % 100
    else:
        start_yy = (dt.year - 1) % 100
        end_yy = dt.year % 100
    return f'{start_yy:02d}-{end_yy:02d}'


def _unit_prefix_for_name(name: str) -> str:
    """Map ship-to unit name to voucher prefix (Unit I→SB, Unit II→SS, Unit III→SD)."""
    n = (name or '').upper()
    if 'UNIT III' in n or re.search(r'\bUNIT\s*3\b', n):
        return 'SD'
    if 'UNIT II' in n or re.search(r'\bUNIT\s*2\b', n):
        return 'SS'
    if 'UNIT I' in n or re.search(r'\bUNIT\s*1\b', n):
        return 'SB'
    raise ValueError('Unknown Ship To unit — cannot determine voucher prefix')


def _unit_prefix_for_ship_to(cur, ship_to_detail_id: int) -> str:
    cur.execute(
        'SELECT name FROM po_ship_to_details WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND id = %s',
        (ship_to_detail_id,),
    )
    row = cur.fetchone()
    if not row:
        raise ValueError('Invalid Ship To Detail selection')
    return _unit_prefix_for_name(row['name'])


def _max_unit_fy_voucher_seq(
    cur, prefix: str, fy: str, *, for_auto: bool = False
) -> tuple[int, int]:
    """
    Return (max_sequence, max_width) for prefix/FY vouchers in DB.

    When for_auto=True, sequences at or below VOUCHER_SEQ_FLOOR (historical
    import band) are ignored so manual historical POs do not drive the next
    automatic voucher number.
    """
    regex = f'^{re.escape(prefix)}/PO/{re.escape(fy)}/([0-9]+)$'
    cur.execute(
        """
        SELECT voucher_no
        FROM po_headers
        WHERE voucher_no ~* %s
          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
        """,
        (regex,),
    )
    floor = VOUCHER_SEQ_FLOOR.get(prefix, {}).get(fy, 0) if for_auto else 0
    max_seq = 0
    max_width = 0
    for row in cur.fetchall():
        m = re.match(regex, (row['voucher_no'] or '').strip(), re.IGNORECASE)
        if not m:
            continue
        seq_s = m.group(1)
        seq = int(seq_s)
        max_width = max(max_width, len(seq_s))
        if for_auto and seq <= floor:
            continue
        max_seq = max(max_seq, seq)
    return max_seq, max_width


def _format_unit_voucher(prefix: str, fy: str, seq: int, *, seq_width: int = 0) -> str:
    width = max(seq_width, 4)
    return f'{prefix}/PO/{fy}/{int(seq):0{width}d}'


def _next_voucher_seq(prefix: str, fy: str, max_seq: int) -> int:
    floor = VOUCHER_SEQ_FLOOR.get(prefix, {}).get(fy, 0)
    return max(max_seq, floor) + 1


def _allocate_voucher_no(cur, ship_to_detail_id: int, po_date, max_attempts: int = 25) -> str:
    """Allocate next unit/FY voucher inside an open transaction."""
    prefix = _unit_prefix_for_ship_to(cur, int(ship_to_detail_id))
    fy = indian_fy_label(po_date)
    max_seq, seq_width = _max_unit_fy_voucher_seq(cur, prefix, fy, for_auto=True)
    seq = _next_voucher_seq(prefix, fy, max_seq)
    for _ in range(max_attempts):
        voucher_no = _format_unit_voucher(prefix, fy, seq, seq_width=seq_width)
        cur.execute(
            'SELECT id FROM po_headers WHERE UPPER(TRIM(voucher_no)) = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',
            (normalize_voucher_no(voucher_no),),
        )
        if not cur.fetchone():
            return voucher_no
        seq += 1
    raise ValueError('Could not allocate voucher number')


def peek_next_voucher_no(ship_to_detail_id: int, po_date=None) -> str:
    """Return the next voucher number that would be assigned (preview only)."""
    if ship_to_detail_id is None:
        raise ValueError('ship_to_detail_id is required')
    con = _get_conn()
    cur = con.cursor()
    try:
        prefix = _unit_prefix_for_ship_to(cur, int(ship_to_detail_id))
        fy = indian_fy_label(po_date)
        max_seq, seq_width = _max_unit_fy_voucher_seq(cur, prefix, fy, for_auto=True)
        seq = _next_voucher_seq(prefix, fy, max_seq)
        return _format_unit_voucher(prefix, fy, seq, seq_width=seq_width)
    finally:
        con.close()


def normalize_voucher_no(voucher_no: str | None) -> str:
    """Canonical voucher comparison key (trim + uppercase, no internal spaces)."""
    if not voucher_no:
        return ''
    return re.sub(r'\s+', '', str(voucher_no).strip()).upper()


def historical_po_voucher_limits() -> dict:
    """Public shape for UI / API consumers of the temporary historical entry feature."""
    return {
        'enabled': bool(ALLOW_HISTORICAL_PO_VOUCHER_ENTRY),
        'fy': HISTORICAL_PO_VOUCHER_FY,
        'max_by_prefix': dict(HISTORICAL_PO_VOUCHER_MAX),
        'prefixes': {
            'SB': f'SB/PO/{HISTORICAL_PO_VOUCHER_FY}/',
            'SS': f'SS/PO/{HISTORICAL_PO_VOUCHER_FY}/',
            'SD': f'SD/PO/{HISTORICAL_PO_VOUCHER_FY}/',
        },
    }


def validate_historical_po_voucher(
    cur, voucher_no: str, ship_to_detail_id: int
) -> str:
    """
    Validate a manually entered historical voucher for the selected unit.

    Returns the canonical formatted voucher (PREFIX/PO/26-27/NNNN).
    Raises ValueError with a clear message on any failure.
    """
    if not ALLOW_HISTORICAL_PO_VOUCHER_ENTRY:
        raise ValueError('Historical PO voucher entry is disabled')

    raw = (voucher_no or '').strip()
    if not raw:
        raise ValueError('PO Voucher No. is required for historical entry')

    normalized = normalize_voucher_no(raw)
    m = VOUCHER_UNIT_FY_RE.match(normalized)
    if not m:
        raise ValueError(
            f'Invalid voucher format. Expected PREFIX/PO/{HISTORICAL_PO_VOUCHER_FY}/NNNN '
            f'(e.g. SB/PO/{HISTORICAL_PO_VOUCHER_FY}/0001).'
        )

    prefix = m.group(1).upper()
    fy = m.group(2)
    seq_s = m.group(3)
    seq = int(seq_s)

    if fy != HISTORICAL_PO_VOUCHER_FY:
        raise ValueError(
            f'Historical vouchers must use financial year {HISTORICAL_PO_VOUCHER_FY} '
            f'(got {fy}).'
        )

    expected_prefix = _unit_prefix_for_ship_to(cur, int(ship_to_detail_id))
    if prefix != expected_prefix:
        raise ValueError(
            f'Voucher prefix {prefix} does not match the selected unit '
            f'(expected {expected_prefix}/PO/{HISTORICAL_PO_VOUCHER_FY}/…).'
        )

    max_seq = HISTORICAL_PO_VOUCHER_MAX.get(prefix)
    if max_seq is None:
        raise ValueError(f'Historical entry is not allowed for prefix {prefix}')
    if seq < 1 or seq > max_seq:
        raise ValueError(
            f'Historical {prefix} vouchers must be between '
            f'{_format_unit_voucher(prefix, HISTORICAL_PO_VOUCHER_FY, 1)} and '
            f'{_format_unit_voucher(prefix, HISTORICAL_PO_VOUCHER_FY, max_seq)} '
            f'(got sequence {seq:04d}).'
        )

    canonical = _format_unit_voucher(prefix, HISTORICAL_PO_VOUCHER_FY, seq, seq_width=4)

    cur.execute(
        'SELECT id FROM po_headers WHERE UPPER(TRIM(voucher_no)) = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',
        (normalize_voucher_no(canonical),),
    )
    if cur.fetchone():
        raise ValueError(f'PO Voucher No. {canonical} already exists.')

    return canonical


def _max_manual_voucher_seq(cur):
    """Highest SS/PO/###### sequence among vouchers matching SS/PO/<digits> only."""
    cur.execute("""
        SELECT voucher_no
        FROM po_headers WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND voucher_no ~ '^SS/PO/[0-9]+$'
    """)
    max_seq = 0
    for row in cur.fetchall():
        m = VOUCHER_SEQ_RE.match((row['voucher_no'] or '').strip())
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    return max_seq


def _clean_lines(lines):
    """Drop completely empty rows; keep description independent from CI name."""
    cleaned = []
    for line in lines or []:
        desc = (line.get('description_of_goods') or '').strip()
        ci = (line.get('ci_name') or '').strip()
        qty = line.get('quantity')
        rate = line.get('rate')
        if not desc and not ci and not qty and not rate:
            continue
        cleaned.append({
            'description_of_goods': desc,
            'ci_name':              ci or None,
            'quantity':             qty,
            'unit':                 line.get('unit'),
            'rate':                 rate,
            'gst_percent':          line.get('gst_percent'),
            'gst_label':            (line.get('gst_label') or '').strip() or None,
            'cgst_amount':          line.get('cgst_amount'),
            'sgst_amount':          line.get('sgst_amount'),
            'igst_amount':          line.get('igst_amount'),
        })
    return cleaned


def _insert_line_items(cur, po_id, lines):
    inserted = 0
    for i, line in enumerate(lines or []):
        qty = line.get('quantity')
        rate = line.get('rate')
        amount = _calc_line_amount(qty, rate)
        gst_percent = _to_float(line.get('gst_percent'), default=0.0)
        if gst_percent < 0:
            raise ValueError('GST percentage cannot be negative')

        # Prefer client-supplied tax amounts / label. Only auto-derive when
        # no tax amount fields were provided (legacy import / old clients).
        has_tax_amounts = any(
            line.get(k) is not None and str(line.get(k)).strip() != ''
            for k in ('cgst_amount', 'sgst_amount', 'igst_amount')
        )
        if has_tax_amounts:
            cgst = _nonneg_money(line.get('cgst_amount'), default=0.0)
            sgst = _nonneg_money(line.get('sgst_amount'), default=0.0)
            igst = _nonneg_money(line.get('igst_amount'), default=0.0)
        elif gst_percent > 0:
            half = gst_percent / 2.0
            cgst = round(amount * (half / 100.0), 2)
            sgst = round(amount * (half / 100.0), 2)
            igst = 0.0
        else:
            cgst = 0.0
            sgst = 0.0
            igst = 0.0

        # Blank label is valid; do not regenerate from percentage on save.
        if 'gst_label' in line:
            raw_label = line.get('gst_label')
            gst_label = (str(raw_label).strip() if raw_label is not None else '') or None
        elif not has_tax_amounts and gst_percent > 0:
            gst_label = f'{gst_percent:g}% GST'
        else:
            gst_label = None

        cur.execute(
            """INSERT INTO po_line_items
                   (po_id, description_of_goods, ci_name, quantity, unit, rate, amount,
                    gst_percent, gst_label, cgst_amount, sgst_amount, igst_amount,
                    sort_order)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                po_id,
                (line.get('description_of_goods') or '').strip() or None,
                (line.get('ci_name') or '').strip() or None,
                qty,
                _normalize_unit(line.get('unit')),
                rate,
                amount,
                gst_percent if gst_percent else None,
                gst_label,
                cgst,
                sgst,
                igst if igst else None,
                i,
            )
        )
        inserted += 1
    return inserted


# ── Store ──────────────────────────────────────────────────────────────────────

def store_pos(pos: list, actor: dict | None = None) -> dict:
    """
    Persist a list of parsed PO dicts (from po_service.get_sample_po_data()).

    Returns:
        {
          "stored":     [voucher_no, ...],   # newly inserted
          "duplicates": [voucher_no, ...],   # already existed — skipped
          "errors":     [message, ...],      # parse errors or missing voucher
        }
    """
    con = _get_conn()
    cur = con.cursor()
    stored = []
    duplicates = []
    errors = []
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    approval = _approval_snapshot_for_actor(actor, now)

    try:
        migrate_po_schema(con)
        for po in pos:
            source = po.get('source_file', 'unknown')

            if po.get('error'):
                errors.append(f"{source}: {po['error']}")
                continue

            voucher_no = po.get('voucher_no')
            if not voucher_no:
                errors.append(f"{source}: voucher number not found")
                continue

            cur.execute(
                "SELECT id FROM po_headers WHERE voucher_no = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (voucher_no,)
            )
            if cur.fetchone():
                duplicates.append(voucher_no)
                print(f'[po_db] duplicate — skipping {voucher_no}')
                continue

            cur.execute(
                "INSERT INTO po_documents (file_name, imported_at) VALUES (%s, %s) RETURNING id",
                (source, now)
            )
            doc_id = cur.fetchone()['id']

            cur.execute(
                """INSERT INTO po_headers
                       (voucher_no, supplier_name, po_date, terms_of_payment,
                        terms_of_delivery, document_id, created_at, approval_status,
                        approved_by_user_id, approved_by_username, approved_at,
                        created_by_user_id, created_by_username)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (
                    voucher_no,
                    po.get('supplier_name'),
                    po.get('po_date'),
                    po.get('terms_of_payment'),
                    po.get('terms_of_delivery'),
                    doc_id,
                    now,
                    approval['approval_status'],
                    approval['approved_by_user_id'],
                    approval['approved_by_username'],
                    approval['approved_at'],
                    approval['created_by_user_id'],
                    approval['created_by_username'],
                )
            )
            po_id = cur.fetchone()['id']

            pdf_lines = []
            for line in po.get('lines', []):
                pdf_lines.append({
                    'description_of_goods': line.get('description_of_goods'),
                    'ci_name': line.get('ci_name'),
                    'quantity': line.get('quantity'),
                    'unit': line.get('unit'),
                    'rate': line.get('rate'),
                    'amount': line.get('amount'),
                })
            _insert_line_items(cur, po_id, pdf_lines)

            print(f'[po_db] stored {voucher_no} ({len(po.get("lines", []))} line items)')
            stored.append(voucher_no)

        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    return {'stored': stored, 'duplicates': duplicates, 'errors': errors}


# ── Fetch ──────────────────────────────────────────────────────────────────────

def get_all_pos() -> list:
    """
    Return all stored POs with their line items.

    Shape matches the po-preview response so the frontend can reuse buildPoSection():
        [
          {
            "voucher_no": ..., "supplier_name": ..., "po_date": ...,
            "terms_of_payment": ..., "terms_of_delivery": ..., "source_file": ...,
            "lines": [{"description_of_goods": ..., "ci_name": ..., "quantity": ...,
                        "unit": ..., "rate": ..., "amount": ...}, ...]
          },
          ...
        ]
    """
    # Ensure schema exists before selecting newly added columns
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        print("[po_db] get_all_pos: query start", flush=True)
        cur.execute("""
            SELECT
                h.id            AS po_id,
                h.voucher_no,
                h.supplier_name,
                h.po_date,
                h.terms_of_payment,
                h.terms_of_delivery,
                h.ship_to_detail_id,
                h.unit_name,
                h.unit_address,
                h.unit_gstn,
                h.unit_contact_no,
                h.unit_email,
                h.remarks,
                h.approval_status,
                h.approved_by_user_id,
                h.approved_by_username,
                h.approved_at,
                h.created_by_user_id,
                h.created_by_username,
                h.created_at,
                h.supplier_party_name_id,
                h.supplier_address,
                h.supplier_gstn,
                h.supplier_contact_no,
                h.supplier_email,
                COALESCE(NULLIF(TRIM(h.currency), ''), 'INR') AS currency,
                d.file_name     AS source_file,
                l.description_of_goods,
                l.ci_name,
                l.quantity,
                l.unit,
                l.rate,
                l.amount,
                l.gst_percent,
                l.gst_label,
                l.cgst_amount,
                l.sgst_amount,
                l.igst_amount,
                l.sort_order
            FROM po_headers h
            JOIN      po_documents  d ON d.id    = h.document_id
            LEFT JOIN po_line_items l ON l.po_id = h.id WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            ORDER BY h.id ASC, l.sort_order ASC
        """)
        rows = cur.fetchall()
        print(f"[po_db] get_all_pos: query ok rows={len(rows)}", flush=True)

        pos = {}
        order = []

        for row in rows:
            pid = row['po_id']
            if pid not in pos:
                pos[pid] = {
                    'id':                 pid,
                    'voucher_no':         row['voucher_no'],
                    'supplier_name':      row['supplier_name'],
                    'po_date':            row['po_date'],
                    'terms_of_payment':   row['terms_of_payment'],
                    'terms_of_delivery':  row['terms_of_delivery'],
                    'ship_to_detail_id':  row.get('ship_to_detail_id'),
                    'unit_name':          row.get('unit_name'),
                    'unit_address':       row.get('unit_address'),
                    'unit_gstn':          row.get('unit_gstn'),
                    'unit_contact_no':    row.get('unit_contact_no'),
                    'unit_email':         row.get('unit_email'),
                    'remarks':            row.get('remarks'),
                    'approval_status':    _approval_label(row.get('approval_status')),
                    'approved_by_user_id': row.get('approved_by_user_id'),
                    'approved_by_username': row.get('approved_by_username'),
                    'approved_at':        row.get('approved_at'),
                    'created_by_user_id': row.get('created_by_user_id'),
                    'created_by_username': row.get('created_by_username'),
                    'created_at':         row.get('created_at'),
                    'supplier_party_name_id': row.get('supplier_party_name_id'),
                    'supplier_address':   row.get('supplier_address'),
                    'supplier_gstn':      row.get('supplier_gstn'),
                    'supplier_contact_no':row.get('supplier_contact_no'),
                    'supplier_email':     row.get('supplier_email'),
                    'currency':           row.get('currency') or DEFAULT_CURRENCY,
                    'source_file':        row['source_file'],
                    'lines':              [],
                }
                order.append(pid)
            # Do not key line existence off description text (it may be blank/NULL).
            if row.get('sort_order') is not None:
                pos[pid]['lines'].append({
                    'description_of_goods': row.get('description_of_goods') or '',
                    'ci_name':              row.get('ci_name'),
                    'quantity':             row.get('quantity') or 0,
                    'unit':                 row.get('unit') or '',
                    'rate':                 row.get('rate') or 0,
                    'amount':               row.get('amount') or 0,
                    'gst_percent':          row.get('gst_percent') or 0,
                    'gst_label':            row.get('gst_label'),
                    'cgst_amount':          row.get('cgst_amount') or 0,
                    'sgst_amount':          row.get('sgst_amount') or 0,
                    'igst_amount':          row.get('igst_amount') or 0,
                })

        return [pos[pid] for pid in order]
    finally:
        con.close()


def get_po_by_id(po_id: int) -> dict | None:
    """Return a single PO with line items, or None if not found."""
    # Ensure schema exists before selecting newly added columns
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT
                h.id            AS po_id,
                h.voucher_no,
                h.supplier_name,
                h.po_date,
                h.terms_of_payment,
                h.terms_of_delivery,
                h.ship_to_detail_id,
                h.unit_name,
                h.unit_address,
                h.unit_gstn,
                h.unit_contact_no,
                h.unit_email,
                h.remarks,
                h.approval_status,
                h.approved_by_user_id,
                h.approved_by_username,
                h.approved_at,
                h.created_by_user_id,
                h.created_by_username,
                h.created_at,
                h.supplier_party_name_id,
                h.supplier_address,
                h.supplier_gstn,
                h.supplier_contact_no,
                h.supplier_email,
                COALESCE(NULLIF(TRIM(h.currency), ''), 'INR') AS currency,
                d.file_name     AS source_file,
                l.description_of_goods,
                l.ci_name,
                l.quantity,
                l.unit,
                l.rate,
                l.amount,
                l.gst_percent,
                l.gst_label,
                l.cgst_amount,
                l.sgst_amount,
                l.igst_amount,
                l.sort_order
            FROM po_headers h
            JOIN      po_documents  d ON d.id    = h.document_id
            LEFT JOIN po_line_items l ON l.po_id = h.id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND h.id = %s
            ORDER BY l.sort_order ASC
        """, (po_id,))
        rows = cur.fetchall()
        if not rows:
            return None

        first = rows[0]
        po = {
            'id':                 first['po_id'],
            'voucher_no':         first['voucher_no'],
            'supplier_name':      first['supplier_name'],
            'po_date':            first['po_date'],
            'terms_of_payment':   first['terms_of_payment'],
            'terms_of_delivery':  first['terms_of_delivery'],
            'ship_to_detail_id':  first.get('ship_to_detail_id'),
            'unit_name':          first.get('unit_name'),
            'unit_address':       first.get('unit_address'),
            'unit_gstn':          first.get('unit_gstn'),
            'unit_contact_no':    first.get('unit_contact_no'),
            'unit_email':         first.get('unit_email'),
            'remarks':            first.get('remarks'),
            'approval_status':    _approval_label(first.get('approval_status')),
            'approved_by_user_id': first.get('approved_by_user_id'),
            'approved_by_username': first.get('approved_by_username'),
            'approved_at':        first.get('approved_at'),
            'created_by_user_id': first.get('created_by_user_id'),
            'created_by_username': first.get('created_by_username'),
            'created_at':         first.get('created_at'),
            'supplier_party_name_id': first.get('supplier_party_name_id'),
            'supplier_address':   first.get('supplier_address'),
            'supplier_gstn':      first.get('supplier_gstn'),
            'supplier_contact_no':first.get('supplier_contact_no'),
            'supplier_email':     first.get('supplier_email'),
            'currency':           first.get('currency') or DEFAULT_CURRENCY,
            'source_file':        first['source_file'],
            'lines':              [],
        }
        for row in rows:
            if row.get('sort_order') is not None:
                po['lines'].append({
                    'description_of_goods': row.get('description_of_goods') or '',
                    'ci_name':              row.get('ci_name'),
                    'quantity':             row.get('quantity') or 0,
                    'unit':                 row.get('unit') or '',
                    'rate':                 row.get('rate') or 0,
                    'amount':               row.get('amount') or 0,
                    'gst_percent':          row.get('gst_percent') or 0,
                    'gst_label':            row.get('gst_label'),
                    'cgst_amount':          row.get('cgst_amount') or 0,
                    'sgst_amount':          row.get('sgst_amount') or 0,
                    'igst_amount':          row.get('igst_amount') or 0,
                })
        return po
    finally:
        con.close()


def list_po_approvals(status: str | None = None) -> list[dict]:
    rows = get_all_pos()
    wanted = None
    if status in (PO_APPROVAL_PENDING, PO_APPROVAL_APPROVED):
        wanted = status
    out = []
    for row in rows:
        state = _approval_label(row.get('approval_status'))
        if wanted and state != wanted:
            continue
        row['approval_status'] = state
        out.append(row)
    out.sort(
        key=lambda r: (
            str(r.get('created_at') or ''),
            int(r.get('id') or 0),
        ),
        reverse=True,
    )
    return out


def get_pending_po_approval_count() -> int:
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT COUNT(*)::int AS cnt
            FROM po_headers
            WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND COALESCE(NULLIF(TRIM(approval_status), ''), %s) = %s
            """,
            (PO_APPROVAL_APPROVED, PO_APPROVAL_PENDING),
        )
        row = cur.fetchone() or {}
        return int(row.get('cnt') or 0)
    finally:
        con.close()


def get_po_approval_history(po_id: int) -> list[dict]:
    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, po_id, voucher_no, previous_status, new_status,
                   approved_by_user_id, approved_by_username, approved_at, created_at
            FROM po_approval_history
            WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND po_id = %s
            ORDER BY approved_at DESC, id DESC
            """,
            (po_id,),
        )
        return cur.fetchall() or []
    finally:
        con.close()


def _insert_po_approval_history(
    cur,
    *,
    po_id: int,
    voucher_no: str | None,
    previous_status: str | None,
    new_status: str,
    approved_by_user_id: int | None,
    approved_by_username: str | None,
    approved_at: str,
) -> None:
    cur.execute(
        """
        INSERT INTO po_approval_history (
            po_id, voucher_no, previous_status, new_status,
            approved_by_user_id, approved_by_username, approved_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            po_id,
            voucher_no,
            previous_status,
            new_status,
            approved_by_user_id,
            approved_by_username,
            approved_at,
        ),
    )


def approve_po(po_id: int, actor: dict | None) -> dict:
    if _actor_role(actor) != 'owner':
        raise PermissionError('Only owner users can approve POs')

    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, voucher_no, approval_status, approved_by_user_id,
                   approved_by_username, approved_at, company_id
            FROM po_headers
            WHERE id = %s
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            FOR UPDATE
            """,
            (po_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f'PO {po_id} not found')

        current = _approval_label(row.get('approval_status'))
        if current == PO_APPROVAL_APPROVED:
            con.commit()
            return {
                'ok': True,
                'id': int(row['id']),
                'voucher_no': row.get('voucher_no'),
                'approval_status': PO_APPROVAL_APPROVED,
                'approved_by_user_id': row.get('approved_by_user_id'),
                'approved_by_username': row.get('approved_by_username'),
                'approved_at': row.get('approved_at'),
                'already_approved': True,
            }

        approved_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        approved_by_user_id = _actor_user_id(actor)
        approved_by_username = _actor_username(actor)
        cur.execute(
            """
            UPDATE po_headers
            SET approval_status = %s,
                approved_by_user_id = %s,
                approved_by_username = %s,
                approved_at = %s
            WHERE id = %s
            """,
            (
                PO_APPROVAL_APPROVED,
                approved_by_user_id,
                approved_by_username,
                approved_at,
                po_id,
            ),
        )
        _insert_po_approval_history(
            cur,
            po_id=po_id,
            voucher_no=row.get('voucher_no'),
            previous_status=current,
            new_status=PO_APPROVAL_APPROVED,
            approved_by_user_id=approved_by_user_id,
            approved_by_username=approved_by_username,
            approved_at=approved_at,
        )
        con.commit()
        return {
            'ok': True,
            'id': int(po_id),
            'voucher_no': row.get('voucher_no'),
            'approval_status': PO_APPROVAL_APPROVED,
            'approved_by_user_id': approved_by_user_id,
            'approved_by_username': approved_by_username,
            'approved_at': approved_at,
            'already_approved': False,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def reject_po(po_id: int, actor: dict | None, reason: str | None = None) -> dict:
    if _actor_role(actor) != 'owner':
        raise PermissionError('Only owner users can reject POs')

    ensure_po_tables()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, voucher_no, approval_status
            FROM po_headers
            WHERE id = %s
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            FOR UPDATE
            """,
            (po_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f'PO {po_id} not found')

        current = _approval_label(row.get('approval_status'))
        if current == PO_APPROVAL_APPROVED:
            raise ValueError('Approved POs cannot be rejected')

        acted_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        acted_by_user_id = _actor_user_id(actor)
        acted_by_username = _actor_username(actor)
        if current != PO_APPROVAL_REJECTED:
            cur.execute(
                """
                UPDATE po_headers
                SET approval_status = %s,
                    approved_by_user_id = NULL,
                    approved_by_username = NULL,
                    approved_at = NULL
                WHERE id = %s
                """,
                (PO_APPROVAL_REJECTED, po_id),
            )
            _insert_po_approval_history(
                cur,
                po_id=po_id,
                voucher_no=row.get('voucher_no'),
                previous_status=current,
                new_status=PO_APPROVAL_REJECTED,
                approved_by_user_id=acted_by_user_id,
                approved_by_username=acted_by_username,
                approved_at=acted_at,
            )
        con.commit()
        out = get_po_by_id(po_id) or {'id': po_id, 'voucher_no': row.get('voucher_no')}
        out['rejection_reason'] = reason
        return out
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Create / Update / Delete ────────────────────────────────────────────────────

def _resolve_party_name_id(data: dict) -> int:
    """Accept party_name_id, party_id, or supplier_party_name_id from the client."""
    for key in ('party_name_id', 'party_id', 'supplier_party_name_id'):
        val = data.get(key)
        if val is None or val == '':
            continue
        try:
            return int(val)
        except (TypeError, ValueError):
            raise ValueError(f'{key} must be a number')
    raise ValueError(
        'party_name_id is required. Please select a supplier from the dropdown.'
    )


def create_po(data: dict, actor: dict | None = None) -> dict:
    """
    Manually create a new PO.
    Voucher number is allocated server-side from Ship To unit + PO date,
    unless temporary historical voucher entry is enabled and requested.
    Returns {id, voucher_no}.
    """
    raw_lines = list(data.get('lines') or [])
    lines = _clean_lines(raw_lines)
    print(f'[po_db] CREATE PO: {len(raw_lines)} line(s) received, {len(lines)} valid')
    if raw_lines and not lines:
        raise ValueError('Line items were submitted but none were valid (each needs a description or CI name)')
    if not lines:
        raise ValueError('At least one line item is required')

    ensure_po_tables()
    currency = _normalize_currency(data.get('currency'))

    con = _get_conn()
    cur = con.cursor()
    voucher_no = None
    try:
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        approval = _approval_snapshot_for_actor(actor, now)

        ship_to_detail_id = data.get('ship_to_detail_id')
        unit_snapshot = None
        if ship_to_detail_id is None:
            raise ValueError('ship_to_detail_id is required')
        try:
            ship_to_detail_id = int(ship_to_detail_id)
        except (TypeError, ValueError):
            raise ValueError('ship_to_detail_id must be a number')
        unit_snapshot = get_ship_to_detail_by_id(ship_to_detail_id)
        if not unit_snapshot or not unit_snapshot.get('is_active'):
            raise ValueError('Invalid Ship To Detail selection')

        po_date = data.get('po_date')
        use_historical = bool(
            ALLOW_HISTORICAL_PO_VOUCHER_ENTRY
            and data.get('use_historical_voucher')
        )
        if use_historical:
            voucher_no = validate_historical_po_voucher(
                cur, data.get('voucher_no') or '', ship_to_detail_id
            )
        else:
            voucher_no = _allocate_voucher_no(cur, ship_to_detail_id, po_date)

        supplier_party_name_id = _resolve_party_name_id(data)
        supplier_snapshot = get_supplier_detail_by_party_id(supplier_party_name_id)
        if not supplier_snapshot:
            raise ValueError('Invalid Supplier selection')
        print(
            f'[po_db] CREATE PO {voucher_no}: party_name_id={supplier_party_name_id} '
            f'supplier={supplier_snapshot.get("name")!r}'
            f'{" [historical]" if use_historical else ""}',
            flush=True,
        )

        cur.execute(
            'INSERT INTO po_documents (file_name, imported_at) VALUES (%s, %s) RETURNING id',
            ('manual', now)
        )
        doc_id = cur.fetchone()['id']

        cur.execute(
            """INSERT INTO po_headers
                   (voucher_no, supplier_name, po_date, terms_of_payment,
                    terms_of_delivery, ship_to_detail_id,
                    unit_name, unit_address, unit_gstn, unit_contact_no, unit_email,
                    remarks, currency,
                    supplier_party_name_id, supplier_address, supplier_gstn, supplier_contact_no, supplier_email,
                    document_id, created_at, approval_status,
                    approved_by_user_id, approved_by_username, approved_at,
                    created_by_user_id, created_by_username)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (
                voucher_no,
                (supplier_snapshot or {}).get('name') or data.get('supplier_name'),
                po_date,
                data.get('terms_of_payment'),
                data.get('terms_of_delivery'),
                ship_to_detail_id,
                (unit_snapshot or {}).get('name'),
                (unit_snapshot or {}).get('address'),
                (unit_snapshot or {}).get('gstn'),
                (unit_snapshot or {}).get('contact_no'),
                (unit_snapshot or {}).get('email'),
                data.get('remarks'),
                currency,
                supplier_party_name_id,
                (supplier_snapshot or {}).get('address'),
                (supplier_snapshot or {}).get('gstn'),
                (supplier_snapshot or {}).get('contact_no'),
                (supplier_snapshot or {}).get('email'),
                doc_id,
                now,
                approval['approval_status'],
                approval['approved_by_user_id'],
                approval['approved_by_username'],
                approval['approved_at'],
                approval['created_by_user_id'],
                approval['created_by_username'],
            )
        )
        po_id = cur.fetchone()['id']
        print(f'[po_db] CREATE PO {voucher_no}: header inserted po_id={po_id}', flush=True)
        inserted = _insert_line_items(cur, po_id, lines)
        if inserted != len(lines):
            raise ValueError(f'Expected to save {len(lines)} line item(s) but saved {inserted}')

        con.commit()
        print(f'[po_db] created {voucher_no} (po_id={po_id}, {inserted} line items)', flush=True)
        return {
            'id': po_id,
            'voucher_no': voucher_no,
            'line_items': inserted,
            'currency': currency,
            'approval_status': approval['approval_status'],
        }
    except pg_errors.UniqueViolation as exc:
        con.rollback()
        if voucher_no:
            raise ValueError(f'PO Voucher No. {voucher_no} already exists.') from exc
        raise ValueError('Voucher number conflict — please try saving again') from exc
    except Exception as exc:
        print(f'[CREATE PO ERROR]: {exc!r}', flush=True)
        traceback.print_exc()
        con.rollback()
        raise
    finally:
        con.close()


def update_po(po_id: int, data: dict) -> None:
    """
    Update PO header and replace all line items.
    Retains the original voucher number; Ship To unit cannot be changed.
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        ensure_po_tables()
        cur.execute(
            'SELECT id, voucher_no, ship_to_detail_id FROM po_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',
            (po_id,),
        )
        existing = cur.fetchone()
        if not existing:
            raise ValueError(f'PO {po_id} not found')

        voucher_no = (existing['voucher_no'] or '').strip()
        if not voucher_no:
            raise ValueError('Existing PO is missing a voucher number')

        currency = _normalize_currency(data.get('currency'))

        ship_to_detail_id = data.get('ship_to_detail_id')
        if ship_to_detail_id is None:
            raise ValueError('ship_to_detail_id is required')
        try:
            ship_to_detail_id = int(ship_to_detail_id)
        except (TypeError, ValueError):
            raise ValueError('ship_to_detail_id must be a number')
        if ship_to_detail_id != int(existing['ship_to_detail_id'] or 0):
            raise ValueError(
                'Cannot change Ship To Unit on an existing PO — the voucher number is tied to the unit.'
            )

        unit_snapshot = get_ship_to_detail_by_id(ship_to_detail_id)
        if not unit_snapshot or not unit_snapshot.get('is_active'):
            raise ValueError('Invalid Ship To Detail selection')

        supplier_party_name_id = _resolve_party_name_id(data)
        supplier_snapshot = get_supplier_detail_by_party_id(supplier_party_name_id)
        if not supplier_snapshot:
            raise ValueError('Invalid Supplier selection')

        cur.execute(
            """UPDATE po_headers
               SET supplier_name = %s, po_date = %s,
                   terms_of_payment = %s, terms_of_delivery = %s,
                   ship_to_detail_id = %s,
                   unit_name = %s, unit_address = %s, unit_gstn = %s,
                   unit_contact_no = %s, unit_email = %s,
                   remarks = %s, currency = %s,
                   supplier_party_name_id = %s,
                   supplier_address = %s,
                   supplier_gstn = %s,
                   supplier_contact_no = %s,
                   supplier_email = %s
               WHERE id = %s""",
            (
                (supplier_snapshot or {}).get('name') or data.get('supplier_name'),
                data.get('po_date'),
                data.get('terms_of_payment'),
                data.get('terms_of_delivery'),
                ship_to_detail_id,
                (unit_snapshot or {}).get('name'),
                (unit_snapshot or {}).get('address'),
                (unit_snapshot or {}).get('gstn'),
                (unit_snapshot or {}).get('contact_no'),
                (unit_snapshot or {}).get('email'),
                data.get('remarks'),
                currency,
                supplier_party_name_id,
                (supplier_snapshot or {}).get('address'),
                (supplier_snapshot or {}).get('gstn'),
                (supplier_snapshot or {}).get('contact_no'),
                (supplier_snapshot or {}).get('email'),
                po_id,
            )
        )

        lines = _clean_lines(data.get('lines') or [])
        cur.execute('DELETE FROM po_line_items WHERE po_id = %s', (po_id,))
        inserted = _insert_line_items(cur, po_id, lines)

        con.commit()
        print(f'[po_db] updated po_id={po_id} → {voucher_no} ({inserted} line items)', flush=True)
    except Exception as exc:
        print(f'[UPDATE PO ERROR] po_id={po_id}: {exc!r}', flush=True)
        traceback.print_exc()
        con.rollback()
        raise
    finally:
        con.close()


def delete_po(po_id: int) -> None:
    """
    Delete a PO and cascade to its line items and source document.
    Raises ValueError if PO not found.
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute('SELECT document_id FROM po_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT', (po_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError(f'PO {po_id} not found')
        doc_id = row['document_id']

        # Archive before anything goes, on this cursor so it shares the
        # transaction: if the delete rolls back the archive does too, and the
        # two can never disagree. This is the record that did not exist on
        # 14 August, which is why 283 POs vanished with no trace of who or why.
        audit.capture(cur, 'po_headers', po_id)
        cur.execute('DELETE FROM po_line_items WHERE po_id = %s',  (po_id,))
        cur.execute('DELETE FROM po_headers    WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',     (po_id,))
        if doc_id:
            cur.execute('DELETE FROM po_documents WHERE id = %s', (doc_id,))

        con.commit()
        print(f'[po_db] deleted po_id={po_id}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_pending_po(po_id: int, actor: dict | None) -> dict:
    if _actor_role(actor) != 'owner':
        raise PermissionError('Only owner users can delete POs from approvals')

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, document_id, voucher_no, approval_status
            FROM po_headers
            WHERE id = %s
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            FOR UPDATE
            """,
            (po_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f'PO {po_id} not found')
        current = _approval_label(row.get('approval_status'))
        if current == PO_APPROVAL_APPROVED:
            raise ValueError('Approved POs cannot be deleted from approvals')
        acted_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        _insert_po_approval_history(
            cur,
            po_id=po_id,
            voucher_no=row.get('voucher_no'),
            previous_status=current,
            new_status='deleted',
            approved_by_user_id=_actor_user_id(actor),
            approved_by_username=_actor_username(actor),
            approved_at=acted_at,
        )
        audit.capture(cur, 'po_headers', po_id)
        cur.execute('DELETE FROM po_line_items WHERE po_id = %s', (po_id,))
        cur.execute('DELETE FROM po_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT', (po_id,))
        if row.get('document_id'):
            cur.execute('DELETE FROM po_documents WHERE id = %s', (row['document_id'],))
        con.commit()
        return {'ok': True, 'id': int(po_id), 'voucher_no': row.get('voucher_no')}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

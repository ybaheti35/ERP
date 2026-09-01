import os
import json
import re
import traceback
import psycopg
from decimal import Decimal
from datetime import date as _date, datetime as _datetime
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
import http.server
import socketserver
import sys
import time as _perf_time
import pdfplumber
import secrets
from datetime import datetime, date

# Allow importing sibling modules (po_service, po_parser)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit
import po_service
import po_db
import request_perf
import schema_once
import invoice_db
import po_fulfillment
import zone_placement
import permissions
import passwords
import po_pdf
import invoice_in_suggestions
import ims_locations
import ims_transfers
import production_wip_suggestions
import pi_uploads
import pi_upload_parser
import order_docs
import buyer_po_parser
import final_invoice_parser
import export_buyers
import export_entries
import accounts_reports
import electricity_readings
import insurance
import crm
import advance_licenses
import pi_documents
import tasks
import task_scores
import notifications
import worker
import dashboards
import vision_extract

from paths import FRONTEND_DIR, UPLOADS_DIR, PROJECT_ROOT
DIR  = FRONTEND_DIR
PORT = int(os.environ.get("PORT", 8083))

CORS_HEADERS = {
    'Access-Control-Allow-Origin':  '*',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Authorization',
}

SESSIONS = {}

# Roles a user may be created or edited with. manager, staff, employee and
# the read-only production role were removed; an account still holding one of them
# normalises to permissions.ROLE_NONE and is refused everywhere until an owner
# reassigns it (see permissions.normalize_role).
# Derived from permissions.ROLES rather than restated. Keeping a second hand-
# written list here is what let the DB CHECK constraint fall behind the code and
# reject inventory_manager.
ERP_ALLOWED_USER_ROLES = frozenset(permissions.ROLES)

_ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED = False


def _ensure_erp_users_role_constraint(cur):
    """
    Point erp_users.role CHECK at the current role list.

    NOT VALID, and that is the whole point. A plain ADD CONSTRAINT validates the
    existing table, so the moment a role was retired every account still holding
    it made the ALTER fail. The failure aborted the transaction, which rolled the
    preceding DROP back, so the OLD constraint survived — one that predated
    inventory_manager and rejected it. That is what "violates check constraint
    erp_users_role_check" on a brand-new Inventory Manager was.

    Worse, the aborted transaction poisoned the caller: _seed_*_user() calls this
    on a shared cursor and then INSERTs, so a failure here took the seeders down
    with it.

    NOT VALID enforces the list on every INSERT and UPDATE from now on while
    leaving legacy rows untouched — which is what we want, since an account on a
    retired role has to stay visible on the Users page to be reassigned. It is
    not silently rewritten to some other role.

    The SAVEPOINT keeps any remaining failure local to this statement.
    """
    global _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED
    if _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED:
        return
    allowed = ",".join(f"'{r}'" for r in sorted(ERP_ALLOWED_USER_ROLES))
    try:
        cur.execute("SAVEPOINT erp_role_check")
        cur.execute("ALTER TABLE erp_users DROP CONSTRAINT IF EXISTS erp_users_role_check")
        cur.execute(
            f"""ALTER TABLE erp_users ADD CONSTRAINT erp_users_role_check
                CHECK (role IN ({allowed})) NOT VALID"""
        )
        cur.execute("RELEASE SAVEPOINT erp_role_check")
        # Only now — a failed attempt should be retried by the next caller
        # rather than being remembered as done for the life of the process.
        _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED = True
    except Exception as exc:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT erp_role_check")
        except Exception:
            pass
        print(f"[erp_users] role constraint migrate: {exc}", flush=True)


# Ensured once per process so Order Sheet → Production Sheet sync can persist confirm_date.
_PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED = False

# Ensured once per process. Finished-product matching for export PI lines is
# temporarily non-blocking at approval — matched_product_id/product_match_status
# let unmatched lines still be identified downstream for later resolution.
_PRODUCTION_PI_PRODUCT_MATCH_ENSURE_ATTEMPTED = False


def _ensure_production_sheet_confirm_date_column(cur):
    """Add confirm_date / line fields if missing (PostgreSQL). Safe no-op when columns exist."""
    global _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED
    if _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED:
        return
    try:
        for ddl in (
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS confirm_date DATE",
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS packing_type TEXT",
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS label TEXT",
        ):
            cur.execute(ddl)
    except Exception as exc:
        print(f"[production_sheet] schema column ensure: {exc}", flush=True)
    finally:
        _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED = True



def _ensure_production_pi_finished_date_column(con) -> None:
    """Ensure production_pi_details schema (finished_date, line fields). Idempotent."""
    _ensure_production_pi_finished_date_column_once(con)


@schema_once.once_per_process
def _ensure_production_pi_finished_date_column_once(con) -> None:
    try:
        with con.cursor() as cur:
            for ddl in (
                "ALTER TABLE production_pi_details "
                "ADD COLUMN IF NOT EXISTS finished_date DATE",
                "ALTER TABLE production_pi_details "
                "ADD COLUMN IF NOT EXISTS packing_type TEXT",
                "ALTER TABLE production_pi_details "
                "ADD COLUMN IF NOT EXISTS label TEXT",
            ):
                cur.execute(ddl)
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        print(f"[production_pi_details] schema ensure: {exc}", flush=True)
        raise


def _ensure_production_pi_upload_source_columns(con) -> None:
    _ensure_production_pi_upload_source_columns_once(con)


@schema_once.once_per_process
def _ensure_production_pi_upload_source_columns_once(con) -> None:
    try:
        with con.cursor() as cur:
            for ddl in (
                "ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS source_pi_upload_id BIGINT",
                "ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS source_pi_upload_line_id BIGINT",
                "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS source_pi_upload_id BIGINT",
                "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS source_pi_upload_line_id BIGINT",
            ):
                cur.execute(ddl)
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        print(f"[production_pi_details] source columns ensure: {exc}", flush=True)
        raise


def _ensure_production_pi_product_match_columns(cur) -> None:
    """Add matched_product_id / product_match_status if missing. Safe no-op when columns exist."""
    global _PRODUCTION_PI_PRODUCT_MATCH_ENSURE_ATTEMPTED
    if _PRODUCTION_PI_PRODUCT_MATCH_ENSURE_ATTEMPTED:
        return
    try:
        for ddl in (
            "ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS matched_product_id BIGINT",
            "ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS product_match_status TEXT",
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS matched_product_id BIGINT",
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS product_match_status TEXT",
        ):
            cur.execute(ddl)
    except Exception as exc:
        print(f"[production_pi_details] product-match columns ensure: {exc}", flush=True)
    finally:
        _PRODUCTION_PI_PRODUCT_MATCH_ENSURE_ATTEMPTED = True


PI_ALLOWED_UNITS = frozenset({"Kgs", "Pcs", "Ltrs", "MT"})
PI_PACKING_TYPES = frozenset({"White", "Color", "Polymer"})


def _validate_production_pi_line(data):
    """Validate optional line-level unit and packing_type. Returns error message or None."""
    unit = (data.get('unit') or '').strip()
    if unit and unit not in PI_ALLOWED_UNITS:
        return 'unit must be one of: Kgs, Pcs, Ltrs, MT'
    packing = (data.get('packing_type') or '').strip()
    if packing and packing not in PI_PACKING_TYPES:
        return 'packing_type must be one of: White, Color, Polymer'
    return None


def _normalize_production_pi_line(data):
    """Normalize line-level optional fields on a PI payload dict (in place)."""
    unit = (data.get('unit') or '').strip()
    data['unit'] = unit or None
    packing = (data.get('packing_type') or '').strip()
    data['packing_type'] = packing or None
    label = data.get('label')
    data['label'] = (str(label).strip() if label is not None else '') or None


# Machines allowed on job cards created from Production Sheet.
JOB_CARD_ALLOWED_MACHINES = frozenset({"F1", "A1", "C1", "LAB 1", "LAB 2", "W 1"})
JOB_CARD_PACKING_TYPES = frozenset({"White", "Colour", "Polymer"})


def _job_card_derive_production_status(planned: float, actual: float) -> str:
    """Pending / Partially Completed / Completed from planned vs cumulative actual."""
    try:
        pl = float(planned or 0)
        ac = float(actual or 0)
    except (TypeError, ValueError):
        return "Pending"
    if ac <= 0:
        return "Pending"
    if ac < pl:
        return "Partially Completed"
    return "Completed"


def _allocation_status_key(ordered: float, assigned: float, produced: float) -> str:
    try:
        o = float(ordered or 0)
        a = float(assigned or 0)
        p = float(produced or 0)
    except (TypeError, ValueError):
        return "not_started"
    if o > 0:
        if p >= o:
            return "completed"
        if a <= 0:
            return "not_started"
        if a < o:
            return "partially_assigned"
        return "fully_assigned"
    if a <= 0:
        return "not_started"
    return "partially_assigned"


def _allocation_status_label(key: str) -> str:
    return {
        "not_started": "Not Started",
        "partially_assigned": "Partially Assigned",
        "fully_assigned": "Fully Assigned",
        "completed": "Completed",
    }.get(key, "Not Started")


def _ensure_job_card_tables(con) -> None:
    """Migrate/create production_job_cards for Production Sheet–linked job cards."""
    _ensure_job_card_tables_once(con)


@schema_once.once_per_process
def _ensure_job_card_tables_once(con) -> None:
    """Migrate/create production_job_cards for Production Sheet–linked job cards."""
    try:
        with con.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS production_job_cards (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY
                )
                """
            )
            alter_cols = [
                ("job_card_no", "TEXT"),
                ("production_sheet_id", "BIGINT"),
                ("pi_no", "TEXT"),
                ("product_name", "TEXT"),
                ("order_qty", "NUMERIC"),
                ("remaining_qty", "NUMERIC"),
                ("unit", "TEXT"),
                ("confirm_date", "DATE"),
                ("finished_date", "DATE"),
                ("machine", "TEXT"),
                ("operator_name", "TEXT"),
                ("shift_supervisor", "TEXT"),
                ("packing_white", "TEXT"),
                ("packing_color", "TEXT"),
                ("packing_polymer", "TEXT"),
                ("lot_number", "TEXT"),
                ("job_date", "DATE"),
                ("shift", "TEXT"),
                ("status", "TEXT"),
                ("notes", "TEXT"),
                ("production_qty", "NUMERIC"),
                ("packing_type", "TEXT"),
                ("actual_qty", "NUMERIC DEFAULT 0"),
                ("production_status", "TEXT DEFAULT 'Pending'"),
                ("completed_at", "TIMESTAMPTZ"),
                ("created_at", "TIMESTAMPTZ DEFAULT NOW()"),
                ("updated_at", "TIMESTAMPTZ DEFAULT NOW()"),
            ]
            for cname, ctyp in alter_cols:
                cur.execute(
                    f"ALTER TABLE production_job_cards "
                    f"ADD COLUMN IF NOT EXISTS {cname} {ctyp}"
                )

            cur.execute(
                """
                UPDATE production_job_cards
                SET production_qty = order_qty
                WHERE production_qty IS NULL AND order_qty IS NOT NULL
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS production_job_card_items (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  job_card_id BIGINT NOT NULL
                    REFERENCES production_job_cards(id) ON DELETE CASCADE,
                  product_name TEXT NOT NULL,
                  planned_qty NUMERIC NOT NULL,
                  unit TEXT,
                  linked_pi_no TEXT,
                  line_status TEXT DEFAULT 'Pending',
                  created_at TIMESTAMPTZ DEFAULT NOW(),
                  updated_at TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_job_card_items_card
                ON production_job_card_items(job_card_id)
                """
            )

            for col in ("job_date", "shift", "machine"):
                try:
                    cur.execute(
                        f"ALTER TABLE production_job_cards "
                        f"ALTER COLUMN {col} DROP NOT NULL"
                    )
                except Exception:
                    pass

            cur.execute(
                """
                UPDATE production_job_cards
                SET job_card_no = 'JC-' || LPAD(id::text, 6, '0')
                WHERE job_card_no IS NULL
                   OR TRIM(BTRIM(job_card_no::text)) = ''
                """
            )
            cur.execute(
                """
                UPDATE production_job_cards
                SET product_name = 'Legacy job card'
                WHERE product_name IS NULL
                   OR TRIM(BTRIM(product_name::text)) = ''
                """
            )

            cur.execute(
                "DROP INDEX IF EXISTS production_job_cards_unique_machine_shift"
            )
            try:
                cur.execute(
                    "ALTER TABLE production_job_cards "
                    "DROP CONSTRAINT IF EXISTS uq_job_card_slot"
                )
            except Exception:
                pass

            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS production_job_cards_job_card_no_uq
                ON production_job_cards(job_card_no)
                WHERE job_card_no IS NOT NULL
                  AND TRIM(BTRIM(job_card_no::text)) <> ''
                """
            )
            cur.execute(
                "DROP INDEX IF EXISTS production_job_cards_sheet_one_uq"
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS production_job_card_entries (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  job_card_id BIGINT NOT NULL
                    REFERENCES production_job_cards(id) ON DELETE CASCADE,
                  job_date DATE NOT NULL,
                  shift TEXT NOT NULL,
                  operator_name TEXT,
                  shift_supervisor TEXT,
                  packing_type TEXT,
                  lot_number TEXT,
                  notes TEXT,
                  created_at TIMESTAMPTZ DEFAULT NOW(),
                  updated_at TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            entry_cols = [
                ("job_card_id", "BIGINT"),
                ("job_date", "DATE"),
                ("shift", "TEXT"),
                ("operator_name", "TEXT"),
                ("shift_supervisor", "TEXT"),
                ("packing_type", "TEXT"),
                ("lot_number", "TEXT"),
                ("notes", "TEXT"),
                ("total_rm", "NUMERIC"),
                ("total_fg", "NUMERIC"),
                ("created_at", "TIMESTAMPTZ DEFAULT NOW()"),
                ("updated_at", "TIMESTAMPTZ DEFAULT NOW()"),
            ]
            for cname, ctyp in entry_cols:
                cur.execute(
                    f"ALTER TABLE production_job_card_entries "
                    f"ADD COLUMN IF NOT EXISTS {cname} {ctyp}"
                )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_job_card_entries_card
                ON production_job_card_entries(job_card_id)
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS production_job_card_entry_machines (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  entry_id BIGINT NOT NULL
                    REFERENCES production_job_card_entries(id) ON DELETE CASCADE,
                  machine TEXT NOT NULL,
                  mixer_qty NUMERIC,
                  quantity NUMERIC,
                  planned_qty NUMERIC,
                  actual_qty NUMERIC,
                  notes TEXT,
                  created_at TIMESTAMPTZ DEFAULT NOW(),
                  updated_at TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            machine_cols = [
                ("entry_id", "BIGINT"),
                ("machine", "TEXT"),
                ("mixer_qty", "NUMERIC"),
                ("quantity", "NUMERIC"),
                ("planned_qty", "NUMERIC"),
                ("actual_qty", "NUMERIC"),
                ("notes", "TEXT"),
                ("created_at", "TIMESTAMPTZ DEFAULT NOW()"),
                ("updated_at", "TIMESTAMPTZ DEFAULT NOW()"),
            ]
            for cname, ctyp in machine_cols:
                cur.execute(
                    f"ALTER TABLE production_job_card_entry_machines "
                    f"ADD COLUMN IF NOT EXISTS {cname} {ctyp}"
                )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_job_card_entry_machines_entry
                ON production_job_card_entry_machines(entry_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS production_job_card_entry_machine_rms (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  machine_line_id BIGINT NOT NULL
                    REFERENCES production_job_card_entry_machines(id) ON DELETE CASCADE,
                  rm_name TEXT NOT NULL,
                  rm_master_id BIGINT,
                  quantity NUMERIC NOT NULL,
                  created_at TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_job_card_entry_machine_rms_line
                ON production_job_card_entry_machine_rms(machine_line_id)
                """
            )
            cur.execute(
                """
                UPDATE production_job_card_entry_machines
                SET quantity = COALESCE(quantity, planned_qty, actual_qty, 0)
                WHERE quantity IS NULL
                """
            )

            cur.execute(
                """
                UPDATE production_job_cards
                SET actual_qty = COALESCE((
                      SELECT SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0))
                      FROM production_job_card_entries e
                      LEFT JOIN production_job_card_entry_machines m
                        ON m.entry_id = e.id
                      WHERE e.job_card_id = production_job_cards.id
                    ), 0),
                    production_status = CASE
                      WHEN COALESCE((
                        SELECT SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0))
                        FROM production_job_card_entries e
                        LEFT JOIN production_job_card_entry_machines m
                          ON m.entry_id = e.id
                        WHERE e.job_card_id = production_job_cards.id
                      ), 0) <= 0 THEN 'Pending'
                      WHEN COALESCE(production_qty, 0) <= 0 THEN 'Pending'
                      WHEN COALESCE((
                        SELECT SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0))
                        FROM production_job_card_entries e
                        LEFT JOIN production_job_card_entry_machines m
                          ON m.entry_id = e.id
                        WHERE e.job_card_id = production_job_cards.id
                      ), 0) < COALESCE(production_qty, 0)
                           THEN 'Partially Completed'
                      ELSE 'Completed'
                    END
                """
            )

        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        print(f"[job-cards] schema ensure: {exc}", flush=True)
        raise


def _parse_multipart(body: bytes, boundary: str) -> dict:
    """
    Parse a multipart/form-data body.
    Returns {field_name: (filename_or_None, bytes)}.
    """
    sep = b'--' + boundary.encode('latin-1')
    result = {}
    for chunk in body.split(sep):
        chunk = chunk.lstrip(b'\r\n')
        if not chunk or chunk.startswith(b'--'):
            continue
        try:
            raw_headers, content = chunk.split(b'\r\n\r\n', 1)
        except ValueError:
            continue
        if content.endswith(b'\r\n'):
            content = content[:-2]
        name = filename = None
        for line in raw_headers.decode('utf-8', errors='replace').splitlines():
            if 'content-disposition' in line.lower():
                for token in line.split(';'):
                    token = token.strip()
                    if token.lower().startswith('name='):
                        name = token[5:].strip('"\'')
                    elif token.lower().startswith('filename='):
                        filename = token[9:].strip('"\'')
        if name is not None:
            result[name] = (filename, content)
    return result


API_ROUTES = {
    '/api/ims/stock',
    '/api/ims/summary',
    '/api/ims/master',
    '/api/ims/in',
    '/api/ims/in-suggestions',
    '/api/ims/production-wip-suggestions',
    '/api/ims/out',
    '/api/ims/inventory',
    '/api/ims/fact-check',
    '/api/ims/product-history',
    '/api/ims/master/options',
    '/api/ims/master/search',
    '/api/ims/dropdown/handover-details',
    '/api/ims/dropdown/grades',
    '/api/ims/dropdown/categories',
    '/api/ims/dropdown/party-names',
    '/api/ims/dropdown/out-custom',
    '/api/ims/rm',
    '/api/ims/consumption',
    '/api/ims/product-breakdown',
    '/api/ims/stock-history-month',
    '/api/ims/finished-goods-summary',
    '/api/ims/finished-goods-history',
    '/api/ims/finished-goods-materials',
    '/api/ims/product-stock',
    '/api/ims/transfers',
    '/api/ims/stock-history',
    '/api/step2/po-preview',
    '/api/step2/store-pos',
    '/api/step2/all-pos',
    '/api/step2/po-approvals',
    '/api/step2/po-approvals/count',
    '/api/step2/upload-po',
    '/api/step2/po',
    '/api/step2/po-next-voucher',
    '/api/step2/upload-invoice',
    '/api/step2/all-invoices',
    '/api/step2/invoice',
    '/api/step2/invoice-list',
    '/api/step2/po-fulfillment',
    '/api/step2/zone/config',
    '/api/step2/zone/items',
    '/api/step2/zone/recommend',
    '/api/step2/zone/confirm',
    '/api/step2/zone/contents',
    '/api/step2/pallets/save',
    '/api/step2/pallets/saved',
    '/api/step2/pallets/all',
    '/api/step2/pallets/delete',
    '/api/step2/pallets/move',
    '/api/step2/zone/item/delete',
    '/api/production-pi',
    '/api/pi-uploads',
    '/api/production-sheet',
    '/api/login',
    '/api/logout',
    '/api/me',
    '/api/users',
    '/api/formulations/for-product',
}


def get_supabase_conn():
    """Return a psycopg connection to Supabase (Postgres). Rows are returned as dicts.

    Applies the authenticated request tenant GUC (app.company_id) for RLS isolation.
    """
    import tenancy
    return tenancy.get_conn()


def _norm_master_ci_name(s):
    """Normalize CI / item names for duplicate checks and fuzzy search."""
    import re
    if not s:
        return ""
    t = str(s).casefold()
    t = re.sub(r"[\s\-_/.,;:]+", " ", t)
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _score_master_ci_match(query, item_name, sku_code):
    """Return a relevance score in [0, 1] for a master row against a search query."""
    from difflib import SequenceMatcher

    q_norm = _norm_master_ci_name(query)
    if not q_norm:
        return 0.0

    name_norm = _norm_master_ci_name(item_name)
    sku_norm = _norm_master_ci_name(sku_code)
    best = 0.0

    for candidate in (name_norm, sku_norm):
        if not candidate:
            continue
        if candidate == q_norm:
            return 1.0
        if q_norm in candidate or candidate in q_norm:
            best = max(best, 0.9)
        best = max(best, SequenceMatcher(None, q_norm, candidate).ratio())

    q_compact = q_norm.replace(" ", "")
    for candidate in (name_norm, sku_norm):
        if not candidate:
            continue
        c_compact = candidate.replace(" ", "")
        if not c_compact:
            continue
        if q_compact == c_compact:
            best = max(best, 0.98)
        elif q_compact in c_compact or c_compact in q_compact:
            best = max(best, 0.88)
        best = max(best, SequenceMatcher(None, q_compact, c_compact).ratio())

    return best


class ERP_Handler(http.server.SimpleHTTPRequestHandler):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIR, **kwargs)

    # ------------------------------------------------------------------
    # Caching
    # ------------------------------------------------------------------
    def end_headers(self):
        """
        Force revalidation of the app shell on every request.

        SimpleHTTPRequestHandler sends only Last-Modified and no Cache-Control.
        With no explicit directive a browser falls back to HEURISTIC caching
        (roughly 10% of the document's age), so after a deploy users kept
        running the previous HTML/JS/CSS until the heuristic expired or they
        hard-reloaded — which surfaced as "the fix isn't live" on an app that
        had in fact already shipped.

        'no-cache' does not mean "don't store": the browser still caches and
        still gets a cheap 304 via Last-Modified, it just has to ask first.
        Applied to the page/script/style shell only — uploaded PDFs and images
        are content-addressed by name and keep the default behaviour.
        """
        path = self.path.split('?')[0]
        if path.startswith('/api/') or path.endswith(('.html', '.js', '.css')) or path.endswith('/'):
            self.send_header('Cache-Control', 'no-cache, must-revalidate')
        super().end_headers()

    # ------------------------------------------------------------------
    # CORS preflight
    # ------------------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------
    def do_GET(self):
        # TEMPORARY perf instrumentation (see request_perf.py).
        path = self.path.split('?')[0]
        if not path.startswith('/api/'):
            self._do_GET_routes()
            return
        request_perf.start('GET', path)
        try:
            self._do_GET_routes()
        finally:
            request_perf.finish()

    def _do_GET_routes(self):
        path = self.path.split('?')[0]

        if path.startswith('/api/'):
            if not permissions.ensure_api_permission(self, 'GET', path, SESSIONS):
                return

        if path == '/api/ims/stock':
            self._get_stock()
        elif path == '/api/ims/summary':
            self._get_summary()
        elif path == '/api/ims/master':
            self._get_master()
        elif path == '/api/ims/in':
            self._get_in()
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/review$', path)):
            self._get_in_suggestion_review(int(m.group(1)))
        elif path == '/api/ims/in-suggestions/review-flags':
            self._get_in_suggestion_review_flags()
        elif path == '/api/ims/in-suggestions':
            self._get_in_suggestions()
        elif path == '/api/ims/production-wip-suggestions':
            self._get_production_wip_suggestions()
        elif path == '/api/ims/out':
            self._get_out()
        elif path == '/api/ims/inventory':
            self._get_inventory()
        elif path == '/api/ims/fact-check':
            self._get_fact_check()
        elif path == '/api/ims/master/options':
            self._get_master_options()
        elif path == '/api/ims/master/search':
            self._get_master_search()
        elif path == '/api/ims/dropdown/handover-details':
            self._get_dropdown_items('handover_detail')
        elif path == '/api/ims/dropdown/grades':
            self._get_dropdown_items('grade')
        elif path == '/api/ims/dropdown/categories':
            self._get_dropdown_items('category')
        elif path == '/api/ims/dropdown/party-names':
            self._get_dropdown_items('party_name')
        elif path == '/api/ims/dropdown/out-custom':
            self._get_dropdown_items('out_custom')
        elif path == '/api/ims/rm':
            self._get_rm()
        elif path == '/api/ims/consumption':
            self._get_consumption()
        elif path == '/api/ims/product-breakdown':
            self._get_product_wise_breakdown()
        elif path == '/api/ims/stock-history-month':
            self._get_stock_history_month()
        elif path == '/api/ims/finished-goods-summary':
            self._get_finished_goods_summary()
        elif path == '/api/ims/finished-goods-history':
            self._get_finished_goods_history()
        elif path == '/api/ims/finished-goods-materials':
            self._get_finished_goods_materials()
        elif path == '/api/ims/product-stock':
            self._get_product_stock()
        elif path == '/api/ims/transfers':
            self._get_transfers()
        elif (m := re.match(r'^/api/ims/transfers/(\d+)$', path)):
            self._get_transfer(int(m.group(1)))
        elif path == '/api/ims/stock-history':
            self._get_stock_history()
        elif path == '/api/ims/product-history':
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            product_name = qs.get('product_name', [None])[0]
            if product_name:
                self._get_product_history(product_name)
            else:
                self.send_json({'error': 'product_name query param required'}, status=400)
        elif path == '/api/step2/po-preview':
            self._get_po_preview()
        elif path == '/api/step2/all-pos':
            self._get_all_pos()
        elif path == '/api/step2/po-approvals':
            self._get_po_approvals()
        elif path == '/api/step2/po-approvals/count':
            self._get_po_approvals_count()
        elif path == '/api/step2/ship-to-details':
            self._get_ship_to_details()
        elif path == '/api/step2/supplier-details':
            self._get_supplier_details()
        elif path == '/api/step2/po-next-voucher':
            self._get_po_next_voucher()
        elif path == '/api/step2/po-units':
            self._get_po_units()
        elif path == '/api/step2/all-invoices':
            self._get_all_invoices()
        elif path == '/api/step2/invoice-list':
            self._get_invoice_list()
        elif (m := re.match(r'^/api/step2/invoice/(\d+)/attachment/(coa|tds)$', path)):
            self._get_invoice_attachment(int(m.group(1)), m.group(2))
        elif path.startswith('/api/step2/invoice/'):
            try:
                inv_id = int(path.split('/')[-1])
                self._get_invoice_detail(inv_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path == '/api/step2/po-fulfillment':
            self._get_po_fulfillment()
        elif (m := re.match(r'^/api/step2/po/(\d+)/pdf$', path)):
            self._get_po_pdf(int(m.group(1)))
        elif (m := re.match(r'^/api/step2/po/(\d+)/approval-history$', path)):
            self._get_po_approval_history(int(m.group(1)))
        elif path == '/api/step2/zone/config':
            self._get_zone_config()
        elif path == '/api/step2/zone/items':
            self._get_zone_items()
        elif path == '/api/step2/zone/recommend':
            self._get_zone_recommend()
        elif path == '/api/step2/zone/contents':
            self._get_zone_contents()
        elif path == '/api/step2/pallets/saved':
            self._get_pallets_saved()
        elif path == '/api/step2/pallets/all':
            self._get_pallets_all()
        elif path == '/api/production-pi':
            self._get_production_pi()
        elif path == '/api/pi-uploads':
            self._get_pi_uploads()
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/history$', path)):
            self._get_pi_upload_history(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/file$', path)):
            self._get_pi_upload_file(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-uploads/(\d+)$', path)):
            self._get_pi_upload_detail(int(m.group(1)))
        elif (m := re.match(r'^/api/order-bundle/(buyer-po|final-invoice)/(\d+)/file$', path)):
            self._get_bundle_doc_file(
                order_docs.DOC_BUYER_PO if m.group(1) == 'buyer-po' else order_docs.DOC_FINAL_INVOICE,
                int(m.group(2)))
        elif (m := re.match(r'^/api/order-bundle/(buyer-po|final-invoice)/(\d+)$', path)):
            self._get_bundle_doc(
                order_docs.DOC_BUYER_PO if m.group(1) == 'buyer-po' else order_docs.DOC_FINAL_INVOICE,
                int(m.group(2)))
        elif path == '/api/electricity/readings':
            self._get_electricity_readings()
        elif path == '/api/electricity/summary':
            self._get_electricity_summary()
        elif path == '/api/crm/rai-products':
            self._get_crm_products()
        elif (m := re.match(r'^/api/crm/rai-products/(\d+)/file/(tds|msds)$', path)):
            self._get_crm_product_file(int(m.group(1)), m.group(2))
        elif path == '/api/crm/rai-development':
            self._get_crm_development()
        elif path == '/api/pi-documents':
            self._get_pi_documents()
        elif path == '/api/pi-documents/products':
            self.send_json({'ok': True, 'products': pi_documents.master_products()})
        elif path == '/api/pi-documents/options':
            self._get_pi_document_options()
        elif path == '/api/pi-documents/next-reference':
            self.send_json({'ok': True, 'reference': pi_documents.next_reference()})
        elif (m := re.match(r'^/api/pi-documents/(\d+)/pdf$', path)):
            self._get_pi_document_pdf(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-documents/(\d+)$', path)):
            self._get_pi_document(int(m.group(1)))
        elif path == '/api/advance-licenses':
            self._get_advance_licenses()
        elif (m := re.match(r'^/api/advance-licenses/(\d+)/usage$', path)):
            self._get_advance_license_usage(int(m.group(1)))
        elif (m := re.match(r'^/api/dashboards/([a-z]+)$', path)):
            self._get_dashboard(m.group(1))
        elif path == '/api/notifications':
            self._get_notifications()
        elif path == '/api/notifications/prefs':
            self._get_notification_prefs()
        elif path == '/api/worker/status':
            self._get_worker_status()
        elif path == '/api/worker/outbox':
            self._get_worker_outbox()
        elif path == '/api/audit/deletions':
            self._get_audit_deletions()
        elif (m := re.match(r'^/api/audit/deletions/(\d+)$', path)):
            self._get_audit_deletion(int(m.group(1)))
        elif path == '/api/audit/logins':
            self._get_audit_logins()
        elif path == '/api/analytics/usage':
            self._get_analytics_usage()
        elif path == '/api/tasks':
            self._get_tasks()
        elif path == '/api/tasks/options':
            self._get_tasks_options()
        elif path == '/api/tasks/counts':
            self._get_tasks_counts()
        elif path == '/api/tasks/people':
            self._get_tasks_people()
        elif path == '/api/tasks/workload':
            self._get_tasks_workload()
        elif path == '/api/tasks/scorecard':
            self._get_task_scorecard()
        elif (m := re.match(r'^/api/tasks/(\d+)$', path)):
            self._get_task(int(m.group(1)))
        elif path == '/api/crm/tracking/buyers':
            self._get_crm_tracking_buyers()
        elif path == '/api/crm/tracking':
            self._get_crm_tracking()
        elif path == '/api/accounts/insurance':
            self._get_insurance_policies()
        elif path == '/api/accounts/fx-rate':
            self._get_accounts_fx_rate()
        elif path == '/api/accounts/options':
            self._get_accounts_options()
        elif path == '/api/accounts/checklist':
            self._get_accounts_checklist()
        elif (m := re.match(r'^/api/accounts/(inward|forward|due-dates)$', path)):
            self._get_accounts_sheet(m.group(1))
        elif path == '/api/export-entries':
            self._get_export_entries()
        elif path == '/api/export-buyers':
            self._get_export_buyers()
        elif (m := re.match(r'^/api/export-buyers/(\d+)$', path)):
            self._get_export_buyer(int(m.group(1)))
        elif path == '/api/export-lookup/parties':
            self._get_export_lookup_parties()
        elif path == '/api/export-lookup/pis':
            self._get_export_lookup_pis()
        elif (m := re.match(r'^/api/export-lookup/pi/(\d+)$', path)):
            self._get_export_lookup_pi_context(int(m.group(1)))
        elif (m := re.match(r'^/api/production-sheet/(\d+)/allocation$', path)):
            self._get_production_sheet_allocation(int(m.group(1)))
        elif path == '/api/production-sheet':
            self._get_production_sheet()
        elif (m := re.match(r'^/api/job-cards/(\d+)/entries$', path)):
            self._get_job_card_entries(int(m.group(1)))
        elif path == '/api/job-cards':
            self._get_job_cards()
        elif path == '/api/formulations/for-product':
            self._get_formulation_for_product()
        elif path == '/api/me':
            self._get_me()
        elif path == '/api/users':
            self._get_users()
        else:
            super().do_GET()

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------
    def do_POST(self):
        path = self.path.split('?')[0]

        if path.startswith('/api/'):
            if not permissions.ensure_api_permission(self, 'POST', path, SESSIONS):
                return

        if path == '/api/ims/dropdown/handover-details':
            self._post_dropdown_item('handover_detail')
        elif path == '/api/ims/dropdown/grades':
            self._post_dropdown_item('grade')
        elif path == '/api/ims/dropdown/categories':
            self._post_dropdown_item('category')
        elif path == '/api/ims/dropdown/party-names':
            self._post_dropdown_item('party_name')
        elif path == '/api/ims/dropdown/out-custom':
            self._post_dropdown_item('out_custom')
        elif path == '/api/ims/rm':
            self._post_rm()
        elif path == '/api/ims/stock':
            self._post_stock()
        elif path == '/api/ims/master':
            self._post_master()
        elif path == '/api/ims/in':
            self._post_in()
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/acknowledge-current$', path)):
            self._post_in_suggestion_acknowledge(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/update-approved-entry$', path)):
            self._post_in_suggestion_update_approved(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/delete-approved-entry$', path)):
            self._post_in_suggestion_delete_approved(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/recreate-approved-entry$', path)):
            self._post_in_suggestion_recreate(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/dismiss$', path)):
            self._post_in_suggestion_dismiss(int(m.group(1)))
        elif path == '/api/ims/in-suggestions/bulk-approve':
            self._post_in_suggestions_bulk_approve()
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/approve$', path)):
            self._post_in_suggestion_approve(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)/reject$', path)):
            self._post_in_suggestion_reject(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/production-wip-suggestions/(\d+)/approve$', path)):
            self._post_production_wip_suggestion_approve(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/production-wip-suggestions/(\d+)/reject$', path)):
            self._post_production_wip_suggestion_reject(int(m.group(1)))
        elif path == '/api/ims/out':
            self._post_out()
        elif path == '/api/ims/transfers':
            self._post_transfer()
        elif (m := re.match(r'^/api/ims/transfers/(\d+)/dispatch$', path)):
            self._post_transfer_dispatch(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/transfers/(\d+)/receive$', path)):
            self._post_transfer_receive(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/transfers/(\d+)/cancel$', path)):
            self._post_transfer_cancel(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/transfers/(\d+)/reject$', path)):
            self._post_transfer_reject(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/transfers/(\d+)/resolve-discrepancy$', path)):
            self._post_transfer_resolve(int(m.group(1)))
        elif path == '/api/step2/store-pos':
            self._post_store_pos()
        elif path == '/api/step2/upload-po':
            self._post_upload_po()
        elif (m := re.match(r'^/api/step2/po/(\d+)/approve$', path)):
            self._post_po_approve(int(m.group(1)))
        elif (m := re.match(r'^/api/step2/po/(\d+)/reject$', path)):
            self._post_po_reject(int(m.group(1)))
        elif (m := re.match(r'^/api/step2/po/(\d+)/delete$', path)):
            self._post_po_delete_from_approvals(int(m.group(1)))
        elif path == '/api/step2/po':
            self._post_create_po()
        elif path == '/api/step2/po-units':
            self._post_po_unit()
        elif path == '/api/pi-uploads':
            self._post_pi_upload()
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/approve$', path)):
            self._post_pi_upload_approve(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/reject$', path)):
            self._post_pi_upload_reject(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/delete$', path)):
            self._post_pi_upload_delete(int(m.group(1)))
        elif path == '/api/export-buyers':
            self._post_export_buyer()
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/buyer-link$', path)):
            self._post_pi_buyer_link(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-uploads/(\d+)/buyer-match$', path)):
            self._post_pi_buyer_match(int(m.group(1)))
        elif (m := re.match(r'^/api/order-bundle/pi/(\d+)/buyer-po$', path)):
            self._post_bundle_buyer_po(int(m.group(1)))
        elif (m := re.match(r'^/api/order-bundle/pi/(\d+)/final-invoice$', path)):
            self._post_bundle_final_invoice(int(m.group(1)))
        elif (m := re.match(r'^/api/order-bundle/final-invoice/(\d+)/export-entries$', path)):
            self._post_bundle_export_entries(int(m.group(1)))
        elif (m := re.match(r'^/api/order-bundle/(buyer-po|final-invoice)/(\d+)/confirm-link$', path)):
            self._post_bundle_confirm_link(
                order_docs.DOC_BUYER_PO if m.group(1) == 'buyer-po' else order_docs.DOC_FINAL_INVOICE,
                int(m.group(2)))
        elif path == '/api/electricity/readings':
            self._post_electricity_reading()
        elif path == '/api/electricity/preview':
            self._post_electricity_preview()
        elif path == '/api/notifications/read':
            self._post_notifications_read()
        elif path == '/api/notifications/test':
            self._post_notifications_test()
        elif path == '/api/worker/run':
            self._post_worker_run()
        elif (m := re.match(r'^/api/audit/deletions/(\d+)/restore$', path)):
            self._post_audit_restore(int(m.group(1)))
        elif path == '/api/tasks':
            self._post_task()
        elif path == '/api/tasks/sync':
            self._post_tasks_sync()
        elif (m := re.match(r'^/api/tasks/(\d+)/status$', path)):
            self._post_task_status(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/claim$', path)):
            self._post_task_claim(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/reopen$', path)):
            self._post_task_reopen(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/comments$', path)):
            self._post_task_comment(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/subtasks$', path)):
            self._post_task_subtask(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/subtasks/(\d+)$', path)):
            self._post_task_subtask_toggle(int(m.group(1)), int(m.group(2)))
        elif path == '/api/crm/rai-products':
            self._post_crm_product()
        elif (m := re.match(r'^/api/crm/rai-products/(\d+)/file/(tds|msds)$', path)):
            self._post_crm_product_file(int(m.group(1)), m.group(2))
        elif path == '/api/crm/rai-development':
            self._post_crm_development()
        elif path == '/api/pi-documents':
            self._post_pi_document()
        elif path == '/api/pi-documents/preview':
            self._post_pi_document_preview()
        elif path == '/api/pi-documents/options':
            self._post_pi_document_option()
        elif path == '/api/pi-documents/banks':
            self._post_pi_document_bank()
        elif path == '/api/advance-licenses':
            self._post_advance_license()
        elif path == '/api/accounts/insurance':
            self._post_insurance_policy()
        elif path == '/api/accounts/insurance/names':
            self._post_insurance_name()
        elif (m := re.match(r'^/api/accounts/(inward|forward|due-dates)$', path)):
            self._post_accounts_sheet(m.group(1))
        elif path == '/api/export-entries':
            self._post_export_entry()
        elif path == '/api/step2/supplier-details':
            self._post_supplier_details()
        elif path == '/api/step2/ship-to-details':
            self._post_ship_to_details()
        elif path == '/api/step2/upload-invoice':
            self._post_upload_invoice()
        elif (m := re.match(r'^/api/step2/invoice/(\d+)/attachment/(coa|tds)$', path)):
            self._post_invoice_attachment(int(m.group(1)), m.group(2))
        elif (m := re.match(r'^/api/step2/invoice/(\d+)/supplier-match$', path)):
            self._put_invoice_supplier_match(int(m.group(1)))
        elif path == '/api/step2/invoice':
            self._post_create_invoice()
        elif path == '/api/step2/zone/confirm':
            self._post_zone_confirm()
        elif path == '/api/step2/pallets/save':
            self._post_pallets_save()
        elif path == '/api/step2/pallets/delete':
            self._post_pallets_delete()
        elif path == '/api/step2/pallets/move':
            self._post_pallets_move()
        elif path == '/api/step2/zone/item/delete':
            self._post_zone_item_delete()
        elif path == '/api/production-pi':
            self._post_production_pi()
        elif path == '/api/production-sheet':
            self._post_production_sheet()
        elif (m := re.match(r'^/api/job-cards/(\d+)/entries$', path)):
            self._post_job_card_entry(int(m.group(1)))
        elif path == '/api/job-cards':
            self._post_job_card()
        elif path == '/api/login':
            self._post_login()
        elif path == '/api/logout':
            self._post_logout()
        elif path.startswith('/api/users/') and path.endswith('/reset-password'):
            parts = [p for p in path.split('/') if p]
            try:
                if len(parts) >= 4 and parts[-1] == 'reset-password':
                    uid = int(parts[-2])
                    self._post_users_reset_password(uid)
                else:
                    self._send_error(400)
            except ValueError:
                self._send_error(400)
        elif path == '/api/users':
            self._post_users_create()
        else:
            self._send_error(404)

    # ------------------------------------------------------------------
    # PUT
    # ------------------------------------------------------------------
    def do_PUT(self):
        path = self.path.split('?')[0]

        if path.startswith('/api/'):
            if not permissions.ensure_api_permission(self, 'PUT', path, SESSIONS):
                return

        if path.startswith('/api/ims/dropdown/') and len(path.split('/')) == 6:
            try:
                item_id = int(path.split('/')[-1])
                self._put_dropdown_item(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/rm/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_rm(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/stock/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_stock(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/master/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_master(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/in/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_in(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif (m := re.match(r'^/api/ims/in-suggestions/(\d+)$', path)):
            self._put_in_suggestion(int(m.group(1)))
        elif path.startswith('/api/ims/out/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_out(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif (m := re.match(r'^/api/ims/transfers/(\d+)$', path)):
            self._put_transfer(int(m.group(1)))
        elif path.startswith('/api/step2/po/'):
            try:
                po_id = int(path.split('/')[-1])
                self._put_po(po_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/supplier-details/'):
            try:
                supplier_id = int(path.split('/')[-1])
                self._put_supplier_details(supplier_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/ship-to-details/'):
            try:
                ship_to_id = int(path.split('/')[-1])
                self._put_ship_to_details(ship_to_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/invoice/') and path.endswith('/supplier-match'):
            try:
                inv_id = int(path.split('/')[-2])
                self._put_invoice_supplier_match(inv_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/invoice/'):
            try:
                inv_id = int(path.split('/')[-1])
                self._put_invoice(inv_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/production-pi/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_production_pi(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif (m := re.match(r'^/api/export-buyers/(\d+)$', path)):
            self._put_export_buyer(int(m.group(1)))
        elif path.startswith('/api/pi-uploads/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_pi_upload(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif (m := re.match(r'^/api/electricity/readings/(\d+)$', path)):
            self._put_electricity_reading(int(m.group(1)))
        elif path == '/api/notifications/prefs':
            self._put_notification_prefs()
        elif (m := re.match(r'^/api/tasks/(\d+)$', path)):
            self._put_task(int(m.group(1)))
        elif (m := re.match(r'^/api/crm/rai-products/(\d+)$', path)):
            self._put_crm_product(int(m.group(1)))
        elif (m := re.match(r'^/api/crm/rai-development/(\d+)$', path)):
            self._put_crm_development(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-documents/(\d+)$', path)):
            self._put_pi_document(int(m.group(1)))
        elif (m := re.match(r'^/api/advance-licenses/(\d+)$', path)):
            self._put_advance_license(int(m.group(1)))
        elif (m := re.match(r'^/api/accounts/insurance/(\d+)$', path)):
            self._put_insurance_policy(int(m.group(1)))
        elif path == '/api/accounts/checklist/record':
            self._put_accounts_checklist_record()
        elif (m := re.match(r'^/api/accounts/(inward|forward|due-dates)/(\d+)$', path)):
            self._put_accounts_sheet(m.group(1), int(m.group(2)))
        elif (m := re.match(r'^/api/export-entries/(\d+)$', path)):
            self._put_export_entry(int(m.group(1)))
        elif path.startswith('/api/production-sheet/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_production_sheet(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/job-card-entries/'):
            try:
                entry_id = int(path.split('/')[-1])
                self._put_job_card_entry(entry_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/job-cards/'):
            try:
                jc_id = int(path.split('/')[-1])
                self._put_job_card(jc_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/users/'):
            parts = [p for p in path.split('/') if p]
            if len(parts) == 3 and parts[0] == 'api' and parts[1] == 'users':
                try:
                    uid = int(parts[2])
                    self._put_users(uid)
                except ValueError:
                    self._send_error(400)
            else:
                self._send_error(404)
        else:
            self._send_error(404)

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------
    def do_DELETE(self):
        path = self.path.split('?')[0]

        if path.startswith('/api/'):
            if not permissions.ensure_api_permission(self, 'DELETE', path, SESSIONS):
                return

        if (m := re.match(r'^/api/electricity/readings/(\d+)$', path)):
            self._delete_electricity_reading(int(m.group(1)))
        elif (m := re.match(r'^/api/tasks/(\d+)/subtasks/(\d+)$', path)):
            self._delete_task_subtask(int(m.group(1)), int(m.group(2)))
        elif (m := re.match(r'^/api/tasks/(\d+)$', path)):
            self._delete_task(int(m.group(1)))
        elif (m := re.match(r'^/api/crm/rai-products/(\d+)$', path)):
            self._delete_crm_product(int(m.group(1)))
        elif (m := re.match(r'^/api/crm/rai-development/(\d+)$', path)):
            self._delete_crm_development(int(m.group(1)))
        elif (m := re.match(r'^/api/pi-documents/(\d+)$', path)):
            self._delete_pi_document(int(m.group(1)))
        elif (m := re.match(r'^/api/advance-licenses/(\d+)$', path)):
            self._delete_advance_license(int(m.group(1)))
        elif (m := re.match(r'^/api/accounts/insurance/(\d+)$', path)):
            self._delete_insurance_policy(int(m.group(1)))
        elif (m := re.match(r'^/api/accounts/(inward|forward|due-dates)/(\d+)$', path)):
            self._delete_accounts_sheet(m.group(1), int(m.group(2)))
        elif (m := re.match(r'^/api/export-entries/(\d+)$', path)):
            self._delete_export_entry(int(m.group(1)))
        elif (m := re.match(r'^/api/ims/transfers/(\d+)$', path)):
            self._delete_transfer(int(m.group(1)))
        elif path.startswith('/api/ims/dropdown/') and len(path.split('/')) == 6:
            try:
                item_id = int(path.split('/')[-1])
                self._delete_dropdown_item(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/rm/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_rm(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/stock/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_stock(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/master/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_master(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/in/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_in(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/ims/out/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_out(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/po/'):
            try:
                po_id = int(path.split('/')[-1])
                self._delete_po(po_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/supplier-details/'):
            try:
                supplier_id = int(path.split('/')[-1])
                self._delete_supplier_details(supplier_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/ship-to-details/'):
            try:
                ship_to_id = int(path.split('/')[-1])
                self._delete_ship_to_details(ship_to_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/invoice/'):
            try:
                inv_id = int(path.split('/')[-1])
                self._delete_invoice(inv_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/production-pi/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_production_pi(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/production-sheet/'):
            try:
                item_id = int(path.split('/')[-1])
                self._delete_production_sheet(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/job-card-entries/'):
            try:
                entry_id = int(path.split('/')[-1])
                self._delete_job_card_entry(entry_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/job-cards/'):
            try:
                jc_id = int(path.split('/')[-1])
                self._delete_job_card(jc_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/users/'):
            parts = [p for p in path.split('/') if p]
            if len(parts) == 3 and parts[0] == 'api' and parts[1] == 'users':
                try:
                    uid = int(parts[2])
                    self._delete_users(uid)
                except ValueError:
                    self._send_error(400)
            else:
                self._send_error(404)
        else:
            self._send_error(404)

    # ------------------------------------------------------------------
    # API handlers
    # ------------------------------------------------------------------
    def _get_stock(self):
        try:
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v

            con = get_supabase_conn()
            cur = con.cursor()

            # Auto-provision inventory_stock rows for master products that have none
            cur.execute("""
                INSERT INTO inventory_stock
                    (product, grade, qty_unit, total_available, price_per_kg,
                     rm_cost, last_stock_update, status, import_run_id)
                SELECT
                    m.item_name, m.grade, m.qty_unit, 0, 0, 0, NULL, NULL,
                    (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                FROM inventory_master m
                WHERE m.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                AND m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                AND NOT EXISTS (
                    SELECT 1 FROM inventory_stock s
                    WHERE s.product = m.item_name
                      AND s.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND s.import_run_id = (
                          SELECT MAX(id)::text FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      )
                )
            """)

            # Auto-provision inventory_rm rows for master products that have none
            cur.execute("""
                INSERT INTO inventory_rm
                    (grade, product, qty_unit, total_available, price_per_kg,
                     rm_cost, match_status, matched_sku, match_score, import_run_id)
                SELECT
                    m.grade, m.item_name, m.qty_unit, 0, 0, 0,
                    'unmatched', NULL, 0,
                    (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                FROM inventory_master m
                WHERE m.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                AND m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                AND NOT EXISTS (
                    SELECT 1 FROM inventory_rm r
                    WHERE r.product = m.item_name
                      AND r.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND r.import_run_id = (
                          SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      )
                )
            """)
            con.commit()

            cur.execute("""
                SELECT
                    s.id,
                    m.item_name                                                         AS product,
                    m.grade,
                    m.qty_unit,
                    COALESCE(o.opening_stock, 0)
                    + COALESCE(in_sum.total_in,  0)
                    - COALESCE(out_sum.total_out, 0)                                    AS total_available,
                    COALESCE(NULLIF(s.price_per_kg, '')::numeric, 0)                    AS price_per_kg,
                    (COALESCE(o.opening_stock, 0)
                     + COALESCE(in_sum.total_in,  0)
                     - COALESCE(out_sum.total_out, 0))
                    * COALESCE(NULLIF(s.price_per_kg, '')::numeric, 0)                  AS rm_cost,
                    s.last_stock_update,
                    s.status
                FROM inventory_master m
                LEFT JOIN inventory_opening_stock o
                    ON o.item_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(qty) AS total_in
                    FROM inventory_in WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) in_sum ON in_sum.product_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = m.item_name
                LEFT JOIN inventory_stock s
                    ON s.product = m.item_name
                    AND s.import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                ORDER BY m.grade, m.item_name
            """)
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_summary(self):
        try:
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT
                    SUM(NULLIF(rm_cost, '')::numeric)                                          AS total_stock_cost,
                    SUM(NULLIF(total_available, '')::numeric)                                  AS total_qty,
                    SUM(CASE WHEN status='active' THEN NULLIF(total_available, '')::numeric ELSE 0 END) AS active_qty,
                    SUM(CASE WHEN status='active' THEN NULLIF(rm_cost, '')::numeric         ELSE 0 END) AS active_value,
                    SUM(CASE WHEN status='slow'   THEN NULLIF(total_available, '')::numeric ELSE 0 END) AS slow_qty,
                    SUM(CASE WHEN status='slow'   THEN NULLIF(rm_cost, '')::numeric         ELSE 0 END) AS slow_value,
                    SUM(CASE WHEN status='dead'   THEN NULLIF(total_available, '')::numeric ELSE 0 END) AS dead_qty,
                    SUM(CASE WHEN status='dead'   THEN NULLIF(rm_cost, '')::numeric         ELSE 0 END) AS dead_value,
                    COUNT(*)                                              AS total_count,
                    COUNT(CASE WHEN status='active' THEN 1 END)          AS active_count,
                    COUNT(CASE WHEN status='slow'   THEN 1 END)          AS slow_count,
                    COUNT(CASE WHEN status='dead'   THEN 1 END)          AS dead_count
                FROM inventory_stock WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
            """)
            row = cur.fetchone()
            con.close()
            result = {k: _safe(v) for k, v in dict(row).items()} if row else {}
            self.send_json(result)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_stock(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            product           = data.get('product')
            grade             = data.get('grade')
            qty_unit          = data.get('qty_unit')
            total_available   = data.get('total_available')
            price_per_kg      = data.get('price_per_kg')
            rm_cost           = data.get('rm_cost')
            last_stock_update = data.get('last_stock_update')
            status            = data.get('status')

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']

            cur.execute(
                """INSERT INTO inventory_stock
                   (product, grade, qty_unit, total_available, price_per_kg,
                    rm_cost, last_stock_update, status, import_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (product, grade, qty_unit, total_available, price_per_kg,
                 rm_cost, last_stock_update, status, run_id)
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_stock(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """UPDATE inventory_stock SET
                   grade=%s, product=%s, qty_unit=%s, total_available=%s,
                   price_per_kg=%s, rm_cost=%s, last_stock_update=%s, status=%s
                   WHERE id=%s""",
                (data.get('grade'), data.get('product'), data.get('qty_unit'),
                 data.get('total_available'), data.get('price_per_kg'),
                 data.get('rm_cost'), data.get('last_stock_update'),
                 data.get('status'), item_id)
            )
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_master(self):
        import traceback
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, sku_code, item_name, category, qty_unit, grade
                FROM inventory_master WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                ORDER BY grade, item_name
            """)
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _delete_stock(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "inventory_stock", item_id)
            cur.execute("DELETE FROM inventory_stock WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_master(self):
        try:
            import tenancy

            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            item_name = (data.get('item_name') or '').strip()
            if not item_name:
                self.send_json({'error': 'Item name is required.'}, status=400)
                return

            company_id = tenancy.get_request_company_id()
            if not company_id:
                self.send_json({'error': 'Missing tenant context'}, status=403)
                return

            sku_code = (data.get('sku_code') or '').strip() or None
            category = (data.get('category') or '').strip() or None
            qty_unit = (data.get('qty_unit') or '').strip() or None
            grade    = (data.get('grade') or '').strip() or None
            norm_new = _norm_master_ci_name(item_name)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id) AS run_id FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']

            cur.execute(
                """
                SELECT id, item_name, sku_code
                FROM inventory_master
                WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  AND import_run_id = %s
                """,
                (str(run_id),),
            )
            for row in cur.fetchall():
                existing_name = (row.get('item_name') or '').strip()
                if _norm_master_ci_name(existing_name) == norm_new:
                    self.send_json(
                        {
                            'error': (
                                f'A master item with this CI Name already exists: '
                                f'"{existing_name}".'
                            ),
                        },
                        status=409,
                    )
                    con.close()
                    return

            cur.execute(
                """INSERT INTO inventory_master
                   (sku_code, item_name, category, qty_unit, grade, import_run_id, company_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (sku_code, item_name, category, qty_unit, grade, run_id, company_id)
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_master(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """UPDATE inventory_master SET
                   sku_code=%s, item_name=%s, category=%s, qty_unit=%s, grade=%s
                   WHERE id=%s""",
                (data.get('sku_code'), data.get('item_name'),
                 data.get('category'), data.get('qty_unit'),
                 data.get('grade'), item_id)
            )
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_master(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "inventory_master", item_id)
            cur.execute("DELETE FROM inventory_master WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # IMS Out handlers
    # ------------------------------------------------------------------
    def _get_out(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            location = ims_locations.normalize_location(qs.get('location', [None])[0])
            user = self._get_session_user() or {}
            if permissions.is_wip_scoped_role(user.get('role')):
                location = ims_locations.LOC_WIP
            ims_locations.ensure_location_schema()
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, product_name, sku_code, dispatch_qty, handover_to,
                       indent_no, output_product, date, is_valid_master, source_row,
                       location, transfer_id, transfer_line_id, transfer_direction,
                       bag_count, kg_per_bag, txn_type, production_ref_type,
                       production_ref_id, notes
                FROM inventory_out WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                  AND COALESCE(NULLIF(TRIM(location), ''), 'store') = %s
                ORDER BY
                    CASE WHEN date IS NOT NULL AND date != ''
                         THEN substr(date,7,4)||substr(date,4,2)||substr(date,1,2)
                         ELSE '' END DESC,
                    COALESCE(NULLIF(source_row, '')::integer, 9999999) ASC,
                    id ASC
            """, (location,))
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            import traceback; traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _post_out(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            ims_locations.ensure_location_schema()
            location = ims_locations.normalize_location(data.get('location'))
            user = self._get_session_user() or {}
            role = user.get('role')
            if permissions.is_wip_scoped_role(role):
                location = ims_locations.LOC_WIP
            if location == ims_locations.LOC_WIP and not ims_locations.can_use_location_action(
                role, 'manual_wip_out'
            ):
                self.send_json({'error': 'Manager required for WIP Out'}, status=403)
                return

            bag_count = data.get('bag_count')
            kg_per_bag = data.get('kg_per_bag')
            dispatch_qty = data.get('dispatch_qty')
            if dispatch_qty in (None, '') and bag_count not in (None, '') and kg_per_bag not in (None, ''):
                try:
                    dispatch_qty = float(bag_count) * float(kg_per_bag)
                except (TypeError, ValueError):
                    pass

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']

            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)
            txn_type = data.get('txn_type') or (
                ims_locations.TXN_PRODUCTION if location == ims_locations.LOC_WIP
                else ims_locations.TXN_DISPATCH
            )

            cur.execute(
                """INSERT INTO inventory_out
                   (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                    output_product, date, is_valid_master, import_run_id,
                    location, bag_count, kg_per_bag, txn_type,
                    production_ref_type, production_ref_id, notes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (product_name, data.get('sku_code'), dispatch_qty,
                 data.get('handover_to'), data.get('indent_no'),
                 data.get('output_product'), data.get('date'),
                 is_valid, run_id,
                 location, bag_count, kg_per_bag, txn_type,
                 data.get('production_ref_type'), data.get('production_ref_id'),
                 data.get('notes'))
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'is_valid_master': is_valid,
                            'location': location})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_out(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            ims_locations.ensure_location_schema()
            user = self._get_session_user() or {}
            wip_scoped = permissions.is_wip_scoped_role(user.get('role'))
            con          = get_supabase_conn()
            cur          = con.cursor()
            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)
            location = ims_locations.normalize_location(data.get('location'))
            if wip_scoped:
                location = ims_locations.LOC_WIP
            bag_count = data.get('bag_count')
            kg_per_bag = data.get('kg_per_bag')
            dispatch_qty = data.get('dispatch_qty')
            if dispatch_qty in (None, '') and bag_count not in (None, '') and kg_per_bag not in (None, ''):
                try:
                    dispatch_qty = float(bag_count) * float(kg_per_bag)
                except (TypeError, ValueError):
                    pass

            if wip_scoped:
                cur.execute(
                    "SELECT location FROM inventory_out WHERE id = %s "
                    "AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
                    (item_id,)
                )
                existing = cur.fetchone()
                if not existing or ims_locations.normalize_location(existing.get('location')) != ims_locations.LOC_WIP:
                    con.close()
                    self.send_json({'error': 'Forbidden'}, status=403)
                    return

            cur.execute(
                """UPDATE inventory_out SET
                   product_name=%s, sku_code=%s, dispatch_qty=%s, handover_to=%s,
                   indent_no=%s, output_product=%s, date=%s, is_valid_master=%s,
                   location=%s, bag_count=%s, kg_per_bag=%s, txn_type=%s,
                   production_ref_type=%s, production_ref_id=%s, notes=%s
                   WHERE id=%s""",
                (product_name, data.get('sku_code'), dispatch_qty,
                 data.get('handover_to'), data.get('indent_no'),
                 data.get('output_product'), data.get('date'),
                 is_valid, location, bag_count, kg_per_bag,
                 data.get('txn_type'), data.get('production_ref_type'),
                 data.get('production_ref_id'), data.get('notes'), item_id)
            )
            con.commit()
            con.close()
            self.send_json({'ok': True, 'is_valid_master': is_valid})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_out(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "inventory_out", item_id)
            cur.execute("DELETE FROM inventory_out WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # IMS In handlers
    # ------------------------------------------------------------------
    def _check_master_sku(self, con, product_name):
        """Return 1 if product_name matches item_name in inventory_master, else 0."""
        if not product_name:
            return 0
        cur = con.cursor()
        cur.execute(
            """SELECT 1 FROM inventory_master
               WHERE item_name = %s
                 AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
               LIMIT 1""",
            (product_name,)
        )
        return 1 if cur.fetchone() else 0

    def _get_in(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            location = ims_locations.normalize_location(qs.get('location', [None])[0])
            user = self._get_session_user() or {}
            if permissions.is_wip_scoped_role(user.get('role')):
                location = ims_locations.LOC_WIP
            ims_locations.ensure_location_schema()
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, product_name, product, qty, party_name,
                       invoice_number, inc_date, received_date, is_valid_master,
                       location, transfer_id, transfer_line_id, transfer_direction,
                       bag_count, kg_per_bag, txn_type, notes,
                       output_product, indent_no
                FROM inventory_in WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                  AND COALESCE(NULLIF(TRIM(location), ''), 'store') = %s
                ORDER BY id DESC
            """, (location,))
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            if location == ims_locations.LOC_STORE:
                try:
                    flags = {
                        f['ims_in_id']: f
                        for f in invoice_in_suggestions.list_row_review_flags()
                        if f.get('ims_in_id')
                    }
                    for row in rows:
                        flag = flags.get(row['id'])
                        if flag:
                            row['review_status'] = flag.get('status')
                            row['review_badge'] = flag.get('badge')
                            row['review_suggestion_id'] = flag.get('suggestion_id')
                            row['review_invoice_id'] = flag.get('invoice_id')
                            row['review_invoice_number'] = flag.get('invoice_number')
                except Exception as flag_exc:
                    print(f'[get-in] review flags enrich failed: {flag_exc}')
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_in_suggestion_review_flags(self):
        try:
            self.send_json(invoice_in_suggestions.list_row_review_flags())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_in_suggestions(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            status_raw = (qs.get('status', [''])[0] or '').strip()
            if status_raw.lower() == 'all':
                status_filter = ['all']
            elif status_raw:
                status_filter = [
                    s.strip()
                    for s in status_raw.split(',')
                    if s.strip() in invoice_in_suggestions.VALID_STATUSES
                ]
            else:
                status_filter = None
            rows = invoice_in_suggestions.list_suggestions(status_filter)
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_production_wip_suggestions(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            direction = (qs.get('direction', [''])[0] or '').strip().lower() or None
            status = (qs.get('status', ['pending'])[0] or 'pending').strip().lower()
            if status == 'all':
                status = None
            rows = production_wip_suggestions.list_suggestions(
                direction=direction if direction in ('in', 'out') else None,
                status=status,
            )
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_production_wip_suggestion_approve(self, suggestion_id: int):
        try:
            user = self._get_session_user() or {}
            result = production_wip_suggestions.approve_suggestion(
                suggestion_id, approved_by=user.get('username')
            )
            self.send_json(result)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_production_wip_suggestion_reject(self, suggestion_id: int):
        try:
            user = self._get_session_user() or {}
            result = production_wip_suggestions.reject_suggestion(
                suggestion_id, rejected_by=user.get('username')
            )
            self.send_json(result)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_in_suggestion_review(self, suggestion_id: int):
        try:
            diff = invoice_in_suggestions.get_review_diff(suggestion_id)
            self.send_json(diff)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_acknowledge(self, suggestion_id: int):
        try:
            user = self._get_session_user()
            resolved_by = (user or {}).get('username')
            row = invoice_in_suggestions.acknowledge_current(
                suggestion_id, resolved_by=resolved_by
            )
            self.send_json({'ok': True, 'suggestion': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_update_approved(self, suggestion_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user()
            resolved_by = (user or {}).get('username')
            result = invoice_in_suggestions.update_approved_entry(
                suggestion_id,
                resolved_by=resolved_by,
                confirm_quantity=bool(body.get('confirm_quantity')),
            )
            self.send_json(result)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_delete_approved(self, suggestion_id: int):
        try:
            user = self._get_session_user()
            resolved_by = (user or {}).get('username')
            result = invoice_in_suggestions.delete_approved_entry_for_source_deleted(
                suggestion_id, resolved_by=resolved_by
            )
            self.send_json(result)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_recreate(self, suggestion_id: int):
        try:
            user = self._get_session_user()
            approved_by = (user or {}).get('username')
            result = invoice_in_suggestions.recreate_approved_entry(
                suggestion_id, approved_by=approved_by
            )
            self.send_json(result)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_dismiss(self, suggestion_id: int):
        try:
            user = self._get_session_user()
            resolved_by = (user or {}).get('username')
            row = invoice_in_suggestions.dismiss_suggestion(
                suggestion_id, resolved_by=resolved_by
            )
            self.send_json({'ok': True, 'suggestion': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_invoice_supplier_match(self, inv_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                self.send_json({'ok': False, 'error': 'Invalid JSON body'}, status=400)
                return
            party_id = body.get('supplier_party_name_id')
            if party_id is None:
                self.send_json(
                    {'ok': False, 'error': 'supplier_party_name_id required'},
                    status=400,
                )
                return
            try:
                party_id = int(party_id)
            except (TypeError, ValueError):
                self.send_json(
                    {'ok': False, 'error': 'supplier_party_name_id must be a number'},
                    status=400,
                )
                return
            import invoice_supplier_match
            match = invoice_supplier_match.sync_invoice_supplier_match(
                inv_id, manual_party_id=party_id
            )
            if not match:
                self.send_json({'ok': False, 'error': f'Invoice {inv_id} not found'}, status=404)
                return
            try:
                invoice_in_suggestions.sync_invoice_in_suggestions(inv_id)
            except Exception as sync_exc:
                print(f'[supplier-match] suggestion sync failed: {sync_exc}', flush=True)
            self.send_json({'ok': True, 'match': match})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            print(f'[supplier-match] FAILED inv={inv_id}: {exc}', flush=True)
            print(traceback.format_exc())
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_in_suggestion(self, suggestion_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            row = invoice_in_suggestions.update_suggestion(suggestion_id, body)
            self.send_json({'ok': True, 'suggestion': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_approve(self, suggestion_id: int):
        try:
            user = self._get_session_user()
            approved_by = (user or {}).get('username')
            result = invoice_in_suggestions.approve_suggestion(
                suggestion_id, approved_by=approved_by
            )
            self.send_json(result)
        except invoice_in_suggestions.SupplierNotVerifiedError as exc:
            self.send_json(
                {'ok': False, 'error': exc.error_code, 'message': str(exc)},
                status=400,
            )
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestion_reject(self, suggestion_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            reason = body.get('reason') or body.get('rejection_reason')
            row = invoice_in_suggestions.reject_suggestion(suggestion_id, reason)
            self.send_json({'ok': True, 'suggestion': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_in_suggestions_bulk_approve(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            ids = body.get('ids') or body.get('suggestion_ids') or []
            if not isinstance(ids, list) or not ids:
                self.send_json({'ok': False, 'error': 'ids array required'}, status=400)
                return
            user = self._get_session_user()
            approved_by = (user or {}).get('username')
            result = invoice_in_suggestions.bulk_approve_suggestions(
                ids, approved_by=approved_by
            )
            self.send_json(result)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _sync_breakdown_delta(self, cur, product_name, party_name, received_date_str, delta_qty):
        """Apply delta_qty to the matching ims_product_wise_breakdown row.
        received_date_str must be in DD/MM/YYYY format (as stored in inventory_in).
        UPSERT: creates the row if absent, adds delta to qty if present.
        Rows with qty <= 0 after the update are deleted to keep the table clean."""
        if not product_name or not party_name or not received_date_str:
            return
        from datetime import datetime
        try:
            breakdown_date = datetime.strptime(received_date_str.strip(), '%d/%m/%Y').date()
        except ValueError:
            return  # unparseable date — skip sync silently
        cur.execute("""
            INSERT INTO ims_product_wise_breakdown (product_name, party_name, breakdown_date, qty)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (product_name, party_name, breakdown_date)
            DO UPDATE SET qty = ims_product_wise_breakdown.qty + EXCLUDED.qty
        """, (product_name, party_name, breakdown_date, delta_qty))
        cur.execute("""
            DELETE FROM ims_product_wise_breakdown
            WHERE product_name = %s AND party_name = %s AND breakdown_date = %s AND qty <= 0
        """, (product_name, party_name, breakdown_date))

    def _post_in(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            ims_locations.ensure_location_schema()
            location = ims_locations.normalize_location(data.get('location'))
            user = self._get_session_user() or {}
            role = user.get('role')
            if permissions.is_wip_scoped_role(role):
                location = ims_locations.LOC_WIP
            if location == ims_locations.LOC_WIP and not ims_locations.can_use_location_action(
                role, 'manual_wip_in'
            ):
                self.send_json({'error': 'Manager required for manual WIP In'}, status=403)
                return

            bag_count = data.get('bag_count')
            kg_per_bag = data.get('kg_per_bag')
            qty = data.get('qty')
            if qty in (None, '') and bag_count not in (None, '') and kg_per_bag not in (None, ''):
                try:
                    qty = float(bag_count) * float(kg_per_bag)
                except (TypeError, ValueError):
                    pass

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']

            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)
            txn_type = data.get('txn_type') or ims_locations.TXN_RECEIPT

            cur.execute(
                """INSERT INTO inventory_in
                   (product_name, product, qty, party_name, invoice_number,
                    inc_date, received_date, is_valid_master, import_run_id,
                    location, bag_count, kg_per_bag, txn_type, notes,
                    output_product, indent_no)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (product_name, data.get('product'), qty,
                 data.get('party_name'), data.get('invoice_number'),
                 data.get('inc_date'), data.get('received_date'),
                 is_valid, run_id,
                 location, bag_count, kg_per_bag, txn_type, data.get('notes'),
                 data.get('output_product'), data.get('indent_no'))
            )
            new_id = cur.fetchone()['id']
            # Keep existing breakdown behaviour for Store receipts only.
            if location == ims_locations.LOC_STORE and not data.get('transfer_id'):
                self._sync_breakdown_delta(
                    cur,
                    product_name,
                    data.get('party_name'),
                    data.get('received_date'),
                    float(qty or 0),
                )
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'is_valid_master': is_valid,
                            'location': location})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_in(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            ims_locations.ensure_location_schema()
            user = self._get_session_user() or {}
            wip_scoped = permissions.is_wip_scoped_role(user.get('role'))
            con          = get_supabase_conn()
            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)
            location = ims_locations.normalize_location(data.get('location'))
            if wip_scoped:
                location = ims_locations.LOC_WIP
            bag_count = data.get('bag_count')
            kg_per_bag = data.get('kg_per_bag')
            qty = data.get('qty')
            if qty in (None, '') and bag_count not in (None, '') and kg_per_bag not in (None, ''):
                try:
                    qty = float(bag_count) * float(kg_per_bag)
                except (TypeError, ValueError):
                    pass

            cur = con.cursor()
            cur.execute(
                "SELECT product_name, party_name, received_date, qty, location, transfer_id "
                "FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
                (item_id,)
            )
            old = cur.fetchone()

            if wip_scoped and (not old or ims_locations.normalize_location(old.get('location')) != ims_locations.LOC_WIP):
                con.close()
                self.send_json({'error': 'Forbidden'}, status=403)
                return

            cur.execute(
                """UPDATE inventory_in SET
                   product_name=%s, product=%s, qty=%s, party_name=%s,
                   invoice_number=%s, inc_date=%s, received_date=%s, is_valid_master=%s,
                   location=%s, bag_count=%s, kg_per_bag=%s, txn_type=%s, notes=%s,
                   output_product=%s, indent_no=%s
                   WHERE id=%s""",
                (product_name, data.get('product'), qty,
                 data.get('party_name'), data.get('invoice_number'),
                 data.get('inc_date'), data.get('received_date'),
                 is_valid, location, bag_count, kg_per_bag,
                 data.get('txn_type'), data.get('notes'),
                 data.get('output_product'), data.get('indent_no'), item_id)
            )
            if old and not old.get('transfer_id'):
                old_loc = ims_locations.normalize_location(old.get('location'))
                if old_loc == ims_locations.LOC_STORE:
                    self._sync_breakdown_delta(
                        cur,
                        old['product_name'],
                        old['party_name'],
                        old['received_date'],
                        -(float(old['qty']) or 0),
                    )
                if location == ims_locations.LOC_STORE:
                    self._sync_breakdown_delta(
                        cur,
                        product_name,
                        data.get('party_name'),
                        data.get('received_date'),
                        float(qty or 0),
                    )
            con.commit()
            con.close()
            self.send_json({'ok': True, 'is_valid_master': is_valid})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_in(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            # Fetch before delete so we can reverse its breakdown contribution
            cur.execute(
                "SELECT product_name, party_name, received_date, qty FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
                (item_id,)
            )
            old = cur.fetchone()
            audit.capture(cur, "inventory_in", item_id)
            cur.execute("DELETE FROM inventory_in WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            if old:
                self._sync_breakdown_delta(
                    cur,
                    old['product_name'],
                    old['party_name'],
                    old['received_date'],
                    -(float(old['qty']) or 0),
                )
            con.commit()
            con.close()
            try:
                invoice_in_suggestions.handle_ims_in_deleted(item_id)
            except Exception as link_exc:
                print(f'[delete-in] suggestion link update failed: {link_exc}')
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — PO preview (parse-only, no DB write)
    # ------------------------------------------------------------------
    def _get_po_preview(self):
        try:
            data = po_service.get_sample_po_data()
            self.send_json(data)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — Store POs in DB
    # ------------------------------------------------------------------
    def _post_store_pos(self):
        try:
            pos = po_service.get_sample_po_data()
            result = po_db.store_pos(pos, actor=self._get_session_user())
            self.send_json(result)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — Create / Update / Delete PO
    # ------------------------------------------------------------------
    def _post_create_po(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw    = self.rfile.read(length) if length > 0 else b''
            if not raw:
                self.send_json({
                    'ok': False,
                    'success': False,
                    'error': 'Request body is required',
                }, status=400)
                return
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                self.send_json({
                    'ok': False,
                    'success': False,
                    'error': 'Invalid JSON in request body',
                }, status=400)
                return
            result = po_db.create_po(data, actor=self._get_session_user())
            self.send_json({'ok': True, 'success': True, **result})
        except ValueError as exc:
            msg = str(exc)
            status = 409 if 'already exists' in msg.lower() else 400
            self.send_json({'ok': False, 'success': False, 'error': msg}, status=status)
        except Exception as exc:
            print('[CREATE PO ERROR]', repr(exc), flush=True)
            traceback.print_exc()
            self.send_json({'ok': False, 'success': False, 'error': str(exc)}, status=500)

    def _post_supplier_details(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = po_db.create_supplier_from_party(data)
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_ship_to_details(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = po_db.upsert_ship_to_detail(data, ship_to_id=None)
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_supplier_details(self, supplier_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = po_db.update_supplier_by_party_id(supplier_id, data)
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_supplier_details(self, supplier_id: int):
        try:
            po_db.delete_supplier_by_party_id(supplier_id)
            self.send_json({'ok': True})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_ship_to_details(self, ship_to_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = po_db.upsert_ship_to_detail(data, ship_to_id=ship_to_id)
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_ship_to_details(self, ship_to_id: int):
        try:
            po_db.deactivate_ship_to_detail(ship_to_id)
            self.send_json({'ok': True})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_po(self, po_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw    = self.rfile.read(length) if length > 0 else b''
            if not raw:
                self.send_json({
                    'ok': False,
                    'success': False,
                    'error': 'Request body is required',
                }, status=400)
                return
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                self.send_json({
                    'ok': False,
                    'success': False,
                    'error': 'Invalid JSON in request body',
                }, status=400)
                return
            po_db.update_po(po_id, data)
            self.send_json({'ok': True, 'success': True})
        except ValueError as exc:
            msg = str(exc)
            status = 404 if 'not found' in msg.lower() else 400
            self.send_json({'ok': False, 'success': False, 'error': msg}, status=status)
        except Exception as exc:
            self.send_json({'ok': False, 'success': False, 'error': str(exc)}, status=500)

    def _delete_po(self, po_id):
        try:
            po_db.delete_po(po_id)
            self.send_json({'ok': True})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — fetch all stored POs
    # ------------------------------------------------------------------
    def _get_all_pos(self):
        try:
            print("LOADING PO LIST", flush=True)
            print("PO LIST QUERY START", flush=True)
            self.send_json(po_db.get_all_pos())
            print("PO LIST QUERY OK", flush=True)
        except Exception as exc:
            print("PO LIST ERROR:", repr(exc), flush=True)
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_approvals(self):
        try:
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            status = (qs.get('status') or ['pending'])[0].strip().lower() or None
            if status == 'all':
                status = None
            self.send_json(po_db.list_po_approvals(status=status))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_approvals_count(self):
        try:
            self.send_json({'pending_count': po_db.get_pending_po_approval_count()})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_po_reject(self, po_id: int):
        actor = self._get_session_user() or {}
        if permissions.normalize_role(actor.get('role')) != 'owner':
            self.send_json({'error': 'Only owner users can reject POs'}, status=403)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length > 0 else b''
            body = json.loads(raw) if raw else {}
            po = po_db.reject_po(po_id, actor, (body.get('reason') or '').strip() or None)
            self.send_json({'ok': True, 'po': po})
        except PermissionError as exc:
            self.send_json({'error': str(exc)}, status=403)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_po_delete_from_approvals(self, po_id: int):
        actor = self._get_session_user() or {}
        if permissions.normalize_role(actor.get('role')) != 'owner':
            self.send_json({'error': 'Only owner users can delete POs from approvals'}, status=403)
            return
        try:
            result = po_db.delete_pending_po(po_id, actor)
            self.send_json(result)
        except PermissionError as exc:
            self.send_json({'error': str(exc)}, status=403)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_next_voucher(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            ship_raw = (qs.get('ship_to_detail_id', [''])[0] or '').strip()
            po_date = (qs.get('po_date', [''])[0] or '').strip() or None
            if not ship_raw:
                self.send_json({'error': 'ship_to_detail_id is required'}, status=400)
                return
            ship_to_detail_id = int(ship_raw)
            self.send_json({
                'voucher_no': po_db.peek_next_voucher_no(ship_to_detail_id, po_date),
                'historical_voucher': po_db.historical_po_voucher_limits(),
            })
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_ship_to_details(self):
        try:
            rows = po_db.get_ship_to_details(active_only=True)
            self.send_json(rows)
        except Exception as exc:
            print(f'[_get_ship_to_details] ERROR: {exc}', flush=True)
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _get_supplier_details(self):
        try:
            self.send_json(po_db.get_supplier_details())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_pdf(self, po_id: int):
        response_started = False
        try:
            po = po_db.get_po_by_id(po_id)
            if po is None:
                self.send_json({'error': f'PO {po_id} not found'}, status=404)
                return
            pdf_bytes = po_pdf.generate_po_pdf(po)
            filename = po_pdf.safe_po_pdf_filename(po.get('voucher_no') or str(po_id))
            response_started = True
            if not self.send_bytes(
                pdf_bytes,
                content_type='application/pdf',
                disposition=f'attachment; filename="{filename}"',
            ):
                return
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            when = 'during' if response_started else 'before'
            print(
                f'[api] client disconnected {when} PO PDF download (po_id={po_id}): {exc}',
                flush=True,
            )
            return
        except FileNotFoundError as exc:
            if not response_started:
                self.send_json({'error': str(exc)}, status=500)
        except ValueError as exc:
            if not response_started:
                self.send_json({'error': str(exc)}, status=400)
        except RuntimeError as exc:
            if not response_started:
                self.send_json({'error': str(exc)}, status=500)
        except Exception as exc:
            if response_started:
                print(
                    f'[api] error after PO PDF response started (po_id={po_id}): {exc}',
                    flush=True,
                )
                return
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_approval_history(self, po_id: int):
        try:
            self.send_json(po_db.get_po_approval_history(po_id))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_po_approve(self, po_id: int):
        try:
            self.send_json(po_db.approve_po(po_id, self._get_session_user()))
        except PermissionError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=403)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Customer PI upload workflow
    # ------------------------------------------------------------------
    def _get_pi_uploads(self):
        try:
            rows = pi_uploads.list_uploads()
            # Attach the linked Buyer PO / Final Invoice summary so the PI cards
            # can render all three bundle stages from one request. Summaries
            # only — the full extraction is fetched lazily on Show Details.
            try:
                ids = [int(r['id']) for r in rows]
                bundles = order_docs.bundles_for_pis(ids)
                dispatch = export_entries.dispatch_summary_for_pis(ids)
                export_buyers.ensure_backfill()
                buyers = export_buyers.buyer_summaries_for_pis(ids)
                inv_ids = [
                    int(i['id'])
                    for b in bundles.values()
                    for i in (b.get('final_invoices') or [])
                ]
                # How many export rows each invoice actually produced, so the
                # card can say "no export entries yet" instead of leaving the
                # user to notice their absence over on the export page.
                inv_counts = export_entries.entry_counts_by_invoice(inv_ids)
                for r in rows:
                    b = bundles.get(int(r['id'])) or {}
                    r['buyer_po'] = b.get('buyer_po')
                    r['final_invoice'] = b.get('final_invoice')
                    r['final_invoices'] = b.get('final_invoices') or []
                    for inv in r['final_invoices']:
                        inv['export_entry_count'] = inv_counts.get(int(inv['id']), 0)
                    if r['final_invoice']:
                        r['final_invoice']['export_entry_count'] = \
                            inv_counts.get(int(r['final_invoice']['id']), 0)
                    r['dispatch'] = dispatch.get(int(r['id']))
                    r['buyer'] = buyers.get(int(r['id']))
            except Exception as bundle_exc:
                # A bundle-side failure must not blank the PI list itself.
                print(f'[pi-uploads] bundle attach failed: {bundle_exc}', flush=True)
                for r in rows:
                    r.setdefault('buyer_po', None)
                    r.setdefault('final_invoice', None)
                    r.setdefault('final_invoices', [])
                    r.setdefault('dispatch', None)
                    r.setdefault('buyer', None)
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_pi_upload_detail(self, upload_id: int):
        try:
            row = pi_uploads.get_upload_detail(upload_id)
            if not row:
                self.send_json({'error': 'Uploaded PI not found'}, status=404)
                return
            self.send_json(row)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_pi_upload_history(self, upload_id: int):
        try:
            self.send_json(pi_uploads.get_history(upload_id))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_pi_upload_file(self, upload_id: int):
        try:
            row = pi_uploads.get_upload_detail(upload_id)
            if not row:
                self.send_json({'error': 'Uploaded PI not found'}, status=404)
                return
            path = self._resolve_upload_path(row.get('source_saved_name'))
            if not path or not os.path.isfile(path):
                self.send_json({'error': 'PI source PDF not found'}, status=404)
                return
            with open(path, 'rb') as fh:
                payload = fh.read()
            self.send_bytes(
                payload,
                content_type='application/pdf',
                disposition=f'inline; filename=\"{os.path.basename(row.get("source_file_name") or row.get("source_saved_name") or "pi.pdf")}\"',
            )
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pi_upload(self):
        try:
            ct = self.headers.get('Content-Type', '')
            if 'multipart/form-data' not in ct:
                self.send_json({'error': 'Expected multipart/form-data'}, status=400)
                return
            boundary = None
            for part in ct.split(';'):
                part = part.strip()
                if part.lower().startswith('boundary='):
                    boundary = part[9:].strip('"')
                    break
            if not boundary:
                self.send_json({'error': 'Missing boundary in Content-Type'}, status=400)
                return
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            parts = _parse_multipart(body, boundary)
            if 'file' not in parts:
                self.send_json({'error': 'No "file" field in upload'}, status=400)
                return
            original_name, file_bytes = parts['file']
            if not original_name:
                original_name = 'pi-upload.pdf'
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            ext = self._sniff_attachment_ext(file_bytes, original_name or '')
            if ext != '.pdf':
                self.send_json({'error': 'Upload a PI PDF file.'}, status=400)
                return
            stamp = datetime.now().strftime('%Y%m%d%H%M%S')
            base = re.sub(r'[^\w.\-]+', '_', os.path.splitext(os.path.basename(original_name))[0]).strip('._') or 'pi'
            save_name = f'{stamp}_pi_{base}{ext}'
            save_path = os.path.join(UPLOADS_DIR, save_name)
            with open(save_path, 'wb') as fh:
                fh.write(file_bytes)
            parsed = pi_upload_parser.parse_pi_file(save_path)
            extracted_text = ''
            try:
                with pdfplumber.open(save_path) as pdf:
                    extracted_text = '\n'.join((page.extract_text() or '') for page in pdf.pages)
            except Exception:
                extracted_text = ''
            detail = pi_uploads.create_uploaded_pi(original_name, save_name, extracted_text, self._get_session_user(), parsed=parsed)
            self.send_json({'ok': True, 'upload': detail})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ── Order bundle: Buyer PO + Final Invoice linked to a customer PI ──────

    def _read_bundle_upload(self, kind_label: str):
        """
        Shared multipart read for a bundle document upload.

        Returns (original_name, save_name, save_path) or None when a JSON error
        response has already been sent. Filename convention embeds the parent PI
        and the document kind, following the invoice-attachment precedent, so an
        orphaned file on disk is still identifiable.
        """
        ct = self.headers.get('Content-Type', '')
        if 'multipart/form-data' not in ct:
            self.send_json({'error': 'Expected multipart/form-data'}, status=400)
            return None
        boundary = None
        for part in ct.split(';'):
            part = part.strip()
            if part.lower().startswith('boundary='):
                boundary = part[9:].strip('"')
                break
        if not boundary:
            self.send_json({'error': 'Missing boundary in Content-Type'}, status=400)
            return None
        length = int(self.headers.get('Content-Length', 0))
        parts = _parse_multipart(self.rfile.read(length), boundary)
        if 'file' not in parts:
            self.send_json({'error': 'No "file" field in upload'}, status=400)
            return None
        original_name, file_bytes = parts['file']
        original_name = original_name or f'{kind_label}.pdf'
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        ext = self._sniff_attachment_ext(file_bytes, original_name)
        if ext != '.pdf':
            self.send_json({'error': f'Upload a {kind_label} PDF file.'}, status=400)
            return None
        stamp = datetime.now().strftime('%Y%m%d%H%M%S')
        base = re.sub(r'[^\w.\-]+', '_', os.path.splitext(os.path.basename(original_name))[0]).strip('._') or kind_label
        save_name = f'{stamp}_{kind_label}_{base}{ext}'
        save_path = os.path.join(UPLOADS_DIR, save_name)
        with open(save_path, 'wb') as fh:
            fh.write(file_bytes)
        return original_name, save_name, save_path

    def _post_bundle_buyer_po(self, pi_upload_id: int):
        try:
            read = self._read_bundle_upload('buyerpo')
            if read is None:
                return
            original_name, save_name, save_path = read
            parsed = buyer_po_parser.parse_buyer_po_file(save_path)
            detail = order_docs.create_buyer_po(
                pi_upload_id, original_name, save_name,
                vision_extract.pdf_text(save_path), parsed, self._get_session_user(),
            )
            self.send_json({'ok': True, 'buyer_po': detail})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _post_bundle_final_invoice(self, pi_upload_id: int):
        try:
            read = self._read_bundle_upload('finalinvoice')
            if read is None:
                return
            original_name, save_name, save_path = read
            # One PI can ship in instalments — 500 t goes out as four or five
            # part-shipments, each with its own invoice — so an upload is either
            # an additional invoice or a replacement for one specific existing
            # one. Passed on the query string to leave the multipart body alone.
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            add = (q.get('mode', [''])[0] or '').lower() == 'add'
            try:
                replaces_id = int(q.get('replaces', [''])[0])
            except (TypeError, ValueError):
                replaces_id = None
            parsed = final_invoice_parser.parse_final_invoice_file(save_path)
            detail = order_docs.create_final_invoice(
                pi_upload_id, original_name, save_name,
                vision_extract.pdf_text(save_path), parsed, self._get_session_user(),
                add=add, replaces_id=replaces_id,
            )
            # The invoice states the party, PI, products and shipped quantities,
            # so raise the export entries straight away rather than making the
            # user re-key all of it. Never fatal to the upload: the invoice is
            # already stored and linked, and entries can still be added by hand.
            export_result = None
            try:
                export_result = export_entries.create_entries_from_invoice(
                    int(detail['id']), self._get_session_user())
            except Exception as exc:
                print(f'[order-bundle] export entry auto-create failed: {exc}', flush=True)
                export_result = {'created_count': 0, 'skipped': [str(exc)]}
            self.send_json({'ok': True, 'final_invoice': detail, 'export_entries': export_result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _post_bundle_export_entries(self, invoice_id: int):
        """
        Raise the export entries for an invoice that is already uploaded.

        The same call the upload makes, on demand. Auto-create runs once, at
        upload, and anything that stopped it then — an extraction that read no
        product lines, a PI whose products had not been matched yet, a transient
        failure — left the user with no way to try again short of re-uploading
        the PDF. It is safe to repeat: create_entry's duplicate check and the
        cross-invoice guard mean a line already recorded is skipped, not doubled.
        """
        try:
            result = export_entries.create_entries_from_invoice(
                invoice_id, self._get_session_user())
            self.send_json({'ok': True, 'export_entries': result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _get_bundle_doc(self, kind: str, doc_id: int):
        try:
            doc = (order_docs.get_buyer_po(doc_id) if kind == order_docs.DOC_BUYER_PO
                   else order_docs.get_final_invoice(doc_id))
            if not doc:
                self.send_json({'error': 'Document not found'}, status=404)
                return
            self.send_json(doc)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_bundle_doc_file(self, kind: str, doc_id: int):
        try:
            doc = (order_docs.get_buyer_po(doc_id) if kind == order_docs.DOC_BUYER_PO
                   else order_docs.get_final_invoice(doc_id))
            if not doc:
                self.send_json({'error': 'Document not found'}, status=404)
                return
            path = self._resolve_upload_path(doc.get('source_saved_name'))
            if not path or not os.path.isfile(path):
                self.send_json({'error': 'Source PDF not found'}, status=404)
                return
            with open(path, 'rb') as fh:
                payload = fh.read()
            name = os.path.basename(doc.get('source_file_name') or doc.get('source_saved_name') or 'document.pdf')
            self.send_bytes(payload, content_type='application/pdf',
                            disposition=f'inline; filename="{name}"')
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_bundle_confirm_link(self, kind: str, doc_id: int):
        try:
            self.send_json({'ok': True, 'document': order_docs.confirm_link(
                kind, doc_id, self._get_session_user())})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ── SPL export entries ─────────────────────────────────────────────────

    def _get_export_entries(self):
        try:
            self.send_json(export_entries.list_entries())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ── Accounts Reports ─────────────────────────────────────────────────
    # Four owner-module sheets behind owner-accounts.html. Authorization and
    # tenant binding already happened in permissions.ensure_api_permission
    # (module "accounts", owner-only); these handlers only marshal and let
    # accounts_reports do the validating, which is where the rules live so the
    # frontend cannot be the only thing enforcing them.

    def _accounts_error(self, exc: Exception, status: int = 400):
        self.send_json({'ok': False, 'error': str(exc)}, status=status)

    def _get_accounts_checklist(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            today = date.today()
            year = int(qs.get('year', [today.year])[0])
            raw_months = (qs.get('months', [''])[0] or '').strip()
            if raw_months:
                months = [int(m) for m in raw_months.split(',') if m.strip()]
            else:
                # Default to the quarter containing the current month, so the
                # table opens at a readable width rather than 12 months wide.
                start = ((today.month - 1) // 3) * 3 + 1
                months = [start, start + 1, start + 2]
            self.send_json(accounts_reports.get_checklist(year, months))
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _put_accounts_checklist_record(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            saved = accounts_reports.save_checklist_record(body, self._get_session_user())
            self.send_json({'ok': True, 'record': saved})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _get_accounts_fx_rate(self):
        """Live rate to INR. Convenience for the form — the field stays editable."""
        try:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            currency = (q.get('currency', [''])[0] or '').strip()
            self.send_json({'ok': True, **accounts_reports.fx_rate_to_inr(currency)})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _get_accounts_options(self):
        try:
            self.send_json({'ok': True, 'options': accounts_reports.sheet_options()})
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    # ── CRM: RAI product management ──────────────────────────────────────
    # Authorization and tenant binding already happened in
    # permissions.ensure_api_permission (module "crm"). These handlers only
    # marshal; every rule lives in crm.py so the frontend is never the only
    # thing enforcing it.

    # ── Dashboards ────────────────────────────────────────────────────────
    def _get_dashboard(self, page: str):
        """
        One page of aggregation. Permission is enforced by the route table, which
        maps each page to the module whose data it reports.
        """
        try:
            self.send_json({'ok': True, 'dashboard': dashboards.build(
                page, self._get_session_user(),
                fresh=(self._tasks_query('fresh') or '') in ('1', 'true'))})
        except Exception as exc:
            self._tasks_error(exc)

    # ── Notifications and the worker ──────────────────────────────────────
    def _get_notifications(self):
        try:
            self.send_json({'ok': True, **notifications.inbox(
                self._get_session_user(),
                unread_only=(self._tasks_query('unread') or '') in ('1', 'true'))})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_notifications_read(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, **notifications.mark_read(
                self._get_session_user(), (body or {}).get('ids'))})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_notifications_test(self):
        """Send the caller one message now and report the real outcome."""
        try:
            self.send_json({'ok': True, 'result': notifications.send_test(
                self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_notification_prefs(self):
        try:
            self.send_json({'ok': True, 'prefs': notifications.get_prefs(
                self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _put_notification_prefs(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'prefs': notifications.save_prefs(
                body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    # ------------------------------------------------------------------
    # Audit — the deletion archive and the sign-in log. Owner-only, gated
    # through OWNER_ONLY_MODULES in permissions.py.
    # ------------------------------------------------------------------
    def _audit_qs(self):
        from urllib.parse import urlparse, parse_qs
        return parse_qs(urlparse(self.path).query)

    def _get_audit_deletions(self):
        try:
            q = self._audit_qs()
            self.send_json({'ok': True, **audit.list_deletions(
                days=int((q.get('days') or ['30'])[0]),
                module=(q.get('module') or [None])[0] or None,
                actor=(q.get('actor') or [None])[0] or None,
                table=(q.get('table') or [None])[0] or None,
                include_restored=(q.get('restored') or ['1'])[0] != '0',
            )})
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_audit_deletion(self, archive_id):
        try:
            rec = audit.get_deletion(archive_id)
            if not rec:
                self.send_json({'ok': False, 'error': 'Not found'}, status=404)
                return
            self.send_json({'ok': True, 'record': rec})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_audit_restore(self, archive_id):
        length = int(self.headers.get('Content-Length', 0))
        if length:
            self.rfile.read(length)
        try:
            self.send_json({'ok': True, **audit.restore(archive_id, self._get_session_user())})
        except LookupError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=404)
        except ValueError as exc:
            # Already restored, or the id has since been taken by a new row.
            self.send_json({'ok': False, 'error': str(exc)}, status=409)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_audit_logins(self):
        try:
            q = self._audit_qs()
            self.send_json({'ok': True, **audit.list_logins(
                days=int((q.get('days') or ['30'])[0]),
                username=(q.get('username') or [None])[0] or None,
                only_failures=(q.get('failures') or ['0'])[0] == '1',
            )})
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_analytics_usage(self):
        try:
            import user_analytics
            q = self._audit_qs()
            self.send_json({'ok': True, **user_analytics.usage_dashboard(
                days=int((q.get('days') or ['30'])[0]),
            )})
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_worker_status(self):
        """Recent job runs plus which channels are actually live."""
        try:
            import tenancy as _t
            con = _t.get_conn()
            try:
                cur = con.cursor()
                cur.execute(
                    f"""
                    SELECT job_name, status, items, detail, error, started_at
                      FROM worker_runs WHERE {_t.TENANT_PRED}
                     ORDER BY started_at DESC, id DESC LIMIT 60
                    """
                )
                runs = [dict(r) for r in cur.fetchall()]
            finally:
                con.close()
            self.send_json({
                'ok': True,
                'enabled': worker.enabled(),
                'tick_seconds': worker.TICK_SECONDS,
                'channels': notifications.channel_status(),
                'jobs': [{'name': j.name, 'every_minutes': j.every_minutes,
                          'at_hour': j.at_hour} for j in worker.JOBS],
                'runs': runs,
            })
        except Exception as exc:
            self._tasks_error(exc)

    def _get_worker_outbox(self):
        try:
            self.send_json({'ok': True, 'outbox': notifications.outbox_log()})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_worker_run(self):
        """
        Force a pass now. Honours the same dry-run rules as the scheduled tick,
        so pressing this on an unconfigured deployment cannot send anything.
        """
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'result': worker.run_once(
                force_job=(body or {}).get('job') or None,
                force=bool((body or {}).get('force')))})
        except Exception as exc:
            self._tasks_error(exc)

    # ── Tasks ────────────────────────────────────────────────────────────
    def _tasks_error(self, exc: Exception):
        """
        One error map for the whole module. tasks.py signals intent by exception
        type — ValueError for a bad payload, PermissionError for "not yours",
        LookupError for a row this caller cannot see — so the status code is
        derived here instead of at twenty call sites.
        """
        if isinstance(exc, ValueError):
            status = 400
        elif isinstance(exc, PermissionError):
            status = 403
        elif isinstance(exc, LookupError):
            status = 404
        else:
            status = 500
            traceback.print_exc()
        self.send_json({'ok': False, 'error': str(exc)}, status=status)

    def _tasks_query(self, key: str):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        return (q.get(key, [''])[0] or '').strip() or None

    def _sync_system_tasks_quietly(self):
        """
        Refresh the ERP-derived tasks on a page load. Deliberately swallowed: the
        board must still render if one generator hits a table an older
        deployment does not have yet.
        """
        try:
            return tasks.sync_system_tasks(self._get_session_user())
        except Exception as exc:  # noqa: BLE001
            print(f'[tasks] system sync skipped: {exc}', flush=True)
            return None

    def _get_tasks(self):
        try:
            self.send_json({'ok': True, 'tasks': tasks.list_tasks(
                self._get_session_user(),
                view=self._tasks_query('view') or 'mine',
                status=self._tasks_query('status'),
                assignee_id=self._tasks_query('assignee_id'),
                q=self._tasks_query('q'),
                include_closed=(self._tasks_query('include_closed') or '') in ('1', 'true', 'yes'),
            )})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_tasks_options(self):
        """Everything the page needs in one round trip, plus a system-task refresh."""
        try:
            self._sync_system_tasks_quietly()
            session_user = self._get_session_user()
            self.send_json({
                'ok': True,
                'options': tasks.options(),
                'people': tasks.people(session_user),
                'counts': tasks.counts(session_user),
                'me': {
                    'user_id': (session_user or {}).get('user_id'),
                    'username': (session_user or {}).get('username'),
                    'full_name': (session_user or {}).get('full_name'),
                    'role': (session_user or {}).get('role'),
                },
            })
        except Exception as exc:
            self._tasks_error(exc)

    def _get_tasks_counts(self):
        try:
            self._sync_system_tasks_quietly()
            self.send_json({'ok': True, 'counts': tasks.counts(self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_tasks_people(self):
        try:
            self.send_json({'ok': True, 'people': tasks.people(self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_tasks_workload(self):
        try:
            self.send_json({'ok': True, 'workload': tasks.workload(self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_task_scorecard(self):
        """
        Performance scores over the task data. Scoped by the same rank rule as
        delegation, inside task_scores — a peer cannot read a peer's score.
        """
        try:
            self.send_json({'ok': True, 'scorecard': task_scores.build(
                self._get_session_user(),
                period=self._tasks_query('period') or task_scores.DEFAULT_PERIOD)})
        except Exception as exc:
            self._tasks_error(exc)

    def _get_task(self, task_id: int):
        try:
            task = tasks.get_task(task_id, self._get_session_user())
            if task is None:
                self.send_json({'ok': False, 'error': 'Task not found'}, status=404)
                return
            self.send_json({'ok': True, 'task': task})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_tasks_sync(self):
        try:
            self.send_json({'ok': True, 'result': tasks.sync_system_tasks(
                self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.create_task(
                body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _put_task(self, task_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.update_task(
                task_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_status(self, task_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.set_status(
                task_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_claim(self, task_id: int):
        try:
            self.send_json({'ok': True, 'task': tasks.claim(
                task_id, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_reopen(self, task_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.reopen(
                task_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_comment(self, task_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.add_comment(
                task_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_subtask(self, task_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.add_subtask(
                task_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _post_task_subtask_toggle(self, task_id: int, subtask_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'task': tasks.toggle_subtask(
                task_id, subtask_id, body, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _delete_task_subtask(self, task_id: int, subtask_id: int):
        try:
            self.send_json({'ok': True, 'task': tasks.delete_subtask(
                task_id, subtask_id, self._get_session_user())})
        except Exception as exc:
            self._tasks_error(exc)

    def _delete_task(self, task_id: int):
        try:
            if not tasks.delete_task(task_id, self._get_session_user()):
                self.send_json({'ok': False, 'error': 'Task not found'}, status=404)
                return
            self.send_json({'ok': True})
        except Exception as exc:
            self._tasks_error(exc)

    def _crm_error(self, exc: Exception, status: int = 400):
        self.send_json({'ok': False, 'error': str(exc)}, status=status)

    def _crm_query(self, key: str):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        return (q.get(key, [''])[0] or '').strip() or None

    def _get_crm_products(self):
        try:
            self.send_json({
                'ok': True,
                'products': crm.list_products(self._crm_query('q'),
                                              buyer_id=self._crm_query('buyer_id')),
                'unassigned_count': crm.unassigned_count('rai_approved_products'),
                'options': crm.options(),
            })
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_crm_product(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'product': crm.create_product(
                body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _put_crm_product(self, product_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'product': crm.update_product(
                product_id, body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _delete_crm_product(self, product_id: int):
        try:
            if not crm.delete_product(product_id):
                self.send_json({'ok': False, 'error': 'Product not found'}, status=404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_crm_product_file(self, product_id: int, kind: str):
        """
        Attach a TDS / MSDS PDF.

        Reuses _read_bundle_upload, which is the project's existing document
        intake: same multipart reader, same PDF sniffing, same UPLOADS_DIR and
        the same timestamped filename convention as the PI / Buyer PO / Final
        Invoice attachments. No second storage mechanism.
        """
        try:
            if kind not in crm.DOC_KINDS:
                self.send_json({'ok': False, 'error': 'Unknown document kind'}, status=400)
                return
            if crm.get_product(product_id) is None:
                self.send_json({'ok': False, 'error': 'Product not found'}, status=404)
                return
            read = self._read_bundle_upload(kind.upper())
            if read is None:
                return
            original_name, save_name, _ = read
            self.send_json({'ok': True, 'product': crm.set_product_document(
                product_id, kind, original_name, save_name, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_crm_product_file(self, product_id: int, kind: str):
        """Serve a stored TDS / MSDS, same shape as the bundle document route."""
        try:
            if kind not in crm.DOC_KINDS:
                self.send_json({'error': 'Unknown document kind'}, status=400)
                return
            product = crm.get_product(product_id)
            if not product:
                self.send_json({'error': 'Product not found'}, status=404)
                return
            path = self._resolve_upload_path(product.get(f'{kind}_saved_name'))
            if not path or not os.path.isfile(path):
                self.send_json({'error': f'No {kind.upper()} file stored for this product'}, status=404)
                return
            with open(path, 'rb') as fh:
                payload = fh.read()
            name = os.path.basename(product.get(f'{kind}_file_name')
                                    or product.get(f'{kind}_saved_name') or f'{kind}.pdf')
            self.send_bytes(payload, content_type='application/pdf',
                            disposition=f'inline; filename="{name}"')
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_crm_development(self):
        try:
            self.send_json({
                'ok': True,
                'entries': crm.list_development(
                    search=self._crm_query('q'),
                    date_from=self._crm_query('from'), date_to=self._crm_query('to'),
                    buyer_id=self._crm_query('buyer_id')),
                'unassigned_count': crm.unassigned_count('rai_product_development'),
                'options': crm.options(),
            })
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    # ── Create Proforma Invoice ───────────────────────────────────────────
    # Gated as ("production_pi", ...) by permissions.ensure_api_permission —
    # the same desk that uploads PIs and keeps the Order Sheet. These handlers
    # only marshal; every rule lives in pi_documents.py.

    def _get_pi_documents(self):
        try:
            self.send_json({'ok': True,
                            'documents': pi_documents.list_documents(self._crm_query('q'))})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_pi_document_options(self):
        try:
            self.send_json({'ok': True, **pi_documents.list_options()})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_pi_document(self, document_id: int):
        try:
            found = pi_documents.get_document(document_id)
            if not found:
                self._crm_error(ValueError('Proforma Invoice not found.'), 404)
                return
            self.send_json({'ok': True, 'document': found})
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _render_pi_pdf(self, payload: dict, reference):
        """Shared by the saved-document route and the unsaved preview."""
        import pi_pdf
        data = pi_pdf.generate_pi_pdf(payload)
        self.send_bytes(
            data, content_type='application/pdf',
            disposition=f'inline; filename="{pi_pdf.safe_pi_pdf_filename(reference)}"')

    def _get_pi_document_pdf(self, document_id: int):
        try:
            payload = pi_documents.pdf_payload(document_id)
            self._render_pi_pdf(payload, payload.get('pi_no'))
        except ValueError as exc:
            self._crm_error(exc, 404)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_pi_document_preview(self):
        """Render what is on screen without saving it."""
        try:
            body = self._read_json_body()
            if body is None:
                return
            payload = pi_documents.preview_payload(body)
            self._render_pi_pdf(payload, payload.get('pi_no') or 'preview')
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_pi_document(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'document': pi_documents.create_document(
                body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _put_pi_document(self, document_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'document': pi_documents.update_document(
                document_id, body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _delete_pi_document(self, document_id: int):
        try:
            if not pi_documents.delete_document(document_id):
                self._crm_error(ValueError('Proforma Invoice not found.'), 404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_pi_document_option(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'option': pi_documents.add_option(
                (body or {}).get('option_type'), (body or {}).get('value'))})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_pi_document_bank(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'bank': pi_documents.create_bank(body)})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    # ── Advance License Master ────────────────────────────────────────────
    # Gated as ("exports", ...) by permissions.ensure_api_permission. These
    # handlers only marshal; every rule lives in advance_licenses.py.

    def _get_advance_licenses(self):
        try:
            self.send_json({
                'ok': True,
                'licenses': advance_licenses.list_licenses(self._crm_query('q')),
                'options': advance_licenses.options(),
            })
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_advance_license_usage(self, license_id: int):
        try:
            self.send_json({'ok': True, **advance_licenses.usage(license_id)})
        except ValueError as exc:
            self._crm_error(exc, 404)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_advance_license(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'license': advance_licenses.create_license(
                body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _put_advance_license(self, license_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'license': advance_licenses.update_license(
                license_id, body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _delete_advance_license(self, license_id: int):
        try:
            if not advance_licenses.delete_license(license_id):
                self._crm_error(ValueError('Advance licence not found.'), 404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_crm_tracking_buyers(self):
        try:
            self.send_json({'ok': True, 'buyers': crm.tracking_buyers()})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _get_crm_tracking(self):
        try:
            self.send_json({'ok': True, **crm.tracking(self._crm_query('buyer_id'))})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _post_crm_development(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'entry': crm.create_development(
                body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _put_crm_development(self, entry_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'entry': crm.update_development(
                entry_id, body, self._get_session_user())})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    def _delete_crm_development(self, entry_id: int):
        try:
            if not crm.delete_development(entry_id):
                self.send_json({'ok': False, 'error': 'Entry not found'}, status=404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._crm_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._crm_error(exc, 500)

    # ── Satyam Group Insurance Policies ──
    # Rides on the existing "accounts" permission module (owner-only) — the
    # route table already maps everything under /api/accounts/.

    def _get_insurance_policies(self):
        try:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            one = lambda k: (q.get(k, [''])[0] or '').strip() or None
            self.send_json({
                'ok': True,
                'policies': insurance.list_policies(
                    search=one('q'),
                    month=int(one('month')) if one('month') else None,
                    year=int(one('year')) if one('year') else None,
                    name=one('name'),
                    insurance_type=one('type'),
                ),
                'filters': insurance.filter_options(),
            })
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _post_insurance_policy(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'policy': insurance.create_policy(
                body, self._get_session_user())})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _put_insurance_policy(self, policy_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'policy': insurance.update_policy(
                policy_id, body, self._get_session_user())})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _delete_insurance_policy(self, policy_id: int):
        try:
            if not insurance.delete_policy(policy_id):
                self.send_json({'ok': False, 'error': 'Policy not found'}, status=404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _post_insurance_name(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, **insurance.add_name(
                body.get('name'), self._get_session_user())})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _get_accounts_sheet(self, key: str):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            rows = accounts_reports.list_sheet(key, qs.get('q', [''])[0])
            payload = {'ok': True, 'rows': rows}
            if key == 'due-dates':
                payload['summary'] = accounts_reports.due_date_summary()
            self.send_json(payload)
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _post_accounts_sheet(self, key: str):
        try:
            body = self._read_json_body()
            if body is None:
                return
            row = accounts_reports.create_sheet_row(key, body, self._get_session_user())
            self.send_json({'ok': True, 'row': row})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _put_accounts_sheet(self, key: str, row_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            row = accounts_reports.update_sheet_row(key, row_id, body, self._get_session_user())
            self.send_json({'ok': True, 'row': row})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    def _delete_accounts_sheet(self, key: str, row_id: int):
        try:
            if not accounts_reports.delete_sheet_row(key, row_id):
                self.send_json({'ok': False, 'error': 'Row not found'}, status=404)
                return
            self.send_json({'ok': True})
        except ValueError as exc:
            self._accounts_error(exc)
        except Exception as exc:
            traceback.print_exc()
            self._accounts_error(exc, 500)

    # ── Electricity & Maintenance: Solar / Main Power Supply readings ────
    # Authorization and tenant binding already happened in
    # permissions.ensure_api_permission (module "electricity", owner-only).
    # Every calculation lives in electricity_readings; these handlers only
    # marshal, so the workbook's arithmetic has exactly one home.

    def _electricity_query(self):
        from urllib.parse import parse_qs, urlparse
        return parse_qs(urlparse(self.path).query)

    def _get_electricity_readings(self):
        try:
            q = self._electricity_query()
            one = lambda k: (q.get(k, [''])[0] or '').strip() or None
            year, month = one('year'), one('month')
            self.send_json({'ok': True, 'readings': electricity_readings.list_readings(
                year=int(year) if year else None,
                month=int(month) if month else None,
                date_from=one('from'), date_to=one('to'),
                order=one('order') or 'desc',
            )})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_electricity_summary(self):
        try:
            q = self._electricity_query()
            today = date.today()
            year = int((q.get('year', [today.year])[0]))
            month = int((q.get('month', [today.month])[0]))
            self.send_json({
                'ok': True,
                'summary': electricity_readings.monthly_summary(year, month),
                'latest': electricity_readings.latest_reading(),
            })
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_electricity_preview(self):
        """Derived figures for readings not yet saved — same code path as save."""
        try:
            body = self._read_json_body()
            if body is None:
                return
            self.send_json({'ok': True, 'preview': electricity_readings.preview(
                body.get('reading_date'), body)})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_electricity_reading(self):
        try:
            body = self._read_json_body()
            if body is None:
                return
            row = electricity_readings.create_reading(body, self._get_session_user())
            self.send_json({'ok': True, 'reading': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_electricity_reading(self, row_id: int):
        try:
            body = self._read_json_body()
            if body is None:
                return
            row = electricity_readings.update_reading(row_id, body, self._get_session_user())
            self.send_json({'ok': True, 'reading': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _delete_electricity_reading(self, row_id: int):
        try:
            self.send_json({'ok': True, **electricity_readings.delete_reading(row_id)})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_export_entry(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length > 0 else b''
            if not raw:
                self.send_json({'error': 'Request body is required'}, status=400)
                return
            entry = export_entries.create_entry(json.loads(raw), self._get_session_user())
            self.send_json({'ok': True, 'entry': entry})
        except ValueError as exc:
            # User-facing validation (over-dispatch, duplicate, bad enum) — a
            # readable 400, never a raw traceback.
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'error': str(exc)}, status=500)

    def _put_export_entry(self, entry_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length > 0 else b''
            if not raw:
                self.send_json({'error': 'Request body is required'}, status=400)
                return
            entry = export_entries.update_entry(entry_id, json.loads(raw), self._get_session_user())
            self.send_json({'ok': True, 'entry': entry})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_export_entry(self, entry_id: int):
        try:
            if not export_entries.delete_entry(entry_id):
                self.send_json({'error': 'Export entry not found'}, status=404)
                return
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Buyer Master (export side). Lives inside the PI Upload page; the tenant
    # always comes from the session, never from the request.
    # ------------------------------------------------------------------
    def _read_json_body(self):
        """Parse a JSON request body, or answer 400 and return None."""
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            length = 0
        raw = self.rfile.read(length) if length > 0 else b''
        if not raw:
            self.send_json({'ok': False, 'error': 'Request body is required'}, status=400)
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            self.send_json({'ok': False, 'error': 'Request body must be valid JSON'}, status=400)
            return None
        if not isinstance(data, dict):
            self.send_json({'ok': False, 'error': 'Request body must be a JSON object'}, status=400)
            return None
        return data

    def _optional_json_body(self) -> dict:
        """Best-effort JSON body for endpoints where a body is optional.

        Unlike _read_json_body, a missing/empty/unparseable body is not an
        error here — it just means the caller passed no extra instructions
        (e.g. approving a PI that is already buyer-linked, with nothing to
        select). Malformed JSON is treated the same as "nothing supplied"
        rather than rejected, since these are all-optional hint fields.
        """
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _get_export_buyers(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            search = (qs.get('q', [''])[0] or '').strip()
            include_inactive = (qs.get('include_inactive', ['1'])[0] or '1') not in ('0', 'false')
            self.send_json(export_buyers.list_buyers(search or None, include_inactive))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_export_buyer(self, buyer_id: int):
        try:
            buyer = export_buyers.get_buyer(buyer_id)
            if not buyer:
                self.send_json({'error': 'Buyer not found'}, status=404)
                return
            self.send_json(buyer)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_export_buyer(self):
        data = self._read_json_body()
        if data is None:
            return
        try:
            buyer = export_buyers.create_buyer(data, self._get_session_user())
            self.send_json({'ok': True, 'buyer': buyer})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_export_buyer(self, buyer_id: int):
        data = self._read_json_body()
        if data is None:
            return
        try:
            buyer = export_buyers.update_buyer(buyer_id, data, self._get_session_user())
            self.send_json({'ok': True, 'buyer': buyer})
        except ValueError as exc:
            status = 404 if str(exc) == 'Buyer not found' else 400
            self.send_json({'ok': False, 'error': str(exc)}, status=status)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_pi_buyer_link(self, upload_id: int):
        data = self._read_json_body()
        if data is None:
            return
        raw = data.get('buyer_id')
        try:
            buyer_id = None if raw in (None, '', 0, '0') else int(raw)
        except (TypeError, ValueError):
            self.send_json({'ok': False, 'error': 'buyer_id must be a number or null'}, status=400)
            return
        try:
            result = export_buyers.link_pi(upload_id, buyer_id, self._get_session_user())
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_pi_buyer_match(self, upload_id: int):
        try:
            self.send_json({'ok': True, **export_buyers.match_pi(upload_id, self._get_session_user())})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_export_lookup_parties(self):
        try:
            self.send_json(export_entries.list_export_parties())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_export_lookup_pis(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            party = (qs.get('party', [''])[0] or '').strip()
            raw_buyer = (qs.get('buyer_id', [''])[0] or '').strip()
            buyer_id = int(raw_buyer) if raw_buyer.isdigit() else None
            if not buyer_id and not party:
                self.send_json([])
                return
            self.send_json(export_entries.list_open_pis_for_party(party or None, buyer_id))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_export_lookup_pi_context(self, pi_upload_id: int):
        try:
            ctx = export_entries.pi_dispatch_context(pi_upload_id)
            if not ctx:
                self.send_json({'error': 'PI not found'}, status=404)
                return
            self.send_json(ctx)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_pi_upload(self, upload_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length > 0 else b''
            if not raw:
                self.send_json({'error': 'Request body is required'}, status=400)
                return
            data = json.loads(raw)
            self.send_json({'ok': True, 'upload': pi_uploads.update_upload(upload_id, data, self._get_session_user())})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pi_upload_approve(self, upload_id: int):
        """
        Approve an uploaded export PI.

        The buyer that receives this order is resolved against the Buyer
        Master (export_buyers) — not the old IMS Party Name / canonical-party
        match, which is a supplier-side concept and stays untouched for
        incoming-invoice matching and procurement.

        The request body is optional JSON:
          { "buyer_id": <int> }            link to an existing buyer, or
          { "create_buyer_from_pi": true } create one from the PI's own
                                            extracted buyer details

        With neither field, an already-linked PI approves normally. A PI with
        no usable link instead gets a 409 carrying `needs_buyer_link: true` so
        the caller can offer a buyer-selection step and resubmit — it is never
        surfaced as a generic failure toast.

        Buyer resolution, the Order Sheet inserts and marking the PI approved
        all run in one transaction: approval cannot end up committed with the
        buyer link rolled back, or the reverse.
        """
        actor = self._get_session_user() or {}
        if permissions.normalize_role(actor.get('role')) != 'owner':
            self.send_json({'error': 'Only owner users can approve uploaded PIs'}, status=403)
            return
        body = self._optional_json_body()
        raw_buyer_id = body.get('buyer_id')
        try:
            buyer_id = None if raw_buyer_id in (None, '', 0, '0') else int(raw_buyer_id)
        except (TypeError, ValueError):
            self.send_json({'error': 'buyer_id must be a number'}, status=400)
            return
        create_buyer_from_pi = bool(body.get('create_buyer_from_pi'))
        confirm_order = bool(body.get('confirm_order'))

        try:
            detail = pi_uploads.get_upload_detail(upload_id)
            if not detail:
                self.send_json({'error': 'Uploaded PI not found'}, status=404)
                return
            if detail.get('approval_status') == pi_uploads.STATUS_APPROVED:
                self.send_json({'ok': True, 'already_approved': True, 'upload': detail})
                return
            if detail.get('approval_status') == pi_uploads.STATUS_REJECTED:
                self.send_json({'error': 'A rejected PI cannot be approved.'}, status=400)
                return
            if not detail.get('pi_no'):
                self.send_json({'error': 'PI No. is required before approval'}, status=400)
                return
            if not detail.get('pi_date'):
                self.send_json({'error': 'PI Date is required before approval'}, status=400)
                return
            if not detail.get('currency'):
                self.send_json({'error': 'Currency is required before approval'}, status=400)
                return
            if not detail.get('port'):
                self.send_json({'error': 'Port is required before approval'}, status=400)
                return
            if not detail.get('finished_date'):
                self.send_json({'error': 'Finished Date is required before approval'}, status=400)
                return
            order_confirm_value = (detail.get('order_confirm') or '').strip()
            if order_confirm_value != pi_uploads.ORDER_CONFIRM_VALUE and not confirm_order:
                self.send_json({
                    'ok': False,
                    'needs_order_confirm': True,
                    'error': 'Order Confirm must be set to Confirm before approval',
                    'current_order_confirm': detail.get('order_confirm'),
                    'pi_no': detail.get('pi_no'),
                    'buyer_name': detail.get('party_name') or detail.get('buyer_raw_name'),
                }, status=409)
                return
            if not detail.get('lines'):
                self.send_json({'error': 'At least one PI line is required before approval'}, status=400)
                return
            for line in detail.get('lines') or []:
                # Finished-product matching is temporarily non-blocking for export
                # PI approval — matched_product_id may be NULL below. The proper
                # matching workflow will be finalized later; until then, unmatched
                # lines still approve and are tagged product_match_status =
                # 'unmatched_review_required' for later resolution instead of
                # blocking the owner here.
                # A line whose product never matched the Finished Product master
                # can still have product_name blank (pre-fix uploads) — fall back
                # to the PI's own extracted description rather than blocking.
                if not (line.get('product_name') or line.get('raw_product_description')):
                    self.send_json({'error': 'Each PI line requires a product name before approval'}, status=400)
                    return
                # Internal Packing Type is also temporarily non-blocking for export
                # PI approval, same as finished-product matching above — a line can
                # be approved with packing_type still NULL and set later.
                if float(line.get('quantity') or 0) <= 0:
                    self.send_json({'error': 'Each PI line requires quantity > 0 before approval'}, status=400)
                    return

            con = get_supabase_conn()
            _ensure_production_pi_finished_date_column(con)
            _ensure_production_pi_upload_source_columns(con)
            cur = con.cursor()
            _ensure_production_pi_product_match_columns(cur)
            try:
                try:
                    buyer = export_buyers.resolve_buyer_for_approval(
                        cur, upload_id, buyer_id, create_buyer_from_pi, actor
                    )
                except export_buyers.BuyerLinkRequired as exc:
                    con.rollback()
                    self.send_json({
                        'ok': False,
                        'needs_buyer_link': True,
                        'error': str(exc),
                        'extracted_buyer_name': exc.extracted_name,
                        'extracted_buyer_address': exc.extracted_address,
                        'suggested_buyer': exc.suggested_buyer,
                    }, status=409)
                    return

                # The Buyer Master name becomes the authoritative displayed
                # party name from here on; buyer_raw_name on the PI (the
                # original extraction) is left exactly as it was.
                confirmed_party_name = buyer.get('buyer_name')

                if order_confirm_value != pi_uploads.ORDER_CONFIRM_VALUE:
                    pi_uploads.confirm_order_tx(cur, upload_id, actor)
                    effective_order_confirm = pi_uploads.ORDER_CONFIRM_VALUE
                else:
                    effective_order_confirm = detail.get('order_confirm')

                first_order_sheet_id = None
                for line in detail.get('lines') or []:
                    qty = float(line.get('quantity') or 0)
                    unit_price = float(line.get('rate') or 0)
                    matched_product_id = line.get('matched_product_id')
                    # Never invented here — only carries forward whatever
                    # matching (if any) already happened on the PI line.
                    product_match_status = 'matched' if matched_product_id else 'unmatched_review_required'
                    # Same fallback as the validation pass above: use the PI's
                    # own extracted text when no product name was saved.
                    product_name = line.get('product_name') or line.get('raw_product_description')
                    payload = {
                        'pi_date': detail.get('pi_date'),
                        'finished_date': detail.get('finished_date'),
                        'pi_no': detail.get('pi_no'),
                        'party_name': confirmed_party_name,
                        'currency': detail.get('currency'),
                        'port': detail.get('port'),
                        'order_confirm': effective_order_confirm,
                        'sign_pi_order_by': detail.get('sign_pi_order_by'),
                        'remark': detail.get('remark'),
                        'product_name': product_name,
                        'qty': qty,
                        'unit': line.get('unit'),
                        'unit_price': unit_price,
                        'packing_type': line.get('packing_type'),
                        'label': line.get('label'),
                        'matched_product_id': matched_product_id,
                        'product_match_status': product_match_status,
                    }
                    total_price = qty * unit_price
                    cur.execute(
                        """INSERT INTO production_pi_details
                           (pi_date, pi_no, party_name, product_name, qty, unit,
                            unit_price, total_price, currency, port, order_confirm,
                            sign_pi_order_by, remark, finished_date, packing_type, label,
                            matched_product_id, product_match_status,
                            source_pi_upload_id, source_pi_upload_line_id)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           RETURNING id""",
                        (
                            payload.get('pi_date') or None, payload.get('pi_no'),
                            payload.get('party_name'), payload.get('product_name'),
                            qty, payload.get('unit'), unit_price, total_price,
                            payload.get('currency'), payload.get('port'),
                            payload.get('order_confirm'), payload.get('sign_pi_order_by'),
                            payload.get('remark'), payload.get('finished_date'),
                            payload.get('packing_type'), payload.get('label'),
                            payload.get('matched_product_id'), payload.get('product_match_status'),
                            upload_id, line.get('id'),
                        ),
                    )
                    created_id = cur.fetchone()['id']
                    if first_order_sheet_id is None:
                        first_order_sheet_id = created_id
                    self._sync_to_production_sheet(cur, payload)
                    cur.execute(
                        """
                        UPDATE production_sheet
                        SET source_pi_upload_id = %s, source_pi_upload_line_id = %s
                        WHERE pi_product_key = %s
                          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                        """,
                        (upload_id, line.get('id'), f"{detail.get('pi_no')}__{product_name}"),
                    )

                pi_uploads.mark_approved_tx(cur, upload_id, actor, first_order_sheet_id or 0)
                con.commit()
            except Exception:
                con.rollback()
                raise
            finally:
                con.close()

            updated = pi_uploads.get_upload_detail(upload_id)
            self.send_json({'ok': True, 'already_approved': False, 'upload': updated})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pi_upload_reject(self, upload_id: int):
        actor = self._get_session_user() or {}
        if permissions.normalize_role(actor.get('role')) != 'owner':
            self.send_json({'error': 'Only owner users can reject uploaded PIs'}, status=403)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length > 0 else b''
            body = json.loads(raw) if raw else {}
            updated = pi_uploads.reject_upload(upload_id, actor, (body.get('reason') or '').strip() or None)
            self.send_json({'ok': True, 'upload': updated})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pi_upload_delete(self, upload_id: int):
        try:
            deleted = pi_uploads.delete_upload(upload_id, self._get_session_user())
            file_name = deleted.get('source_saved_name')
            path = self._resolve_upload_path(file_name) if file_name else None
            if path and os.path.isfile(path):
                try:
                    os.remove(path)
                except Exception:
                    pass
            self.send_json({'ok': True, 'deleted': deleted})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — fetch all stored invoices
    # ------------------------------------------------------------------
    def _get_all_invoices(self):
        try:
            self.send_json(invoice_db.get_all_invoices())
        except Exception as exc:
            print('[get-all-invoices] FAILED')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — lightweight invoice list (for selector)
    # ------------------------------------------------------------------
    def _get_invoice_list(self):
        try:
            self.send_json(invoice_db.get_invoice_list())
        except Exception as exc:
            print('[get-invoice-list] FAILED')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — single invoice detail (for palletization)
    # ------------------------------------------------------------------
    def _get_invoice_detail(self, inv_id: int):
        try:
            inv = invoice_db.get_invoice_by_id(inv_id)
            if inv is None:
                self.send_json({'error': f'Invoice {inv_id} not found'}, status=404)
            else:
                self.send_json(inv)
        except Exception as exc:
            print(f'[get-invoice-detail] FAILED invoice_id={inv_id}')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    def _invoice_attachment_content_type(self, file_name: str) -> str:
        ext = os.path.splitext(file_name or '')[1].lower()
        return {
            '.pdf': 'application/pdf',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.webp': 'image/webp',
        }.get(ext, 'application/octet-stream')

    def _sniff_attachment_ext(self, file_bytes: bytes, original_name: str) -> str:
        """
        Resolve a safe lowercase extension for COA/TDS uploads.
        Prefer magic-bytes so PNG/JPEG still work when the browser omits
        or mangles the filename extension.
        """
        data = file_bytes or b''
        name = (original_name or '').lower()
        name_ext = os.path.splitext(os.path.basename(name))[1].lower()

        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            return '.png'
        if data.startswith(b'\xff\xd8\xff'):
            return '.jpg'
        if data.startswith(b'%PDF'):
            return '.pdf'
        if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            return '.webp'

        allowed = {'.pdf', '.jpg', '.jpeg', '.png', '.webp'}
        if name_ext in allowed:
            return '.jpg' if name_ext == '.jpeg' else name_ext
        raise ValueError(
            f'Unsupported attachment type "{name_ext or "(none)"}". '
            'Upload a PDF or image (JPEG, PNG, WebP).'
        )

    def _save_invoice_attachment_bytes(self, inv_id: int, kind: str, original_name: str, file_bytes: bytes) -> dict:
        """Save COA/TDS bytes under uploads/ and link on the invoice header. No parsing."""
        if not file_bytes:
            raise ValueError(f'{kind.upper()} file is empty')
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        ext = self._sniff_attachment_ext(file_bytes, original_name or '')
        base = os.path.splitext(os.path.basename(original_name or f'{kind}{ext}'))[0]
        base = re.sub(r'[^\w.\-]+', '_', base).strip('._') or kind
        stamp = datetime.now().strftime('%Y%m%d%H%M%S')
        save_name = f'{stamp}_inv{inv_id}_{kind}_{base}{ext}'
        save_path = os.path.join(UPLOADS_DIR, save_name)
        with open(save_path, 'wb') as fh:
            fh.write(file_bytes)
        if not os.path.isfile(save_path) or os.path.getsize(save_path) <= 0:
            raise RuntimeError(f'Failed to store {kind.upper()} file on server')
        return invoice_db.set_invoice_attachment(inv_id, kind, save_name)

    def _resolve_upload_path(self, file_name: str) -> str | None:
        """Resolve an uploads/ file by basename; case-insensitive fallback for PNG/.PNG."""
        safe_name = os.path.basename(file_name or '')
        if not safe_name:
            return None
        path = os.path.join(UPLOADS_DIR, safe_name)
        if os.path.isfile(path):
            return path
        # Case-insensitive match (Linux FS is case-sensitive; some uploads keep .PNG).
        try:
            wanted = safe_name.lower()
            for entry in os.listdir(UPLOADS_DIR):
                if entry.lower() == wanted:
                    found = os.path.join(UPLOADS_DIR, entry)
                    if os.path.isfile(found):
                        return found
        except OSError:
            pass
        return None

    def _get_invoice_attachment(self, inv_id: int, kind: str):
        try:
            kind = (kind or '').strip().lower()
            if kind not in ('coa', 'tds'):
                self.send_json({'error': 'kind must be "coa" or "tds"'}, status=400)
                return
            file_name = invoice_db.get_invoice_attachment_name(inv_id, kind)
            if not file_name:
                self.send_json({'error': f'No {kind.upper()} attached'}, status=404)
                return
            path = self._resolve_upload_path(file_name)
            if not path:
                print(
                    f'[get-invoice-attachment] missing file inv={inv_id} kind={kind} name={file_name!r}',
                    flush=True,
                )
                try:
                    invoice_db.clear_invoice_attachment(inv_id, kind)
                except Exception as clear_exc:
                    print(f'[get-invoice-attachment] clear stale ref failed: {clear_exc}', flush=True)
                self.send_json({
                    'error': f'{kind.upper()} file not found — please re-upload',
                    'cleared': True,
                }, status=404)
                return
            with open(path, 'rb') as fh:
                payload = fh.read()
            # Prefer sniffed type from bytes so PNG always gets image/png.
            try:
                sniff_ext = self._sniff_attachment_ext(payload, os.path.basename(path))
                ctype = self._invoice_attachment_content_type(f'x{sniff_ext}')
            except ValueError:
                ctype = self._invoice_attachment_content_type(os.path.basename(path))
            if not self.send_bytes(
                payload,
                content_type=ctype,
                disposition=f'inline; filename="{os.path.basename(path)}"',
            ):
                return
        except LookupError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            print(f'[get-invoice-attachment] FAILED invoice_id={inv_id} kind={kind}: {exc}')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    def _post_invoice_attachment(self, inv_id: int, kind: str):
        try:
            ct = self.headers.get('Content-Type', '')
            if 'multipart/form-data' not in ct:
                self.send_json({'error': 'Expected multipart/form-data'}, status=400)
                return
            boundary = None
            for part in ct.split(';'):
                part = part.strip()
                if part.lower().startswith('boundary='):
                    boundary = part[9:].strip('"')
                    break
            if not boundary:
                self.send_json({'error': 'Missing boundary in Content-Type'}, status=400)
                return
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            parts = _parse_multipart(body, boundary)
            if 'file' not in parts:
                self.send_json({'error': 'No "file" field in upload'}, status=400)
                return
            original_name, file_bytes = parts['file']
            result = self._save_invoice_attachment_bytes(inv_id, kind, original_name, file_bytes)
            self.send_json({'status': 'success', **result})
        except LookupError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            print(f'[post-invoice-attachment] FAILED invoice_id={inv_id} kind={kind}: {exc}')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — PO fulfillment (PO vs invoice matching)
    # ------------------------------------------------------------------
    def _get_po_fulfillment(self):
        try:
            self.send_json(po_fulfillment.compute_fulfillment())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — Zone Placement
    # ------------------------------------------------------------------
    def _get_zone_config(self):
        try:
            self.send_json(zone_placement.get_config())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_zone_items(self):
        try:
            self.send_json(zone_placement.get_pallet_items())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_zone_recommend(self):
        try:
            from urllib.parse import urlparse, parse_qs
            qs       = parse_qs(urlparse(self.path).query)
            inv_id   = int(qs.get('invoice_id', [0])[0])
            line_id  = int(qs.get('line_id',    [0])[0])
            self.send_json(zone_placement.get_recommendation(inv_id, line_id))
        except (ValueError, KeyError):
            self.send_json({'error': 'invoice_id and line_id required'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_zone_contents(self):
        try:
            from urllib.parse import urlparse, parse_qs
            qs   = parse_qs(urlparse(self.path).query)
            zone = qs.get('zone', [None])[0]
            if not zone:
                self.send_json({'error': 'zone parameter required'}, status=400)
                return
            self.send_json(zone_placement.get_zone_contents(zone.upper()))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_pallets_saved(self):
        try:
            from urllib.parse import urlparse, parse_qs
            qs         = parse_qs(urlparse(self.path).query)
            invoice_id = int(qs.get('invoice_id', [0])[0])
            self.send_json(zone_placement.get_saved_pallets_for_invoice(invoice_id))
        except (ValueError, KeyError):
            self.send_json({'error': 'invoice_id required'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_pallets_all(self):
        try:
            from urllib.parse import urlparse, parse_qs
            qs     = parse_qs(urlparse(self.path).query)
            status = qs.get('status', ['all'])[0]
            zone   = qs.get('zone',   ['all'])[0]
            self.send_json(zone_placement.get_all_pallets(status=status, zone=zone))
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pallets_save(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = zone_placement.save_pallets_for_invoice(
                invoice_id      = int(data['invoice_id']),
                invoice_number  = data.get('invoice_number'),
                po_number       = data.get('po_number'),
                lines           = data.get('lines', []),
            )
            self.send_json(result)
        except (KeyError, ValueError) as exc:
            self.send_json({'error': f'Bad request: {exc}'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pallets_delete(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = zone_placement.delete_pallet(str(data['pallet_id']))
            status = 200 if result.get('ok') else 404
            self.send_json(result, status=status)
        except (KeyError, ValueError) as exc:
            self.send_json({'error': f'Bad request: {exc}'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_pallets_move(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = zone_placement.move_pallet(str(data['pallet_id']), str(data['new_zone']))
            status = 200 if result.get('ok') else 404
            self.send_json(result, status=status)
        except (KeyError, ValueError) as exc:
            self.send_json({'error': f'Bad request: {exc}'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_zone_item_delete(self):
        """Unified delete for zone items — routes to pallet or legacy placement delete."""
        try:
            length    = int(self.headers.get('Content-Length', 0))
            data      = json.loads(self.rfile.read(length))
            item_type = data.get('item_type', 'pallet')
            if item_type == 'legacy':
                result = zone_placement.delete_zone_placement(
                    int(data['invoice_id']), int(data['line_id'])
                )
            else:
                result = zone_placement.delete_pallet(str(data['pallet_id']))
            status = 200 if result.get('ok') else (404 if 'not found' in result.get('error', '').lower() else 400)
            self.send_json(result, status=status)
        except (KeyError, ValueError) as exc:
            self.send_json({'error': f'Bad request: {exc}'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_zone_confirm(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = zone_placement.confirm_placement(
                invoice_id       = int(data['invoice_id']),
                line_id          = int(data['line_id']),
                confirmed_zone   = str(data['confirmed_zone']),
                product_name     = data.get('product_name'),
                invoice_number   = data.get('invoice_number'),
                po_number        = data.get('po_number'),
                grade            = data.get('grade'),
                recommended_zone = data.get('recommended_zone'),
            )
            self.send_json(result)
        except (KeyError, ValueError) as exc:
            self.send_json({'error': f'Bad request: {exc}'}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — upload an invoice PDF, parse (AI or regex), and store
    # ------------------------------------------------------------------
    def _post_upload_invoice(self):
        try:
            ct = self.headers.get('Content-Type', '')
            if 'multipart/form-data' not in ct:
                self.send_json({'error': 'Expected multipart/form-data'}, status=400)
                return

            boundary = None
            for part in ct.split(';'):
                part = part.strip()
                if part.lower().startswith('boundary='):
                    boundary = part[9:].strip('"')
                    break
            if not boundary:
                self.send_json({'error': 'Missing boundary in Content-Type'}, status=400)
                return

            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            parts  = _parse_multipart(body, boundary)

            if 'file' not in parts:
                self.send_json({'error': 'No "file" field in upload'}, status=400)
                return

            original_name, file_bytes = parts['file']
            if not original_name:
                original_name = 'invoice.pdf'

            safe_name = os.path.basename(original_name)
            ext = os.path.splitext(safe_name)[1].lower()
            allowed = {'.pdf', '.jpg', '.jpeg', '.png', '.webp'}
            if ext not in allowed:
                self.send_json({
                    'error': f'Unsupported file type "{ext or "(none)"}". '
                             'Upload a PDF or image (JPEG, PNG).',
                }, status=400)
                return

            stamp     = datetime.now().strftime('%Y%m%d%H%M%S')
            save_name = f'{stamp}_{safe_name}'
            save_path = os.path.join(UPLOADS_DIR, save_name)
            with open(save_path, 'wb') as fh:
                fh.write(file_bytes)
            print(f'[upload-invoice] saved {save_name} ({len(file_bytes)} bytes)')

            print(f'[upload-invoice] starting extraction: {save_name}')

            # Image-first extraction for scanned invoices / photos
            from invoice_parser import parse_invoice_file, is_empty_result
            try:
                parsed = parse_invoice_file(save_path)
            except ValueError as extraction_err:
                # Vision failed AND no text layer — do not store empty invoice
                err_msg = str(extraction_err)
                print(f'[upload-invoice] EXTRACTION EMPTY — not storing. Reason: {err_msg}')
                self.send_json({
                    'status': 'extraction_failed',
                    'error':  err_msg,
                }, status=422)
                return

            # Extra guard: never silently store a completely blank record
            if is_empty_result(parsed):
                print('[upload-invoice] EXTRACTION EMPTY — all fields null, 0 line items. '
                      'Not storing.')
                self.send_json({
                    'status': 'extraction_failed',
                    'error':  'Extraction returned no usable data (no fields, no line items). '
                              'Check server logs for details. '
                              'Verify ANTHROPIC_API_KEY is set.',
                }, status=422)
                return

            print(f'[upload-invoice] extraction OK: '
                  f'supplier={parsed.get("supplier_name")!r}, '
                  f'inv={parsed.get("supplier_invoice_number")!r}, '
                  f'date={parsed.get("invoice_date")!r}, '
                  f'{len(parsed.get("lines", []))} line item(s)')

            # Store in DB — invoice/PO number may still be null, that is fine
            result = invoice_db.store_invoice(parsed, save_name, save_path)

            # Optional COA / TDS supporting docs — stored only, never extracted.
            for kind in ('coa', 'tds'):
                if kind not in parts:
                    continue
                att_name, att_bytes = parts[kind]
                if not att_bytes:
                    continue
                try:
                    self._save_invoice_attachment_bytes(
                        result['id'], kind, att_name or f'{kind}.bin', att_bytes,
                    )
                except Exception as att_exc:
                    print(f'[upload-invoice] {kind.upper()} save failed (invoice kept): {att_exc}')

            try:
                invoice_in_suggestions.sync_invoice_pipeline(result['id'])
            except Exception as sync_exc:
                print(f'[upload-invoice] suggestion sync failed: {sync_exc}')
            self.send_json({
                'status':                   'success',
                'id':                       result['id'],
                'supplier_invoice_number':  result['supplier_invoice_number'],
                'line_items':               len(parsed.get('lines', [])),
            })

        except ValueError as exc:
            # duplicate invoice (same invoice number + supplier already stored)
            self.send_json({'status': 'duplicate', 'error': str(exc)}, status=409)
        except Exception as exc:
            import traceback
            print(f'[upload-invoice] UNEXPECTED ERROR: {exc}')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — manually create an invoice
    # ------------------------------------------------------------------
    def _post_create_invoice(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = json.loads(self.rfile.read(length))
            result = invoice_db.create_invoice(
                body.get('header', {}),
                body.get('lines', []),
            )
            try:
                invoice_in_suggestions.sync_invoice_pipeline(result['id'])
            except Exception as sync_exc:
                print(f'[create-invoice] suggestion sync failed: {sync_exc}')
            self.send_json({'status': 'success', 'id': result['id']})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — update an existing invoice
    # ------------------------------------------------------------------
    def _put_invoice(self, inv_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = json.loads(self.rfile.read(length))
            invoice_db.update_invoice(
                inv_id,
                body.get('header', {}),
                body.get('lines', []),
            )
            try:
                invoice_in_suggestions.sync_invoice_pipeline(inv_id)
            except Exception as sync_exc:
                print(f'[update-invoice] suggestion sync failed: {sync_exc}')
            self.send_json({'status': 'success'})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — delete an invoice
    # ------------------------------------------------------------------
    def _delete_invoice(self, inv_id: int):
        print(f'[delete-invoice] request received: invoice_id={inv_id}')
        try:
            invoice_in_suggestions.handle_invoice_deleted(inv_id)
            invoice_db.delete_invoice(inv_id)
            print(f'[delete-invoice] success: invoice_id={inv_id}')
            self.send_json({'status': 'success'})
        except Exception as exc:
            import traceback
            print(f'[delete-invoice] FAILED invoice_id={inv_id}: {exc}')
            print(traceback.format_exc())
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — upload a PO PDF, parse, and store
    # ------------------------------------------------------------------
    def _post_upload_po(self):
        try:
            ct = self.headers.get('Content-Type', '')
            if 'multipart/form-data' not in ct:
                self.send_json({'error': 'Expected multipart/form-data'}, status=400)
                return

            boundary = None
            for part in ct.split(';'):
                part = part.strip()
                if part.lower().startswith('boundary='):
                    boundary = part[9:].strip('"')
                    break
            if not boundary:
                self.send_json({'error': 'Missing boundary in Content-Type'}, status=400)
                return

            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            parts  = _parse_multipart(body, boundary)

            if 'file' not in parts:
                self.send_json({'error': 'No "file" field in upload'}, status=400)
                return

            original_name, file_bytes = parts['file']
            if not original_name:
                original_name = 'upload.pdf'

            # Save to uploads/ with timestamp prefix to avoid collisions
            safe_name  = os.path.basename(original_name)
            stamp      = datetime.now().strftime('%Y%m%d%H%M%S')
            save_name  = f'{stamp}_{safe_name}'
            save_path  = os.path.join(UPLOADS_DIR, save_name)
            with open(save_path, 'wb') as fh:
                fh.write(file_bytes)
            print(f'[upload] saved {save_name} ({len(file_bytes)} bytes)')

            # Extract text
            text_pages = []
            with pdfplumber.open(save_path) as pdf:
                for page in pdf.pages:
                    text_pages.append(page.extract_text() or '')
            text = '\n'.join(text_pages)

            # Parse
            from po_parser import parse_po_text
            parsed = parse_po_text(text)
            parsed['source_file'] = save_name

            voucher_no = parsed.get('voucher_no')
            if not voucher_no:
                self.send_json(
                    {'error': 'Could not extract voucher number from PDF'}, status=422
                )
                return

            # Store (handles duplicate check internally)
            result = po_db.store_pos([parsed], actor=self._get_session_user())

            if result['stored']:
                self.send_json({
                    'status':     'success',
                    'voucher_no': voucher_no,
                    'line_items': len(parsed.get('lines', [])),
                })
            elif result['duplicates']:
                self.send_json({'status': 'duplicate', 'voucher_no': voucher_no})
            else:
                msg = result['errors'][0] if result['errors'] else 'Unknown error'
                self.send_json({'error': msg}, status=422)

        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Store ↔ WIP Transfers
    # ------------------------------------------------------------------
    def _get_transfers(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            include_lines = (qs.get('include_lines', [''])[0] or '').lower() in (
                '1', 'true', 'yes',
            )
            rows = ims_transfers.list_transfers(
                direction=(qs.get('direction', [None])[0] or None),
                status=(qs.get('status', [None])[0] or None),
                include_lines=include_lines,
            )
            self.send_json(rows)
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_transfer(self, transfer_id: int):
        try:
            self.send_json(ims_transfers.get_transfer(transfer_id))
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_transfer(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            user = self._get_session_user() or {}
            common = dict(
                direction=body.get('direction'),
                lines=body.get('lines') or [],
                notes=body.get('notes'),
                requested_by=user.get('username'),
                require_complete_bags=bool(body.get('require_complete_bags')),
                output_product=body.get('output_product'),
                indent_no=body.get('indent_no'),
                requested_date=body.get('requested_date'),
                shift=body.get('shift'),
                source=body.get('source'),
            )
            if body.get('auto_dispatch'):
                row = ims_transfers.create_and_dispatch_transfer(
                    **common,
                    dispatched_by=user.get('username'),
                )
            else:
                row = ims_transfers.create_transfer(**common)
            self.send_json({'ok': True, 'transfer': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_transfer_dispatch(self, transfer_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user() or {}
            row = ims_transfers.dispatch_transfer(
                transfer_id,
                line_overrides=body.get('lines') or body.get('line_overrides'),
                dispatched_by=user.get('username'),
            )
            self.send_json({'ok': True, 'transfer': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _delete_transfer(self, transfer_id: int):
        try:
            user = self._get_session_user() or {}
            result = ims_transfers.delete_transfer(
                transfer_id, deleted_by=user.get('username'))
            self.send_json({'ok': True, 'deleted': result})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_transfer_receive(self, transfer_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user() or {}
            row = ims_transfers.receive_transfer(
                transfer_id,
                line_overrides=body.get('lines') or body.get('line_overrides'),
                received_by=user.get('username'),
                role=user.get('role'),
            )
            self.send_json({'ok': True, 'transfer': row, 'warning': row.get('warning')})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_transfer(self, transfer_id: int):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            row = ims_transfers.update_transfer_request(
                transfer_id,
                output_product=body.get('output_product'),
                indent_no=body.get('indent_no'),
                requested_date=body.get('requested_date'),
                lines=body.get('lines'),
            )
            self.send_json({'ok': True, 'transfer': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_transfer_reject(self, transfer_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user() or {}
            row = ims_transfers.reject_transfer(
                transfer_id,
                rejected_by=user.get('username'),
                reason=body.get('reason') or body.get('reject_reason'),
            )
            self.send_json({'ok': True, 'transfer': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_transfer_cancel(self, transfer_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user() or {}
            row = ims_transfers.cancel_transfer(
                transfer_id,
                cancelled_by=user.get('username'),
                reason=body.get('reason'),
            )
            self.send_json({'ok': True, 'transfer': row})
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_transfer_resolve(self, transfer_id: int):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            user = self._get_session_user() or {}
            row = ims_transfers.resolve_discrepancy(
                transfer_id,
                note=body.get('note') or body.get('discrepancy_note') or '',
                resolved_by=user.get('username'),
                role=user.get('role'),
            )
            self.send_json({'ok': True, 'transfer': row})
        except PermissionError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=403)
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _get_stock_history(self):
        """GET /api/ims/stock-history — transaction list with location / transfer filters."""
        from urllib.parse import parse_qs, urlparse
        try:
            ims_locations.ensure_location_schema()
            qs = parse_qs(urlparse(self.path).query)
            location = (qs.get('location', ['all'])[0] or 'all').strip().lower()
            kind = (qs.get('kind', ['all'])[0] or 'all').strip().lower()
            # kind: all | transfer | normal
            con = get_supabase_conn()
            cur = con.cursor()
            loc_filter_in = ""
            loc_filter_out = ""
            params_in = []
            params_out = []
            if location in (ims_locations.LOC_STORE, ims_locations.LOC_WIP):
                loc_filter_in = "AND COALESCE(NULLIF(TRIM(location), ''), 'store') = %s"
                loc_filter_out = loc_filter_in
                params_in.append(location)
                params_out.append(location)
            transfer_in = ""
            transfer_out = ""
            if kind == 'transfer':
                transfer_in = "AND transfer_id IS NOT NULL"
                transfer_out = "AND transfer_id IS NOT NULL"
            elif kind == 'normal':
                transfer_in = "AND transfer_id IS NULL"
                transfer_out = "AND transfer_id IS NULL"

            cur.execute(f"""
                SELECT id, 'in' AS side, product_name, qty AS quantity,
                       party_name AS counterparty, invoice_number AS reference,
                       received_date AS txn_date, location, transfer_id,
                       transfer_direction, bag_count, kg_per_bag, txn_type
                FROM inventory_in WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                {loc_filter_in}
                {transfer_in}
                UNION ALL
                SELECT id, 'out' AS side, product_name, dispatch_qty AS quantity,
                       handover_to AS counterparty, indent_no AS reference,
                       date AS txn_date, location, transfer_id,
                       transfer_direction, bag_count, kg_per_bag, txn_type
                FROM inventory_out WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                {loc_filter_out}
                {transfer_out}
                ORDER BY
                    CASE WHEN txn_date IS NOT NULL AND txn_date != ''
                         THEN substr(txn_date,7,4)||substr(txn_date,4,2)||substr(txn_date,1,2)
                         ELSE '' END DESC,
                    id DESC
                LIMIT 2000
            """, params_in + params_out)
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # IMS Inventory (computed: opening + IN - OUT by location)
    # ------------------------------------------------------------------
    def _get_inventory(self):
        try:
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v

            ims_locations.ensure_location_schema()
            fr = ims_locations.location_stock_sql_fragments()
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(f"""
                SELECT
                    m.id,
                    m.sku_code,
                    m.item_name,
                    m.qty_unit,
                    m.category,
                    m.grade,
                    ({fr['store_qty_expr']}) AS store_qty,
                    ({fr['wip_qty_expr']}) AS wip_qty,
                    ({fr['total_qty_expr']}) AS total_available
                FROM inventory_master m
                LEFT JOIN inventory_opening_stock o
                    ON o.item_name = m.item_name
                {fr['store_in']}
                {fr['store_out']}
                {fr['wip_in']}
                {fr['wip_out']}
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
                ORDER BY m.grade, m.item_name
            """)
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_master_search(self):
        """Tenant-scoped fuzzy CI Name search for inline master suggestions."""
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self.path).query)
        query = (qs.get('q', [''])[0] or '').strip()
        category = (qs.get('category', [''])[0] or '').strip()
        try:
            limit = int(qs.get('limit', ['12'])[0])
        except (TypeError, ValueError):
            limit = 12
        limit = max(1, min(limit, 25))

        if len(query) < 2:
            self.send_json([])
            return

        try:
            con = get_supabase_conn()
            cur = con.cursor()
            if category:
                cur.execute(
                    """
                    SELECT id, sku_code, item_name, category, grade
                    FROM inventory_master
                    WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND import_run_id = (
                        SELECT MAX(id)::text FROM import_runs
                        WHERE module = 'ims_master'
                          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      )
                      AND COALESCE(TRIM(item_name), '') <> ''
                      AND LOWER(TRIM(category)) = LOWER(TRIM(%s))
                    """,
                    (category,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, sku_code, item_name, category, grade
                    FROM inventory_master
                    WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND import_run_id = (
                        SELECT MAX(id)::text FROM import_runs
                        WHERE module = 'ims_master'
                          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      )
                      AND COALESCE(TRIM(item_name), '') <> ''
                    """
                )
            rows = []
            for row in cur.fetchall():
                item = dict(row)
                score = _score_master_ci_match(
                    query,
                    item.get('item_name'),
                    item.get('sku_code'),
                )
                if score >= 0.55:
                    item['score'] = round(score, 4)
                    rows.append(item)
            con.close()

            rows.sort(
                key=lambda r: (
                    -r['score'],
                    (r.get('item_name') or '').casefold(),
                    (r.get('sku_code') or '').casefold(),
                )
            )
            self.send_json(rows[:limit])
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_master_options(self):
        """Return sku_code + item_name, ordered by item_name.
        Query param: category (e.g. 'Raw Material', 'Finish Goods'). If omitted, returns all items.
        """
        from urllib.parse import parse_qs, urlparse
        qs       = parse_qs(urlparse(self.path).query)
        category = qs.get('category', [None])[0]
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            if category:
                cur.execute("""
                    SELECT id, sku_code, item_name
                    FROM inventory_master
                    WHERE category = %s
                      AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                      AND COALESCE(TRIM(item_name), '') <> ''
                    ORDER BY item_name, sku_code
                """, (category,))
            else:
                cur.execute("""
                    SELECT id, sku_code, item_name
                    FROM inventory_master
                    WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                      AND COALESCE(TRIM(item_name), '') <> ''
                    ORDER BY item_name, sku_code
                """)
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_dropdown_items(self, dropdown_type):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT DISTINCT ON (value) id, value
                FROM inventory_dropdown_values WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND dropdown_type = %s
                  AND (
                      import_run_id IS NULL
                      OR import_run_id = (
                          SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_dropdown' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      )
                  )
                ORDER BY value, id
            """, (dropdown_type,))
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_dropdown_item(self, dropdown_type):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            value  = (data.get('value') or '').strip()
            if not value:
                self.send_json({'error': 'value is required'}, status=400)
                return
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_dropdown' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']
            cur.execute(
                "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) VALUES (%s, %s, %s) RETURNING id",
                (dropdown_type, value, run_id)
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_dropdown_item(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            value  = (data.get('value') or '').strip()
            if not value:
                self.send_json({'error': 'value is required'}, status=400)
                return
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "UPDATE inventory_dropdown_values SET value=%s WHERE id=%s",
                (value, item_id)
            )
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_po_units(self):
        """
        Custom PO line-item units the owner has added (beyond the built-in
        Kgs/MT/Pcs/Ltr). Stored in the same generic dropdown-values table as
        other master lists, but under its own dropdown_type and with no
        import_run_id — that field is specific to IMS's CSV-import lifecycle
        and unrelated to units added one at a time from the Create PO form,
        so reusing it here would risk a unit silently disappearing the next
        time someone imports an unrelated IMS dropdown CSV.
        """
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT DISTINCT ON (value) id, value
                FROM inventory_dropdown_values
                WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  AND dropdown_type = 'po_unit'
                ORDER BY value, id
            """)
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_po_unit(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = json.loads(self.rfile.read(length))
            value = (data.get('value') or '').strip()
            if not value:
                self.send_json({'error': 'Unit name is required'}, status=400)
                return
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """
                INSERT INTO inventory_dropdown_values (dropdown_type, value, company_id)
                VALUES ('po_unit', %s, NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                RETURNING id
                """,
                (value,),
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'value': value})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_dropdown_item(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "inventory_dropdown_values", item_id)
            cur.execute("DELETE FROM inventory_dropdown_values WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # RM handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _sync_rm_price_to_stock(con, product, price_per_kg):
        """Push a price change from inventory_rm into inventory_stock for the same product.

        Called inside the same DB transaction as the RM write so the update is atomic.
        Only updates price_per_kg; rm_cost in the Grade Wise GET is computed dynamically
        as total_available * price_per_kg, so it reflects the new price automatically.
        If no matching stock row exists yet, inserts a default row so the price is never lost.
        """
        if price_per_kg is None:
            return
        cur = con.cursor()
        cur.execute(
            "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
        )
        run_id = cur.fetchone()['run_id']
        cur.execute(
            """UPDATE inventory_stock
               SET price_per_kg = %s
               WHERE product = %s AND import_run_id = %s""",
            (price_per_kg, product, run_id)
        )
        if cur.rowcount == 0:
            # No stock row yet — look up grade/qty_unit from master and insert a default row
            cur.execute(
                """SELECT grade, qty_unit FROM inventory_master
                   WHERE item_name = %s
                     AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                   LIMIT 1""",
                (product,)
            )
            m = cur.fetchone()
            cur.execute(
                """INSERT INTO inventory_stock
                   (product, grade, qty_unit, total_available, price_per_kg,
                    rm_cost, last_stock_update, status, import_run_id)
                   VALUES (%s, %s, %s, 0, %s, 0, NULL, NULL, %s)""",
                (product,
                 m['grade'] if m else None,
                 m['qty_unit'] if m else None,
                 price_per_kg, run_id)
            )

    @staticmethod
    def _rm_compute_match(product):
        """Recompute exact/fuzzy/unmatched for a product string against live master SKUs."""
        from difflib import SequenceMatcher
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT sku_code FROM inventory_master
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                  AND sku_code IS NOT NULL AND sku_code != ''
            """)
            master_skus = [r['sku_code'] for r in cur.fetchall()]
            con.close()
        except Exception:
            return 'unmatched', None, 0.0

        norm = lambda s: ' '.join(str(s).lower().split())
        p_norm = norm(product)
        best_score, best_sku = 0.0, None
        for sku in master_skus:
            s_norm = norm(sku)
            if p_norm == s_norm:
                return 'exact', sku, 1.0
            ratio = SequenceMatcher(None, p_norm, s_norm).ratio()
            if ratio > best_score:
                best_score, best_sku = ratio, sku
        if best_score >= 0.75:
            return 'fuzzy', best_sku, round(best_score, 4)
        return 'unmatched', None, round(best_score, 4)

    def _get_rm(self):
        try:
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, grade, product, qty_unit, total_available,
                       price_per_kg, match_status, matched_sku, match_score
                FROM inventory_rm
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                ORDER BY grade NULLS LAST, product
            """)
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_consumption(self):
        try:
            from decimal import Decimal
            def _f(v):
                return float(v) if isinstance(v, Decimal) else (v or 0)

            con = get_supabase_conn()
            cur = con.cursor()

            # RM Consumption: OUT rows where handover_to = 'D&N Shift', sum dispatch_qty by date
            cur.execute("""
                SELECT date, SUM(dispatch_qty) AS total
                FROM inventory_out
                WHERE handover_to = 'D&N Shift'
                  AND (date IS NOT NULL AND date != '')
                  AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                GROUP BY date
            """)
            rm_by_date = {r['date']: _f(r['total']) for r in cur.fetchall()}

            # Production: IN rows where party_name = 'Production Unit 2 D&N Shift', sum qty by inc_date
            cur.execute("""
                SELECT inc_date, SUM(qty) AS total
                FROM inventory_in
                WHERE party_name = 'Production Unit 2 D&N Shift'
                  AND (inc_date IS NOT NULL AND inc_date != '')
                  AND import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                GROUP BY inc_date
            """)
            prod_by_date = {r['inc_date']: _f(r['total']) for r in cur.fetchall()}

            con.close()

            # All unique dates from both, sorted chronologically (dd/MM/yyyy)
            def _date_sort_key(d):
                try:
                    return d[6:10] + d[3:5] + d[0:2]
                except Exception:
                    return d

            all_dates = sorted(
                set(rm_by_date.keys()) | set(prod_by_date.keys()),
                key=_date_sort_key
            )

            self.send_json({
                'dates': all_dates,
                'rm_consumption': rm_by_date,
                'production': prod_by_date,
            })
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_product_wise_breakdown(self):
        """Serve /api/ims/product-breakdown.
        Reads ims_product_wise_breakdown from Supabase (Postgres).
        breakdown_date is stored as YYYY-MM-DD and converted to DD/MM/YYYY
        to match the date format used throughout the IMS frontend."""
        PARTY = 'Production Unit 2 D&N Shift'
        try:
            from decimal import Decimal
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT product_name, party_name, breakdown_date, qty
                FROM ims_product_wise_breakdown
                WHERE party_name = %s
                ORDER BY product_name, breakdown_date
            """, (PARTY,))
            rows = []
            for r in cur.fetchall():
                d = r['breakdown_date']
                # Convert YYYY-MM-DD → DD/MM/YYYY for frontend consistency
                if hasattr(d, 'strftime'):
                    date_str = d.strftime('%d/%m/%Y')
                else:
                    # Already a string in YYYY-MM-DD form
                    parts = str(d).split('-')
                    date_str = f"{parts[2]}/{parts[1]}/{parts[0]}" if len(parts) == 3 else str(d)
                rows.append({
                    'product_name':    r['product_name'],
                    'party_name':      r['party_name'],
                    'breakdown_date':  date_str,
                    'qty':             float(r['qty']) if isinstance(r['qty'], Decimal) else (r['qty'] or 0),
                })
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)


    def _get_stock_history_month(self):
        """GET /api/ims/stock-history-month?month=MM&year=YYYY&location=all|store|wip
        Daily cumulative stock. Opening stock applies to Store / Total only.
        """
        from urllib.parse import parse_qs, urlparse
        from calendar import monthrange
        from decimal import Decimal
        import datetime
        from collections import OrderedDict
        try:
            ims_locations.ensure_location_schema()
            qs = parse_qs(urlparse(self.path).query)
            location = (qs.get('location', ['all'])[0] or 'all').strip().lower()
            con = get_supabase_conn()
            cur = con.cursor()

            if 'month' in qs and 'year' in qs:
                month = int(qs['month'][0])
                year = int(qs['year'][0])
            else:
                cur.execute("""
                    SELECT MAX(TO_DATE(received_date, 'DD/MM/YYYY')) AS latest
                    FROM inventory_in
                    WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                      AND received_date IS NOT NULL AND received_date <> ''
                """)
                row = cur.fetchone()
                latest = (row['latest'] if row and row['latest'] else datetime.date.today())
                month = latest.month
                year = latest.year

            loc_in_clause = ""
            loc_out_clause = ""
            opening_expr = "COALESCE(o.opening_stock, 0)"
            if location == ims_locations.LOC_STORE:
                loc_in_clause = "AND COALESCE(NULLIF(TRIM(location), ''), 'store') = 'store'"
                loc_out_clause = loc_in_clause
            elif location == ims_locations.LOC_WIP:
                loc_in_clause = "AND COALESCE(NULLIF(TRIM(location), ''), 'store') = 'wip'"
                loc_out_clause = loc_in_clause
                opening_expr = "0"

            cur.execute(f"""
                WITH
                days AS (
                    SELECT generate_series(
                        MAKE_DATE(%s, %s, 1),
                        (MAKE_DATE(%s, %s, 1) + INTERVAL '1 month' - INTERVAL '1 day')::date,
                        '1 day'
                    )::date AS day
                ),
                products AS (
                    SELECT item_name AS product_name
                    FROM inventory_master
                    WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                ),
                opening AS (
                    SELECT item_name, COALESCE(opening_stock, 0) AS opening_stock
                    FROM inventory_opening_stock
                ),
                in_agg AS (
                    SELECT product_name,
                           TO_DATE(received_date, 'DD/MM/YYYY') AS txn_date,
                           SUM(qty) AS qty
                    FROM inventory_in
                    WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                      AND received_date IS NOT NULL AND received_date <> ''
                      {loc_in_clause}
                    GROUP BY product_name, TO_DATE(received_date, 'DD/MM/YYYY')
                ),
                out_agg AS (
                    SELECT oo.product_name,
                           TO_DATE(oo.date, 'DD/MM/YYYY') AS txn_date,
                           SUM(oo.dispatch_qty) AS qty
                    FROM inventory_out oo
                    WHERE oo.import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                      AND oo.date IS NOT NULL AND oo.date <> ''
                      {loc_out_clause}
                    GROUP BY oo.product_name, TO_DATE(oo.date, 'DD/MM/YYYY')
                ),
                cum_in AS (
                    SELECT p.product_name, d.day,
                           COALESCE(SUM(i.qty) FILTER (WHERE i.txn_date <= d.day), 0) AS total_in
                    FROM days d
                    CROSS JOIN products p
                    LEFT JOIN in_agg i ON i.product_name = p.product_name
                    GROUP BY p.product_name, d.day
                ),
                cum_out AS (
                    SELECT p.product_name, d.day,
                           COALESCE(SUM(ou.qty) FILTER (WHERE ou.txn_date <= d.day), 0) AS total_out
                    FROM days d
                    CROSS JOIN products p
                    LEFT JOIN out_agg ou ON ou.product_name = p.product_name
                    GROUP BY p.product_name, d.day
                )
                SELECT
                    p.product_name,
                    d.day,
                    {opening_expr} + ci.total_in - co.total_out AS stock_level
                FROM days d
                CROSS JOIN products p
                LEFT JOIN opening o ON o.item_name = p.product_name
                JOIN cum_in  ci ON ci.product_name = p.product_name AND ci.day = d.day
                JOIN cum_out co ON co.product_name = p.product_name AND co.day = d.day
                ORDER BY p.product_name, d.day
            """, (year, month, year, month))

            rows = cur.fetchall()
            con.close()

            _, n_days = monthrange(year, month)
            dates = [f'{d:02d}/{month:02d}/{year}' for d in range(1, n_days + 1)]

            product_map = OrderedDict()
            for r in rows:
                pname = r['product_name']
                day = r['day']
                if hasattr(day, 'day'):
                    dmy = f'{day.day:02d}/{day.month:02d}/{day.year}'
                else:
                    dmy = str(day)
                val = float(r['stock_level']) if isinstance(r['stock_level'], Decimal) else (r['stock_level'] or 0)
                product_map.setdefault(pname, {})[dmy] = val

            data = [{'product_name': pname, 'values': product_map[pname]} for pname in product_map]
            self.send_json({
                'month': month, 'year': year, 'dates': dates, 'data': data, 'location': location,
            })
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_finished_goods_summary(self):
        """GET /api/ims/finished-goods-summary
        One row per finished good (category = 'Finish Goods') with aggregated dispatch data."""
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT
                    m.item_name AS product_name,
                    COALESCE(SUM(o.dispatch_qty), 0)  AS total_dispatch_qty,
                    COUNT(o.id)                        AS dispatch_entries_count,
                    TO_CHAR(MIN(TO_DATE(o.date, 'DD/MM/YYYY')), 'DD/MM/YYYY') AS first_dispatch_date,
                    TO_CHAR(MAX(TO_DATE(o.date, 'DD/MM/YYYY')), 'DD/MM/YYYY') AS latest_dispatch_date
                FROM inventory_master m
                LEFT JOIN inventory_out o
                    ON  o.product_name  = m.item_name
                    AND o.import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                    AND o.date IS NOT NULL AND o.date <> ''
                WHERE m.category        = 'Finish Goods'
                  AND m.import_run_id   = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                GROUP BY m.item_name
                ORDER BY MAX(TO_DATE(o.date, 'DD/MM/YYYY')) DESC NULLS LAST, m.item_name
            """)
            rows = cur.fetchall()
            con.close()
            result = []
            for r in rows:
                result.append({
                    'product_name':          r['product_name'],
                    'total_dispatch_qty':    float(r['total_dispatch_qty']) if r['total_dispatch_qty'] else 0.0,
                    'dispatch_entries_count': int(r['dispatch_entries_count']),
                    'first_dispatch_date':   r['first_dispatch_date'],
                    'latest_dispatch_date':  r['latest_dispatch_date'],
                })
            self.send_json(result)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_finished_goods_history(self):
        """GET /api/ims/finished-goods-history?product=...
        All dispatch rows from inventory_out for a single finished good, sorted date DESC."""
        from urllib.parse import parse_qs, urlparse
        qs      = parse_qs(urlparse(self.path).query)
        product = qs.get('product', [None])[0]
        if not product:
            self.send_json({'error': 'product query param required'}, status=400)
            return
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT date, product_name, dispatch_qty, handover_to, indent_no, output_product
                FROM inventory_out
                WHERE product_name  = %s
                  AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                ORDER BY TO_DATE(NULLIF(date, ''), 'DD/MM/YYYY') DESC NULLS LAST
            """, (product,))
            rows = cur.fetchall()
            con.close()
            result = []
            for r in rows:
                result.append({
                    'date':           r['date'] or '',
                    'product':        r['product_name'] or '',
                    'dispatch_qty':   float(r['dispatch_qty']) if r['dispatch_qty'] else 0.0,
                    'handover_to':    r['handover_to'] or '',
                    'indent_no':      r['indent_no'] or '',
                    'output_product': r['output_product'] or '',
                })
            self.send_json(result)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_finished_goods_materials(self):
        """GET /api/ims/finished-goods-materials?product=...
        Returns DISTINCT raw material names used to produce the given finished good.
        Matching is case-insensitive and whitespace-normalized (UPPER + collapse runs of spaces)
        so that variants like 'DRYING ADDITIVE ST10A0115' match 'Drying  Additive ST10A0115'."""
        import re
        from urllib.parse import parse_qs, urlparse
        qs      = parse_qs(urlparse(self.path).query)
        product = qs.get('product', [None])[0]
        if not product:
            self.send_json({'error': 'product query param required'}, status=400)
            return
        try:
            # Normalize the search key: strip, collapse internal whitespace, uppercase
            product_norm = re.sub(r'\s+', ' ', product.strip()).upper()
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT DISTINCT TRIM(product_name) AS material_name
                FROM inventory_out
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)
                  AND UPPER(REGEXP_REPLACE(TRIM(output_product), '\s+', ' ', 'g')) = %s
                  AND product_name IS NOT NULL
                  AND TRIM(product_name) <> ''
                  AND UPPER(REGEXP_REPLACE(TRIM(product_name), '\s+', ' ', 'g')) <> %s
                ORDER BY TRIM(product_name)
            """, (product_norm, product_norm))
            rows = cur.fetchall()
            con.close()
            self.send_json([{'material_name': r['material_name']} for r in rows])
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_product_stock(self):
        """GET /api/ims/product-stock?product=...&location=store|wip|total
        Returns current live stock for a single product.
        Default location=store for Out modal compatibility.
        """
        from urllib.parse import parse_qs, urlparse
        qs      = parse_qs(urlparse(self.path).query)
        product = qs.get('product', [None])[0]
        location = (qs.get('location', ['store'])[0] or 'store').strip().lower()
        if not product:
            self.send_json({'error': 'product query param required'}, status=400)
            return
        try:
            ims_locations.ensure_location_schema()
            con = get_supabase_conn()
            cur = con.cursor()
            if location == 'total':
                store = ims_locations.get_location_stock(cur, product, ims_locations.LOC_STORE)
                wip = ims_locations.get_location_stock(cur, product, ims_locations.LOC_WIP)
                stock = store + wip
                con.close()
                self.send_json({'stock': stock, 'store_qty': store, 'wip_qty': wip, 'location': 'total'})
                return
            loc = ims_locations.normalize_location(location)
            stock = ims_locations.get_location_stock(cur, product, loc)
            con.close()
            self.send_json({'stock': stock, 'location': loc})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_rm(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            product = (body.get('product') or '').strip()
            if not product:
                self.send_json({'error': 'product is required'}, status=400)
                return
            grade           = (body.get('grade') or '').strip() or None
            qty_unit        = (body.get('qty_unit') or '').strip() or None
            def _nf(v):
                try: return float(str(v).replace(',','').replace('₹','').strip())
                except: return None
            total_available = _nf(body.get('total_available'))
            price_per_kg    = _nf(body.get('price_per_kg'))

            match_status, matched_sku, match_score = ERP_Handler._rm_compute_match(product)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_rm' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
            )
            run_id = cur.fetchone()['run_id']

            # Duplicate guard — one RM row per product per run
            cur.execute(
                "SELECT 1 FROM inventory_rm WHERE product = %s AND import_run_id = %s LIMIT 1",
                (product, run_id)
            )
            if cur.fetchone():
                con.close()
                self.send_json({'error': 'Product already exists in RM'}, status=409)
                return

            cur.execute(
                """INSERT INTO inventory_rm
                   (grade, product, qty_unit, total_available, price_per_kg, rm_cost,
                    match_status, matched_sku, match_score, import_run_id)
                   VALUES (%s, %s, %s, %s, %s, 0,
                           %s, %s, %s, %s)
                   RETURNING id""",
                (grade, product, qty_unit, total_available, price_per_kg,
                 match_status, matched_sku, match_score, run_id)
            )
            new_id = cur.fetchone()['id']
            ERP_Handler._sync_rm_price_to_stock(con, product, price_per_kg)
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id,
                            'match_status': match_status, 'matched_sku': matched_sku,
                            'match_score': match_score})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_rm(self, item_id):
        try:
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            product = (body.get('product') or '').strip()
            if not product:
                self.send_json({'error': 'product is required'}, status=400)
                return
            grade           = (body.get('grade') or '').strip() or None
            qty_unit        = (body.get('qty_unit') or '').strip() or None
            def _nf(v):
                try: return float(str(v).replace(',','').replace('₹','').strip())
                except: return None
            total_available = _nf(body.get('total_available'))
            price_per_kg    = _nf(body.get('price_per_kg'))

            match_status, matched_sku, match_score = ERP_Handler._rm_compute_match(product)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """UPDATE inventory_rm
                   SET grade=%s, product=%s, qty_unit=%s, total_available=%s,
                       price_per_kg=%s,
                       match_status=%s, matched_sku=%s, match_score=%s
                   WHERE id=%s""",
                (grade, product, qty_unit, total_available, price_per_kg,
                 match_status, matched_sku, match_score, item_id)
            )
            ERP_Handler._sync_rm_price_to_stock(con, product, price_per_kg)
            con.commit()
            con.close()
            self.send_json({'ok': True, 'match_status': match_status,
                            'matched_sku': matched_sku, 'match_score': match_score})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _delete_rm(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "inventory_rm", item_id)
            cur.execute("DELETE FROM inventory_rm WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_product_history(self, product_name):
        """Return merged IN/OUT timeline for a single product, sorted DESC by date.
        Uses Supabase Postgres (get_supabase_conn) — migrated from legacy SQLite."""
        def _to_iso(s):
            """Convert DD/MM/YYYY → YYYY-MM-DD for reliable sorting. Returns '' on failure."""
            try:
                d, m, y = (s or '').split('/')
                return f'{y}-{m.zfill(2)}-{d.zfill(2)}'
            except Exception:
                return ''

        try:
            con = get_supabase_conn()
            cur = con.cursor()

            cur.execute("""
                SELECT product_name, qty, party_name, invoice_number, received_date
                FROM inventory_in
                WHERE product_name = %s
                  AND import_run_id = (
                      SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  )
            """, (product_name,))
            in_rows = [
                {
                    'type':           'IN',
                    'date':           r['received_date'] or '',
                    'date_iso':       _to_iso(r['received_date']),
                    'qty':            float(r['qty']) if r['qty'] is not None else 0,
                    'party':          r['party_name'],
                    'invoice':        r['invoice_number'],
                    'handover_to':    None,
                    'indent':         None,
                    'output_product': None,
                }
                for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT product_name, dispatch_qty, handover_to, indent_no,
                       output_product, date
                FROM inventory_out
                WHERE product_name = %s
                  AND import_run_id = (
                      SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  )
            """, (product_name,))
            out_rows = [
                {
                    'type':           'OUT',
                    'date':           r['date'] or '',
                    'date_iso':       _to_iso(r['date']),
                    'qty':            float(r['dispatch_qty']) if r['dispatch_qty'] is not None else 0,
                    'party':          None,
                    'invoice':        None,
                    'handover_to':    r['handover_to'],
                    'indent':         r['indent_no'],
                    'output_product': r['output_product'],
                }
                for r in cur.fetchall()
            ]

            con.close()

            history = sorted(in_rows + out_rows, key=lambda x: x['date_iso'], reverse=True)
            for entry in history:
                del entry['date_iso']

            self.send_json({'product': product_name, 'history': history})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_fact_check(self):
        """Compare total qty from Inventory (master-based) vs Grade Wise Stock (CSV-based)."""
        from decimal import Decimal
        TOLERANCE = 0.001
        try:
            con = get_supabase_conn()
            cur = con.cursor()

            # ── Inventory total: same formula as _get_inventory ──────────
            # import_run_id types: ims_master→text, ims_in→bigint, ims_out→text
            cur.execute("""
                SELECT COALESCE(SUM(
                    COALESCE(o.opening_stock, 0)
                    + COALESCE(in_sum.total_in,  0)
                    - COALESCE(out_sum.total_out, 0)
                ), 0) AS total
                FROM inventory_master m
                LEFT JOIN inventory_opening_stock o
                    ON o.item_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(qty) AS total_in
                    FROM inventory_in WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) in_sum ON in_sum.product_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = m.item_name
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
            """)
            row = cur.fetchone()
            inv_total = float(row['total']) if row['total'] is not None else 0.0

            # ── Grade Wise total: same formula as _get_stock ──────────────
            # import_run_id types: ims→text, ims_in→bigint, ims_out→text
            cur.execute("""
                SELECT COALESCE(SUM(
                    COALESCE(o.opening_stock,   0)
                    + COALESCE(in_sum.total_in,  0)
                    - COALESCE(out_sum.total_out, 0)
                ), 0) AS total
                FROM inventory_stock s
                LEFT JOIN inventory_opening_stock o
                    ON o.item_name = s.product
                LEFT JOIN (
                    SELECT product_name, SUM(qty) AS total_in
                    FROM inventory_in WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) in_sum  ON in_sum.product_name  = s.product
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = s.product
                WHERE s.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                )
            """)
            row = cur.fetchone()
            gw_total = float(row['total']) if row['total'] is not None else 0.0

            con.close()

            unmatched = abs(inv_total - gw_total)
            is_matched = unmatched <= TOLERANCE

            self.send_json({
                'inventory_total_qty': round(inv_total, 3),
                'grade_wise_total_qty': round(gw_total, 3),
                'unmatched_qty': round(unmatched, 3),
                'is_matched': is_matched,
            })
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Production PI
    # ------------------------------------------------------------------
    def _get_production_pi(self):
        try:
            from urllib.parse import parse_qs, urlparse
            from decimal import Decimal
            import datetime as _dt

            qs = parse_qs(urlparse(self.path).query)
            search = (qs.get('search', [''])[0] or '').strip()
            from_date = qs.get('from_date', [None])[0]
            to_date = qs.get('to_date', [None])[0]

            con = get_supabase_conn()
            _ensure_production_pi_finished_date_column(con)
            cur = con.cursor()

            clauses = []
            params = []
            if search:
                clauses.append("""(
                    pi_no ILIKE %s OR party_name ILIKE %s OR product_name ILIKE %s
                    OR port ILIKE %s OR remark ILIKE %s
                )""")
                like = f'%{search}%'
                params.extend([like, like, like, like, like])
            if from_date:
                clauses.append("pi_date >= %s")
                params.append(from_date)
            if to_date:
                clauses.append("pi_date <= %s")
                params.append(to_date)

            where = (' AND ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"SELECT * FROM production_pi_details WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT{where} ORDER BY pi_date DESC NULLS LAST, id DESC",
                params
            )

            def _safe(v):
                if isinstance(v, Decimal):
                    return float(v)
                if isinstance(v, (_dt.date, _dt.datetime)):
                    return v.isoformat()
                return v

            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            print(f'[production-pi GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _post_production_pi(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            pi_no = (data.get('pi_no') or '').strip()
            if not pi_no:
                self.send_json({'error': 'pi_no is required'}, status=400)
                return
            qty = float(data.get('qty') or 0)
            if qty <= 0:
                self.send_json({'error': 'qty must be > 0'}, status=400)
                return
            unit_price = float(data.get('unit_price') or 0)
            if unit_price < 0:
                self.send_json({'error': 'unit_price must be >= 0'}, status=400)
                return
            pi_date = (data.get('pi_date') or '').strip()
            if pi_date:
                from datetime import date as _date
                if pi_date > str(_date.today()):
                    self.send_json({'error': 'pi_date cannot be in the future'}, status=400)
                    return

            finished_date = (data.get('finished_date') or '').strip() or None

            line_err = _validate_production_pi_line(data)
            if line_err:
                self.send_json({'error': line_err}, status=400)
                return
            _normalize_production_pi_line(data)

            total_price = qty * unit_price

            con = get_supabase_conn()
            _ensure_production_pi_finished_date_column(con)
            cur = con.cursor()
            cur.execute(
                """INSERT INTO production_pi_details
                   (pi_date, pi_no, party_name, product_name, qty, unit,
                    unit_price, total_price, currency, port, order_confirm,
                    sign_pi_order_by, remark, finished_date, packing_type, label)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (pi_date or None, pi_no,
                 data.get('party_name'), data.get('product_name'),
                 qty, data.get('unit'), unit_price, total_price,
                 data.get('currency'), data.get('port'),
                 data.get('order_confirm'), data.get('sign_pi_order_by'),
                 data.get('remark'), finished_date,
                 data.get('packing_type'), data.get('label'))
            )
            new_id = cur.fetchone()['id']
            if (data.get('order_confirm') or '').strip() == 'Confirm':
                self._sync_to_production_sheet(cur, data)
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            print(f'[production-pi POST] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _put_production_pi(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            pi_no = (data.get('pi_no') or '').strip()
            if not pi_no:
                self.send_json({'error': 'pi_no is required'}, status=400)
                return
            qty = float(data.get('qty') or 0)
            if qty <= 0:
                self.send_json({'error': 'qty must be > 0'}, status=400)
                return
            unit_price = float(data.get('unit_price') or 0)
            if unit_price < 0:
                self.send_json({'error': 'unit_price must be >= 0'}, status=400)
                return
            pi_date = (data.get('pi_date') or '').strip()
            if pi_date:
                from datetime import date as _date
                if pi_date > str(_date.today()):
                    self.send_json({'error': 'pi_date cannot be in the future'}, status=400)
                    return

            finished_date = (data.get('finished_date') or '').strip() or None

            line_err = _validate_production_pi_line(data)
            if line_err:
                self.send_json({'error': line_err}, status=400)
                return
            _normalize_production_pi_line(data)

            total_price = qty * unit_price

            con = get_supabase_conn()
            _ensure_production_pi_finished_date_column(con)
            cur = con.cursor()
            cur.execute(
                """UPDATE production_pi_details SET
                   pi_date=%s, pi_no=%s, party_name=%s, product_name=%s,
                   qty=%s, unit=%s, unit_price=%s, total_price=%s,
                   currency=%s, port=%s, order_confirm=%s,
                   sign_pi_order_by=%s, remark=%s, finished_date=%s,
                   packing_type=%s, label=%s
                   WHERE id=%s""",
                (pi_date or None, pi_no,
                 data.get('party_name'), data.get('product_name'),
                 qty, data.get('unit'), unit_price, total_price,
                 data.get('currency'), data.get('port'),
                 data.get('order_confirm'), data.get('sign_pi_order_by'),
                 data.get('remark'), finished_date,
                 data.get('packing_type'), data.get('label'), item_id)
            )
            if (data.get('order_confirm') or '').strip() == 'Confirm':
                self._sync_to_production_sheet(cur, data)
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[production-pi PUT] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _delete_production_pi(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "production_pi_details", item_id)
            cur.execute("DELETE FROM production_pi_details WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[production-pi DELETE] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Order → Production Sheet sync
    # ------------------------------------------------------------------
    def _sync_to_production_sheet(self, cur, pi_row):
        """Upsert a confirmed PI order into production_sheet.
        Uses pi_product_key (pi_no||'__'||product_name) for duplicate prevention.
        If the row already exists, update order fields; never duplicate."""
        _ensure_production_sheet_confirm_date_column(cur)
        _ensure_production_pi_product_match_columns(cur)
        pi_no = (pi_row.get('pi_no') or '').strip()
        product_name = (pi_row.get('product_name') or '').strip()
        if not pi_no or not product_name:
            return
        pi_product_key = f"{pi_no}__{product_name}"
        order_qty = float(pi_row.get('qty') or 0)
        confirm_day = str(date.today())
        # Only set on the export-PI-approval path; manual Production PI entry
        # doesn't carry these, so COALESCE below leaves an existing row's
        # match status untouched when this call doesn't know it.
        matched_product_id = pi_row.get('matched_product_id')
        product_match_status = pi_row.get('product_match_status')

        cur.execute(
            """SELECT id, production_qty
               FROM production_sheet
               WHERE pi_product_key = %s
                 AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
            (pi_product_key,)
        )
        existing = cur.fetchone()

        if existing:
            prod_qty = float(existing['production_qty'] or 0)
            remaining = order_qty - prod_qty
            cur.execute(
                """UPDATE production_sheet SET
                   pi_date=%s, pi_no=%s, product_name=%s,
                   order_qty=%s, unit=%s, remaining_qty=%s,
                   packing_type=%s, label=%s,
                   confirm_date = COALESCE(confirm_date, %s::date),
                   matched_product_id = COALESCE(%s, matched_product_id),
                   product_match_status = COALESCE(%s, product_match_status)
                   WHERE id=%s""",
                (pi_row.get('pi_date') or None, pi_no, product_name,
                 order_qty, pi_row.get('unit'), remaining,
                 pi_row.get('packing_type'), pi_row.get('label'),
                 confirm_day, matched_product_id, product_match_status, existing['id'])
            )
        else:
            cur.execute(
                """INSERT INTO production_sheet
                   (pi_date, pi_no, product_name, order_qty, unit,
                    production_qty, remaining_qty, pi_product_key, confirm_date,
                    packing_type, label, matched_product_id, product_match_status, company_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                           NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT)""",
                (pi_row.get('pi_date') or None, pi_no, product_name,
                 order_qty, pi_row.get('unit'),
                 0, order_qty, pi_product_key, confirm_day,
                 pi_row.get('packing_type'), pi_row.get('label'),
                 matched_product_id, product_match_status)
            )

    # ------------------------------------------------------------------
    # Production Sheet CRUD
    # ------------------------------------------------------------------
    def _get_production_sheet(self):
        try:
            from urllib.parse import parse_qs, urlparse
            from decimal import Decimal
            import datetime as _dt

            qs = parse_qs(urlparse(self.path).query)
            search = (qs.get('search', [''])[0] or '').strip()

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()

            clauses = []
            params = []
            if search:
                clauses.append("""(
                    ps.pi_no ILIKE %s OR ps.product_name ILIKE %s
                    OR ps.dispatch_notes ILIKE %s OR ps.export_remark ILIKE %s
                    OR ps.plant ILIKE %s OR ps.label ILIKE %s
                    OR ps.packing_type ILIKE %s
                )""")
                like = f'%{search}%'
                params.extend([like, like, like, like, like, like, like])

            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"""
                SELECT ps.*,
                  COALESCE(jagg.assigned_qty, 0) AS assigned_qty,
                  COALESCE(jagg.produced_qty, 0) AS produced_qty,
                  COALESCE(jagg.job_card_count, 0) AS job_card_count
                FROM production_sheet ps
                LEFT JOIN (
                  SELECT j.production_sheet_id,
                    SUM(COALESCE(j.production_qty, 0)) AS assigned_qty,
                    SUM(COALESCE(magg.produced_qty, 0)) AS produced_qty,
                    COUNT(*)::bigint AS job_card_count
                  FROM production_job_cards j
                  LEFT JOIN (
                    SELECT e.job_card_id,
                           SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0)) AS produced_qty
                    FROM production_job_card_entries e
                    JOIN production_job_cards j2 ON j2.id = e.job_card_id
                    LEFT JOIN production_job_card_entry_machines m
                      ON m.entry_id = e.id
                    WHERE j2.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                    GROUP BY e.job_card_id
                  ) magg ON magg.job_card_id = j.id
                  WHERE j.production_sheet_id IS NOT NULL
                    AND j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  GROUP BY j.production_sheet_id
                ) jagg ON jagg.production_sheet_id = ps.id
                {where}
                ORDER BY ps.created_at DESC NULLS LAST, ps.id DESC
                """,
                params,
            )

            def _safe(v):
                if isinstance(v, Decimal):
                    return float(v)
                if isinstance(v, (_dt.date, _dt.datetime)):
                    return v.isoformat()
                return v

            raw_rows = [dict(r) for r in cur.fetchall()]
            jc_by_sheet = {}
            if raw_rows:
                ids = [r['id'] for r in raw_rows]
                cur.execute(
                    """SELECT production_sheet_id, id AS job_card_id, job_card_no
                       FROM production_job_cards
                       WHERE production_sheet_id = ANY(%s)
                         AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                       ORDER BY production_sheet_id ASC, id ASC""",
                    (ids,),
                )
                for jr in cur.fetchall():
                    sid = jr['production_sheet_id']
                    if sid is None:
                        continue
                    entry = {
                        'job_card_id': jr['job_card_id'],
                        'job_card_no': jr['job_card_no'],
                    }
                    jc_by_sheet.setdefault(sid, []).append(entry)

            for row in raw_rows:
                sid = row.get('id')
                jclist = jc_by_sheet.get(sid, [])
                row['job_cards'] = jclist
                row['job_card'] = jclist[0] if jclist else None

                oq = float(row.get('order_qty') or 0)
                aq = float(row.get('assigned_qty') or 0)
                pq = float(row.get('produced_qty') or 0)
                row['ordered_qty'] = oq
                row['remaining_to_assign'] = oq - aq
                row['remaining_to_produce'] = oq - pq
                ak = _allocation_status_key(oq, aq, pq)
                row['allocation_status_key'] = ak
                row['allocation_status'] = _allocation_status_label(ak)

            rows = [{k: _safe(v) for k, v in row.items()} for row in raw_rows]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            print(f'[production-sheet GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _get_production_sheet_allocation(self, sheet_id):
        try:
            from decimal import Decimal
            import datetime as _dt

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            cur.execute(
                """SELECT id, pi_no, product_name, order_qty, unit
                   FROM production_sheet WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (sheet_id,),
            )
            ps = cur.fetchone()
            if not ps:
                con.close()
                self.send_json({'error': 'production_sheet row not found'}, status=404)
                return

            cur.execute(
                """SELECT j.id AS job_card_id, j.job_card_no,
                          j.production_qty,
                          COALESCE(agg.actual_qty, 0) AS actual_qty,
                          j.status, j.created_at, j.completed_at,
                          COALESCE(agg.entries_count, 0) AS entries_count
                   FROM production_job_cards j
                   LEFT JOIN (
                     SELECT e.job_card_id,
                            COUNT(DISTINCT e.id)::bigint AS entries_count,
                            SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0)) AS actual_qty
                     FROM production_job_card_entries e
                     JOIN production_job_cards j2 ON j2.id = e.job_card_id
                     LEFT JOIN production_job_card_entry_machines m
                       ON m.entry_id = e.id
                     WHERE j2.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                     GROUP BY e.job_card_id
                   ) agg ON agg.job_card_id = j.id
                   WHERE j.production_sheet_id=%s
                     AND j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                   ORDER BY j.id ASC""",
                (sheet_id,),
            )
            cards_raw = cur.fetchall()

            def _sf(v):
                if isinstance(v, Decimal):
                    return float(v)
                if isinstance(v, (_dt.date, _dt.datetime)):
                    return v.isoformat()
                return v

            oq = float(ps.get('order_qty') or 0)
            assigned = 0.0
            produced = 0.0
            linked = []
            for r in cards_raw:
                rd = dict(r)
                planned = float(rd.get('production_qty') or 0)
                actual = float(rd.get('actual_qty') or 0)
                assigned += planned
                produced += actual
                rem_jc = planned - actual
                linked.append({
                    'job_card_id': rd['job_card_id'],
                    'job_card_no': rd.get('job_card_no'),
                    'machine': None,
                    'operator_name': None,
                    'planned_qty': planned,
                    'actual_produced_qty': actual,
                    'remaining_qty': rem_jc,
                    'production_status': _job_card_derive_production_status(planned, actual),
                    'workflow_status': rd.get('status'),
                    'lot_number': None,
                    'entries_count': int(rd.get('entries_count') or 0),
                    'created_at': _sf(rd.get('created_at')),
                    'completed_at': _sf(rd.get('completed_at')),
                })

            rem_assign = oq - assigned
            rem_produce = oq - produced
            ak = _allocation_status_key(oq, assigned, produced)

            out = {
                'production_line_id': sheet_id,
                'pi_number': ps.get('pi_no'),
                'product_name': ps.get('product_name'),
                'unit': ps.get('unit'),
                'ordered_qty': oq,
                'assigned_qty': assigned,
                'produced_qty': produced,
                'remaining_to_assign': rem_assign,
                'remaining_to_produce': rem_produce,
                'allocation_status_key': ak,
                'allocation_status': _allocation_status_label(ak),
                'linked_job_cards': linked,
            }
            con.close()
            self.send_json(out)
        except Exception as exc:
            print(f'[production-sheet allocation GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _post_production_sheet(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            pi_no = (data.get('pi_no') or '').strip()
            product_name = (data.get('product_name') or '').strip()
            if not pi_no:
                self.send_json({'error': 'pi_no is required'}, status=400)
                return
            if not product_name:
                self.send_json({'error': 'product_name is required'}, status=400)
                return

            order_qty = float(data.get('order_qty') or 0)
            production_qty = float(data.get('production_qty') or 0)
            remaining_qty = order_qty - production_qty

            pi_product_key = data.get('pi_product_key') or f"{pi_no}__{product_name}"

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """INSERT INTO production_sheet
                   (pi_date, pi_no, product_name, order_qty, unit,
                    production_qty, remaining_qty, dispatch_notes, export_remark,
                    production_end_date, pi_remove_flag, misc_date,
                    pi_product_key, plant)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (data.get('pi_date') or None, pi_no, product_name,
                 order_qty, data.get('unit'),
                 production_qty, remaining_qty,
                 data.get('dispatch_notes'), data.get('export_remark'),
                 data.get('production_end_date') or None,
                 data.get('pi_remove_flag'), data.get('misc_date') or None,
                 pi_product_key, data.get('plant'))
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            print(f'[production-sheet POST] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _put_production_sheet(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            pi_no = (data.get('pi_no') or '').strip()
            product_name = (data.get('product_name') or '').strip()
            if not pi_no:
                self.send_json({'error': 'pi_no is required'}, status=400)
                return
            if not product_name:
                self.send_json({'error': 'product_name is required'}, status=400)
                return

            order_qty = float(data.get('order_qty') or 0)
            production_qty = float(data.get('production_qty') or 0)
            remaining_qty = order_qty - production_qty

            pi_product_key = data.get('pi_product_key') or f"{pi_no}__{product_name}"

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """UPDATE production_sheet SET
                   pi_date=%s, pi_no=%s, product_name=%s,
                   order_qty=%s, unit=%s, production_qty=%s, remaining_qty=%s,
                   dispatch_notes=%s, export_remark=%s,
                   production_end_date=%s, pi_remove_flag=%s, misc_date=%s,
                   pi_product_key=%s, plant=%s
                   WHERE id=%s""",
                (data.get('pi_date') or None, pi_no, product_name,
                 order_qty, data.get('unit'), production_qty, remaining_qty,
                 data.get('dispatch_notes'), data.get('export_remark'),
                 data.get('production_end_date') or None,
                 data.get('pi_remove_flag'), data.get('misc_date') or None,
                 pi_product_key, data.get('plant'), item_id)
            )
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[production-sheet PUT] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _delete_production_sheet(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            audit.capture(cur, "production_sheet", item_id)
            cur.execute("DELETE FROM production_sheet WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[production-sheet DELETE] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Job Cards (one row per Production Sheet line)
    # ------------------------------------------------------------------

    def _job_cards_safe_val(self, v):
        from decimal import Decimal
        import datetime as _dt
        if isinstance(v, Decimal):
            return float(v)
        if isinstance(v, (_dt.date, _dt.datetime)):
            return v.isoformat()
        return v

    def _job_card_parse_opt_date(self, raw):
        if raw is None or str(raw).strip() == '':
            return None
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None

    def _job_card_parse_opt_float(self, raw):
        if raw is None or str(raw).strip() == '':
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _job_card_fetch_entries(self, cur, card_ids):
        """Return {job_card_id: [entry with machine_lines...]}."""
        if not card_ids:
            return {}
        cur.execute(
            """SELECT id, job_card_id, job_date, shift, operator_name,
                      shift_supervisor, packing_type, lot_number, notes,
                      total_rm, total_fg,
                      created_at, updated_at
               FROM production_job_card_entries
               WHERE job_card_id = ANY(%s)
               ORDER BY job_date DESC, id DESC""",
            (card_ids,),
        )
        entries = []
        entry_ids = []
        for r in cur.fetchall():
            rd = {k: self._job_cards_safe_val(v) for k, v in dict(r).items()}
            rd['machine_lines'] = []
            rd['entry_total_quantity'] = 0.0
            entries.append(rd)
            entry_ids.append(rd['id'])

        by_entry = {e['id']: e for e in entries}
        machine_ids = []
        by_machine = {}
        if entry_ids:
            cur.execute(
                """SELECT id, entry_id, machine, mixer_qty,
                          COALESCE(quantity, planned_qty, actual_qty, 0) AS quantity,
                          notes, created_at, updated_at
                   FROM production_job_card_entry_machines
                   WHERE entry_id = ANY(%s)
                   ORDER BY id ASC""",
                (entry_ids,),
            )
            for r in cur.fetchall():
                md = {k: self._job_cards_safe_val(v) for k, v in dict(r).items()}
                md['raw_materials'] = []
                ent = by_entry.get(md['entry_id'])
                if not ent:
                    continue
                ent['machine_lines'].append(md)
                ent['entry_total_quantity'] += float(md.get('quantity') or 0)
                machine_ids.append(md['id'])
                by_machine[md['id']] = md

            if machine_ids:
                cur.execute(
                    """SELECT id, machine_line_id, rm_name, rm_master_id, quantity, created_at
                       FROM production_job_card_entry_machine_rms
                       WHERE machine_line_id = ANY(%s)
                       ORDER BY id ASC""",
                    (machine_ids,),
                )
                for r in cur.fetchall():
                    rd = {k: self._job_cards_safe_val(v) for k, v in dict(r).items()}
                    line = by_machine.get(rd['machine_line_id'])
                    if line is not None:
                        line['raw_materials'].append(rd)

        for ent in entries:
            if ent.get('total_fg') is None:
                ent['total_fg'] = ent['entry_total_quantity']
            if ent.get('total_rm') is None:
                ent['total_rm'] = sum(
                    float(rm.get('quantity') or 0)
                    for line in ent['machine_lines']
                    for rm in (line.get('raw_materials') or [])
                )

        by_card = {}
        for ent in entries:
            by_card.setdefault(ent['job_card_id'], []).append(ent)
        return by_card

    def _job_card_insert_machine_lines(self, cur, entry_id, lines):
        for line in lines:
            cur.execute(
                """INSERT INTO production_job_card_entry_machines (
                     entry_id, machine, mixer_qty, quantity, notes
                   ) VALUES (%s,%s,%s,%s,%s)
                   RETURNING id""",
                (
                    entry_id,
                    line['machine'],
                    None,
                    line['quantity'],
                    line['notes'],
                ),
            )
            machine_line_id = cur.fetchone()['id']
            for rm in line.get('raw_materials') or []:
                cur.execute(
                    """INSERT INTO production_job_card_entry_machine_rms (
                         machine_line_id, rm_name, rm_master_id, quantity
                       ) VALUES (%s,%s,%s,%s)""",
                    (
                        machine_line_id,
                        rm['rm_name'],
                        rm.get('rm_master_id'),
                        rm['quantity'],
                    ),
                )

    def _job_card_total_quantity(self, cur, jc_id, exclude_entry_id=None):
        if exclude_entry_id is None:
            cur.execute(
                """SELECT COALESCE(SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0)), 0) AS s
                   FROM production_job_card_entries e
                   LEFT JOIN production_job_card_entry_machines m
                     ON m.entry_id = e.id
                   WHERE e.job_card_id=%s""",
                (jc_id,),
            )
        else:
            cur.execute(
                """SELECT COALESCE(SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0)), 0) AS s
                   FROM production_job_card_entries e
                   LEFT JOIN production_job_card_entry_machines m
                     ON m.entry_id = e.id
                   WHERE e.job_card_id=%s AND e.id <> %s""",
                (jc_id, exclude_entry_id),
            )
        return float(cur.fetchone()['s'] or 0)

    def _job_card_refresh_parent_status(self, cur, jc_id):
        cur.execute(
            "SELECT COALESCE(production_qty, 0) AS planned FROM production_job_cards WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
            (jc_id,),
        )
        row = cur.fetchone()
        if not row:
            return
        planned = float(row['planned'] or 0)
        produced = self._job_card_total_quantity(cur, jc_id)
        stat = _job_card_derive_production_status(planned, produced)
        cur.execute(
            """UPDATE production_job_cards
               SET actual_qty=%s,
                   production_status=%s,
                   completed_at=CASE
                     WHEN %s THEN COALESCE(completed_at, NOW())
                     ELSE NULL END,
                   updated_at=NOW()
               WHERE id=%s""",
            (produced, stat, stat == 'Completed', jc_id),
        )

    def _job_card_validate_entry_payload(self, data):
        job_date = self._job_card_parse_opt_date(data.get('job_date'))
        if job_date is None:
            return None, 'Job Date is required.'
        shift = (data.get('shift') or '').strip()
        if not shift:
            return None, 'Shift is required.'
        packing_type = (data.get('packing_type') or '').strip() or None
        if packing_type and packing_type not in JOB_CARD_PACKING_TYPES:
            return None, 'packing_type must be White, Colour, or Polymer'

        lines = data.get('machine_lines')
        if lines is None:
            lines = data.get('machines')
        if not isinstance(lines, list) or not lines:
            return None, 'At least one machine line is required.'

        clean_lines = []
        total_fg = 0.0
        total_rm = 0.0
        for idx, line in enumerate(lines, start=1):
            machine = (line.get('machine') or '').strip()
            if not machine:
                return None, f'Machine is required for line {idx}.'
            if machine not in JOB_CARD_ALLOWED_MACHINES:
                return None, 'machine must be one of: F1, A1, C1, LAB 1, LAB 2, W 1'
            quantity = self._job_card_parse_opt_float(line.get('quantity'))
            if quantity is None:
                quantity = self._job_card_parse_opt_float(line.get('planned_qty'))
            if quantity is None:
                quantity = self._job_card_parse_opt_float(line.get('actual_qty'))
            if quantity is None or quantity <= 0:
                return None, f'FG quantity must be greater than zero for line {idx}.'

            raw_materials = line.get('raw_materials')
            if raw_materials is None:
                raw_materials = line.get('rms')
            if not isinstance(raw_materials, list) or not raw_materials:
                return None, f'At least one raw material is required for machine line {idx}.'

            clean_rms = []
            for rm_idx, rm in enumerate(raw_materials, start=1):
                rm_name = (rm.get('rm_name') or rm.get('name') or rm.get('item_name') or '').strip()
                if not rm_name:
                    return None, f'Raw material name is required for line {idx}, RM {rm_idx}.'
                rm_qty = self._job_card_parse_opt_float(rm.get('quantity'))
                if rm_qty is None or rm_qty <= 0:
                    return None, f'Raw material quantity must be greater than zero for line {idx}, RM {rm_idx}.'
                rm_master_id = rm.get('rm_master_id') or rm.get('master_id') or rm.get('id')
                try:
                    rm_master_id = int(rm_master_id) if rm_master_id not in (None, '') else None
                except (TypeError, ValueError):
                    rm_master_id = None
                clean_rms.append({
                    'rm_name': rm_name,
                    'rm_master_id': rm_master_id,
                    'quantity': rm_qty,
                })
                total_rm += float(rm_qty)

            notes_raw = line.get('notes')
            clean_lines.append({
                'machine': machine,
                'quantity': quantity,
                'notes': (
                    notes_raw.strip()
                    if isinstance(notes_raw, str) and notes_raw.strip()
                    else None
                ),
                'raw_materials': clean_rms,
            })
            total_fg += float(quantity)

        stated_rm = self._job_card_parse_opt_float(data.get('total_rm'))
        stated_fg = self._job_card_parse_opt_float(data.get('total_fg'))
        if stated_rm is not None and abs(stated_rm - total_rm) > 1e-6:
            return None, 'Total RM must equal the sum of raw material quantities.'
        if stated_fg is not None and abs(stated_fg - total_fg) > 1e-6:
            return None, 'Total FG must equal the sum of machine FG quantities.'

        notes_raw = data.get('notes')
        payload = {
            'job_date': job_date,
            'shift': shift,
            'operator_name': (data.get('operator_name') or '').strip() or None,
            'shift_supervisor': (data.get('shift_supervisor') or '').strip() or None,
            'packing_type': packing_type,
            'lot_number': (data.get('lot_number') or '').strip() or None,
            'notes': (
                notes_raw.strip()
                if isinstance(notes_raw, str) and notes_raw.strip()
                else None
            ),
            'machine_lines': clean_lines,
            'total_rm': total_rm,
            'total_fg': total_fg,
            'entry_quantity': total_fg,
        }
        return payload, None

    def _get_job_cards(self):
        from urllib.parse import parse_qs, urlparse

        try:
            qs = parse_qs(urlparse(self.path).query)
            search = (qs.get('search', [''])[0] or '').strip()
            status_f = (qs.get('status', [''])[0] or '').strip()
            prod_status_f = (qs.get('production_status', [''])[0] or '').strip()
            machine_f = (qs.get('machine', [''])[0] or '').strip()
            job_date_s = (qs.get('job_date', [''])[0] or '').strip()

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()

            clauses = []
            params = []
            if job_date_s:
                clauses.append(
                    """EXISTS (
                         SELECT 1 FROM production_job_card_entries e
                         WHERE e.job_card_id = j.id AND e.job_date = %s
                       )"""
                )
                params.append(job_date_s)
            if status_f:
                clauses.append('j.status = %s')
                params.append(status_f)
            if machine_f:
                clauses.append(
                    """EXISTS (
                         SELECT 1
                         FROM production_job_card_entries e
                         JOIN production_job_card_entry_machines m
                           ON m.entry_id = e.id
                         WHERE e.job_card_id = j.id AND m.machine = %s
                       )"""
                )
                params.append(machine_f)
            if search:
                like = f'%{search}%'
                clauses.append(
                    """(
                    COALESCE(j.job_card_no,'') ILIKE %s
                    OR COALESCE(j.pi_no,'') ILIKE %s
                    OR COALESCE(j.product_name,'') ILIKE %s
                    OR COALESCE(j.notes,'') ILIKE %s
                    OR EXISTS (
                      SELECT 1
                      FROM production_job_card_entries e
                      LEFT JOIN production_job_card_entry_machines m
                        ON m.entry_id = e.id
                      WHERE e.job_card_id = j.id
                        AND (
                          COALESCE(e.operator_name,'') ILIKE %s
                          OR COALESCE(e.shift_supervisor,'') ILIKE %s
                          OR COALESCE(e.packing_type,'') ILIKE %s
                          OR COALESCE(e.lot_number,'') ILIKE %s
                          OR COALESCE(e.notes,'') ILIKE %s
                          OR COALESCE(m.machine,'') ILIKE %s
                          OR COALESCE(m.notes,'') ILIKE %s
                        )
                    )
                )"""
                )
                params.extend([like, like, like, like, like, like, like, like, like, like, like])

            clauses.insert(0, "j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT")
            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"""SELECT
                      j.id, j.job_card_no, j.production_sheet_id, j.pi_no,
                      j.product_name, j.production_qty, j.unit, j.notes,
                      COALESCE(j.status, 'Pending') AS status,
                      j.created_at, j.updated_at,
                      COALESCE(agg.produced_qty, 0) AS produced_qty,
                      COALESCE(agg.entries_count, 0) AS entries_count
                    FROM production_job_cards j
                    LEFT JOIN (
                      SELECT e.job_card_id,
                             COUNT(DISTINCT e.id)::bigint AS entries_count,
                             SUM(COALESCE(m.quantity, m.planned_qty, m.actual_qty, 0)) AS produced_qty
                      FROM production_job_card_entries e
                      JOIN production_job_cards j2 ON j2.id = e.job_card_id
                      LEFT JOIN production_job_card_entry_machines m
                        ON m.entry_id = e.id
                      WHERE j2.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                      GROUP BY e.job_card_id
                    ) agg ON agg.job_card_id = j.id
                    {where}
                    ORDER BY j.id DESC""",
                params,
            )
            out = []
            for r in cur.fetchall():
                row = dict(r)
                planned = float(row.get('production_qty') or 0)
                produced = float(row.get('produced_qty') or 0)
                row['remaining_qty'] = planned - produced
                row['production_status'] = _job_card_derive_production_status(planned, produced)
                if prod_status_f and row['production_status'] != prod_status_f:
                    continue
                out.append({k: self._job_cards_safe_val(v) for k, v in row.items()})

            entries = self._job_card_fetch_entries(cur, [r['id'] for r in out])
            for row in out:
                row['entries'] = entries.get(row['id'], [])
            con.close()
            self.send_json(out)
        except Exception as exc:
            print(f'[job-cards GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _job_card_sum_planned_others(self, cur, sheet_id, exclude_jc_id=None):
        """Sum planned qty on job cards for a sheet, optionally excluding one card."""
        if exclude_jc_id is None:
            cur.execute(
                """SELECT COALESCE(SUM(COALESCE(production_qty, 0)), 0) AS s
                   FROM production_job_cards
                   WHERE production_sheet_id=%s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (sheet_id,),
            )
        else:
            cur.execute(
                """SELECT COALESCE(SUM(COALESCE(production_qty, 0)), 0) AS s
                   FROM production_job_cards
                   WHERE production_sheet_id=%s AND id <> %s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (sheet_id, exclude_jc_id),
            )
        return float(cur.fetchone()['s'] or 0)

    def _job_card_validate_sheet_assignment(self, cur, ps_id, exclude_jc_id, planned_qty):
        """Ensure sum(planned job cards) <= production_sheet.order_qty."""
        cur.execute(
            'SELECT COALESCE(order_qty, 0) AS oq FROM production_sheet WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',
            (ps_id,),
        )
        ps_row = cur.fetchone()
        if not ps_row:
            return 'production_sheet row not found'
        order_qty = float(ps_row['oq'] or 0)
        others = self._job_card_sum_planned_others(cur, ps_id, exclude_jc_id)
        if others + float(planned_qty) > order_qty + 1e-9:
            return (
                'Total assigned quantity from job cards cannot exceed '
                'ordered quantity on the production sheet.'
            )
        return None

    def _post_job_card(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            ps_raw = data.get('production_sheet_id')
            try:
                ps_id = int(ps_raw)
            except (TypeError, ValueError):
                self.send_json({'error': 'production_sheet_id is required'}, status=400)
                return

            product_name = (data.get('product_name') or '').strip()
            unit = (data.get('unit') or '').strip()
            pi_no = (data.get('pi_no') or '').strip() or None
            notes_raw = data.get('notes')
            notes = (
                (notes_raw.strip() if isinstance(notes_raw, str) else '')
                or None
            )

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()

            cur.execute(
                """SELECT id FROM production_job_cards
                   WHERE production_sheet_id=%s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                   LIMIT 1""",
                (ps_id,),
            )
            if cur.fetchone():
                con.close()
                self.send_json(
                    {'error': 'A job card already exists for this production sheet row.'},
                    status=409,
                )
                return

            cur.execute(
                """SELECT pi_no, product_name, unit,
                          COALESCE(remaining_qty, order_qty, 0) AS remaining_qty
                   FROM production_sheet
                   WHERE id=%s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (ps_id,),
            )
            ps_row = cur.fetchone()
            if not ps_row:
                con.close()
                self.send_json({'error': 'production_sheet row not found'}, status=404)
                return
            pq = float(ps_row.get('remaining_qty') or 0)
            if pq <= 0:
                con.close()
                self.send_json(
                    {'error': 'No remaining quantity is available for this production sheet row.'},
                    status=400,
                )
                return
            if not pi_no:
                pi_no = (ps_row.get('pi_no') or '').strip() or None
            if not product_name:
                product_name = (ps_row.get('product_name') or '').strip()
            if not unit:
                unit = (ps_row.get('unit') or '').strip()
            if not product_name:
                con.close()
                self.send_json({'error': 'product_name is required'}, status=400)
                return
            if not unit:
                con.close()
                self.send_json({'error': 'unit is required'}, status=400)
                return

            err_am = self._job_card_validate_sheet_assignment(cur, ps_id, None, pq)
            if err_am:
                con.close()
                self.send_json({'error': err_am}, status=400)
                return

            status = 'Pending'

            job_card_no = None
            try:
                cur.execute(
                    """INSERT INTO production_job_cards (
                       production_sheet_id, pi_no, product_name, production_qty,
                       unit, status, notes
                     ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                     RETURNING id""",
                    (
                        ps_id,
                        pi_no,
                        product_name,
                        pq,
                        unit,
                        status,
                        notes,
                    ),
                )
                new_id = cur.fetchone()['id']
                job_card_no = f'JC-{new_id:06d}'
                cur.execute(
                    """UPDATE production_job_cards SET job_card_no=%s,
                       updated_at=NOW() WHERE id=%s""",
                    (job_card_no, new_id),
                )
                con.commit()
            except UniqueViolation:
                con.rollback()
                con.close()
                self.send_json(
                    {
                        'error': (
                            'Could not create job card '
                            '(duplicate job card number or conflict).'
                        ),
                    },
                    status=409,
                )
                return
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'job_card_no': job_card_no})
        except Exception as exc:
            print(f'[job-cards POST] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _put_job_card(self, jc_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            unit = (data.get('unit') or '').strip()
            if not unit:
                self.send_json({'error': 'unit is required'}, status=400)
                return

            status = (data.get('status') or 'Pending').strip() or 'Pending'
            notes_raw = data.get('notes')
            notes = (
                (notes_raw.strip() if isinstance(notes_raw, str) else '')
                or None
            )

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            cur.execute(
                """SELECT id, production_sheet_id
                   FROM production_job_cards
                   WHERE id=%s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (jc_id,),
            )
            row = cur.fetchone()
            if not row:
                con.close()
                self.send_json({'error': 'Job card not found'}, status=404)
                return

            cur.execute(
                """UPDATE production_job_cards SET
                   unit=%s, status=%s, notes=%s,
                   updated_at=NOW()
                   WHERE id=%s
                     AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT""",
                (
                    unit,
                    status,
                    notes,
                    jc_id,
                ),
            )
            self._job_card_refresh_parent_status(cur, jc_id)
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[job-cards PUT] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _delete_job_card(self, jc_id):
        try:
            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            audit.capture(cur, "production_job_cards", jc_id)
            cur.execute(
                'DELETE FROM production_job_cards WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT RETURNING id',
                (jc_id,),
            )
            deleted = cur.fetchone()
            if not deleted:
                con.close()
                self.send_json({'error': 'Job card not found'}, status=404)
                return
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[job-cards DELETE] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _get_job_card_entries(self, jc_id):
        try:
            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            cur.execute(
                "SELECT id FROM production_job_cards WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
                (jc_id,),
            )
            if not cur.fetchone():
                con.close()
                self.send_json({'error': 'Job card not found'}, status=404)
                return
            entries = self._job_card_fetch_entries(cur, [jc_id]).get(jc_id, [])
            con.close()
            self.send_json({'job_card_id': jc_id, 'entries': entries})
        except Exception as exc:
            print(f'[job-card entries GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _post_job_card_entry(self, jc_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = json.loads(self.rfile.read(length) if length else b'{}')
            payload, err = self._job_card_validate_entry_payload(data)
            if err:
                self.send_json({'error': err}, status=400)
                return

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            cur.execute(
                """SELECT id, COALESCE(production_qty, 0) AS production_qty,
                          job_card_no, product_name, unit
                   FROM production_job_cards WHERE id=%s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE""",
                (jc_id,),
            )
            card = cur.fetchone()
            if not card:
                con.close()
                self.send_json({'error': 'Job card not found'}, status=404)
                return

            planned = float(card['production_qty'] or 0)
            produced_before = self._job_card_total_quantity(cur, jc_id)
            remaining = planned - produced_before
            if payload['entry_quantity'] > remaining + 1e-9:
                con.close()
                self.send_json(
                    {'error': 'Quantity cannot exceed remaining job card quantity.'},
                    status=400,
                )
                return

            cur.execute(
                """INSERT INTO production_job_card_entries (
                     job_card_id, job_date, shift, operator_name,
                     shift_supervisor, packing_type, lot_number, notes,
                     total_rm, total_fg
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (
                    jc_id,
                    payload['job_date'],
                    payload['shift'],
                    payload['operator_name'],
                    payload['shift_supervisor'],
                    payload['packing_type'],
                    payload['lot_number'],
                    payload['notes'],
                    payload['total_rm'],
                    payload['total_fg'],
                ),
            )
            entry_id = cur.fetchone()['id']
            self._job_card_insert_machine_lines(cur, entry_id, payload['machine_lines'])
            production_wip_suggestions.ensure_schema(con)
            production_wip_suggestions.sync_for_entry(
                cur,
                entry_id=entry_id,
                job_card_id=jc_id,
                job_card_no=card.get('job_card_no'),
                product_name=card.get('product_name'),
                unit=card.get('unit'),
                job_date=payload['job_date'],
                total_fg=payload['total_fg'],
                machine_lines=payload['machine_lines'],
                notes=payload.get('notes'),
            )
            self._job_card_refresh_parent_status(cur, jc_id)
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': entry_id})
        except Exception as exc:
            print(f'[job-card entries POST] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _put_job_card_entry(self, entry_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = json.loads(self.rfile.read(length) if length else b'{}')
            payload, err = self._job_card_validate_entry_payload(data)
            if err:
                self.send_json({'error': err}, status=400)
                return

            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            cur = con.cursor()
            cur.execute(
                """SELECT e.id, e.job_card_id,
                          COALESCE(j.production_qty, 0) AS production_qty,
                          j.job_card_no, j.product_name, j.unit
                   FROM production_job_card_entries e
                   JOIN production_job_cards j ON j.id = e.job_card_id
                   WHERE e.id=%s FOR UPDATE""",
                (entry_id,),
            )
            row = cur.fetchone()
            if not row:
                con.close()
                self.send_json({'error': 'Entry not found'}, status=404)
                return
            jc_id = row['job_card_id']
            planned = float(row['production_qty'] or 0)
            produced_other = self._job_card_total_quantity(cur, jc_id, exclude_entry_id=entry_id)
            remaining_for_entry = planned - produced_other
            if payload['entry_quantity'] > remaining_for_entry + 1e-9:
                con.close()
                self.send_json(
                    {'error': 'Quantity cannot exceed remaining job card quantity.'},
                    status=400,
                )
                return

            cur.execute(
                """UPDATE production_job_card_entries SET
                     job_date=%s, shift=%s, operator_name=%s,
                     shift_supervisor=%s, packing_type=%s, lot_number=%s,
                     notes=%s, total_rm=%s, total_fg=%s, updated_at=NOW()
                   WHERE id=%s""",
                (
                    payload['job_date'],
                    payload['shift'],
                    payload['operator_name'],
                    payload['shift_supervisor'],
                    payload['packing_type'],
                    payload['lot_number'],
                    payload['notes'],
                    payload['total_rm'],
                    payload['total_fg'],
                    entry_id,
                ),
            )
            cur.execute(
                "DELETE FROM production_job_card_entry_machines WHERE entry_id=%s",
                (entry_id,),
            )
            self._job_card_insert_machine_lines(cur, entry_id, payload['machine_lines'])
            production_wip_suggestions.ensure_schema(con)
            production_wip_suggestions.sync_for_entry(
                cur,
                entry_id=entry_id,
                job_card_id=jc_id,
                job_card_no=row.get('job_card_no'),
                product_name=row.get('product_name'),
                unit=row.get('unit'),
                job_date=payload['job_date'],
                total_fg=payload['total_fg'],
                machine_lines=payload['machine_lines'],
                notes=payload.get('notes'),
            )
            self._job_card_refresh_parent_status(cur, jc_id)
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[job-card entries PUT] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _delete_job_card_entry(self, entry_id):
        try:
            con = get_supabase_conn()
            _ensure_job_card_tables(con)
            production_wip_suggestions.ensure_schema(con)
            cur = con.cursor()
            production_wip_suggestions.delete_pending_for_entry(cur, entry_id)
            audit.capture(cur, "production_job_card_entries", entry_id, module="job_card")
            cur.execute(
                "DELETE FROM production_job_card_entries WHERE id=%s RETURNING job_card_id",
                (entry_id,),
            )
            row = cur.fetchone()
            if not row:
                con.close()
                self.send_json({'error': 'Entry not found'}, status=404)
                return
            self._job_card_refresh_parent_status(cur, row['job_card_id'])
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[job-card entries DELETE] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Formulations
    # ------------------------------------------------------------------

    def _get_formulation_for_product(self):
        """Return the active/newest formulation for a finished good with qty-scaled items."""
        from urllib.parse import parse_qs, urlparse
        from decimal import Decimal

        def safe(v):
            if isinstance(v, Decimal):
                return float(v)
            if hasattr(v, 'isoformat'):
                return v.isoformat()
            return v

        def first_col(columns, names):
            for name in names:
                if name in columns:
                    return name
            return None

        qs = parse_qs(urlparse(self.path).query)
        product = (qs.get('product', [''])[0] or '').strip()
        qty_raw = (qs.get('qty', ['0'])[0] or '0').strip()
        try:
            entry_qty = float(qty_raw)
        except (TypeError, ValueError):
            entry_qty = 0.0

        if not product:
            self.send_json({'error': 'product query param required'}, status=400)
            return

        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """SELECT column_name
                   FROM information_schema.columns
                   WHERE table_schema='public'
                     AND table_name='formulation_headers'"""
            )
            header_cols = {r['column_name'] for r in cur.fetchall()}
            cur.execute(
                """SELECT column_name
                   FROM information_schema.columns
                   WHERE table_schema='public'
                     AND table_name='formulation_items'"""
            )
            item_cols = {r['column_name'] for r in cur.fetchall()}

            if 'finished_good_name' not in header_cols or 'id' not in header_cols:
                con.close()
                self.send_json(
                    {
                        'matched': False,
                        'message': 'formulation_headers is missing required columns.',
                        'items': [],
                    }
                )
                return
            if 'formulation_id' not in item_cols or 'quantity_per_100kg' not in item_cols:
                con.close()
                self.send_json(
                    {
                        'matched': False,
                        'message': 'formulation_items is missing required columns.',
                        'items': [],
                    }
                )
                return

            order_parts = []
            if 'is_active' in header_cols:
                order_parts.append("CASE WHEN COALESCE(is_active, false) THEN 0 ELSE 1 END")
            if 'version' in header_cols:
                order_parts.append(
                    """CASE
                         WHEN version::text ~ '^[0-9]+(\\.[0-9]+)?$'
                         THEN version::numeric
                         ELSE NULL
                       END DESC NULLS LAST"""
                )
                order_parts.append('version::text DESC NULLS LAST')
            elif 'updated_at' in header_cols:
                order_parts.append('updated_at DESC NULLS LAST')
            elif 'created_at' in header_cols:
                order_parts.append('created_at DESC NULLS LAST')
            order_parts.append('id DESC')
            order_sql = ', '.join(order_parts)

            cur.execute(
                f"""SELECT *
                    FROM formulation_headers
                    WHERE LOWER(TRIM(finished_good_name)) = LOWER(TRIM(%s))
                    ORDER BY {order_sql}
                    LIMIT 1""",
                (product,),
            )
            header = cur.fetchone()
            if not header:
                con.close()
                self.send_json(
                    {
                        'matched': False,
                        'product': product,
                        'entry_quantity': entry_qty,
                        'message': 'No formulation match found for this product.',
                        'items': [],
                    }
                )
                return

            name_col = first_col(
                item_cols,
                [
                    'raw_material_name',
                    'material_name',
                    'item_name',
                    'product_name',
                    'rm_name',
                    'name',
                ],
            )
            code_col = first_col(
                item_cols,
                ['code', 'raw_material_code', 'material_code', 'sku_code', 'rm_code'],
            )
            unit_col = first_col(item_cols, ['unit', 'qty_unit', 'uom'])

            item_order_sql = 'id ASC' if 'id' in item_cols else 'formulation_id ASC'
            cur.execute(
                f"""SELECT *
                    FROM formulation_items
                    WHERE formulation_id=%s
                    ORDER BY {item_order_sql}""",
                (header['id'],),
            )
            rows = []
            for r in cur.fetchall():
                q100 = float(r.get('quantity_per_100kg') or 0)
                rows.append(
                    {
                        'raw_material_name': r.get(name_col) if name_col else None,
                        'code': r.get(code_col) if code_col else None,
                        'required_qty': entry_qty * q100 / 100.0,
                        'unit': r.get(unit_col) if unit_col else None,
                    }
                )
            con.close()

            self.send_json(
                {
                    'matched': True,
                    'product': product,
                    'entry_quantity': entry_qty,
                    'formulation': {k: safe(v) for k, v in dict(header).items()},
                    'items': rows,
                }
            )
        except Exception as exc:
            print(f'[formulations for-product GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # ERP Users (manager-only API)
    # ------------------------------------------------------------------

    def _serialize_user_row(self, row):
        out = dict(row)
        out.pop('password_hash', None)
        for k in ('created_at', 'updated_at'):
            v = out.get(k)
            if v is not None and hasattr(v, 'isoformat'):
                out[k] = v.isoformat()
        return out

    def _get_users(self):
        mu = permissions.require_user_admin(self, SESSIONS)
        if mu is None:
            return
        from urllib.parse import parse_qs, urlparse
        import tenancy

        company_id = tenancy.session_company_id(mu)
        if not company_id:
            self.send_json({'ok': False, 'error': 'Missing tenant'}, status=401)
            return

        qs = parse_qs(urlparse(self.path).query)
        q = (qs.get('q') or [''])[0].strip()
        role_f = (qs.get('role') or [''])[0].strip().lower()
        active_f = (qs.get('active') or [''])[0].strip().lower()
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_erp_users_role_constraint(cur)
            sql = """SELECT id, username, full_name, role, is_active, created_at, updated_at, company_id
                     FROM erp_users WHERE company_id = %s"""
            params = [company_id]
            if q:
                sql += " AND (username ILIKE %s OR COALESCE(full_name, '') ILIKE %s)"
                wild = '%' + q + '%'
                params.extend([wild, wild])
            if role_f in ERP_ALLOWED_USER_ROLES:
                sql += " AND lower(role::text) = %s"
                params.append(role_f)
            if active_f == 'true':
                sql += " AND is_active IS TRUE"
            elif active_f == 'false':
                sql += " AND is_active IS FALSE"
            sql += " ORDER BY id ASC"
            cur.execute(sql, params)
            rows = cur.fetchall()
            con.close()
            users = [self._serialize_user_row(r) for r in rows]
            self.send_json({'ok': True, 'users': users})
        except Exception as exc:
            print(f'[users GET] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_users_create(self):
        mu = permissions.require_user_admin(self, SESSIONS)
        if mu is None:
            return
        import tenancy
        company_id = tenancy.session_company_id(mu)
        if not company_id:
            self.send_json({'ok': False, 'error': 'Missing tenant'}, status=401)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            username = (data.get('username') or '').strip()
            password = data.get('password') or ''
            role = (data.get('role') or '').strip().lower()
            full_name = data.get('full_name')
            if full_name is not None:
                full_name = str(full_name).strip() or None
            is_active = data.get('is_active', True)
            if not username or not password:
                self.send_json({'ok': False, 'error': 'Username and password required'}, status=400)
                return
            if role not in ERP_ALLOWED_USER_ROLES:
                self.send_json({'ok': False, 'error': 'invalid role'}, status=400)
                return
            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_erp_users_role_constraint(cur)
            cur.execute(
                """INSERT INTO erp_users (username, password_hash, full_name, role, is_active, company_id)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   RETURNING id, username, full_name, role, is_active, created_at, updated_at, company_id""",
                (username, passwords.hash_password(password), full_name, role,
                 bool(is_active), company_id),
            )
            row = cur.fetchone()
            con.commit()
            con.close()
            self.send_json({'ok': True, 'user': self._serialize_user_row(row)})
        except Exception as exc:
            err_l = str(exc).lower()
            if 'unique' in err_l or 'duplicate' in err_l:
                self.send_json({'ok': False, 'error': 'Username already exists'}, status=409)
                return
            print(f'[users POST] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _put_users(self, user_id):
        mu = permissions.require_user_admin(self, SESSIONS)
        if mu is None:
            return
        import tenancy
        if not tenancy.session_company_id(mu):
            self.send_json({'ok': False, 'error': 'Missing tenant'}, status=401)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body) if length else {}
            username = data.get('username')
            if username is not None:
                username = str(username).strip()
            full_name = data.get('full_name')
            if full_name is not None:
                full_name = str(full_name).strip() or None
            role = data.get('role')
            if role is not None:
                role = str(role).strip().lower()
                if role not in ERP_ALLOWED_USER_ROLES:
                    self.send_json({'ok': False, 'error': 'invalid role'}, status=400)
                    return
            is_active = data.get('is_active')
            password = data.get('password')

            if int(mu['user_id']) == int(user_id):
                my_role = permissions.normalize_role(mu.get('role'))
                if is_active is False:
                    self.send_json({'ok': False, 'error': 'You cannot deactivate your own account'}, status=400)
                    return
                if role is not None and role != my_role:
                    self.send_json({'ok': False, 'error': 'You cannot change your own admin role'}, status=400)
                    return

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_erp_users_role_constraint(cur)
            fields = []
            vals = []
            if username is not None:
                fields.append('username=%s')
                vals.append(username)
            if full_name is not None:
                fields.append('full_name=%s')
                vals.append(full_name)
            if role is not None:
                fields.append('role=%s')
                vals.append(role)
            if is_active is not None:
                fields.append('is_active=%s')
                vals.append(bool(is_active))
            if password:
                fields.append('password_hash=%s')
                vals.append(passwords.hash_password(password))

            if not fields:
                con.close()
                self.send_json({'ok': False, 'error': 'No fields to update'}, status=400)
                return

            vals.append(user_id)
            vals.append(tenancy.session_company_id(mu))
            sql = (
                'UPDATE erp_users SET ' + ', '.join(fields)
                + ', updated_at = NOW() WHERE id=%s AND company_id=%s'
            )
            cur.execute(sql, vals)
            if cur.rowcount == 0:
                con.close()
                self.send_json({'ok': False, 'error': 'User not found'}, status=404)
                return
            cur.execute(
                'SELECT id, username, full_name, role, is_active, created_at, updated_at, company_id '
                'FROM erp_users WHERE id=%s AND company_id=%s',
                (user_id, tenancy.session_company_id(mu)),
            )
            row = cur.fetchone()
            con.commit()
            con.close()
            self.send_json({'ok': True, 'user': self._serialize_user_row(row)})
        except Exception as exc:
            err_l = str(exc).lower()
            if 'unique' in err_l or 'duplicate' in err_l:
                self.send_json({'ok': False, 'error': 'Username already exists'}, status=409)
                return
            print(f'[users PUT] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_users_reset_password(self, user_id):
        mu = permissions.require_user_admin(self, SESSIONS)
        if mu is None:
            return
        import tenancy
        company_id = tenancy.session_company_id(mu)
        if not company_id:
            self.send_json({'ok': False, 'error': 'Missing tenant'}, status=401)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body) if length else {}
            password = data.get('password') or ''
            if not password:
                self.send_json({'ok': False, 'error': 'password required'}, status=400)
                return
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                'UPDATE erp_users SET password_hash=%s, updated_at = NOW() WHERE id=%s AND company_id=%s',
                (passwords.hash_password(password), user_id, company_id),
            )
            if cur.rowcount == 0:
                con.close()
                self.send_json({'ok': False, 'error': 'User not found'}, status=404)
                return
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[users reset-password] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _delete_users(self, user_id):
        mu = permissions.require_user_admin(self, SESSIONS)
        if mu is None:
            return
        import tenancy
        company_id = tenancy.session_company_id(mu)
        if not company_id:
            self.send_json({'ok': False, 'error': 'Missing tenant'}, status=401)
            return
        if int(mu['user_id']) == int(user_id):
            self.send_json({'ok': False, 'error': 'You cannot delete your own account'}, status=400)
            return
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            # A deleted account is the one archive nobody should ever be without:
            # `DELETE /api/users/20` sat unexplained in the log for four days.
            audit.capture(cur, 'erp_users', user_id, module='users', children=())
            cur.execute('DELETE FROM erp_users WHERE id=%s AND company_id=%s', (user_id, company_id))
            if cur.rowcount == 0:
                con.close()
                self.send_json({'ok': False, 'error': 'User not found'}, status=404)
                return
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[users DELETE] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------
    def _get_session_user(self):
        auth = self.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            token = auth[7:]
            return SESSIONS.get(token)
        return None

    def _post_login(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            username = (data.get('username') or '').strip()
            password = data.get('password') or ''
            # Recorded on every branch below, including the failures. Three 401s
            # followed by a 200 preceded the 14 August deletions and the log kept
            # only the status codes — no username, no address, nothing to ask a
            # question about afterwards.
            ip = audit.client_ip(self)
            agent = audit.user_agent(self)
            if not username or not password:
                audit.record_login(username=username or '(blank)', success=False,
                                   reason='missing_credentials', ip=ip, agent=agent)
                self.send_json({'ok': False, 'error': 'Username and password required'}, status=400)
                return
            import tenancy
            con = tenancy._raw_conn()
            try:
                cur = con.cursor()
                cur.execute(
                    """
                    SELECT id, username, password_hash, full_name, role, is_active, company_id
                      FROM erp_users WHERE username = %s
                    """,
                    (username,)
                )
                user = cur.fetchone()
            finally:
                con.close()
            if not user:
                # No such account. Kept with the username exactly as typed —
                # attempts on names that do not exist are the ones worth seeing.
                audit.record_login(username=username, success=False,
                                   reason='unknown_user', ip=ip, agent=agent)
                self.send_json({'ok': False, 'error': 'Invalid username or password'}, status=401)
                return
            if not user['is_active']:
                audit.record_login(username=username, success=False, reason='inactive',
                                   user=user, ip=ip, agent=agent)
                self.send_json({'ok': False, 'error': 'Account is deactivated'}, status=401)
                return
            ok, upgraded = passwords.verify(password, user['password_hash'])
            if not ok:
                audit.record_login(username=username, success=False, reason='bad_password',
                                   user=user, ip=ip, agent=agent)
                self.send_json({'ok': False, 'error': 'Invalid username or password'}, status=401)
                return
            if upgraded:
                # The stored value was clear text and matched. Convert it now, so
                # the account is migrated by the act of signing in and nobody
                # needs a password reset. See passwords.verify().
                try:
                    up = tenancy._raw_conn()
                    try:
                        upcur = up.cursor()
                        tenancy.enable_tenant_bypass(up)
                        upcur.execute(
                            'UPDATE erp_users SET password_hash=%s, updated_at=NOW() WHERE id=%s',
                            (upgraded, user['id']))
                        up.commit()
                    finally:
                        up.close()
                    print(f"[auth] upgraded stored password for {username} to "
                          f"{passwords.ALGORITHM}", flush=True)
                except Exception as _up_exc:
                    # Never fail a valid login because the upgrade could not be
                    # written; it will be retried on the next sign-in.
                    print(f'[auth] password upgrade failed for {username}: {_up_exc}',
                          flush=True)
            session_user = tenancy.enrich_session_user(user)
            token = secrets.token_hex(32)
            SESSIONS[token] = session_user
            audit.record_login(username=username, success=True, reason='ok',
                               user=user, ip=ip, agent=agent)
            self.send_json({
                'ok': True,
                'token': token,
                'user': {
                    'username': session_user['username'],
                    'full_name': session_user['full_name'],
                    'role': session_user['role'],
                    'company_id': session_user.get('company_id'),
                    'company_slug': session_user.get('company_slug'),
                    'company_name': session_user.get('company_name'),
                    'is_demo': session_user.get('is_demo'),
                }
            })
        except Exception as exc:
            print(f'[login POST] ERROR: {exc}', flush=True)
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def _post_logout(self):
        auth = self.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            token = auth[7:]
            SESSIONS.pop(token, None)
        length = int(self.headers.get('Content-Length', 0))
        if length:
            self.rfile.read(length)
        self.send_json({'ok': True})

    def _get_me(self):
        user = self._get_session_user()
        if not user:
            self.send_json({'ok': False, 'error': 'Not authenticated'}, status=401)
            return
        self.send_json({'ok': True, 'user': user})

    def send_json(self, data, status=200):
        def _json_default(obj):
            if isinstance(obj, Decimal):
                return float(obj)
            if isinstance(obj, (_date, _datetime)):
                return obj.isoformat()
            raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")

        _json_t0 = _perf_time.perf_counter()
        payload = json.dumps(data, default=_json_default).encode()
        request_perf.record_json(_perf_time.perf_counter() - _json_t0)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def send_bytes(self, payload: bytes, content_type: str, disposition: str | None = None, status: int = 200) -> bool:
        """Send a binary response. Returns False if the client disconnected mid-write."""
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            if disposition:
                self.send_header('Content-Disposition', disposition)
            for k, v in CORS_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            print(
                f'[api] client disconnected while sending {content_type} ({len(payload)} bytes): {exc}',
                flush=True,
            )
            return False

    def _send_error(self, status):
        """Send a plain error response that still includes CORS headers."""
        self.send_json({'error': str(status)}, status=status)

    def log_message(self, fmt, *args):
        # Only print API requests; suppress static-file noise
        if self.path.startswith('/api/'):
            super().log_message(fmt, *args)


# ----------------------------------------------------------------------
# Startup
# ----------------------------------------------------------------------
def _seed_party_name_values():
    """Ensure the default Party Name dropdown value exists. Idempotent."""
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        cur.execute(
            "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id, company_id) "
            "SELECT 'party_name', 'Production Unit 2 D&N Shift', NULL, %s "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM inventory_dropdown_values "
            "  WHERE dropdown_type = 'party_name' AND value = 'Production Unit 2 D&N Shift' "
            "    AND company_id = %s"
            ")",
            (satyam_id, satyam_id),
        )
        con.commit()
    finally:
        con.close()

def _seed_category_values():
    """Ensure the three default Category dropdown values exist. Idempotent."""
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    defaults = ['Finish Goods', 'Raw Material', 'Spare Parts']
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        for val in defaults:
            cur.execute(
                "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id, company_id) "
                "SELECT 'category', %s, NULL, %s "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM inventory_dropdown_values "
                "  WHERE dropdown_type = 'category' AND value = %s AND company_id = %s"
                ")",
                (val, satyam_id, val, satyam_id)
            )
        con.commit()
    finally:
        con.close()

def _seed_out_custom_values():
    """Ensure default OUT_CUSTOM outbound output types exist. Idempotent."""
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    defaults = ['Export', 'Job Work', 'Stock Updation']
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        for val in defaults:
            cur.execute(
                "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id, company_id) "
                "SELECT 'out_custom', %s, NULL, %s "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM inventory_dropdown_values "
                "  WHERE dropdown_type = 'out_custom' AND value = %s AND company_id = %s"
                ")",
                (val, satyam_id, val, satyam_id)
            )
        con.commit()
    finally:
        con.close()

def _seed_export_user():
    """
    Ensure the default Export login exists for the Satyam tenant.
    Idempotent: reuses the existing user by username if already present and never
    touches its password — only inserts when no such user exists yet.
    """
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        _ensure_erp_users_role_constraint(cur)
        cur.execute("SELECT id FROM erp_users WHERE username = %s", ("Mahesh",))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO erp_users
                    (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
                VALUES (%s, %s, %s, 'export', TRUE, %s, NOW(), NOW())
                """,
                ("Mahesh", passwords.hash_password("Export"), "Mahesh", satyam_id),
            )
        con.commit()
    finally:
        con.close()


def _seed_inventory_user():
    """
    Ensure the default Inventory login exists for the Satyam tenant.
    Idempotent: reuses the existing user by username if already present and never
    touches its password — only inserts when no such user exists yet.
    """
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        _ensure_erp_users_role_constraint(cur)
        cur.execute("SELECT id FROM erp_users WHERE username = %s", ("DayaShankar",))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO erp_users
                    (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
                VALUES (%s, %s, %s, 'inventory', TRUE, %s, NOW(), NOW())
                """,
                ("DayaShankar", passwords.hash_password("Inventory"), "Daya Shankar", satyam_id),
            )
        con.commit()
    finally:
        con.close()


def _seed_production_manager_user():
    """
    Ensure the default Production Manager login exists for the Satyam tenant.
    Idempotent: reuses the existing user by username if already present and never
    touches its password — only inserts when no such user exists yet.
    """
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        _ensure_erp_users_role_constraint(cur)
        cur.execute("SELECT id FROM erp_users WHERE username = %s", ("Sandip",))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO erp_users
                    (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
                VALUES (%s, %s, %s, 'production_manager', TRUE, %s, NOW(), NOW())
                """,
                ("Sandip", passwords.hash_password("production"), "Sandip", satyam_id),
            )
        con.commit()
    finally:
        con.close()


def _seed_inventory_manager_user():
    """
    Ensure the default Inventory Manager login exists for the Satyam tenant.
    Idempotent: reuses the existing user by username if already present and never
    touches its password — only inserts when no such user exists yet.
    """
    import tenancy
    ids = tenancy.ensure_tenant_schema()
    satyam_id = ids["satyam_id"]
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        _ensure_erp_users_role_constraint(cur)
        cur.execute("SELECT id FROM erp_users WHERE username = %s", ("Shivom",))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO erp_users
                    (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
                VALUES (%s, %s, %s, 'inventory_manager', TRUE, %s, NOW(), NOW())
                """,
                ("Shivom", passwords.hash_password("Inventory"), "Shivom", satyam_id),
            )
        con.commit()
    finally:
        con.close()

po_db.ensure_po_tables()
invoice_db.ensure_invoice_tables()
invoice_in_suggestions.ensure_invoice_in_suggestions_table()
zone_placement.ensure_zone_tables()
ims_locations.ensure_location_schema()
try:
    order_docs.ensure_schema()
except Exception as _bundle_exc:
    print(f'[startup] order bundle schema ERROR: {_bundle_exc}', flush=True)
try:
    export_entries.ensure_schema()
except Exception as _export_exc:
    print(f'[startup] export entries schema ERROR: {_export_exc}', flush=True)
try:
    pi_documents.ensure_schema()
except Exception as _pi_doc_exc:
    print(f'[startup] pi documents schema ERROR: {_pi_doc_exc}', flush=True)
try:
    # After export_entries: this adds the advance_license_id column to it.
    advance_licenses.ensure_schema()
except Exception as _adv_lic_exc:
    print(f'[startup] advance licenses schema ERROR: {_adv_lic_exc}', flush=True)
try:
    accounts_reports.ensure_schema()
except Exception as _accounts_exc:
    print(f'[startup] accounts reports schema ERROR: {_accounts_exc}', flush=True)
try:
    crm.ensure_schema()
except Exception as _crm_exc:
    print(f'[startup] crm schema ERROR: {_crm_exc}', flush=True)
try:
    insurance.ensure_schema()
except Exception as _ins_exc:
    print(f'[startup] insurance schema ERROR: {_ins_exc}', flush=True)
try:
    electricity_readings.ensure_schema()
except Exception as _elec_exc:
    print(f'[startup] electricity readings schema ERROR: {_elec_exc}', flush=True)
try:
    tasks.ensure_schema()
except Exception as _tasks_exc:
    print(f'[startup] tasks schema ERROR: {_tasks_exc}', flush=True)
try:
    notifications.ensure_schema()
except Exception as _notif_exc:
    print(f'[startup] notifications schema ERROR: {_notif_exc}', flush=True)
try:
    dashboards.ensure_schema()
except Exception as _dash_exc:
    print(f'[startup] dashboards schema ERROR: {_dash_exc}', flush=True)
try:
    import tenancy as _tenancy
    _tenancy.ensure_tenant_schema()
except Exception as _tenancy_exc:
    print(f'[startup] tenancy schema ERROR: {_tenancy_exc}', flush=True)
# After tenancy: audit registers its own RLS via ensure_table_isolation, which
# needs erp_tenant_ok() and erp_bi_set_company_id() to already exist.
try:
    audit.ensure_schema()
except Exception as _audit_exc:
    print(f'[startup] audit schema ERROR: {_audit_exc}', flush=True)
_seed_category_values()
_seed_party_name_values()

# The clock. A daemon thread in this process rather than a second Render
# service; guarded by a Postgres advisory lock so a scaled deployment still
# sends each message once. See worker.py for why it lives here.
try:
    worker.start_background_thread()
except Exception as _worker_exc:
    print(f'[startup] worker did not start: {_worker_exc}', flush=True)
_seed_out_custom_values()
try:
    _seed_inventory_user()
except Exception as _inv_seed_exc:
    print(f'[startup] inventory seed ERROR: {_inv_seed_exc}', flush=True)
try:
    _seed_inventory_manager_user()
except Exception as _invmgr_seed_exc:
    print(f'[startup] inventory_manager seed ERROR: {_invmgr_seed_exc}', flush=True)
try:
    _seed_production_manager_user()
except Exception as _pm_seed_exc:
    print(f'[startup] production_manager seed ERROR: {_pm_seed_exc}', flush=True)
try:
    _seed_export_user()
except Exception as _exp_seed_exc:
    print(f'[startup] export seed ERROR: {_exp_seed_exc}', flush=True)
# The demo tenant gets the same treatment the four Satyam logins above get.
# Without it the demo account's role could drift out of the allowed set — which
# it had — and every module card on its homepage silently disappears. Scoped to
# the demo company only; SEED_DEMO_ON_BOOT=0 turns it off.
try:
    import seed_demo_tenant as _seed_demo
    _seed_demo.ensure_demo_ready()
except Exception as _demo_seed_exc:
    print(f'[startup] demo tenant seed ERROR: {_demo_seed_exc}', flush=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)

print()
print("  Satyam Polyplast ERP — API + Static Server")
print("  ─────────────────────────────────────────")
print(f"  Server:  http://0.0.0.0:{PORT}")
print(f"  DB:      Supabase (Postgres)")
print("  Press Ctrl+C to stop\n")

# ThreadingHTTPServer handles each request on its own thread so independent
# API calls no longer queue behind one another. Safe here because every
# request opens/acquires its own DB connection (no shared cursors) and the
# tenant context is a ContextVar (thread-local under threading).
class _ThreadingERPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


with _ThreadingERPServer(('', PORT), ERP_Handler) as httpd:
    httpd.serve_forever()

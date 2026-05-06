import os
import json
import psycopg
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
import http.server
import socketserver
import sys
import pdfplumber
import secrets
from datetime import datetime, date

# Allow importing sibling modules (po_service, po_parser)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import po_service
import po_db
import invoice_db
import po_fulfillment
import zone_placement
import permissions

from paths import FRONTEND_DIR, UPLOADS_DIR, PROJECT_ROOT
DIR  = FRONTEND_DIR
PORT = int(os.environ.get("PORT", 8083))

CORS_HEADERS = {
    'Access-Control-Allow-Origin':  '*',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Authorization',
}

SESSIONS = {}

ERP_ALLOWED_USER_ROLES = frozenset(
    {"manager", "staff", "employee", "marketing", "production"}
)

_ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED = False


def _ensure_erp_users_role_constraint(cur):
    """Widen erp_users.role CHECK to include marketing and production (PostgreSQL)."""
    global _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED
    if _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED:
        return
    try:
        cur.execute("ALTER TABLE erp_users DROP CONSTRAINT IF EXISTS erp_users_role_check")
        cur.execute(
            """ALTER TABLE erp_users ADD CONSTRAINT erp_users_role_check
               CHECK (role IN ('manager','staff','employee','marketing','production'))"""
        )
    except Exception as exc:
        print(f"[erp_users] role constraint migrate: {exc}", flush=True)
    finally:
        _ERP_USERS_ROLE_CONSTRAINT_ATTEMPTED = True


# Ensured once per process so Order Sheet → Production Sheet sync can persist confirm_date.
_PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED = False


def _ensure_production_sheet_confirm_date_column(cur):
    """Add confirm_date if missing (PostgreSQL). Safe no-op when column exists."""
    global _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED
    if _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED:
        return
    try:
        cur.execute(
            "ALTER TABLE production_sheet ADD COLUMN IF NOT EXISTS confirm_date DATE"
        )
    except Exception as exc:
        print(f"[production_sheet] confirm_date column ensure: {exc}", flush=True)
    finally:
        _PRODUCTION_SHEET_CONFIRM_DATE_ENSURE_ATTEMPTED = True


_PRODUCTION_PI_FINISHED_DATE_ENSURE_ATTEMPTED = False


def _ensure_production_pi_finished_date_column(cur):
    """Add finished_date if missing (PostgreSQL). Safe no-op when column exists."""
    global _PRODUCTION_PI_FINISHED_DATE_ENSURE_ATTEMPTED
    if _PRODUCTION_PI_FINISHED_DATE_ENSURE_ATTEMPTED:
        return
    try:
        cur.execute(
            "ALTER TABLE production_pi_details ADD COLUMN IF NOT EXISTS finished_date DATE"
        )
    except Exception as exc:
        print(f"[production_pi_details] finished_date column ensure: {exc}", flush=True)
    finally:
        _PRODUCTION_PI_FINISHED_DATE_ENSURE_ATTEMPTED = True


_JOB_CARD_SCHEMA_READY = False

# One job card = one machine + date + shift; capacity = 100 kg/h × 8 h = 800 kg/shift.
JOB_CARD_ALLOWED_MACHINES = frozenset({"F1", "A1", "C1", "LAB 1", "LAB 2", "W 1"})
JOB_CARD_MAX_PLANNED_KG_PER_SHIFT = 800


def _ensure_job_card_tables(cur):
    """Create production_job_cards + production_job_card_items when missing."""
    global _JOB_CARD_SCHEMA_READY
    if _JOB_CARD_SCHEMA_READY:
        return
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS production_job_cards (
              id BIGSERIAL PRIMARY KEY,
              job_date DATE NOT NULL,
              shift TEXT NOT NULL,
              machine TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'Pending',
              notes TEXT,
              created_at TIMESTAMPTZ DEFAULT NOW(),
              updated_at TIMESTAMPTZ DEFAULT NOW(),
              CONSTRAINT uq_job_card_slot UNIQUE (job_date, shift, machine)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS production_job_card_items (
              id BIGSERIAL PRIMARY KEY,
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
    except Exception as exc:
        print(f"[job-cards] schema ensure: {exc}", flush=True)
    finally:
        _JOB_CARD_SCHEMA_READY = True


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
    '/api/ims/out',
    '/api/ims/inventory',
    '/api/ims/fact-check',
    '/api/ims/product-history',
    '/api/ims/master/options',
    '/api/ims/dropdown/handover-details',
    '/api/ims/dropdown/grades',
    '/api/ims/dropdown/categories',
    '/api/ims/dropdown/party-names',
    '/api/ims/rm',
    '/api/ims/consumption',
    '/api/ims/product-breakdown',
    '/api/ims/stock-history-month',
    '/api/ims/finished-goods-summary',
    '/api/ims/finished-goods-history',
    '/api/ims/finished-goods-materials',
    '/api/ims/product-stock',
    '/api/step2/po-preview',
    '/api/step2/store-pos',
    '/api/step2/all-pos',
    '/api/step2/upload-po',
    '/api/step2/po',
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
    '/api/production-sheet',
    '/api/login',
    '/api/logout',
    '/api/me',
    '/api/users',
}


def get_supabase_conn():
    """Return a psycopg connection to Supabase (Postgres). Rows are returned as dicts."""
    return psycopg.connect(os.environ['SUPABASE_DB_URL'], row_factory=dict_row)


class ERP_Handler(http.server.SimpleHTTPRequestHandler):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIR, **kwargs)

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
        elif path == '/api/ims/out':
            self._get_out()
        elif path == '/api/ims/inventory':
            self._get_inventory()
        elif path == '/api/ims/fact-check':
            self._get_fact_check()
        elif path == '/api/ims/master/options':
            self._get_master_options()
        elif path == '/api/ims/dropdown/handover-details':
            self._get_dropdown_items('handover_detail')
        elif path == '/api/ims/dropdown/grades':
            self._get_dropdown_items('grade')
        elif path == '/api/ims/dropdown/categories':
            self._get_dropdown_items('category')
        elif path == '/api/ims/dropdown/party-names':
            self._get_dropdown_items('party_name')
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
        elif path == '/api/step2/all-invoices':
            self._get_all_invoices()
        elif path == '/api/step2/invoice-list':
            self._get_invoice_list()
        elif path.startswith('/api/step2/invoice/'):
            try:
                inv_id = int(path.split('/')[-1])
                self._get_invoice_detail(inv_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path == '/api/step2/po-fulfillment':
            self._get_po_fulfillment()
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
        elif path == '/api/production-sheet':
            self._get_production_sheet()
        elif path == '/api/job-cards':
            self._get_job_cards()
        elif path == '/api/job-cards/finished-goods-options':
            self._get_job_card_finished_goods_options()
        elif path == '/api/job-cards/open-pi-options':
            self._get_job_card_open_pi_options()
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
        elif path == '/api/ims/rm':
            self._post_rm()
        elif path == '/api/ims/stock':
            self._post_stock()
        elif path == '/api/ims/master':
            self._post_master()
        elif path == '/api/ims/in':
            self._post_in()
        elif path == '/api/ims/out':
            self._post_out()
        elif path == '/api/step2/store-pos':
            self._post_store_pos()
        elif path == '/api/step2/upload-po':
            self._post_upload_po()
        elif path == '/api/step2/po':
            self._post_create_po()
        elif path == '/api/step2/upload-invoice':
            self._post_upload_invoice()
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
        elif path.startswith('/api/ims/out/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_out(item_id)
            except (ValueError, IndexError):
                self._send_error(400)
        elif path.startswith('/api/step2/po/'):
            try:
                po_id = int(path.split('/')[-1])
                self._put_po(po_id)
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
        elif path.startswith('/api/production-sheet/'):
            try:
                item_id = int(path.split('/')[-1])
                self._put_production_sheet(item_id)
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

        if path.startswith('/api/ims/dropdown/') and len(path.split('/')) == 6:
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
                    (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims')
                FROM inventory_master m
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM inventory_stock s
                    WHERE s.product = m.item_name
                      AND s.import_run_id = (
                          SELECT MAX(id)::text FROM import_runs WHERE module = 'ims'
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
                    (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm')
                FROM inventory_master m
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM inventory_rm r
                    WHERE r.product = m.item_name
                      AND r.import_run_id = (
                          SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm'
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
                    FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
                    )
                    GROUP BY product_name
                ) in_sum ON in_sum.product_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = m.item_name
                LEFT JOIN inventory_stock s
                    ON s.product = m.item_name
                    AND s.import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims'
                    )
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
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
                FROM inventory_stock
                WHERE import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims'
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
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims'"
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
                FROM inventory_master
                WHERE import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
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
            cur.execute("DELETE FROM inventory_stock WHERE id=%s", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _post_master(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id) AS run_id FROM import_runs WHERE module = 'ims_master'"
            )
            run_id = cur.fetchone()['run_id']

            cur.execute(
                """INSERT INTO inventory_master
                   (sku_code, item_name, category, qty_unit, grade, import_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (data.get('sku_code'), data.get('item_name'),
                 data.get('category'), data.get('qty_unit'),
                 data.get('grade'), run_id)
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
            cur.execute("DELETE FROM inventory_master WHERE id=%s", (item_id,))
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
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, product_name, sku_code, dispatch_qty, handover_to,
                       indent_no, output_product, date, is_valid_master, source_row
                FROM inventory_out
                WHERE import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
                )
                ORDER BY
                    CASE WHEN date IS NOT NULL AND date != ''
                         THEN substr(date,7,4)||substr(date,4,2)||substr(date,1,2)
                         ELSE '' END DESC,
                    COALESCE(NULLIF(source_row, '')::integer, 9999999) ASC,
                    id ASC
            """)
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

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_out'"
            )
            run_id = cur.fetchone()['run_id']

            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)

            cur.execute(
                """INSERT INTO inventory_out
                   (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                    output_product, date, is_valid_master, import_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (product_name, data.get('sku_code'), data.get('dispatch_qty'),
                 data.get('handover_to'), data.get('indent_no'),
                 data.get('output_product'), data.get('date'),
                 is_valid, run_id)
            )
            new_id = cur.fetchone()['id']
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'is_valid_master': is_valid})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_out(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            con          = get_supabase_conn()
            cur          = con.cursor()
            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)

            cur.execute(
                """UPDATE inventory_out SET
                   product_name=%s, sku_code=%s, dispatch_qty=%s, handover_to=%s,
                   indent_no=%s, output_product=%s, date=%s, is_valid_master=%s
                   WHERE id=%s""",
                (product_name, data.get('sku_code'), data.get('dispatch_qty'),
                 data.get('handover_to'), data.get('indent_no'),
                 data.get('output_product'), data.get('date'),
                 is_valid, item_id)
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
            cur.execute("DELETE FROM inventory_out WHERE id=%s", (item_id,))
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
                 AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
               LIMIT 1""",
            (product_name,)
        )
        return 1 if cur.fetchone() else 0

    def _get_in(self):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT id, product_name, product, qty, party_name,
                       invoice_number, inc_date, received_date, is_valid_master
                FROM inventory_in
                WHERE import_run_id = (
                    SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
                )
                ORDER BY id DESC
            """)
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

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

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_in'"
            )
            run_id = cur.fetchone()['run_id']

            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)

            cur.execute(
                """INSERT INTO inventory_in
                   (product_name, product, qty, party_name, invoice_number,
                    inc_date, received_date, is_valid_master, import_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (product_name, data.get('product'), data.get('qty'),
                 data.get('party_name'), data.get('invoice_number'),
                 data.get('inc_date'), data.get('received_date'),
                 is_valid, run_id)
            )
            new_id = cur.fetchone()['id']
            self._sync_breakdown_delta(
                cur,
                product_name,
                data.get('party_name'),
                data.get('received_date'),
                float(data.get('qty') or 0),
            )
            con.commit()
            con.close()
            self.send_json({'ok': True, 'id': new_id, 'is_valid_master': is_valid})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_in(self, item_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)

            con          = get_supabase_conn()
            product_name = data.get('product_name')
            is_valid     = self._check_master_sku(con, product_name)

            cur = con.cursor()
            # Fetch old values before update so we can reverse its breakdown contribution
            cur.execute(
                "SELECT product_name, party_name, received_date, qty FROM inventory_in WHERE id = %s",
                (item_id,)
            )
            old = cur.fetchone()

            cur.execute(
                """UPDATE inventory_in SET
                   product_name=%s, product=%s, qty=%s, party_name=%s,
                   invoice_number=%s, inc_date=%s, received_date=%s, is_valid_master=%s
                   WHERE id=%s""",
                (product_name, data.get('product'), data.get('qty'),
                 data.get('party_name'), data.get('invoice_number'),
                 data.get('inc_date'), data.get('received_date'),
                 is_valid, item_id)
            )
            # Undo the old row's contribution, then apply the new row's contribution
            if old:
                self._sync_breakdown_delta(
                    cur,
                    old['product_name'],
                    old['party_name'],
                    old['received_date'],
                    -(float(old['qty']) or 0),
                )
            self._sync_breakdown_delta(
                cur,
                product_name,
                data.get('party_name'),
                data.get('received_date'),
                float(data.get('qty') or 0),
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
                "SELECT product_name, party_name, received_date, qty FROM inventory_in WHERE id = %s",
                (item_id,)
            )
            old = cur.fetchone()
            cur.execute("DELETE FROM inventory_in WHERE id=%s", (item_id,))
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
            result = po_db.store_pos(pos)
            self.send_json(result)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — Create / Update / Delete PO
    # ------------------------------------------------------------------
    def _post_create_po(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            result = po_db.create_po(data)
            self.send_json({'ok': True, **result})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=409)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _put_po(self, po_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data   = json.loads(self.rfile.read(length))
            po_db.update_po(po_id, data)
            self.send_json({'ok': True})
        except ValueError as exc:
            self.send_json({'error': str(exc)}, status=404)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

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
            self.send_json(po_db.get_all_pos())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — fetch all stored invoices
    # ------------------------------------------------------------------
    def _get_all_invoices(self):
        try:
            self.send_json(invoice_db.get_all_invoices())
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — lightweight invoice list (for selector)
    # ------------------------------------------------------------------
    def _get_invoice_list(self):
        try:
            self.send_json(invoice_db.get_invoice_list())
        except Exception as exc:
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
            stamp     = datetime.now().strftime('%Y%m%d%H%M%S')
            save_name = f'{stamp}_{safe_name}'
            save_path = os.path.join(UPLOADS_DIR, save_name)
            with open(save_path, 'wb') as fh:
                fh.write(file_bytes)
            print(f'[upload-invoice] saved {save_name} ({len(file_bytes)} bytes)')

            print(f'[upload-invoice] starting extraction: {save_name}')

            # Image-first extraction for scanned invoices
            # parse_invoice_pdf raises ValueError if extraction returned empty
            from invoice_parser import parse_invoice_pdf, is_empty_result
            try:
                parsed = parse_invoice_pdf(save_path)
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
            self.send_json({'status': 'success'})
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Step 2 — delete an invoice
    # ------------------------------------------------------------------
    def _delete_invoice(self, inv_id: int):
        print(f'[delete-invoice] request received: invoice_id={inv_id}')
        try:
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
            result = po_db.store_pos([parsed])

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
    # IMS Inventory (computed: opening + IN - OUT)
    # ------------------------------------------------------------------
    def _get_inventory(self):
        try:
            from decimal import Decimal
            def _safe(v):
                return float(v) if isinstance(v, Decimal) else v

            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("""
                SELECT
                    m.id,
                    m.sku_code,
                    m.item_name,
                    m.qty_unit,
                    m.category,
                    m.grade,
                    COALESCE(o.opening_stock, 0)
                    + COALESCE(in_sum.total_in,  0)
                    - COALESCE(out_sum.total_out, 0)
                    AS total_available
                FROM inventory_master m
                LEFT JOIN inventory_opening_stock o
                    ON o.item_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(qty) AS total_in
                    FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
                    )
                    GROUP BY product_name
                ) in_sum ON in_sum.product_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = m.item_name
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
                )
                ORDER BY m.grade, m.item_name
            """)
            rows = [{k: _safe(v) for k, v in dict(r).items()} for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            self.send_json({'error': str(exc)}, status=500)

    def _get_master_options(self):
        """Return sku_code + item_name, ordered by sku_code.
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
                    SELECT sku_code, item_name
                    FROM inventory_master
                    WHERE category = %s
                      AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
                      AND sku_code IS NOT NULL AND sku_code != ''
                    ORDER BY sku_code
                """, (category,))
            else:
                cur.execute("""
                    SELECT sku_code, item_name
                    FROM inventory_master
                    WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
                      AND sku_code IS NOT NULL AND sku_code != ''
                    ORDER BY sku_code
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
                SELECT id, value
                FROM inventory_dropdown_values
                WHERE dropdown_type = %s
                  AND import_run_id = (
                      SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_dropdown'
                  )
                ORDER BY value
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
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_dropdown'"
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

    def _delete_dropdown_item(self, item_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute("DELETE FROM inventory_dropdown_values WHERE id=%s", (item_id,))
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
            "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims'"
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
                     AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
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
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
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
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_rm')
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
                  AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
                GROUP BY date
            """)
            rm_by_date = {r['date']: _f(r['total']) for r in cur.fetchall()}

            # Production: IN rows where party_name = 'Production Unit 2 D&N Shift', sum qty by inc_date
            cur.execute("""
                SELECT inc_date, SUM(qty) AS total
                FROM inventory_in
                WHERE party_name = 'Production Unit 2 D&N Shift'
                  AND (inc_date IS NOT NULL AND inc_date != '')
                  AND import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in')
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
        """GET /api/ims/stock-history-month?month=MM&year=YYYY
        Returns daily cumulative stock level for every master product in the requested month.
        Formula per (product, day):
            opening_stock + SUM(in.qty WHERE received_date <= day)
                          - SUM(out.dispatch_qty WHERE date <= day)
        If month/year are omitted, defaults to the most recent month with IN data."""
        from urllib.parse import parse_qs, urlparse
        from calendar import monthrange
        from decimal import Decimal
        import datetime
        try:
            qs    = parse_qs(urlparse(self.path).query)
            con   = get_supabase_conn()
            cur   = con.cursor()

            if 'month' in qs and 'year' in qs:
                month = int(qs['month'][0])
                year  = int(qs['year'][0])
            else:
                # Default: most recent month that has IN data
                cur.execute("""
                    SELECT MAX(TO_DATE(received_date, 'DD/MM/YYYY')) AS latest
                    FROM inventory_in
                    WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in')
                      AND received_date IS NOT NULL AND received_date <> ''
                """)
                row    = cur.fetchone()
                latest = (row['latest'] if row and row['latest'] else datetime.date.today())
                month  = latest.month
                year   = latest.year

            cur.execute("""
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
                    WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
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
                    WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in')
                      AND received_date IS NOT NULL AND received_date <> ''
                    GROUP BY product_name, TO_DATE(received_date, 'DD/MM/YYYY')
                ),
                out_agg AS (
                    SELECT oo.product_name,
                           TO_DATE(oo.date, 'DD/MM/YYYY') AS txn_date,
                           SUM(oo.dispatch_qty) AS qty
                    FROM inventory_out oo
                    WHERE oo.import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
                      AND oo.date IS NOT NULL AND oo.date <> ''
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
                    COALESCE(o.opening_stock, 0) + ci.total_in - co.total_out AS stock_level
                FROM days d
                CROSS JOIN products p
                LEFT JOIN opening o ON o.item_name = p.product_name
                JOIN cum_in  ci ON ci.product_name = p.product_name AND ci.day = d.day
                JOIN cum_out co ON co.product_name = p.product_name AND co.day = d.day
                ORDER BY p.product_name, d.day
            """, (year, month, year, month))

            rows = cur.fetchall()
            con.close()

            # Build the date list for this month (DD/MM/YYYY strings)
            _, days_in_month = monthrange(year, month)
            dates = [f'{d:02d}/{month:02d}/{year}' for d in range(1, days_in_month + 1)]

            # Pivot flat rows → per-product value map
            product_map = {}
            for r in rows:
                pname = r['product_name']
                sl    = r['stock_level']
                stock = float(sl) if isinstance(sl, Decimal) else (float(sl) if sl is not None else 0.0)
                date_key = r['day'].strftime('%d/%m/%Y')
                if pname not in product_map:
                    product_map[pname] = {}
                product_map[pname][date_key] = stock

            data = [
                {'product_name': pname, 'values': product_map[pname]}
                for pname in product_map
            ]

            self.send_json({'month': month, 'year': year, 'dates': dates, 'data': data})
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
                    AND o.import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
                    AND o.date IS NOT NULL AND o.date <> ''
                WHERE m.category        = 'Finish Goods'
                  AND m.import_run_id   = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master')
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
                  AND import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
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
                WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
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
        """GET /api/ims/product-stock?product=...
        Returns current live stock for a single product:
            opening_stock + SUM(inventory_in) - SUM(inventory_out)
        Used by the Out modal for negative-stock pre-submission warning."""
        from urllib.parse import parse_qs, urlparse
        qs      = parse_qs(urlparse(self.path).query)
        product = qs.get('product', [None])[0]
        if not product:
            self.send_json({'error': 'product query param required'}, status=400)
            return
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            # Scalar subquery base — always returns exactly one row even if the
            # product has no entry in inventory_opening_stock.
            cur.execute("""
                SELECT
                    COALESCE((
                        SELECT opening_stock
                        FROM inventory_opening_stock
                        WHERE item_name = %s
                        LIMIT 1
                    ), 0)
                    + COALESCE((
                        SELECT SUM(qty)
                        FROM inventory_in
                        WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_in')
                          AND product_name = %s
                    ), 0)
                    - COALESCE((
                        SELECT SUM(dispatch_qty)
                        FROM inventory_out
                        WHERE import_run_id = (SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out')
                          AND product_name = %s
                    ), 0) AS stock
            """, (product, product, product))
            row = cur.fetchone()
            con.close()
            stock = float(row['stock']) if row and row['stock'] is not None else 0.0
            self.send_json({'stock': stock})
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
                "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_rm'"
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
            cur.execute("DELETE FROM inventory_rm WHERE id=%s", (item_id,))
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
                      SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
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
                      SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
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
                    FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
                    )
                    GROUP BY product_name
                ) in_sum ON in_sum.product_name = m.item_name
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = m.item_name
                WHERE m.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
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
                    FROM inventory_in
                    WHERE import_run_id = (
                        SELECT MAX(id) FROM import_runs WHERE module = 'ims_in'
                    )
                    GROUP BY product_name
                ) in_sum  ON in_sum.product_name  = s.product
                LEFT JOIN (
                    SELECT product_name, SUM(dispatch_qty) AS total_out
                    FROM inventory_out
                    WHERE import_run_id = (
                        SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_out'
                    )
                    GROUP BY product_name
                ) out_sum ON out_sum.product_name = s.product
                WHERE s.import_run_id = (
                    SELECT MAX(id)::text FROM import_runs WHERE module = 'ims'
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
            cur = con.cursor()
            _ensure_production_pi_finished_date_column(cur)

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

            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"SELECT * FROM production_pi_details{where} ORDER BY pi_date DESC NULLS LAST, id DESC",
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

            total_price = qty * unit_price

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_production_pi_finished_date_column(cur)
            cur.execute(
                """INSERT INTO production_pi_details
                   (pi_date, pi_no, party_name, product_name, qty, unit,
                    unit_price, total_price, currency, port, order_confirm,
                    sign_pi_order_by, remark, finished_date)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (pi_date or None, pi_no,
                 data.get('party_name'), data.get('product_name'),
                 qty, data.get('unit'), unit_price, total_price,
                 data.get('currency'), data.get('port'),
                 data.get('order_confirm'), data.get('sign_pi_order_by'),
                 data.get('remark'), finished_date)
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

            total_price = qty * unit_price

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_production_pi_finished_date_column(cur)
            cur.execute(
                """UPDATE production_pi_details SET
                   pi_date=%s, pi_no=%s, party_name=%s, product_name=%s,
                   qty=%s, unit=%s, unit_price=%s, total_price=%s,
                   currency=%s, port=%s, order_confirm=%s,
                   sign_pi_order_by=%s, remark=%s, finished_date=%s
                   WHERE id=%s""",
                (pi_date or None, pi_no,
                 data.get('party_name'), data.get('product_name'),
                 qty, data.get('unit'), unit_price, total_price,
                 data.get('currency'), data.get('port'),
                 data.get('order_confirm'), data.get('sign_pi_order_by'),
                 data.get('remark'), finished_date, item_id)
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
            cur.execute("DELETE FROM production_pi_details WHERE id=%s", (item_id,))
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
        pi_no = (pi_row.get('pi_no') or '').strip()
        product_name = (pi_row.get('product_name') or '').strip()
        if not pi_no or not product_name:
            return
        pi_product_key = f"{pi_no}__{product_name}"
        order_qty = float(pi_row.get('qty') or 0)
        confirm_day = str(date.today())

        cur.execute(
            "SELECT id, production_qty FROM production_sheet WHERE pi_product_key = %s",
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
                   confirm_date = COALESCE(confirm_date, %s::date)
                   WHERE id=%s""",
                (pi_row.get('pi_date') or None, pi_no, product_name,
                 order_qty, pi_row.get('unit'), remaining,
                 confirm_day, existing['id'])
            )
        else:
            cur.execute(
                """INSERT INTO production_sheet
                   (pi_date, pi_no, product_name, order_qty, unit,
                    production_qty, remaining_qty, pi_product_key, confirm_date)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (pi_row.get('pi_date') or None, pi_no, product_name,
                 order_qty, pi_row.get('unit'),
                 0, order_qty, pi_product_key, confirm_day)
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
            cur = con.cursor()

            clauses = []
            params = []
            if search:
                clauses.append("""(
                    pi_no ILIKE %s OR product_name ILIKE %s
                    OR dispatch_notes ILIKE %s OR export_remark ILIKE %s
                    OR plant ILIKE %s
                )""")
                like = f'%{search}%'
                params.extend([like, like, like, like, like])

            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"SELECT * FROM production_sheet{where} ORDER BY created_at DESC NULLS LAST, id DESC",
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
            print(f'[production-sheet GET] ERROR: {exc}', flush=True)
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
            cur.execute("DELETE FROM production_sheet WHERE id=%s", (item_id,))
            con.commit()
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[production-sheet DELETE] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    # ------------------------------------------------------------------
    # Job Cards (one row per machine+date+shift; nested product lines)
    # ------------------------------------------------------------------

    def _job_cards_safe_val(self, v):
        from decimal import Decimal
        import datetime as _dt
        if isinstance(v, Decimal):
            return float(v)
        if isinstance(v, (_dt.date, _dt.datetime)):
            return v.isoformat()
        return v

    def _normalize_job_card_items_payload(self, raw_items):
        if not isinstance(raw_items, list) or len(raw_items) < 1:
            return None, 'items must be a non-empty array'
        out = []
        for i, row in enumerate(raw_items):
            if not isinstance(row, dict):
                return None, f'items[{i}] must be an object'
            pname = (row.get('product_name') or '').strip()
            if not pname:
                return None, f'items[{i}].product_name is required'
            try:
                pq = float(row.get('planned_qty'))
            except (TypeError, ValueError):
                return None, f'items[{i}].planned_qty must be a number'
            if pq <= 0:
                return (
                    None,
                    f'items[{i}].planned_qty must be greater than zero',
                )
            unit = (row.get('unit') or '').strip() or None
            linked = (row.get('linked_pi_no') or '').strip() or None
            line_status = (row.get('line_status') or '').strip() or None
            out.append({
                'product_name': pname,
                'planned_qty': pq,
                'unit': unit,
                'linked_pi_no': linked,
                'line_status': line_status,
            })
        return out, None

    def _job_card_planned_capacity_error(self, items_norm):
        """Enforce max planned kg per machine/shift (sum of line items)."""
        total = sum(float(it['planned_qty']) for it in items_norm)
        if total > JOB_CARD_MAX_PLANNED_KG_PER_SHIFT:
            return (
                'Total planned quantity for this machine/shift cannot exceed 800 kg.'
            )
        return None

    def _parse_job_card_parent_fields(self, data):
        jd_raw = data.get('job_date')
        if jd_raw is None or str(jd_raw).strip() == '':
            return None, None, None, None, None, 'job_date is required'
        try:
            job_date = date.fromisoformat(str(jd_raw)[:10])
        except ValueError:
            return None, None, None, None, None, 'job_date must be a valid date'
        shift = (data.get('shift') or '').strip()
        machine = (data.get('machine') or '').strip()
        if not shift:
            return None, None, None, None, None, 'shift is required'
        if not machine:
            return None, None, None, None, None, 'machine is required'
        if machine not in JOB_CARD_ALLOWED_MACHINES:
            return (
                None,
                None,
                None,
                None,
                None,
                'machine must be one of: F1, A1, C1, LAB 1, LAB 2, W 1',
            )
        status = (data.get('status') or 'Pending').strip() or 'Pending'
        notes_raw = data.get('notes')
        notes = (
            (notes_raw.strip() if isinstance(notes_raw, str) else '') or None
        )
        return job_date, shift, machine, status, notes, None

    def _get_job_cards(self):
        from urllib.parse import parse_qs, urlparse
        from collections import defaultdict

        try:
            qs = parse_qs(urlparse(self.path).query)
            job_date_s = (qs.get('job_date', [''])[0] or '').strip()
            shift_f = (qs.get('shift', [''])[0] or '').strip()
            status_f = (qs.get('status', [''])[0] or '').strip()
            search = (qs.get('search', [''])[0] or '').strip()

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_job_card_tables(cur)

            clauses = []
            params = []
            if job_date_s:
                clauses.append('j.job_date = %s')
                params.append(job_date_s)
            if shift_f:
                clauses.append('j.shift = %s')
                params.append(shift_f)
            if status_f:
                clauses.append('j.status = %s')
                params.append(status_f)
            if search:
                like = f'%{search}%'
                clauses.append(
                    """(
                    j.machine ILIKE %s OR COALESCE(j.notes,'') ILIKE %s
                    OR EXISTS (
                      SELECT 1 FROM production_job_card_items i2
                      WHERE i2.job_card_id = j.id
                        AND (
                          i2.product_name ILIKE %s
                          OR COALESCE(i2.linked_pi_no,'') ILIKE %s
                        )
                    )
                )"""
                )
                params.extend([like, like, like, like])

            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            cur.execute(
                f"""SELECT j.id, j.job_date, j.shift, j.machine, j.status, j.notes,
                           j.created_at, j.updated_at
                    FROM production_job_cards j
                    {where}
                    ORDER BY j.job_date DESC, j.machine ASC""",
                params,
            )
            cards_raw = [dict(r) for r in cur.fetchall()]
            ids = [r['id'] for r in cards_raw]
            items_by = defaultdict(list)
            if ids:
                cur.execute(
                    """SELECT id, job_card_id, product_name, planned_qty, unit,
                              linked_pi_no, line_status, created_at, updated_at
                       FROM production_job_card_items
                       WHERE job_card_id = ANY(%s)
                       ORDER BY job_card_id, id""",
                    (ids,),
                )
                for ir in cur.fetchall():
                    row = dict(ir)
                    jc_key = row.pop('job_card_id')
                    items_by[jc_key].append(
                        {
                            k: self._job_cards_safe_val(v)
                            for k, v in row.items()
                        }
                    )

            out = []
            for r in cards_raw:
                cid = r['id']
                card = {
                    k: self._job_cards_safe_val(v) for k, v in r.items()
                }
                card['items'] = items_by.get(cid, [])
                out.append(card)

            con.close()
            self.send_json(out)
        except Exception as exc:
            print(f'[job-cards GET] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _get_job_card_finished_goods_options(self):
        """IMS Master rows where category = Finish Goods (latest import run)."""
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """
                SELECT sku_code, item_name
                FROM inventory_master
                WHERE category = %s
                  AND import_run_id = (
                      SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
                  )
                  AND sku_code IS NOT NULL AND sku_code != ''
                ORDER BY sku_code
                """,
                ('Finish Goods',),
            )
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
            self.send_json(rows)
        except Exception as exc:
            print(f'[job-cards FG options] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _get_job_card_open_pi_options(self):
        """Production Sheet rows for a finish good with remaining capacity on the PI line."""
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self.path).query)
        product_name = (qs.get('product_name', [''])[0] or '').strip()
        if not product_name:
            self.send_json({'error': 'product_name query param required'}, status=400)
            return
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute(
                """
                SELECT pi_no, product_name, remaining_qty, unit
                FROM production_sheet
                WHERE LOWER(TRIM(COALESCE(product_name,''))) = LOWER(TRIM(%s))
                  AND COALESCE(remaining_qty, 0) > 0
                ORDER BY pi_no DESC NULLS LAST, id DESC
                """,
                (product_name,),
            )
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                rows.append({
                    'pi_no': d.get('pi_no'),
                    'product_name': d.get('product_name'),
                    'remaining_qty': self._job_cards_safe_val(d.get('remaining_qty')),
                    'unit': d.get('unit'),
                })
            con.close()
            self.send_json(rows)
        except Exception as exc:
            print(f'[job-cards open-pi-options] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _post_job_card(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            parent = self._parse_job_card_parent_fields(data)
            job_date, shift, machine, status, notes, err = parent
            if err:
                self.send_json({'error': err}, status=400)
                return

            items_norm, ierr = self._normalize_job_card_items_payload(
                data.get('items')
            )
            if ierr:
                self.send_json({'error': ierr}, status=400)
                return

            cap_err = self._job_card_planned_capacity_error(items_norm)
            if cap_err:
                self.send_json({'error': cap_err}, status=400)
                return

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_job_card_tables(cur)
            try:
                cur.execute(
                    """INSERT INTO production_job_cards
                       (job_date, shift, machine, status, notes)
                       VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                    (job_date, shift, machine, status, notes),
                )
                new_id = cur.fetchone()['id']
                for it in items_norm:
                    cur.execute(
                        """INSERT INTO production_job_card_items
                           (job_card_id, product_name, planned_qty, unit,
                            linked_pi_no, line_status)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                        (
                            new_id,
                            it['product_name'],
                            it['planned_qty'],
                            it['unit'],
                            it['linked_pi_no'],
                            it['line_status'],
                        ),
                    )
                con.commit()
            except UniqueViolation:
                con.rollback()
                con.close()
                self.send_json(
                    {
                        'error': (
                            'A job card already exists for this date, '
                            'shift, and machine.'
                        ),
                    },
                    status=409,
                )
                return
            con.close()
            self.send_json({'ok': True, 'id': new_id})
        except Exception as exc:
            print(f'[job-cards POST] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _put_job_card(self, jc_id):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            data = json.loads(body)

            parent = self._parse_job_card_parent_fields(data)
            job_date, shift, machine, status, notes, err = parent
            if err:
                self.send_json({'error': err}, status=400)
                return

            items_norm, ierr = self._normalize_job_card_items_payload(
                data.get('items')
            )
            if ierr:
                self.send_json({'error': ierr}, status=400)
                return

            cap_err = self._job_card_planned_capacity_error(items_norm)
            if cap_err:
                self.send_json({'error': cap_err}, status=400)
                return

            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_job_card_tables(cur)
            cur.execute(
                'SELECT id FROM production_job_cards WHERE id=%s',
                (jc_id,),
            )
            if not cur.fetchone():
                con.close()
                self.send_json({'error': 'Job card not found'}, status=404)
                return

            cur.execute(
                """SELECT id FROM production_job_cards
                   WHERE job_date=%s AND shift=%s AND machine=%s AND id <> %s
                   LIMIT 1""",
                (job_date, shift, machine, jc_id),
            )
            if cur.fetchone():
                con.close()
                self.send_json(
                    {
                        'error': (
                            'Another job card already uses this date, '
                            'shift, and machine.'
                        ),
                    },
                    status=409,
                )
                return

            try:
                cur.execute(
                    """UPDATE production_job_cards SET
                       job_date=%s, shift=%s, machine=%s, status=%s, notes=%s,
                       updated_at=NOW()
                       WHERE id=%s""",
                    (job_date, shift, machine, status, notes, jc_id),
                )
                cur.execute(
                    'DELETE FROM production_job_card_items WHERE job_card_id=%s',
                    (jc_id,),
                )
                for it in items_norm:
                    cur.execute(
                        """INSERT INTO production_job_card_items
                           (job_card_id, product_name, planned_qty, unit,
                            linked_pi_no, line_status)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                        (
                            jc_id,
                            it['product_name'],
                            it['planned_qty'],
                            it['unit'],
                            it['linked_pi_no'],
                            it['line_status'],
                        ),
                    )
                con.commit()
            except UniqueViolation:
                con.rollback()
                con.close()
                self.send_json(
                    {
                        'error': (
                            'A job card already exists for this date, '
                            'shift, and machine.'
                        ),
                    },
                    status=409,
                )
                return
            con.close()
            self.send_json({'ok': True})
        except Exception as exc:
            print(f'[job-cards PUT] ERROR: {exc}', flush=True)
            self.send_json({'error': str(exc)}, status=500)

    def _delete_job_card(self, jc_id):
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_job_card_tables(cur)
            cur.execute(
                'DELETE FROM production_job_cards WHERE id=%s RETURNING id',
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
        if permissions.require_manager(self, SESSIONS) is None:
            return
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self.path).query)
        q = (qs.get('q') or [''])[0].strip()
        role_f = (qs.get('role') or [''])[0].strip().lower()
        active_f = (qs.get('active') or [''])[0].strip().lower()
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            _ensure_erp_users_role_constraint(cur)
            sql = """SELECT id, username, full_name, role, is_active, created_at, updated_at
                     FROM erp_users WHERE 1=1"""
            params = []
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
        if permissions.require_manager(self, SESSIONS) is None:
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
                """INSERT INTO erp_users (username, password_hash, full_name, role, is_active)
                   VALUES (%s, %s, %s, %s, %s)
                   RETURNING id, username, full_name, role, is_active, created_at, updated_at""",
                (username, password, full_name, role, bool(is_active)),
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
        mu = permissions.require_manager(self, SESSIONS)
        if mu is None:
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
                if is_active is False:
                    self.send_json({'ok': False, 'error': 'You cannot deactivate your own account'}, status=400)
                    return
                if role is not None and role != 'manager':
                    self.send_json({'ok': False, 'error': 'You cannot remove your own manager role'}, status=400)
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
                vals.append(password)

            if not fields:
                con.close()
                self.send_json({'ok': False, 'error': 'No fields to update'}, status=400)
                return

            vals.append(user_id)
            sql = 'UPDATE erp_users SET ' + ', '.join(fields) + ', updated_at = NOW() WHERE id=%s'
            cur.execute(sql, vals)
            if cur.rowcount == 0:
                con.close()
                self.send_json({'ok': False, 'error': 'User not found'}, status=404)
                return
            cur.execute(
                'SELECT id, username, full_name, role, is_active, created_at, updated_at FROM erp_users WHERE id=%s',
                (user_id,),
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
        if permissions.require_manager(self, SESSIONS) is None:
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
                'UPDATE erp_users SET password_hash=%s, updated_at = NOW() WHERE id=%s',
                (password, user_id),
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
        mu = permissions.require_manager(self, SESSIONS)
        if mu is None:
            return
        if int(mu['user_id']) == int(user_id):
            self.send_json({'ok': False, 'error': 'You cannot delete your own account'}, status=400)
            return
        try:
            con = get_supabase_conn()
            cur = con.cursor()
            cur.execute('DELETE FROM erp_users WHERE id=%s', (user_id,))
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
            if not username or not password:
                self.send_json({'ok': False, 'error': 'Username and password required'}, status=400)
                return
            con = get_supabase_conn()
            try:
                cur = con.cursor()
                cur.execute(
                    "SELECT id, username, password_hash, full_name, role, is_active FROM erp_users WHERE username = %s",
                    (username,)
                )
                user = cur.fetchone()
            finally:
                con.close()
            if not user:
                self.send_json({'ok': False, 'error': 'Invalid username or password'}, status=401)
                return
            if not user['is_active']:
                self.send_json({'ok': False, 'error': 'Account is deactivated'}, status=401)
                return
            if password != user['password_hash']:
                self.send_json({'ok': False, 'error': 'Invalid username or password'}, status=401)
                return
            token = secrets.token_hex(32)
            SESSIONS[token] = {
                'user_id': user['id'],
                'username': user['username'],
                'full_name': user['full_name'],
                'role': user['role'],
            }
            self.send_json({
                'ok': True,
                'token': token,
                'user': {
                    'username': user['username'],
                    'full_name': user['full_name'],
                    'role': user['role'],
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
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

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
    import psycopg as _pg
    con = _pg.connect(os.environ['SUPABASE_DB_URL'])
    try:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) "
            "SELECT 'party_name', 'Production Unit 2 D&N Shift', NULL "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM inventory_dropdown_values "
            "  WHERE dropdown_type = 'party_name' AND value = 'Production Unit 2 D&N Shift'"
            ")"
        )
        con.commit()
    finally:
        con.close()

def _seed_category_values():
    """Ensure the three default Category dropdown values exist. Idempotent."""
    import psycopg as _pg
    defaults = ['Finish Goods', 'Raw Material', 'Spare Parts']
    con = _pg.connect(os.environ['SUPABASE_DB_URL'])
    try:
        cur = con.cursor()
        for val in defaults:
            cur.execute(
                "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) "
                "SELECT 'category', %s, NULL "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM inventory_dropdown_values "
                "  WHERE dropdown_type = 'category' AND value = %s"
                ")",
                (val, val)
            )
        con.commit()
    finally:
        con.close()

po_db.ensure_po_tables()
invoice_db.ensure_invoice_tables()
zone_placement.ensure_zone_tables()
_seed_category_values()
_seed_party_name_values()
os.makedirs(UPLOADS_DIR, exist_ok=True)

print()
print("  Satyam Polyplast ERP — API + Static Server")
print("  ─────────────────────────────────────────")
print(f"  Server:  http://0.0.0.0:{PORT}")
print(f"  DB:      Supabase (Postgres)")
print("  Press Ctrl+C to stop\n")

socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(('', PORT), ERP_Handler) as httpd:
    httpd.serve_forever()

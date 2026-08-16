"""
invoice_db.py
=============
Database logic for Incoming Invoices.

Tables (Supabase/Postgres)
--------------------------
  invoice_documents  — one row per source PDF (file name + import timestamp + path)
  invoice_headers    — one row per invoice
  invoice_line_items — one row per line item, linked to invoice_headers

Line item columns (current schema)
-----------------------------------
  product_no, description_of_goods, ci_name, hsn_sac_code, batch_no,
  no_of_packs, pack_unit, total_qty, uom, price_per_uom, amount
  + legacy: product_name, quantity, unit, rate  (kept for backward compat)

Public API
----------
  migrate_invoice_schema()                            → None
  ensure_invoice_tables()                             → None          (runs migrate_invoice_schema)
  store_invoice(parsed, file_name, file_path)         → dict  {id, supplier_invoice_number}
  create_invoice(header, lines)                       → dict  {id}
  update_invoice(inv_id, header, lines)               → None
  delete_invoice(inv_id)                              → None
  get_all_invoices()                                  → list
  get_invoice_list()                                  → list
  get_invoice_by_id(inv_id)                           → dict | None
"""

import os
import psycopg
from psycopg.rows import dict_row
from datetime import datetime, timezone, date
from decimal import Decimal

import audit
import schema_once


def _get_conn():
    """Open a psycopg connection to Supabase. Rows are returned as dicts."""
    import tenancy
    return tenancy.get_conn()


def _attach_received_at(header: dict) -> dict:
    """Expose immutable ERP receipt time (same as created_at on first insert)."""
    if header is not None and header.get("created_at") is not None:
        header["received_at"] = header["created_at"]
    return header


@schema_once.once_per_process
def migrate_invoice_schema(con=None):
    """Add new columns safely without recreating tables."""
    own_con = con is None
    if own_con:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute('ALTER TABLE invoice_line_items ADD COLUMN IF NOT EXISTS ci_name TEXT')
        cur.execute(
            'ALTER TABLE invoice_line_items ADD COLUMN IF NOT EXISTS sort_order INTEGER'
        )
        for col_ddl in (
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_party_name_id BIGINT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_status TEXT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_reason TEXT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_updated_at TIMESTAMPTZ",
            # Optional invoice-level supporting attachments (no extraction/processing).
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS coa_file_name TEXT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS tds_file_name TEXT",
        ):
            cur.execute(col_ddl)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        if own_con:
            con.close()


def ensure_invoice_tables(con=None):
    """Ensure invoice schema is up to date. Kept for call-site compatibility."""
    migrate_invoice_schema(con)


# ── Line item helpers ──────────────────────────────────────────────────────────

def _normalize_uom(uom) -> str:
    u = (uom or '').strip().lower()
    if u == 'mt':
        return 'MT'
    if u in ('pcs', 'pc', 'piece', 'pieces'):
        return 'Pcs'
    if u in ('kg', 'kgs', 'kilogram', 'kilograms'):
        return 'KG'
    return 'KG'


def _calc_line_amount(total_qty, price_per_uom):
    try:
        q = float(total_qty)
        p = float(price_per_uom)
    except (TypeError, ValueError):
        return None
    if not (q == q and p == p):  # NaN guard
        return None
    return round(q * p, 2)


def _insert_lines(cur, inv_id: int, lines: list):
    """Insert line items for an invoice. Accepts a psycopg cursor."""
    for i, line in enumerate(lines or []):
        total_qty = line.get('total_qty')
        if total_qty is None:
            total_qty = line.get('quantity')
        price_per_uom = line.get('price_per_uom')
        if price_per_uom is None:
            price_per_uom = line.get('rate')
        uom = _normalize_uom(line.get('uom') or line.get('unit'))
        amount = _calc_line_amount(total_qty, price_per_uom)
        if amount is None:
            amount = line.get('amount')

        cur.execute(
            """INSERT INTO invoice_line_items
                   (invoice_id, product_no, description_of_goods, ci_name, hsn_sac_code,
                    batch_no, no_of_packs, pack_unit, total_qty, uom,
                    price_per_uom, amount, sort_order,
                    product_name, quantity, unit, rate)
               VALUES (
                   %s,
                   %s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT,
                   %s::DOUBLE PRECISION, %s::TEXT, %s::DOUBLE PRECISION, %s::TEXT,
                   %s::DOUBLE PRECISION, %s::DOUBLE PRECISION, %s,
                   %s::TEXT, %s::DOUBLE PRECISION, %s::TEXT, %s::DOUBLE PRECISION
               )""",
            (
                inv_id,
                line.get('product_no'),
                line.get('description_of_goods'),
                line.get('ci_name'),
                line.get('hsn_sac_code'),
                line.get('batch_no'),
                line.get('no_of_packs'),
                line.get('pack_unit'),
                total_qty,
                uom,
                price_per_uom,
                amount,
                i,
                # legacy compat columns mirror the primary ones
                line.get('description_of_goods') or line.get('product_name'),
                total_qty,
                uom,
                price_per_uom,
            )
        )


# ── Store (upload flow) ────────────────────────────────────────────────────────

def store_invoice(parsed: dict, file_name: str, file_path: str = None) -> dict:
    """
    Persist one parsed invoice dict (from invoice_parser.parse_invoice_file()).
    Creates an invoice_documents record linked to the uploaded PDF.

    Returns:
        {id, supplier_invoice_number}
    Raises:
        ValueError if the same supplier_invoice_number already exists for the same supplier.
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        supplier_name = parsed.get('supplier_name')
        inv_number    = parsed.get('supplier_invoice_number')

        # Duplicate check: same invoice number + same supplier
        # IS NOT DISTINCT FROM handles NULL equality without a bare %s IS NULL expression
        # (which Postgres cannot type-infer).
        if inv_number:
            cur.execute(
                """SELECT id FROM invoice_headers
                   WHERE supplier_invoice_number = %s
                     AND supplier_name IS NOT DISTINCT FROM %s::TEXT""",
                (inv_number, supplier_name)
            )
            if cur.fetchone():
                raise ValueError(
                    f'Invoice {inv_number!r} from {supplier_name!r} already exists'
                )

        # Insert document record
        cur.execute(
            """INSERT INTO invoice_documents (file_name, file_path, imported_at)
               VALUES (%s, %s::TEXT, %s) RETURNING id""",
            (file_name, file_path, now)
        )
        doc_id = cur.fetchone()['id']

        # Insert invoice header
        cur.execute(
            """INSERT INTO invoice_headers
                   (supplier_name, supplier_invoice_number, invoice_date,
                    our_po_number, total_amount, document_id, created_at)
               VALUES (%s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT, %s::DOUBLE PRECISION, %s, %s)
               RETURNING id""",
            (
                supplier_name,
                inv_number,
                parsed.get('invoice_date'),
                parsed.get('our_po_number'),
                parsed.get('total_amount'),
                doc_id,
                now,
            )
        )
        inv_id = cur.fetchone()['id']

        _insert_lines(cur, inv_id, parsed.get('lines') or [])

        con.commit()
        print(f'[invoice_db] stored invoice_id={inv_id} inv={inv_number!r} '
              f'({len(parsed.get("lines", []))} line items)')
        return {'id': inv_id, 'supplier_invoice_number': inv_number}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Create (manual entry) ──────────────────────────────────────────────────────

def create_invoice(header: dict, lines: list) -> dict:
    """
    Manually create an invoice (no source PDF — document_id stays NULL).
    Returns {id}.
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        cur.execute(
            """INSERT INTO invoice_headers
                   (supplier_name, supplier_invoice_number, invoice_date,
                    our_po_number, total_amount, document_id, created_at)
               VALUES (%s::TEXT, %s::TEXT, %s::TEXT, %s::TEXT, %s::DOUBLE PRECISION, NULL, %s)
               RETURNING id""",
            (
                header.get('supplier_name') or None,
                header.get('supplier_invoice_number') or None,
                header.get('invoice_date') or None,
                header.get('our_po_number') or None,
                header.get('total_amount') or None,
                now,
            )
        )
        inv_id = cur.fetchone()['id']

        _insert_lines(cur, inv_id, lines or [])
        con.commit()
        print(f'[invoice_db] created invoice_id={inv_id} (manual, '
              f'{len(lines or [])} line items)')
        return {'id': inv_id}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Update ─────────────────────────────────────────────────────────────────────

def update_invoice(inv_id: int, header: dict, lines: list) -> None:
    """Update header fields and replace all line items for an existing invoice."""
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        cur.execute(
            """UPDATE invoice_headers SET
                   supplier_name           = %s::TEXT,
                   supplier_invoice_number = %s::TEXT,
                   invoice_date            = %s::TEXT,
                   our_po_number           = %s::TEXT,
                   total_amount            = %s::DOUBLE PRECISION
               WHERE id = %s""",
            (
                header.get('supplier_name') or None,
                header.get('supplier_invoice_number') or None,
                header.get('invoice_date') or None,
                header.get('our_po_number') or None,
                header.get('total_amount') or None,
                inv_id,
            )
        )
        cur.execute('DELETE FROM invoice_line_items WHERE invoice_id = %s', (inv_id,))
        _insert_lines(cur, inv_id, lines or [])
        con.commit()
        print(f'[invoice_db] updated invoice_id={inv_id} ({len(lines or [])} line items)')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Delete ─────────────────────────────────────────────────────────────────────

def delete_invoice(inv_id: int) -> None:
    """Delete an invoice, its line items, and its linked document record (if any)."""
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            'SELECT document_id FROM invoice_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT', (inv_id,)
        )
        row = cur.fetchone()
        audit.capture(cur, 'invoice_headers', inv_id)
        cur.execute('DELETE FROM invoice_line_items WHERE invoice_id = %s', (inv_id,))
        cur.execute('DELETE FROM invoice_headers    WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',         (inv_id,))
        if row and row['document_id']:
            cur.execute('DELETE FROM invoice_documents WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT', (row['document_id'],))
        con.commit()
        print(f'[invoice_db] deleted invoice_id={inv_id}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Fetch ──────────────────────────────────────────────────────────────────────

def _json_safe_value(v):
    """Convert DB values to JSON-serializable forms; NULL stays None."""
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


def _serialize_invoice_header(inv: dict) -> dict:
    """Ensure header fields are JSON-safe for API responses."""
    out = dict(inv)
    for key in (
        'id',
        'supplier_name',
        'supplier_invoice_number',
        'invoice_date',
        'our_po_number',
        'total_amount',
        'created_at',
        'received_at',
        'source_file',
        'coa_file_name',
        'tds_file_name',
        'supplier_party_name_id',
        'supplier_party_name',
        'supplier_match_status',
        'supplier_match_reason',
        'supplier_match_updated_at',
        'matched_po_id',
        'po_party_name_id',
        'po_party_name',
        'po_match_source',
    ):
        if key in out:
            out[key] = _json_safe_value(out[key])
    lines = out.get('lines') or []
    out['lines'] = [_serialize_invoice_line(ln) for ln in lines]
    return out


def _serialize_invoice_line(line: dict) -> dict:
    out = dict(line)
    for key, val in out.items():
        out[key] = _json_safe_value(val)
    return out


_SUPPLIER_HEADER_COLS = """
                h.supplier_party_name_id,
                h.supplier_match_status,
                h.supplier_match_reason,
                h.supplier_match_updated_at,
                pn.value                    AS supplier_party_name,
"""


def _fetch_all_invoices_rows(cur):
    """Load invoice headers + lines; fall back if supplier columns are missing."""
    base_select = """
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
                h.coa_file_name,
                h.tds_file_name,
                d.file_name               AS source_file,
"""
    line_select = """
                l.id                      AS line_id,
                l.product_no,
                l.description_of_goods,
                l.ci_name,
                l.hsn_sac_code,
                l.batch_no,
                l.no_of_packs,
                l.pack_unit,
                l.total_qty,
                l.uom,
                l.price_per_uom,
                l.amount,
                l.sort_order,
                l.product_name,
                l.quantity,
                l.unit,
                l.rate
            FROM invoice_headers h
            LEFT JOIN invoice_documents  d ON d.id         = h.document_id
"""
    tenant_where = """
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
"""
    order_by = """
            ORDER BY h.id DESC, l.sort_order ASC NULLS LAST, l.id ASC
"""
    try:
        cur.execute(
            base_select + _SUPPLIER_HEADER_COLS + line_select
            + """
            LEFT JOIN inventory_dropdown_values pn
                   ON pn.id = h.supplier_party_name_id AND pn.dropdown_type = 'party_name'
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
"""
            + tenant_where
            + order_by
        )
        return cur.fetchall(), True
    except psycopg.Error as exc:
        print(f'[invoice_db] supplier-aware invoice query failed, retrying legacy: {exc}')
        cur.execute(
            base_select + line_select
            + """
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
"""
            + tenant_where
            + order_by
        )
        return cur.fetchall(), False


def _append_invoice_line(invoices: dict, iid: int, row: dict) -> None:
    if row.get('line_id') is None:
        return
    desc = row.get('description_of_goods') or row.get('product_name')
    qty = row.get('total_qty') if row.get('total_qty') is not None else row.get('quantity')
    uom = row.get('uom') or row.get('unit')
    ppu = row.get('price_per_uom') if row.get('price_per_uom') is not None else row.get('rate')
    invoices[iid]['lines'].append({
        'id':                   row.get('line_id'),
        'sort_order':           row.get('sort_order'),
        'product_no':           row.get('product_no'),
        'description_of_goods': desc,
        'ci_name':              row.get('ci_name'),
        'hsn_sac_code':         row.get('hsn_sac_code'),
        'batch_no':             row.get('batch_no'),
        'no_of_packs':          row.get('no_of_packs'),
        'pack_unit':            row.get('pack_unit'),
        'total_qty':            qty,
        'uom':                  uom,
        'price_per_uom':        ppu,
        'amount':               row.get('amount'),
    })


def _build_invoices_from_rows(rows: list, *, has_supplier_cols: bool) -> list:
    invoices = {}
    order = []
    party_ids = set()

    for row in rows:
        iid = row['invoice_id']
        if iid not in invoices:
            invoices[iid] = {
                'id':                       iid,
                'supplier_name':            row.get('supplier_name'),
                'supplier_invoice_number':  row.get('supplier_invoice_number'),
                'invoice_date':             row.get('invoice_date'),
                'our_po_number':            row.get('our_po_number'),
                'total_amount':             row.get('total_amount'),
                'created_at':               row.get('created_at'),
                'source_file':              row.get('source_file'),
                'coa_file_name':            row.get('coa_file_name'),
                'tds_file_name':            row.get('tds_file_name'),
                'lines':                    [],
            }
            if has_supplier_cols:
                _apply_supplier_header_fields(invoices[iid], row)
            else:
                pid = row.get('supplier_party_name_id')
                if pid is not None:
                    party_ids.add(pid)
                    invoices[iid]['supplier_party_name_id'] = pid
            _attach_received_at(invoices[iid])
            order.append(iid)
        _append_invoice_line(invoices, iid, row)

    return invoices, order, party_ids


def _apply_supplier_header_fields(target: dict, row: dict) -> None:
    target['supplier_party_name_id'] = row.get('supplier_party_name_id')
    target['supplier_match_status'] = row.get('supplier_match_status')
    target['supplier_match_reason'] = row.get('supplier_match_reason')
    target['supplier_match_updated_at'] = row.get('supplier_match_updated_at')
    target['supplier_party_name'] = row.get('supplier_party_name')


def get_all_invoices() -> list:
    """
    Return all stored invoices with their line items (newest first).
    Auto-links obvious unmatched suppliers via exact normalized party-name match.
    """
    try:
        import invoice_supplier_match
        invoice_supplier_match.rematch_unlinked_invoices()
    except Exception as exc:
        print(f'[invoice_db] rematch_unlinked_invoices skipped: {exc}', flush=True)

    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        rows, has_supplier_cols = _fetch_all_invoices_rows(cur)
        invoices, order, party_ids = _build_invoices_from_rows(
            rows, has_supplier_cols=has_supplier_cols
        )
        if party_ids:
            names = _lookup_supplier_party_names(cur, party_ids)
            for iid in order:
                pid = invoices[iid].get('supplier_party_name_id')
                if pid in names:
                    invoices[iid]['supplier_party_name'] = names[pid]
        result = [_serialize_invoice_header(invoices[iid]) for iid in order]
        return result
    finally:
        con.close()


def _lookup_supplier_party_names(cur, party_ids: set) -> dict:
    """Batch-resolve canonical Party Name text for invoice headers."""
    ids = [pid for pid in party_ids if pid is not None]
    if not ids:
        return {}
    try:
        cur.execute(
            """
            SELECT id, value
            FROM inventory_dropdown_values
            WHERE dropdown_type = 'party_name' AND id = ANY(%s)
            """,
            (ids,),
        )
        return {row['id']: row['value'] for row in cur.fetchall()}
    except psycopg.Error as exc:
        print(f'[invoice_db] party name lookup failed: {exc}')
        return {}


def get_invoice_list() -> list:
    """
    Lightweight list for invoice selector — no line items.

        [{"id", "supplier_invoice_number", "supplier_name",
          "invoice_date", "source_file", "total_amount"}, ...]
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute("""
            SELECT
                h.id                     AS id,
                h.supplier_invoice_number,
                h.supplier_name,
                h.invoice_date,
                h.total_amount,
                d.file_name              AS source_file
            FROM invoice_headers h
            LEFT JOIN invoice_documents d ON d.id = h.document_id
             WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
             ORDER BY h.id DESC
        """)
        rows = cur.fetchall()
        return [
            {k: _json_safe_value(v) for k, v in _attach_received_at(dict(r)).items()}
            for r in rows
        ]
    finally:
        con.close()


def get_invoice_by_id(inv_id: int) -> dict | None:
    """
    Full invoice with line items for one invoice, or None if not found.
    Same shape as a single element returned by get_all_invoices().
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        try:
            cur.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
                h.coa_file_name,
                h.tds_file_name,
                d.file_name               AS source_file,
""" + _SUPPLIER_HEADER_COLS + """
                l.id                      AS line_id,
                l.product_no,
                l.description_of_goods,
                l.ci_name,
                l.hsn_sac_code,
                l.batch_no,
                l.no_of_packs,
                l.pack_unit,
                l.total_qty,
                l.uom,
                l.price_per_uom,
                l.amount,
                l.sort_order,
                l.product_name,
                l.quantity,
                l.unit,
                l.rate
            FROM invoice_headers h
            LEFT JOIN invoice_documents  d ON d.id         = h.document_id
            LEFT JOIN inventory_dropdown_values pn
                   ON pn.id = h.supplier_party_name_id AND pn.dropdown_type = 'party_name'
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND h.id = %s
            ORDER BY l.sort_order ASC NULLS LAST, l.id ASC
        """, (inv_id,))
            has_supplier_cols = True
        except psycopg.Error as exc:
            print(f'[invoice_db] supplier-aware invoice detail query failed, retrying legacy: {exc}')
            cur.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
                h.coa_file_name,
                h.tds_file_name,
                d.file_name               AS source_file,
                l.id                      AS line_id,
                l.product_no,
                l.description_of_goods,
                l.ci_name,
                l.hsn_sac_code,
                l.batch_no,
                l.no_of_packs,
                l.pack_unit,
                l.total_qty,
                l.uom,
                l.price_per_uom,
                l.amount,
                l.sort_order,
                l.product_name,
                l.quantity,
                l.unit,
                l.rate
            FROM invoice_headers h
            LEFT JOIN invoice_documents  d ON d.id         = h.document_id
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND h.id = %s
            ORDER BY l.sort_order ASC NULLS LAST, l.id ASC
        """, (inv_id,))
            has_supplier_cols = False
        rows = cur.fetchall()

        if not rows:
            return None

        invoices, order, party_ids = _build_invoices_from_rows(
            rows, has_supplier_cols=has_supplier_cols
        )
        inv = invoices.get(order[0]) if order else None
        if not inv:
            return None
        if party_ids:
            names = _lookup_supplier_party_names(cur, party_ids)
            pid = inv.get('supplier_party_name_id')
            if pid in names:
                inv['supplier_party_name'] = names[pid]
        try:
            import po_fulfillment
            po_fulfillment.enrich_invoices_po_supplier([inv])
        except Exception as exc:
            print(f'[invoice_db] PO supplier enrich failed: {exc}')
        return _serialize_invoice_header(inv)
    finally:
        con.close()


_ATTACHMENT_KINDS = frozenset({'coa', 'tds'})


def set_invoice_attachment(inv_id: int, kind: str, file_name: str) -> dict:
    """
    Store or replace an invoice-level COA/TDS attachment file name.
    Does not parse or process the file — storage reference only.
    """
    kind = (kind or '').strip().lower()
    if kind not in _ATTACHMENT_KINDS:
        raise ValueError('kind must be "coa" or "tds"')
    if not file_name or not str(file_name).strip():
        raise ValueError('file_name is required')
    col = 'coa_file_name' if kind == 'coa' else 'tds_file_name'
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        cur.execute('SELECT id FROM invoice_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT', (inv_id,))
        if not cur.fetchone():
            raise LookupError(f'Invoice {inv_id} not found')
        cur.execute(
            f'UPDATE invoice_headers SET {col} = %s WHERE id = %s',
            (str(file_name).strip(), inv_id),
        )
        con.commit()
        return {'id': inv_id, 'kind': kind, 'file_name': str(file_name).strip()}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def clear_invoice_attachment(inv_id: int, kind: str) -> None:
    """Clear a stale COA/TDS attachment reference (file missing on disk)."""
    kind = (kind or '').strip().lower()
    if kind not in _ATTACHMENT_KINDS:
        raise ValueError('kind must be "coa" or "tds"')
    col = 'coa_file_name' if kind == 'coa' else 'tds_file_name'
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        cur.execute(
            f'UPDATE invoice_headers SET {col} = NULL WHERE id = %s',
            (inv_id,),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def get_invoice_attachment_name(inv_id: int, kind: str) -> str | None:
    """Return stored file name for COA/TDS, or None."""
    kind = (kind or '').strip().lower()
    if kind not in _ATTACHMENT_KINDS:
        raise ValueError('kind must be "coa" or "tds"')
    col = 'coa_file_name' if kind == 'coa' else 'tds_file_name'
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        cur.execute(
            f'SELECT {col} AS file_name FROM invoice_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT',
            (inv_id,),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError(f'Invoice {inv_id} not found')
        name = row.get('file_name')
        return str(name).strip() if name else None
    finally:
        con.close()

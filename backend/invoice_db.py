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
from datetime import datetime, timezone


def _get_conn():
    """Open a psycopg connection to Supabase. Rows are returned as dicts."""
    return psycopg.connect(os.environ['SUPABASE_DB_URL'], row_factory=dict_row)


def _attach_received_at(header: dict) -> dict:
    """Expose immutable ERP receipt time (same as created_at on first insert)."""
    if header is not None and header.get("created_at") is not None:
        header["received_at"] = header["created_at"]
    return header


def migrate_invoice_schema(con=None):
    """Add new columns safely without recreating tables."""
    own_con = con is None
    if own_con:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute('ALTER TABLE invoice_line_items ADD COLUMN IF NOT EXISTS ci_name TEXT')
        for col_ddl in (
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_party_name_id BIGINT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_status TEXT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_reason TEXT",
            "ALTER TABLE invoice_headers ADD COLUMN IF NOT EXISTS supplier_match_updated_at TIMESTAMPTZ",
        ):
            cur.execute(col_ddl)
        if own_con:
            con.commit()
    except Exception:
        if own_con:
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
            'SELECT document_id FROM invoice_headers WHERE id = %s', (inv_id,)
        )
        row = cur.fetchone()
        cur.execute('DELETE FROM invoice_line_items WHERE invoice_id = %s', (inv_id,))
        cur.execute('DELETE FROM invoice_headers    WHERE id = %s',         (inv_id,))
        if row and row['document_id']:
            cur.execute('DELETE FROM invoice_documents WHERE id = %s', (row['document_id'],))
        con.commit()
        print(f'[invoice_db] deleted invoice_id={inv_id}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Fetch ──────────────────────────────────────────────────────────────────────

_SUPPLIER_HEADER_COLS = """
                h.supplier_party_name_id,
                h.supplier_match_status,
                h.supplier_match_reason,
                h.supplier_match_updated_at,
                pn.value                    AS supplier_party_name,
"""


def _apply_supplier_header_fields(target: dict, row: dict) -> None:
    target['supplier_party_name_id'] = row.get('supplier_party_name_id')
    target['supplier_match_status'] = row.get('supplier_match_status')
    target['supplier_match_reason'] = row.get('supplier_match_reason')
    target['supplier_match_updated_at'] = row.get('supplier_match_updated_at')
    target['supplier_party_name'] = row.get('supplier_party_name')


def get_all_invoices() -> list:
    """
    Return all stored invoices with their line items (newest first).

        [
          {
            "id": ..., "supplier_name": ..., "supplier_invoice_number": ...,
            "invoice_date": ..., "our_po_number": ..., "total_amount": ...,
            "created_at": ..., "source_file": ...,   # source_file is null for manual entries
            "lines": [
              {
                "product_no": ..., "description_of_goods": ..., "hsn_sac_code": ...,
                "batch_no": ..., "no_of_packs": ..., "pack_unit": ...,
                "total_qty": ..., "uom": ..., "price_per_uom": ..., "amount": ...
              }, ...
            ]
          }, ...
        ]
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        migrate_invoice_schema(con)
        cur.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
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
            ORDER BY h.id DESC, l.sort_order ASC
        """)
        rows = cur.fetchall()

        invoices = {}
        order    = []

        for row in rows:
            iid = row['invoice_id']
            if iid not in invoices:
                invoices[iid] = {
                    'id':                       iid,
                    'supplier_name':            row['supplier_name'],
                    'supplier_invoice_number':  row['supplier_invoice_number'],
                    'invoice_date':             row['invoice_date'],
                    'our_po_number':            row['our_po_number'],
                    'total_amount':             row['total_amount'],
                    'created_at':               row['created_at'],
                    'source_file':              row['source_file'],
                    'lines':                    [],
                }
                _apply_supplier_header_fields(invoices[iid], row)
                _attach_received_at(invoices[iid])
                order.append(iid)

            if row['line_id'] is not None:
                # Prefer new column names; fall back to legacy columns for old data
                desc = row['description_of_goods'] or row['product_name']
                qty  = row['total_qty'] if row['total_qty'] is not None else row['quantity']
                uom  = row['uom'] or row['unit']
                ppu  = row['price_per_uom'] if row['price_per_uom'] is not None else row['rate']
                invoices[iid]['lines'].append({
                    'product_no':           row['product_no'],
                    'description_of_goods': desc,
                    'ci_name':              row['ci_name'],
                    'hsn_sac_code':         row['hsn_sac_code'],
                    'batch_no':             row['batch_no'],
                    'no_of_packs':          row['no_of_packs'],
                    'pack_unit':            row['pack_unit'],
                    'total_qty':            qty,
                    'uom':                  uom,
                    'price_per_uom':        ppu,
                    'amount':               row['amount'],
                })

        result = [_attach_received_at(invoices[iid]) for iid in order]
        try:
            import po_fulfillment
            po_fulfillment.enrich_invoices_po_supplier(result)
        except Exception as exc:
            print(f'[invoice_db] PO supplier enrich failed: {exc}')
        return result
    finally:
        con.close()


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
            ORDER BY h.id DESC
        """)
        rows = cur.fetchall()
        return [_attach_received_at(dict(r)) for r in rows]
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
        cur.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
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
            WHERE h.id = %s
            ORDER BY l.sort_order ASC
        """, (inv_id,))
        rows = cur.fetchall()

        if not rows:
            return None

        inv = None
        for row in rows:
            if inv is None:
                inv = {
                    'id':                       row['invoice_id'],
                    'supplier_name':            row['supplier_name'],
                    'supplier_invoice_number':  row['supplier_invoice_number'],
                    'invoice_date':             row['invoice_date'],
                    'our_po_number':            row['our_po_number'],
                    'total_amount':             row['total_amount'],
                    'created_at':               row['created_at'],
                    'source_file':              row['source_file'],
                    'lines':                    [],
                }
                _apply_supplier_header_fields(inv, row)
                _attach_received_at(inv)
            if row['line_id'] is not None:
                desc = row['description_of_goods'] or row['product_name']
                qty  = row['total_qty'] if row['total_qty'] is not None else row['quantity']
                uom  = row['uom'] or row['unit']
                ppu  = row['price_per_uom'] if row['price_per_uom'] is not None else row['rate']
                inv['lines'].append({
                    'id':                   row['line_id'],
                    'sort_order':           row['sort_order'],
                    'product_no':           row['product_no'],
                    'description_of_goods': desc,
                    'ci_name':              row['ci_name'],
                    'hsn_sac_code':         row['hsn_sac_code'],
                    'batch_no':             row['batch_no'],
                    'no_of_packs':          row['no_of_packs'],
                    'pack_unit':            row['pack_unit'],
                    'total_qty':            qty,
                    'uom':                  uom,
                    'price_per_uom':        ppu,
                    'amount':               row['amount'],
                })
        if inv:
            try:
                import po_fulfillment
                po_fulfillment.enrich_invoices_po_supplier([inv])
            except Exception as exc:
                print(f'[invoice_db] PO supplier enrich failed: {exc}')
        return inv
    finally:
        con.close()

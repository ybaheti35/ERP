"""
invoice_db.py
=============
Database logic for Incoming Invoices.

Tables
------
  invoice_documents  — one row per source PDF (file name + import timestamp + path)
  invoice_headers    — one row per invoice
  invoice_line_items — one row per line item, linked to invoice_headers

Line item columns (current schema)
-----------------------------------
  product_no, description_of_goods, hsn_sac_code, batch_no,
  no_of_packs, pack_unit, total_qty, uom, price_per_uom, amount
  + legacy: product_name, quantity, unit, rate  (kept for backward compat)

Public API
----------
  ensure_invoice_tables(con)                          → None  (idempotent; call on startup)
  store_invoice(parsed, file_name, file_path)         → dict  {id, supplier_invoice_number}
  create_invoice(header, lines)                       → dict  {id}
  update_invoice(inv_id, header, lines)               → None
  delete_invoice(inv_id)                              → None
  get_all_invoices()                                  → list
"""

import os
import sqlite3
from datetime import datetime, timezone

DIR     = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(DIR, 'satyam_erp.db')


# ── Schema ─────────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS invoice_documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name   TEXT    NOT NULL,
    file_path   TEXT,
    imported_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS invoice_headers (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_name            TEXT,
    supplier_invoice_number  TEXT,
    invoice_date             TEXT,
    our_po_number            TEXT,
    total_amount             REAL,
    document_id              INTEGER REFERENCES invoice_documents(id),
    created_at               TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS invoice_line_items (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id           INTEGER NOT NULL REFERENCES invoice_headers(id),
    product_no           TEXT,
    description_of_goods TEXT,
    hsn_sac_code         TEXT,
    batch_no             TEXT,
    no_of_packs          REAL,
    pack_unit            TEXT,
    total_qty            REAL,
    uom                  TEXT,
    price_per_uom        REAL,
    amount               REAL,
    sort_order           INTEGER,
    product_name         TEXT,
    quantity             REAL,
    unit                 TEXT,
    rate                 REAL
);
"""

# Columns added after initial release — added via ALTER TABLE for existing installs
_NEW_LINE_ITEM_COLS = [
    ('product_no',           'TEXT'),
    ('description_of_goods', 'TEXT'),
    ('hsn_sac_code',         'TEXT'),
    ('batch_no',             'TEXT'),
    ('no_of_packs',          'REAL'),
    ('pack_unit',            'TEXT'),
    ('total_qty',            'REAL'),
    ('uom',                  'TEXT'),
    ('price_per_uom',        'REAL'),
]


def _migrate(con):
    """Add new columns to existing tables. Safe to call multiple times."""
    for col, typ in _NEW_LINE_ITEM_COLS:
        try:
            con.execute(f'ALTER TABLE invoice_line_items ADD COLUMN {col} {typ}')
        except sqlite3.OperationalError:
            pass  # column already exists


def ensure_invoice_tables(con=None):
    """Create invoice tables if they don't exist. Accepts an existing connection or opens one."""
    _own = con is None
    if _own:
        con = sqlite3.connect(DB_PATH)
    try:
        con.executescript(_DDL)
        _migrate(con)
        if _own:
            con.commit()
    finally:
        if _own:
            con.close()


# ── Line item helpers ──────────────────────────────────────────────────────────

def _insert_lines(con, inv_id: int, lines: list):
    for i, line in enumerate(lines or []):
        con.execute(
            """INSERT INTO invoice_line_items
                   (invoice_id, product_no, description_of_goods, hsn_sac_code,
                    batch_no, no_of_packs, pack_unit, total_qty, uom,
                    price_per_uom, amount, sort_order,
                    product_name, quantity, unit, rate)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                inv_id,
                line.get('product_no'),
                line.get('description_of_goods'),
                line.get('hsn_sac_code'),
                line.get('batch_no'),
                line.get('no_of_packs'),
                line.get('pack_unit'),
                line.get('total_qty'),
                line.get('uom'),
                line.get('price_per_uom'),
                line.get('amount'),
                i,
                # legacy compat columns mirror the primary ones
                line.get('description_of_goods') or line.get('product_name'),
                line.get('total_qty') if line.get('total_qty') is not None else line.get('quantity'),
                line.get('uom') or line.get('unit'),
                line.get('price_per_uom') if line.get('price_per_uom') is not None else line.get('rate'),
            )
        )


# ── Store (upload flow) ────────────────────────────────────────────────────────

def store_invoice(parsed: dict, file_name: str, file_path: str = None) -> dict:
    """
    Persist one parsed invoice dict (from invoice_parser.parse_invoice_pdf()).
    Creates an invoice_documents record linked to the uploaded PDF.

    Returns:
        {id, supplier_invoice_number}
    Raises:
        ValueError if the same supplier_invoice_number already exists for the same supplier.
    """
    con = sqlite3.connect(DB_PATH)
    try:
        ensure_invoice_tables(con)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        supplier_name = parsed.get('supplier_name')
        inv_number    = parsed.get('supplier_invoice_number')

        # Duplicate check: same invoice number + same supplier
        if inv_number:
            row = con.execute(
                """SELECT id FROM invoice_headers
                   WHERE supplier_invoice_number = ?
                     AND (supplier_name = ? OR (supplier_name IS NULL AND ? IS NULL))""",
                (inv_number, supplier_name, supplier_name)
            ).fetchone()
            if row:
                raise ValueError(
                    f'Invoice {inv_number!r} from {supplier_name!r} already exists'
                )

        # Insert document record
        doc_id = con.execute(
            'INSERT INTO invoice_documents (file_name, file_path, imported_at) VALUES (?, ?, ?)',
            (file_name, file_path, now)
        ).lastrowid

        # Insert invoice header
        inv_id = con.execute(
            """INSERT INTO invoice_headers
                   (supplier_name, supplier_invoice_number, invoice_date,
                    our_po_number, total_amount, document_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                supplier_name,
                inv_number,
                parsed.get('invoice_date'),
                parsed.get('our_po_number'),
                parsed.get('total_amount'),
                doc_id,
                now,
            )
        ).lastrowid

        _insert_lines(con, inv_id, parsed.get('lines') or [])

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
    con = sqlite3.connect(DB_PATH)
    try:
        ensure_invoice_tables(con)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        inv_id = con.execute(
            """INSERT INTO invoice_headers
                   (supplier_name, supplier_invoice_number, invoice_date,
                    our_po_number, total_amount, document_id, created_at)
               VALUES (?, ?, ?, ?, ?, NULL, ?)""",
            (
                header.get('supplier_name') or None,
                header.get('supplier_invoice_number') or None,
                header.get('invoice_date') or None,
                header.get('our_po_number') or None,
                header.get('total_amount') or None,
                now,
            )
        ).lastrowid

        _insert_lines(con, inv_id, lines or [])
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
    con = sqlite3.connect(DB_PATH)
    try:
        ensure_invoice_tables(con)
        con.execute(
            """UPDATE invoice_headers SET
                   supplier_name           = ?,
                   supplier_invoice_number = ?,
                   invoice_date            = ?,
                   our_po_number           = ?,
                   total_amount            = ?
               WHERE id = ?""",
            (
                header.get('supplier_name') or None,
                header.get('supplier_invoice_number') or None,
                header.get('invoice_date') or None,
                header.get('our_po_number') or None,
                header.get('total_amount') or None,
                inv_id,
            )
        )
        con.execute('DELETE FROM invoice_line_items WHERE invoice_id = ?', (inv_id,))
        _insert_lines(con, inv_id, lines or [])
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
    con = sqlite3.connect(DB_PATH)
    try:
        ensure_invoice_tables(con)
        row = con.execute(
            'SELECT document_id FROM invoice_headers WHERE id = ?', (inv_id,)
        ).fetchone()
        con.execute('DELETE FROM invoice_line_items WHERE invoice_id = ?', (inv_id,))
        con.execute('DELETE FROM invoice_headers WHERE id = ?', (inv_id,))
        if row and row[0]:
            con.execute('DELETE FROM invoice_documents WHERE id = ?', (row[0],))
        con.commit()
        print(f'[invoice_db] deleted invoice_id={inv_id}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ── Fetch ──────────────────────────────────────────────────────────────────────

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
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
                d.file_name               AS source_file,
                l.id                      AS line_id,
                l.product_no,
                l.description_of_goods,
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
            LEFT JOIN invoice_documents  d ON d.id        = h.document_id
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
            ORDER BY h.id DESC, l.sort_order ASC
        """).fetchall()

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
                    'hsn_sac_code':         row['hsn_sac_code'],
                    'batch_no':             row['batch_no'],
                    'no_of_packs':          row['no_of_packs'],
                    'pack_unit':            row['pack_unit'],
                    'total_qty':            qty,
                    'uom':                  uom,
                    'price_per_uom':        ppu,
                    'amount':               row['amount'],
                })

        return [invoices[iid] for iid in order]
    finally:
        con.close()


def get_invoice_list() -> list:
    """
    Lightweight list for invoice selector — no line items.

        [{"id", "supplier_invoice_number", "supplier_name",
          "invoice_date", "source_file", "total_amount"}, ...]
    """
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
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
        """).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def get_invoice_by_id(inv_id: int) -> dict | None:
    """
    Full invoice with line items for one invoice, or None if not found.
    Same shape as a single element returned by get_all_invoices().
    """
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT
                h.id                      AS invoice_id,
                h.supplier_name,
                h.supplier_invoice_number,
                h.invoice_date,
                h.our_po_number,
                h.total_amount,
                h.created_at,
                d.file_name               AS source_file,
                l.id                      AS line_id,
                l.product_no,
                l.description_of_goods,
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
            LEFT JOIN invoice_documents  d ON d.id        = h.document_id
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
            WHERE h.id = ?
            ORDER BY l.sort_order ASC
        """, (inv_id,)).fetchall()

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
            if row['line_id'] is not None:
                desc = row['description_of_goods'] or row['product_name']
                qty  = row['total_qty'] if row['total_qty'] is not None else row['quantity']
                uom  = row['uom'] or row['unit']
                ppu  = row['price_per_uom'] if row['price_per_uom'] is not None else row['rate']
                inv['lines'].append({
                    'id':                   row['line_id'],
                    'product_no':           row['product_no'],
                    'description_of_goods': desc,
                    'hsn_sac_code':         row['hsn_sac_code'],
                    'batch_no':             row['batch_no'],
                    'no_of_packs':          row['no_of_packs'],
                    'pack_unit':            row['pack_unit'],
                    'total_qty':            qty,
                    'uom':                  uom,
                    'price_per_uom':        ppu,
                    'amount':               row['amount'],
                })
        return inv
    finally:
        con.close()

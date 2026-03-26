"""
po_db.py
========
Database logic for Purchase Orders.

Tables
------
  po_documents  — one row per source PDF (tracks file name + import timestamp)
  po_headers    — one row per PO (voucher_no UNIQUE)
  po_line_items — one row per line item, linked to po_headers

Public API
----------
  ensure_po_tables(con)       → None          (idempotent; call on startup)
  store_pos(pos: list) -> dict                 (parse results → DB; returns summary)
"""

import os
import sqlite3
from datetime import datetime, timezone

DIR     = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(DIR, 'satyam_erp.db')


# ── Schema ─────────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS po_documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name   TEXT    NOT NULL,
    imported_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS po_headers (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_no       TEXT    NOT NULL UNIQUE,
    supplier_name    TEXT,
    po_date          TEXT,
    terms_of_payment TEXT,
    document_id      INTEGER REFERENCES po_documents(id),
    created_at       TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS po_line_items (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id                INTEGER NOT NULL REFERENCES po_headers(id),
    description_of_goods TEXT,
    quantity             REAL,
    unit                 TEXT,
    rate                 REAL,
    amount               REAL,
    sort_order           INTEGER
);
"""


def ensure_po_tables(con=None):
    """Create PO tables if they don't exist. Accepts an existing connection or opens one."""
    _own = con is None
    if _own:
        con = sqlite3.connect(DB_PATH)
    try:
        con.executescript(_DDL)
        if _own:
            con.commit()
    finally:
        if _own:
            con.close()


# ── Store ──────────────────────────────────────────────────────────────────────

def store_pos(pos: list) -> dict:
    """
    Persist a list of parsed PO dicts (from po_service.get_sample_po_data()).

    Returns:
        {
          "stored":     [voucher_no, ...],   # newly inserted
          "duplicates": [voucher_no, ...],   # already existed — skipped
          "errors":     [message, ...],      # parse errors or missing voucher
        }
    """
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    stored = []
    duplicates = []
    errors = []
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    try:
        ensure_po_tables(con)

        for po in pos:
            source = po.get('source_file', 'unknown')

            # Parse error from po_service
            if po.get('error'):
                errors.append(f"{source}: {po['error']}")
                continue

            voucher_no = po.get('voucher_no')
            if not voucher_no:
                errors.append(f"{source}: voucher number not found")
                continue

            # Duplicate check
            existing = con.execute(
                "SELECT id FROM po_headers WHERE voucher_no = ?", (voucher_no,)
            ).fetchone()
            if existing:
                duplicates.append(voucher_no)
                print(f'[po_db] duplicate — skipping {voucher_no}')
                continue

            # Insert document record
            doc_cur = con.execute(
                "INSERT INTO po_documents (file_name, imported_at) VALUES (?, ?)",
                (source, now)
            )
            doc_id = doc_cur.lastrowid

            # Insert PO header
            hdr_cur = con.execute(
                """INSERT INTO po_headers
                       (voucher_no, supplier_name, po_date, terms_of_payment, document_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    voucher_no,
                    po.get('supplier_name'),
                    po.get('po_date'),
                    po.get('terms_of_payment'),
                    doc_id,
                    now,
                )
            )
            po_id = hdr_cur.lastrowid

            # Insert line items
            for i, line in enumerate(po.get('lines', [])):
                con.execute(
                    """INSERT INTO po_line_items
                           (po_id, description_of_goods, quantity, unit, rate, amount, sort_order)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        po_id,
                        line.get('description_of_goods'),
                        line.get('quantity'),
                        line.get('unit'),
                        line.get('rate'),
                        line.get('amount'),
                        i,
                    )
                )

            print(f'[po_db] stored {voucher_no} ({len(po.get("lines", []))} line items)')
            stored.append(voucher_no)

        con.commit()
    except Exception as exc:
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
            "terms_of_payment": ..., "source_file": ...,
            "lines": [{"description_of_goods": ..., "quantity": ..., "unit": ...,
                        "rate": ..., "amount": ...}, ...]
          },
          ...
        ]
    """
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT
                h.id            AS po_id,
                h.voucher_no,
                h.supplier_name,
                h.po_date,
                h.terms_of_payment,
                d.file_name     AS source_file,
                l.description_of_goods,
                l.quantity,
                l.unit,
                l.rate,
                l.amount,
                l.sort_order
            FROM po_headers h
            JOIN  po_documents  d ON d.id    = h.document_id
            LEFT JOIN po_line_items l ON l.po_id = h.id
            ORDER BY h.id ASC, l.sort_order ASC
        """).fetchall()

        pos = {}          # keyed by po_id to preserve insertion order
        order = []        # tracks insertion sequence

        for row in rows:
            pid = row['po_id']
            if pid not in pos:
                pos[pid] = {
                    'id':               pid,
                    'voucher_no':       row['voucher_no'],
                    'supplier_name':    row['supplier_name'],
                    'po_date':          row['po_date'],
                    'terms_of_payment': row['terms_of_payment'],
                    'source_file':      row['source_file'],
                    'lines':            [],
                }
                order.append(pid)
            if row['description_of_goods'] is not None:
                pos[pid]['lines'].append({
                    'description_of_goods': row['description_of_goods'],
                    'quantity':             row['quantity'],
                    'unit':                 row['unit'],
                    'rate':                 row['rate'],
                    'amount':               row['amount'],
                })

        return [pos[pid] for pid in order]
    finally:
        con.close()


# ── Create / Update / Delete ────────────────────────────────────────────────────

def create_po(data: dict) -> dict:
    """
    Manually create a new PO. data: {voucher_no, supplier_name, po_date, terms_of_payment, lines}.
    Returns {id, voucher_no}.
    Raises ValueError on duplicate or missing voucher_no.
    """
    voucher_no = (data.get('voucher_no') or '').strip()
    if not voucher_no:
        raise ValueError('voucher_no is required')

    con = sqlite3.connect(DB_PATH)
    try:
        ensure_po_tables(con)

        if con.execute('SELECT id FROM po_headers WHERE voucher_no=?', (voucher_no,)).fetchone():
            raise ValueError(f'Voucher {voucher_no} already exists')

        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        doc_id = con.execute(
            'INSERT INTO po_documents (file_name, imported_at) VALUES (?, ?)',
            ('manual', now)
        ).lastrowid

        po_id = con.execute(
            """INSERT INTO po_headers
                   (voucher_no, supplier_name, po_date, terms_of_payment, document_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (voucher_no, data.get('supplier_name'), data.get('po_date'),
             data.get('terms_of_payment'), doc_id, now)
        ).lastrowid

        for i, line in enumerate(data.get('lines') or []):
            con.execute(
                """INSERT INTO po_line_items
                       (po_id, description_of_goods, quantity, unit, rate, amount, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (po_id, line.get('description_of_goods'),
                 line.get('quantity'), line.get('unit', 'kgs'),
                 line.get('rate'), line.get('amount'), i)
            )

        con.commit()
        print(f'[po_db] created {voucher_no} (po_id={po_id})')
        return {'id': po_id, 'voucher_no': voucher_no}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def update_po(po_id: int, data: dict) -> None:
    """
    Update PO header and replace all line items.
    Raises ValueError if PO not found or voucher_no conflicts.
    """
    voucher_no = (data.get('voucher_no') or '').strip()
    if not voucher_no:
        raise ValueError('voucher_no is required')

    con = sqlite3.connect(DB_PATH)
    try:
        if not con.execute('SELECT id FROM po_headers WHERE id=?', (po_id,)).fetchone():
            raise ValueError(f'PO {po_id} not found')

        conflict = con.execute(
            'SELECT id FROM po_headers WHERE voucher_no=? AND id!=?', (voucher_no, po_id)
        ).fetchone()
        if conflict:
            raise ValueError(f'Voucher {voucher_no} belongs to another PO')

        con.execute(
            """UPDATE po_headers
               SET voucher_no=?, supplier_name=?, po_date=?, terms_of_payment=?
               WHERE id=?""",
            (voucher_no, data.get('supplier_name'), data.get('po_date'),
             data.get('terms_of_payment'), po_id)
        )

        con.execute('DELETE FROM po_line_items WHERE po_id=?', (po_id,))
        for i, line in enumerate(data.get('lines') or []):
            con.execute(
                """INSERT INTO po_line_items
                       (po_id, description_of_goods, quantity, unit, rate, amount, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (po_id, line.get('description_of_goods'),
                 line.get('quantity'), line.get('unit', 'kgs'),
                 line.get('rate'), line.get('amount'), i)
            )

        con.commit()
        print(f'[po_db] updated po_id={po_id} → {voucher_no}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_po(po_id: int) -> None:
    """
    Delete a PO and cascade to its line items and source document.
    Raises ValueError if PO not found.
    """
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute('SELECT document_id FROM po_headers WHERE id=?', (po_id,)).fetchone()
        if not row:
            raise ValueError(f'PO {po_id} not found')
        doc_id = row[0]

        con.execute('DELETE FROM po_line_items WHERE po_id=?', (po_id,))
        con.execute('DELETE FROM po_headers    WHERE id=?',    (po_id,))
        if doc_id:
            con.execute('DELETE FROM po_documents WHERE id=?', (doc_id,))

        con.commit()
        print(f'[po_db] deleted po_id={po_id}')
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

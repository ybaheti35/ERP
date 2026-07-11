"""
po_fulfillment.py
=================
Matching logic for comparing stored Purchase Orders against Incoming Invoices
to compute PO fulfillment (ordered vs delivered vs remaining quantities).

Matching priority
-----------------
1. Exact PO number match
   If invoice_headers.our_po_number matches a stored po_headers.voucher_no,
   every invoice line for that invoice is attributed to that PO.

2. Supplier + product similarity fallback
   If the invoice has no our_po_number (or it doesn't match), find candidate
   POs for the same supplier and match lines by product description similarity.

3. Unmatched
   Invoice lines that couldn't be attributed to any PO.

Public API
----------
  compute_fulfillment() -> dict
"""

import os
import re
import psycopg
from psycopg.rows import dict_row
from difflib import SequenceMatcher


def _get_conn():
    """Open a psycopg connection to Supabase. Rows are returned as dicts."""
    return psycopg.connect(os.environ['SUPABASE_DB_URL'], row_factory=dict_row)

# Minimum description similarity (0–1) to count as a product match
SIMILARITY_THRESHOLD = 0.50


# ── Helpers ────────────────────────────────────────────────────────────────────

def _norm_desc(s: str) -> str:
    """Normalise a product description for comparison."""
    if not s:
        return ''
    s = s.upper().strip()
    s = re.sub(r'[/\-_,.()]+', ' ', s)
    s = re.sub(r'\s+', ' ', s)
    return s


def _norm_supplier(s: str) -> str:
    if not s:
        return ''
    s = s.upper().strip()
    # strip common suffixes that differ between PO and invoice
    for suffix in (' PVT LTD', ' PVT. LTD.', ' LTD', ' LTD.', ' INC', ' CO.', ' CO'):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return re.sub(r'\s+', ' ', s)


def _similarity(a: str, b: str) -> float:
    """Return SequenceMatcher ratio on normalised strings."""
    na, nb = _norm_desc(a), _norm_desc(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


# ── Main computation ───────────────────────────────────────────────────────────

def compute_fulfillment() -> dict:
    """
    Compute PO fulfillment status.

    Returns:
        {
          "po_fulfillment": [
            {
              "po_id", "voucher_no", "supplier_name", "po_date",
              "lines": [
                {
                  "description_of_goods", "ordered_qty", "unit",
                  "delivered_qty", "remaining_qty",
                  "match_source",          # label for the whole line
                  "matched_invoices": [
                    {"invoice_number", "invoice_date", "qty", "match_source", "similarity"}
                  ]
                }, ...
              ]
            }, ...
          ],
          "unmatched_invoice_lines": [
            {
              "inv_id", "supplier_invoice_number", "invoice_date", "supplier_name",
              "our_po_number", "description_of_goods", "total_qty", "uom", "match_source"
            }, ...
          ],
          "summary": {
            "total_pos", "total_po_lines",
            "total_matched_po_lines", "total_unmatched_invoice_lines"
          }
        }
    """
    con = _get_conn()
    try:
        return _run(con)
    finally:
        con.close()


def _run(con) -> dict:
    cur = con.cursor()

    # ── Load POs ──────────────────────────────────────────────────────────────
    cur.execute("""
        SELECT
            h.id            AS po_id,
            h.voucher_no,
            h.supplier_name,
            h.supplier_party_name_id,
            h.po_date,
            l.id            AS line_id,
            l.description_of_goods,
            l.ci_name,
            l.quantity,
            l.unit,
            l.sort_order
        FROM po_headers h
        LEFT JOIN po_line_items l ON l.po_id = h.id
        ORDER BY h.id ASC, l.sort_order ASC
    """)
    po_rows = cur.fetchall()

    pos      = {}   # po_id  -> po dict
    po_order = []   # insertion sequence

    for row in po_rows:
        pid = row['po_id']
        if pid not in pos:
            pos[pid] = {
                'po_id':        pid,
                'voucher_no':   row['voucher_no'],
                'supplier_name': row['supplier_name'],
                'supplier_party_name_id': row.get('supplier_party_name_id'),
                'po_date':      row['po_date'],
                'lines':        [],
            }
            po_order.append(pid)
        if row['line_id'] is not None:
            pos[pid]['lines'].append({
                'line_id':              row['line_id'],
                'description_of_goods': row['description_of_goods'],
                'ci_name':              row['ci_name'],
                'quantity':             row['quantity'],
                'unit':                 row['unit'],
                '_deliveries':          [],   # matched invoice line refs
            })

    # Exact PO number index: UPPER(voucher_no) -> po_id
    voucher_index = {
        (po['voucher_no'] or '').strip().upper(): pid
        for pid, po in pos.items()
        if po['voucher_no']
    }

    # Supplier index: normalised supplier -> [po_id, ...]
    supplier_index = {}
    for pid, po in pos.items():
        sn = _norm_supplier(po['supplier_name'])
        if sn:
            supplier_index.setdefault(sn, []).append(pid)

    # ── Load invoices ─────────────────────────────────────────────────────────
    cur.execute("""
        SELECT
            h.id                                                    AS inv_id,
            h.supplier_invoice_number,
            h.invoice_date,
            h.supplier_name,
            h.our_po_number,
            l.id                                                    AS inv_line_id,
            COALESCE(l.description_of_goods, l.product_name)       AS description_of_goods,
            COALESCE(l.total_qty, l.quantity)                       AS total_qty,
            COALESCE(l.uom, l.unit)                                 AS uom
        FROM invoice_headers h
        LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
        ORDER BY h.id ASC, l.sort_order ASC
    """)
    inv_rows = cur.fetchall()

    invs      = {}
    inv_order = []

    for row in inv_rows:
        iid = row['inv_id']
        if iid not in invs:
            invs[iid] = {
                'inv_id':                  iid,
                'supplier_invoice_number': row['supplier_invoice_number'],
                'invoice_date':            row['invoice_date'],
                'supplier_name':           row['supplier_name'],
                'our_po_number':           row['our_po_number'],
                'lines':                   [],
            }
            inv_order.append(iid)
        if row['inv_line_id'] is not None:
            invs[iid]['lines'].append({
                'inv_line_id':          row['inv_line_id'],
                'description_of_goods': row['description_of_goods'],
                'total_qty':            row['total_qty'],
                'uom':                  row['uom'],
                '_matched':             False,
                '_match_source':        'Unmatched',
            })

    # ── Match invoices to POs ─────────────────────────────────────────────────
    for iid in inv_order:
        inv = invs[iid]

        # Step 1: exact PO number match
        po_number    = (inv['our_po_number'] or '').strip().upper()
        matched_po_id    = None
        match_source_pfx = None

        if po_number and po_number in voucher_index:
            matched_po_id    = voucher_index[po_number]
            match_source_pfx = 'Exact PO match'
        else:
            # Step 2: supplier + product similarity fallback
            inv_supplier = _norm_supplier(inv['supplier_name'])
            if inv_supplier and inv_supplier in supplier_index:
                candidates = supplier_index[inv_supplier]
                best_po    = None
                best_score = 0.0

                for cand_pid in candidates:
                    cand_po = pos[cand_pid]
                    score   = 0.0
                    for inv_line in inv['lines']:
                        for po_line in cand_po['lines']:
                            s = _similarity(
                                inv_line['description_of_goods'],
                                po_line['description_of_goods']
                            )
                            if s >= SIMILARITY_THRESHOLD:
                                score += s
                    if score > best_score:
                        best_score = score
                        best_po    = cand_pid

                if best_po is not None and best_score > 0:
                    matched_po_id    = best_po
                    match_source_pfx = 'Supplier+product inferred'

        if matched_po_id is None:
            # All lines stay unmatched
            continue

        # Match each invoice line to the best PO line in that PO
        target_po = pos[matched_po_id]

        for inv_line in inv['lines']:
            best_po_line = None
            best_sim     = 0.0

            for po_line in target_po['lines']:
                s = _similarity(
                    inv_line['description_of_goods'],
                    po_line['description_of_goods']
                )
                if s > best_sim:
                    best_sim     = s
                    best_po_line = po_line

            if best_po_line is not None and best_sim >= SIMILARITY_THRESHOLD:
                qty = inv_line['total_qty'] or 0.0
                best_po_line['_deliveries'].append({
                    'invoice_number': inv['supplier_invoice_number'],
                    'invoice_date':   inv['invoice_date'],
                    'qty':            float(qty),
                    'match_source':   match_source_pfx,
                    'similarity':     round(best_sim, 2),
                })
                inv_line['_matched']      = True
                inv_line['_match_source'] = match_source_pfx
            # else: line stays unmatched even though invoice header was matched

    # ── Build output ──────────────────────────────────────────────────────────
    po_fulfillment       = []
    total_po_lines       = 0
    total_matched_lines  = 0

    for pid in po_order:
        po           = pos[pid]
        result_lines = []

        for line in po['lines']:
            total_po_lines += 1
            deliveries    = line['_deliveries']
            delivered_qty = sum(d['qty'] for d in deliveries)
            ordered_qty   = float(line['quantity'] or 0.0)
            remaining_qty = ordered_qty - delivered_qty

            if deliveries:
                total_matched_lines += 1
                line_source = deliveries[0]['match_source']
            else:
                line_source = 'Unmatched'

            result_lines.append({
                'description_of_goods': line['description_of_goods'],
                'ordered_qty':          ordered_qty,
                'unit':                 line['unit'],
                'delivered_qty':        round(delivered_qty, 3),
                'remaining_qty':        round(remaining_qty, 3),
                'match_source':         line_source,
                'matched_invoices':     deliveries,
            })

        po_fulfillment.append({
            'po_id':         po['po_id'],
            'voucher_no':    po['voucher_no'],
            'supplier_name': po['supplier_name'],
            'po_date':       po['po_date'],
            'lines':         result_lines,
        })

    # Unmatched invoice lines
    unmatched_invoice_lines = []
    for iid in inv_order:
        inv = invs[iid]
        for inv_line in inv['lines']:
            if not inv_line['_matched']:
                unmatched_invoice_lines.append({
                    'inv_id':                  inv['inv_id'],
                    'supplier_invoice_number': inv['supplier_invoice_number'],
                    'invoice_date':            inv['invoice_date'],
                    'supplier_name':           inv['supplier_name'],
                    'our_po_number':           inv['our_po_number'],
                    'description_of_goods':    inv_line['description_of_goods'],
                    'total_qty':               inv_line['total_qty'],
                    'uom':                     inv_line['uom'],
                    'match_source':            inv_line['_match_source'],
                })

    return {
        'po_fulfillment':          po_fulfillment,
        'unmatched_invoice_lines': unmatched_invoice_lines,
        'summary': {
            'total_pos':                     len(po_order),
            'total_po_lines':                total_po_lines,
            'total_matched_po_lines':        total_matched_lines,
            'total_unmatched_invoice_lines': len(unmatched_invoice_lines),
        },
    }


def _load_po_index(cur):
    """Load all PO headers/lines and build lookup indexes."""
    cur.execute("""
        SELECT
            h.id            AS po_id,
            h.voucher_no,
            h.supplier_name,
            h.supplier_party_name_id,
            h.po_date,
            l.id            AS line_id,
            l.description_of_goods,
            l.ci_name,
            l.quantity,
            l.unit,
            l.sort_order
        FROM po_headers h
        LEFT JOIN po_line_items l ON l.po_id = h.id
        ORDER BY h.id ASC, l.sort_order ASC
    """)
    po_rows = cur.fetchall()

    pos = {}
    for row in po_rows:
        pid = row['po_id']
        if pid not in pos:
            pos[pid] = {
                'po_id':         pid,
                'voucher_no':    row['voucher_no'],
                'supplier_name': row['supplier_name'],
                'supplier_party_name_id': row.get('supplier_party_name_id'),
                'po_date':       row['po_date'],
                'lines':         [],
            }
        if row['line_id'] is not None:
            pos[pid]['lines'].append({
                'line_id':              row['line_id'],
                'description_of_goods': row['description_of_goods'],
                'ci_name':              row['ci_name'],
                'quantity':             row['quantity'],
                'unit':                 row['unit'],
            })

    voucher_index = {
        (po['voucher_no'] or '').strip().upper(): pid
        for pid, po in pos.items()
        if po['voucher_no']
    }

    supplier_index = {}
    for pid, po in pos.items():
        sn = _norm_supplier(po['supplier_name'])
        if sn:
            supplier_index.setdefault(sn, []).append(pid)

    return pos, voucher_index, supplier_index


def _resolve_invoice_po_id(inv: dict, voucher_index: dict, supplier_index: dict, pos: dict):
    """Same PO header matching as compute_fulfillment. Returns (po_id, match_source) or (None, None)."""
    po_number = (inv.get('our_po_number') or '').strip().upper()
    if po_number and po_number in voucher_index:
        return voucher_index[po_number], 'Exact PO match'

    inv_supplier = _norm_supplier(inv.get('supplier_name'))
    if inv_supplier and inv_supplier in supplier_index:
        candidates = supplier_index[inv_supplier]
        best_po = None
        best_score = 0.0
        for cand_pid in candidates:
            cand_po = pos[cand_pid]
            score = 0.0
            for inv_line in inv.get('lines') or []:
                for po_line in cand_po['lines']:
                    s = _similarity(
                        inv_line.get('description_of_goods'),
                        po_line.get('description_of_goods'),
                    )
                    if s >= SIMILARITY_THRESHOLD:
                        score += s
            if score > best_score:
                best_score = score
                best_po = cand_pid
        if best_po is not None and best_score > 0:
            return best_po, 'Supplier+product inferred'

    return None, None


def _best_po_line_for_invoice_line(inv_line: dict, po_lines: list):
    """Match one invoice line to the best PO line (same logic as compute_fulfillment)."""
    best_po_line = None
    best_sim = 0.0
    for po_line in po_lines:
        s = _similarity(
            inv_line.get('description_of_goods'),
            po_line.get('description_of_goods'),
        )
        if s > best_sim:
            best_sim = s
            best_po_line = po_line
    if best_po_line is not None and best_sim >= SIMILARITY_THRESHOLD:
        return best_po_line, best_sim
    return None, best_sim


def get_invoice_po_line_matches(invoice_id: int) -> dict:
    """
    Map invoice_line_id -> PO line match metadata for IMS In suggestion sync.

    Uses the same PO / line matching rules as compute_fulfillment().
    """
    con = _get_conn()
    cur = con.cursor()
    try:
        pos, voucher_index, supplier_index = _load_po_index(cur)

        cur.execute("""
            SELECT
                h.id                                              AS inv_id,
                h.supplier_invoice_number,
                h.invoice_date,
                h.supplier_name,
                h.our_po_number,
                l.id                                              AS inv_line_id,
                COALESCE(l.description_of_goods, l.product_name) AS description_of_goods,
                COALESCE(l.total_qty, l.quantity)                 AS total_qty,
                COALESCE(l.uom, l.unit)                           AS uom
            FROM invoice_headers h
            LEFT JOIN invoice_line_items l ON l.invoice_id = h.id
            WHERE h.id = %s
            ORDER BY l.sort_order ASC, l.id ASC
        """, (invoice_id,))
        rows = cur.fetchall()
        if not rows:
            return {}

        inv = {
            'inv_id':                  invoice_id,
            'supplier_invoice_number': rows[0]['supplier_invoice_number'],
            'invoice_date':            rows[0]['invoice_date'],
            'supplier_name':           rows[0]['supplier_name'],
            'our_po_number':           rows[0]['our_po_number'],
            'lines':                   [],
        }
        for row in rows:
            if row['inv_line_id'] is not None:
                inv['lines'].append({
                    'inv_line_id':          row['inv_line_id'],
                    'description_of_goods': row['description_of_goods'],
                    'total_qty':            row['total_qty'],
                    'uom':                  row['uom'],
                })

        results = {}
        for inv_line in inv['lines']:
            lid = inv_line['inv_line_id']
            results[lid] = {
                'matched_po_id':      None,
                'matched_po_line_id': None,
                'po_ci_name':         None,
                'match_status':       'unmatched',
                'match_reason':       'No matched PO',
                'po_match_source':    None,
            }

        matched_po_id, match_source = _resolve_invoice_po_id(
            inv, voucher_index, supplier_index, pos
        )
        if matched_po_id is None:
            return results

        target_po = pos.get(matched_po_id)
        if not target_po:
            return results

        for inv_line in inv['lines']:
            lid = inv_line['inv_line_id']
            entry = results[lid]
            entry['matched_po_id'] = matched_po_id
            entry['po_match_source'] = match_source

            po_line, sim = _best_po_line_for_invoice_line(inv_line, target_po['lines'])
            if po_line is None:
                entry['match_reason'] = 'PO line not matched'
                continue

            entry['matched_po_line_id'] = po_line['line_id']
            ci_raw = (po_line.get('ci_name') or '').strip()
            entry['po_ci_name'] = ci_raw or None
            if not ci_raw:
                entry['match_reason'] = 'CI Name missing in PO'
            else:
                entry['match_reason'] = None

        return results
    finally:
        con.close()


def get_invoice_matched_po(invoice_id: int) -> dict:
    """Return matched PO header supplier info for an invoice, or matched_po_id=None."""
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, supplier_name, our_po_number
            FROM invoice_headers WHERE id = %s
            """,
            (invoice_id,),
        )
        inv_row = cur.fetchone()
        if not inv_row:
            return {"matched_po_id": None}

        cur.execute(
            """
            SELECT
                l.id AS inv_line_id,
                COALESCE(l.description_of_goods, l.product_name) AS description_of_goods,
                COALESCE(l.total_qty, l.quantity) AS total_qty
            FROM invoice_line_items l
            WHERE l.invoice_id = %s
            ORDER BY l.sort_order ASC, l.id ASC
            """,
            (invoice_id,),
        )
        line_rows = cur.fetchall()

        inv = {
            "our_po_number": inv_row["our_po_number"],
            "supplier_name": inv_row["supplier_name"],
            "lines": [
                {
                    "description_of_goods": r["description_of_goods"],
                    "total_qty": r["total_qty"],
                }
                for r in line_rows
            ],
        }

        pos, voucher_index, supplier_index = _load_po_index(cur)
        matched_po_id, match_source = _resolve_invoice_po_id(
            inv, voucher_index, supplier_index, pos
        )
        if not matched_po_id:
            return {"matched_po_id": None}

        po = pos.get(matched_po_id) or {}
        cur.execute(
            """
            SELECT supplier_party_name_id, supplier_name
            FROM po_headers WHERE id = %s
            """,
            (matched_po_id,),
        )
        po_hdr = cur.fetchone() or {}
        return {
            "matched_po_id": matched_po_id,
            "voucher_no": po.get("voucher_no"),
            "supplier_party_name_id": po_hdr.get("supplier_party_name_id")
            or po.get("supplier_party_name_id"),
            "supplier_name": po_hdr.get("supplier_name") or po.get("supplier_name"),
            "match_source": match_source,
        }
    finally:
        con.close()


def enrich_invoices_po_supplier(invoices: list) -> None:
    """Attach matched PO supplier fields to invoice dicts (in place)."""
    if not invoices:
        return
    con = _get_conn()
    cur = con.cursor()
    try:
        pos, voucher_index, supplier_index = _load_po_index(cur)
        for inv in invoices:
            inv_id = inv.get("id")
            if not inv_id:
                continue
            cur.execute(
                """
                SELECT
                    l.id AS inv_line_id,
                    COALESCE(l.description_of_goods, l.product_name) AS description_of_goods,
                    COALESCE(l.total_qty, l.quantity) AS total_qty
                FROM invoice_line_items l
                WHERE l.invoice_id = %s
                ORDER BY l.sort_order ASC, l.id ASC
                """,
                (inv_id,),
            )
            line_rows = cur.fetchall()
            inv_dict = {
                "our_po_number": inv.get("our_po_number"),
                "supplier_name": inv.get("supplier_name"),
                "lines": [
                    {
                        "description_of_goods": r["description_of_goods"],
                        "total_qty": r["total_qty"],
                    }
                    for r in line_rows
                ],
            }
            matched_po_id, match_source = _resolve_invoice_po_id(
                inv_dict, voucher_index, supplier_index, pos
            )
            if not matched_po_id:
                inv["matched_po_id"] = None
                inv["po_party_name_id"] = None
                inv["po_party_name"] = None
                inv["po_match_source"] = None
                continue
            po = pos.get(matched_po_id) or {}
            cur.execute(
                """
                SELECT supplier_party_name_id, supplier_name
                FROM po_headers WHERE id = %s
                """,
                (matched_po_id,),
            )
            po_hdr = cur.fetchone() or {}
            inv["matched_po_id"] = matched_po_id
            inv["po_party_name_id"] = (
                po_hdr.get("supplier_party_name_id") or po.get("supplier_party_name_id")
            )
            inv["po_party_name"] = po_hdr.get("supplier_name") or po.get("supplier_name")
            inv["po_match_source"] = match_source
    finally:
        con.close()


def enrich_invoices_po_supplier(invoices: list) -> None:
    """Attach matched PO supplier fields to invoice dicts (in place)."""
    if not invoices:
        return
    con = _get_conn()
    cur = con.cursor()
    try:
        pos, voucher_index, supplier_index = _load_po_index(cur)
        for inv in invoices:
            inv_id = inv.get("id")
            if not inv_id:
                continue
            cur.execute(
                """
                SELECT
                    l.id AS inv_line_id,
                    COALESCE(l.description_of_goods, l.product_name) AS description_of_goods,
                    COALESCE(l.total_qty, l.quantity) AS total_qty
                FROM invoice_line_items l
                WHERE l.invoice_id = %s
                ORDER BY l.sort_order ASC, l.id ASC
                """,
                (inv_id,),
            )
            line_rows = cur.fetchall()
            inv_dict = {
                "our_po_number": inv.get("our_po_number"),
                "supplier_name": inv.get("supplier_name"),
                "lines": [
                    {
                        "description_of_goods": r["description_of_goods"],
                        "total_qty": r["total_qty"],
                    }
                    for r in line_rows
                ],
            }
            matched_po_id, match_source = _resolve_invoice_po_id(
                inv_dict, voucher_index, supplier_index, pos
            )
            if not matched_po_id:
                inv["matched_po_id"] = None
                inv["po_party_name_id"] = None
                inv["po_party_name"] = None
                inv["po_match_source"] = None
                continue
            po = pos.get(matched_po_id) or {}
            cur.execute(
                """
                SELECT supplier_party_name_id, supplier_name
                FROM po_headers WHERE id = %s
                """,
                (matched_po_id,),
            )
            po_hdr = cur.fetchone() or {}
            inv["matched_po_id"] = matched_po_id
            inv["po_party_name_id"] = (
                po_hdr.get("supplier_party_name_id") or po.get("supplier_party_name_id")
            )
            inv["po_party_name"] = po_hdr.get("supplier_name") or po.get("supplier_name")
            inv["po_match_source"] = match_source
    finally:
        con.close()

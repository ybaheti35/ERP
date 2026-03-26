"""
zone_placement.py — Grade-to-zone mapping, grade lookup, placement persistence.

Grade → Zone assignment (edit GRADE_ZONE_MAP to change):
  A  Polymer Bay          Polymer
  B  Colorants            Pigment, Carbon
  C  Minerals             Calcium, TALC
  D  Bulk Fillers         Filler
  E  Chemicals            Chemical, Oil
  F  Compounding          Master Batch, Additives
  G  Packaging            PP Woven Fabric/Bags
  H  Maintenance          MAINTAINACE
"""

import os
import re
import sqlite3
from datetime import datetime
from difflib import SequenceMatcher

DIR     = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(DIR, 'satyam_erp.db')

SIMILARITY_THRESHOLD = 0.45

# ── Grade → Zone ──────────────────────────────────────────────────────────────
# Single source of truth.  Keys must match grade values in inventory_stock.
GRADE_ZONE_MAP: dict = {
    'Polymer':              'A',
    'Pigment':              'B',
    'Carbon':               'B',
    'Calcium':              'C',
    'TALC':                 'C',
    'Filler':               'D',
    'Chemical':             'E',
    'Oil':                  'E',
    'Master Batch':         'F',
    'Additives':            'F',
    'PP Woven Fabric/Bags': 'G',
    'MAINTAINACE':          'H',
}

# ── Zone display info ─────────────────────────────────────────────────────────
ZONE_INFO: dict = {
    'A': {'name': 'Polymer Bay',  'color': '#1a65f0', 'grades': ['Polymer']},
    'B': {'name': 'Colorants',    'color': '#7c3aed', 'grades': ['Pigment', 'Carbon']},
    'C': {'name': 'Minerals',     'color': '#0891b2', 'grades': ['Calcium', 'TALC']},
    'D': {'name': 'Bulk Fillers', 'color': '#059669', 'grades': ['Filler']},
    'E': {'name': 'Chemicals',    'color': '#d97706', 'grades': ['Chemical', 'Oil']},
    'F': {'name': 'Compounding',  'color': '#db2777', 'grades': ['Master Batch', 'Additives']},
    'G': {'name': 'Packaging',    'color': '#0e7490', 'grades': ['PP Woven Fabric/Bags']},
    'H': {'name': 'Maintenance',  'color': '#64748b', 'grades': ['MAINTAINACE']},
}


def _norm(s: str) -> str:
    if not s:
        return ''
    s = s.upper().strip()
    s = re.sub(r'[/\-_,.()]+', ' ', s)
    return re.sub(r'\s+', ' ', s)


# ── DB setup ──────────────────────────────────────────────────────────────────

def ensure_zone_tables() -> None:
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS zone_placements (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id       INTEGER NOT NULL,
            line_id          INTEGER NOT NULL,
            pallet_batch_id  TEXT    NOT NULL,
            product_name     TEXT,
            invoice_number   TEXT,
            po_number        TEXT,
            grade            TEXT,
            recommended_zone TEXT,
            confirmed_zone   TEXT    NOT NULL,
            placement_status TEXT    NOT NULL DEFAULT 'confirmed',
            placed_at        TEXT    NOT NULL,
            UNIQUE(invoice_id, line_id)
        )
    """)
    # Add bags_per_pallet column if not yet present (idempotent migration)
    try:
        con.execute("ALTER TABLE zone_placements ADD COLUMN bags_per_pallet REAL")
    except Exception:
        pass  # column already exists

    con.execute("""
        CREATE TABLE IF NOT EXISTS pallet_records (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            pallet_id       TEXT    NOT NULL UNIQUE,
            invoice_id      INTEGER NOT NULL,
            line_id         INTEGER NOT NULL,
            pallet_seq      INTEGER NOT NULL,
            is_leftover     INTEGER NOT NULL DEFAULT 0,
            bags            REAL,
            total_qty       REAL,
            uom             TEXT,
            product_name    TEXT,
            invoice_number  TEXT,
            po_number       TEXT,
            grade           TEXT,
            confirmed_zone  TEXT,
            placed_at       TEXT,
            created_at      TEXT    NOT NULL,
            total_pallets   INTEGER,
            qty_per_bag     REAL,
            bags_per_pallet REAL,
            pallet_status   TEXT    NOT NULL DEFAULT 'created'
        )
    """)
    # Idempotent migrations for pallet_records columns added after initial creation
    for _col, _ddl in [
        ('total_pallets',   'ALTER TABLE pallet_records ADD COLUMN total_pallets   INTEGER'),
        ('qty_per_bag',     'ALTER TABLE pallet_records ADD COLUMN qty_per_bag     REAL'),
        ('bags_per_pallet', 'ALTER TABLE pallet_records ADD COLUMN bags_per_pallet REAL'),
        ('pallet_status',   "ALTER TABLE pallet_records ADD COLUMN pallet_status   TEXT NOT NULL DEFAULT 'created'"),
    ]:
        try:
            con.execute(_ddl)
        except Exception:
            pass
    con.commit()
    con.close()


# ── Grade lookup ──────────────────────────────────────────────────────────────

def lookup_grade(product_name: str) -> tuple:
    """
    Return (grade, match_type).
    match_type is 'exact', 'fuzzy', or 'none'.
    Searches the latest IMS import in inventory_stock.
    """
    if not product_name:
        return None, 'none'

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        # Exact (case-insensitive) match
        row = con.execute(
            """SELECT grade FROM inventory_stock
               WHERE UPPER(TRIM(product)) = ?
               AND import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims')
               LIMIT 1""",
            (product_name.upper().strip(),)
        ).fetchone()
        if row and row['grade']:
            return row['grade'], 'exact'

        # Fuzzy fallback
        rows = con.execute(
            """SELECT product, grade FROM inventory_stock
               WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims')"""
        ).fetchall()

        best_score, best_grade = 0.0, None
        na = _norm(product_name)
        for r in rows:
            score = SequenceMatcher(None, na, _norm(r['product'])).ratio()
            if score > best_score:
                best_score, best_grade = score, r['grade']

        if best_score >= SIMILARITY_THRESHOLD and best_grade:
            return best_grade, 'fuzzy'
        return None, 'none'
    finally:
        con.close()


def recommend_zone(grade) -> str:
    """Map a grade string to a zone letter. Returns None if unknown."""
    if not grade:
        return None
    return GRADE_ZONE_MAP.get(grade) or GRADE_ZONE_MAP.get(grade.strip())


# ── API data functions ─────────────────────────────────────────────────────────

def get_pallet_items() -> list:
    """All invoice line items with zone placement status and saved pallet counts."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT
                h.id                       AS invoice_id,
                l.id                       AS line_id,
                h.supplier_invoice_number  AS invoice_number,
                h.supplier_name,
                h.invoice_date,
                h.our_po_number            AS po_number,
                COALESCE(l.description_of_goods, l.product_name) AS product_name,
                COALESCE(l.total_qty, l.quantity)                AS total_qty,
                l.no_of_packs,
                l.uom,
                l.pack_unit,
                zp.pallet_batch_id,
                zp.grade,
                zp.recommended_zone,
                zp.confirmed_zone,
                zp.placement_status,
                zp.placed_at,
                pc.pallet_count,
                pc.placed_count
            FROM invoice_headers h
            JOIN invoice_line_items l ON l.invoice_id = h.id
            LEFT JOIN zone_placements zp
                ON zp.invoice_id = h.id AND zp.line_id = l.id
            LEFT JOIN (
                SELECT invoice_id, line_id,
                       COUNT(*) AS pallet_count,
                       COUNT(CASE WHEN pallet_status = 'placed' THEN 1 END) AS placed_count
                FROM pallet_records
                GROUP BY invoice_id, line_id
            ) pc ON pc.invoice_id = h.id AND pc.line_id = l.id
            ORDER BY h.id DESC, COALESCE(l.sort_order, l.id)
        """).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def get_zone_counts() -> dict:
    """Confirmed placement counts per zone."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT confirmed_zone, COUNT(*) AS cnt
            FROM zone_placements
            WHERE placement_status = 'confirmed'
            GROUP BY confirmed_zone
        """).fetchall()
        return {r['confirmed_zone']: r['cnt'] for r in rows}
    finally:
        con.close()


def get_recommendation(invoice_id: int, line_id: int) -> dict:
    """Look up a line item's product, find its grade, return zone recommendation."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            """SELECT COALESCE(l.description_of_goods, l.product_name) AS product_name
               FROM invoice_line_items l
               WHERE l.id = ? AND l.invoice_id = ?""",
            (line_id, invoice_id)
        ).fetchone()
    finally:
        con.close()

    if not row:
        return {'product_name': None, 'grade': None,
                'recommended_zone': None, 'match_type': 'none'}

    product_name       = row['product_name']
    grade, match_type  = lookup_grade(product_name)
    zone               = recommend_zone(grade)

    return {
        'product_name':     product_name,
        'grade':            grade,
        'recommended_zone': zone,
        'match_type':       match_type,
    }


def save_pallets_for_invoice(invoice_id: int, invoice_number: str,
                             po_number: str, lines: list) -> dict:
    """
    Create individual pallet rows from palletization page.
    Each entry in `lines` must have: line_id, bags_per_pallet, no_of_packs,
    total_qty, uom, product_name.
    Existing rows for a line are replaced (idempotent resave).
    """
    now      = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    date_str = datetime.utcnow().strftime('%Y%m%d')

    total_saved = 0
    summary     = []

    con = sqlite3.connect(DB_PATH)
    try:
        for ld in lines:
            line_id      = ld.get('line_id')
            bpp          = ld.get('bags_per_pallet')
            no_of_packs  = float(ld.get('no_of_packs') or 0)
            total_qty    = float(ld.get('total_qty')   or 0)
            uom          = ld.get('uom') or ''
            product_name = ld.get('product_name')

            if not line_id or not bpp:
                continue
            bpp = float(bpp)
            if bpp <= 0 or no_of_packs <= 0:
                continue

            qty_per_bag   = (total_qty / no_of_packs) if no_of_packs > 0 else 0
            full_pallets  = int(no_of_packs // bpp)
            leftover_bags = no_of_packs % bpp
            total_pallets = full_pallets + (1 if leftover_bags > 0 else 0)

            # Detect if pallets were previously saved (for summary messaging)
            prev_count = con.execute(
                "SELECT COUNT(*) FROM pallet_records WHERE invoice_id=? AND line_id=?",
                (invoice_id, line_id)
            ).fetchone()[0]

            # Carry over confirmed_zone if zone placement already exists for this line
            zp_row = con.execute(
                "SELECT confirmed_zone FROM zone_placements WHERE invoice_id=? AND line_id=?",
                (invoice_id, line_id)
            ).fetchone()
            confirmed_zone = zp_row[0] if zp_row else None
            pallet_status  = 'placed' if confirmed_zone else 'created'
            placed_at      = now if confirmed_zone else None

            # Replace existing rows for this line
            con.execute(
                "DELETE FROM pallet_records WHERE invoice_id=? AND line_id=?",
                (invoice_id, line_id)
            )

            line_saved = 0
            for seq in range(1, full_pallets + 1):
                pid = f'PLT-{date_str}-{invoice_id}-{line_id}-{seq:03d}'
                qty = round(bpp * qty_per_bag, 4) if qty_per_bag else None
                con.execute("""
                    INSERT INTO pallet_records
                        (pallet_id, invoice_id, line_id, pallet_seq, is_leftover,
                         bags, total_qty, uom, product_name, invoice_number, po_number,
                         grade, confirmed_zone, placed_at, created_at,
                         total_pallets, qty_per_bag, bags_per_pallet, pallet_status)
                    VALUES (?,?,?,?,0, ?,?,?,?,?,?, NULL,?,?,?,?,?,?,?)
                """, (pid, invoice_id, line_id, seq,
                      bpp, qty, uom, product_name, invoice_number, po_number,
                      confirmed_zone, placed_at, now,
                      total_pallets, qty_per_bag or None, bpp, pallet_status))
                line_saved += 1

            if leftover_bags > 0:
                seq = full_pallets + 1
                pid = f'PLT-{date_str}-{invoice_id}-{line_id}-{seq:03d}L'
                qty = round(leftover_bags * qty_per_bag, 4) if qty_per_bag else None
                con.execute("""
                    INSERT INTO pallet_records
                        (pallet_id, invoice_id, line_id, pallet_seq, is_leftover,
                         bags, total_qty, uom, product_name, invoice_number, po_number,
                         grade, confirmed_zone, placed_at, created_at,
                         total_pallets, qty_per_bag, bags_per_pallet, pallet_status)
                    VALUES (?,?,?,?,1, ?,?,?,?,?,?, NULL,?,?,?,?,?,?,?)
                """, (pid, invoice_id, line_id, seq,
                      leftover_bags, qty, uom, product_name, invoice_number, po_number,
                      confirmed_zone, placed_at, now,
                      total_pallets, qty_per_bag or None, bpp, pallet_status))
                line_saved += 1

            total_saved += line_saved
            summary.append({
                'line_id':       line_id,
                'product_name':  product_name,
                'total_pallets': total_pallets,
                'full_pallets':  full_pallets,
                'leftover_bags': leftover_bags,
                'replaced':      prev_count > 0,
            })

        con.commit()
        return {'ok': True, 'pallets_saved': total_saved,
                'lines_processed': len(summary), 'summary': summary}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def get_saved_pallets_for_invoice(invoice_id: int) -> dict:
    """Return saved pallet rows for an invoice, grouped by line_id."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT pallet_id, line_id, pallet_seq, is_leftover,
                   bags, total_qty, qty_per_bag, uom, product_name,
                   bags_per_pallet, total_pallets, pallet_status,
                   confirmed_zone, placed_at, created_at
            FROM pallet_records
            WHERE invoice_id = ?
            ORDER BY line_id, pallet_seq
        """, (invoice_id,)).fetchall()

        by_line = {}
        for r in rows:
            lid = r['line_id']
            if lid not in by_line:
                by_line[lid] = []
            by_line[lid].append(dict(r))

        return {'invoice_id': invoice_id, 'by_line': by_line,
                'total_pallets': len(rows)}
    finally:
        con.close()


def confirm_placement(invoice_id: int, line_id: int, confirmed_zone: str,
                      product_name, invoice_number, po_number,
                      grade, recommended_zone) -> dict:
    """Confirm zone assignment for a line item. Updates pallet_records if they exist."""
    now             = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    date_str        = datetime.utcnow().strftime('%Y%m%d')
    pallet_batch_id = f'PLT-{date_str}-{invoice_id}-{line_id}'

    con = sqlite3.connect(DB_PATH)
    try:
        con.execute("""
            INSERT INTO zone_placements
                (invoice_id, line_id, pallet_batch_id, product_name,
                 invoice_number, po_number, grade, recommended_zone,
                 confirmed_zone, placement_status, placed_at)
            VALUES (?,?,?,?,?,?,?,?,?,'confirmed',?)
            ON CONFLICT(invoice_id, line_id) DO UPDATE SET
                confirmed_zone   = excluded.confirmed_zone,
                grade            = excluded.grade,
                recommended_zone = excluded.recommended_zone,
                product_name     = excluded.product_name,
                invoice_number   = excluded.invoice_number,
                po_number        = excluded.po_number,
                placed_at        = excluded.placed_at,
                pallet_batch_id  = excluded.pallet_batch_id,
                placement_status = 'confirmed'
        """, (invoice_id, line_id, pallet_batch_id, product_name,
              invoice_number, po_number, grade, recommended_zone,
              confirmed_zone, now))

        # Mark any saved pallet rows for this line as placed in the confirmed zone
        con.execute("""
            UPDATE pallet_records
               SET confirmed_zone = ?, pallet_status = 'placed', placed_at = ?
             WHERE invoice_id = ? AND line_id = ?
        """, (confirmed_zone, now, invoice_id, line_id))

        con.commit()
        return {'ok': True, 'pallet_batch_id': pallet_batch_id,
                'confirmed_zone': confirmed_zone}
    finally:
        con.close()


def get_pallet_counts() -> dict:
    """Physical pallet count per zone from pallet_records."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""
            SELECT confirmed_zone, COUNT(*) AS cnt
            FROM pallet_records
            GROUP BY confirmed_zone
        """).fetchall()
        return {r['confirmed_zone']: r['cnt'] for r in rows}
    finally:
        con.close()


def get_zone_contents(zone: str) -> dict:
    """All pallet records for a zone, plus any placed items without pallet records."""
    zone = zone.upper().strip()
    con  = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        # Individual pallet rows (created when BPP was provided)
        pallets = con.execute("""
            SELECT pallet_id, pallet_seq, is_leftover,
                   bags, total_qty, uom,
                   product_name, invoice_number, po_number,
                   grade, placed_at
            FROM pallet_records
            WHERE confirmed_zone = ?
            ORDER BY invoice_id, line_id, pallet_seq
        """, (zone,)).fetchall()

        # Line items placed in zone but without pallet records (BPP not entered)
        untracked = con.execute("""
            SELECT zp.invoice_id, zp.line_id,
                   zp.pallet_batch_id, zp.product_name, zp.invoice_number,
                   zp.po_number, zp.grade, zp.placed_at,
                   COALESCE(il.no_of_packs, 0)           AS no_of_packs,
                   COALESCE(il.total_qty, il.quantity, 0) AS total_qty,
                   COALESCE(il.uom, il.unit, '')          AS uom
            FROM zone_placements zp
            JOIN invoice_line_items il
                ON il.id = zp.line_id AND il.invoice_id = zp.invoice_id
            WHERE zp.confirmed_zone = ?
              AND NOT EXISTS (
                  SELECT 1 FROM pallet_records pr
                  WHERE pr.invoice_id = zp.invoice_id AND pr.line_id = zp.line_id
              )
            ORDER BY zp.placed_at
        """, (zone,)).fetchall()

        return {
            'zone':            zone,
            'pallet_records':  [dict(r) for r in pallets],
            'untracked_items': [dict(r) for r in untracked],
            'total_pallets':   len(pallets),
        }
    finally:
        con.close()


def delete_pallet(pallet_id: str) -> dict:
    """Delete a single pallet record. If this is the last pallet for the line,
    also removes the linked zone_placements row so zone counts stay accurate."""
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT invoice_id, line_id, confirmed_zone FROM pallet_records WHERE pallet_id = ?",
            (pallet_id,)
        ).fetchone()
        if not row:
            return {'ok': False, 'error': 'Pallet not found'}
        invoice_id, line_id, zone = row[0], row[1], row[2]
        con.execute("DELETE FROM pallet_records WHERE pallet_id = ?", (pallet_id,))
        # If no pallets remain for this line, remove the zone placement row too
        remaining = con.execute(
            "SELECT COUNT(*) FROM pallet_records WHERE invoice_id=? AND line_id=?",
            (invoice_id, line_id)
        ).fetchone()[0]
        if remaining == 0:
            con.execute(
                "DELETE FROM zone_placements WHERE invoice_id=? AND line_id=?",
                (invoice_id, line_id)
            )
        con.commit()
        return {'ok': True, 'deleted': pallet_id,
                'invoice_id': invoice_id, 'line_id': line_id, 'zone': zone}
    except Exception as e:
        con.rollback()
        return {'ok': False, 'error': str(e)}
    finally:
        con.close()


def delete_zone_placement(invoice_id: int, line_id: int) -> dict:
    """Delete a legacy zone placement row (line item placed in zone without pallet records)."""
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT confirmed_zone FROM zone_placements WHERE invoice_id=? AND line_id=?",
            (invoice_id, line_id)
        ).fetchone()
        if not row:
            return {'ok': False, 'error': 'Placement not found'}
        # Safety: only delete if no pallet_records exist for this line
        has_pallets = con.execute(
            "SELECT COUNT(*) FROM pallet_records WHERE invoice_id=? AND line_id=?",
            (invoice_id, line_id)
        ).fetchone()[0]
        if has_pallets:
            return {'ok': False, 'error': 'Line has pallet records — delete individual pallets instead'}
        con.execute(
            "DELETE FROM zone_placements WHERE invoice_id=? AND line_id=?",
            (invoice_id, line_id)
        )
        con.commit()
        return {'ok': True, 'deleted': True, 'invoice_id': invoice_id,
                'line_id': line_id, 'zone': row[0]}
    except Exception as e:
        con.rollback()
        return {'ok': False, 'error': str(e)}
    finally:
        con.close()


def move_pallet(pallet_id: str, new_zone: str) -> dict:
    """Reassign a pallet to a different zone."""
    now      = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    new_zone = new_zone.upper().strip()
    con      = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT confirmed_zone FROM pallet_records WHERE pallet_id = ?",
            (pallet_id,)
        ).fetchone()
        if not row:
            return {'ok': False, 'error': 'Pallet not found'}
        old_zone = row[0]
        con.execute(
            "UPDATE pallet_records SET confirmed_zone=?, placed_at=?, pallet_status='placed' WHERE pallet_id=?",
            (new_zone, now, pallet_id)
        )
        con.commit()
        return {'ok': True, 'pallet_id': pallet_id, 'old_zone': old_zone, 'new_zone': new_zone}
    except Exception as e:
        con.rollback()
        return {'ok': False, 'error': str(e)}
    finally:
        con.close()


def get_all_pallets(status: str = None, zone: str = None) -> list:
    """Return all pallet records with optional status/zone filters."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        conditions, params = [], []
        if status and status != 'all':
            conditions.append("pallet_status = ?");  params.append(status)
        if zone and zone != 'all':
            conditions.append("confirmed_zone = ?"); params.append(zone.upper())
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        rows = con.execute(f"""
            SELECT pallet_id, invoice_id, line_id, pallet_seq, is_leftover,
                   bags, total_qty, qty_per_bag, uom, product_name,
                   invoice_number, po_number, confirmed_zone,
                   pallet_status, placed_at, created_at, total_pallets, bags_per_pallet
            FROM pallet_records
            {where}
            ORDER BY created_at DESC, invoice_id, line_id, pallet_seq
        """, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def get_config() -> dict:
    """Zone config for frontend bootstrap."""
    return {
        'grade_zone_map': GRADE_ZONE_MAP,
        'zone_info':      ZONE_INFO,
        'zone_counts':    get_zone_counts(),
        'pallet_counts':  get_pallet_counts(),
    }

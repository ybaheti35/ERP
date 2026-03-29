"""
Satyam Polyplast ERP — Database Setup & CSV Import
====================================================
Source of truth for IMS:  Grade_Wise_Stock.csv
No Excel file. No other worksheets. No cross-file lookups.

Run:
    python satyam_erp_setup.py

Re-running is safe — it adds a new import_run record without dropping existing data.
"""

import os
import csv
import sqlite3

BASE_DIR             = os.path.dirname(os.path.abspath(__file__))
DB_PATH              = os.path.join(BASE_DIR, 'satyam_erp.db')
CSV_PATH             = os.path.join(BASE_DIR, 'Grade_Wise_Stock.csv')
MASTER_CSV_PATH      = os.path.join(BASE_DIR, 'Master.csv')
IN_CSV_PATH          = os.path.join(BASE_DIR, 'In.csv')
OUT_CSV_PATH         = os.path.join(BASE_DIR, 'Out.csv')
INVENTORY_CSV_PATH   = os.path.join(BASE_DIR, 'Inventory.csv')
DROPDOWN_CSV_PATH    = os.path.join(BASE_DIR, 'Dropdown.csv')
RM_CSV_PATH          = os.path.join(BASE_DIR, 'RM.csv')

# ── Helpers ──────────────────────────────────────────────────────────────────

def clean_num(raw):
    """Strip ₹ symbol, commas, whitespace and convert to float. Returns None if blank."""
    if raw is None:
        return None
    s = str(raw).replace('₹', '').replace(',', '').strip()
    if not s or s in ('-', '—', 'N/A'):
        return None
    try:
        return float(s)
    except ValueError:
        return None

def norm_status(raw):
    """Normalize status string to lowercase canonical value."""
    if not raw or not raw.strip():
        return None
    v = raw.strip().lower()
    if v == 'active':
        return 'active'
    if v == 'slow':
        return 'slow'
    if v == 'dead':
        return 'dead'
    return None

# ── Schema ────────────────────────────────────────────────────────────────────

SCHEMA = """
-- Tracks every CSV import: which file, which module, when, how many rows.
-- Future modules (exports, sales, etc.) add their own import_run records here.
CREATE TABLE IF NOT EXISTS import_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT    NOT NULL,
    module      TEXT    NOT NULL,
    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_count   INTEGER,
    status      TEXT    DEFAULT 'success'
);

-- IMS: individual stock records imported from Grade_Wise_Stock.csv.
-- Future IMS sub-pages can add their own import_run_id and filter by it.
CREATE TABLE IF NOT EXISTS inventory_stock (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    grade              TEXT,
    product            TEXT    NOT NULL,
    qty_unit           TEXT,
    total_available    REAL,
    price_per_kg       REAL,
    rm_cost            REAL,
    last_stock_update  TEXT,
    status             TEXT,
    import_run_id      INTEGER REFERENCES import_runs(id)
);

-- IMS Out: outbound stock transactions imported from Out.csv.
-- Columns: product_name (B), sku_code (C), dispatch_qty (D), handover_to (E),
--          indent_no (F), output_product (G), date (I).
-- is_valid_master: 1 if product_name matches item_name in inventory_master, else 0.
-- source_row: 1-based CSV row position; NULL for manually added UI rows.
CREATE TABLE IF NOT EXISTS inventory_out (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    product_name     TEXT,
    sku_code         TEXT,
    dispatch_qty     REAL,
    handover_to      TEXT,
    indent_no        TEXT,
    output_product   TEXT,
    date             TEXT,
    is_valid_master  INTEGER DEFAULT 0,
    source_row       INTEGER,
    import_run_id    INTEGER REFERENCES import_runs(id)
);

-- IMS In: inbound stock transactions imported from In.csv.
-- Columns: product_name (B), product (C), qty (D), party_name (E),
--          invoice_number (F), inc_date (G), received_date (H).
-- is_valid_master: 1 if product_name matches a sku_code in inventory_master, else 0.
CREATE TABLE IF NOT EXISTS inventory_in (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    product_name     TEXT,
    product          TEXT,
    qty              REAL,
    party_name       TEXT,
    invoice_number   TEXT,
    inc_date         TEXT,
    received_date    TEXT,
    is_valid_master  INTEGER DEFAULT 0,
    import_run_id    INTEGER REFERENCES import_runs(id)
);

-- IMS Inventory: opening stock per item, sourced from Inventory.csv column K only.
-- item_name must match inventory_master.item_name.
-- total_available is computed at query time: opening_stock + total_in - total_out.
CREATE TABLE IF NOT EXISTS inventory_opening_stock (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    item_name     TEXT    NOT NULL UNIQUE,
    opening_stock REAL    NOT NULL DEFAULT 0
);

-- IMS Master: item registry imported from Master.csv.
-- Columns: sku_code (A), item_name (B), category (C), qty_unit (K), grade (L).
CREATE TABLE IF NOT EXISTS inventory_master (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_code      TEXT,
    item_name     TEXT    NOT NULL,
    category      TEXT,
    qty_unit      TEXT,
    grade         TEXT,
    import_run_id INTEGER REFERENCES import_runs(id)
);

-- IMS: dropdown reference lists (Handover Details + Grades) from Dropdown.csv.
-- Each row is one value; dropdown_type is 'handover_detail' or 'grade'.
CREATE TABLE IF NOT EXISTS inventory_dropdown_values (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    dropdown_type   TEXT    NOT NULL,
    value           TEXT    NOT NULL,
    import_run_id   INTEGER REFERENCES import_runs(id)
);

-- IMS RM: raw-material stock imported from RM.csv (cols Grade/Product/Qty.Unit/Total Available/Price Kg/RM Cost).
-- match_status: 'exact' | 'fuzzy' | 'unmatched' — computed against inventory_master.sku_code at import time.
-- matched_sku: best-matching master SKU (for fuzzy/exact). match_score: SequenceMatcher ratio 0.0–1.0.
CREATE TABLE IF NOT EXISTS inventory_rm (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    grade            TEXT,
    product          TEXT    NOT NULL,
    qty_unit         TEXT,
    total_available  REAL,
    price_per_kg     REAL,
    rm_cost          REAL,
    match_status     TEXT    DEFAULT 'unmatched',
    matched_sku      TEXT,
    match_score      REAL,
    import_run_id    INTEGER REFERENCES import_runs(id)
);

-- IMS: pre-computed KPI values stored once per import run.
-- Other modules will have their own summary tables later.
CREATE TABLE IF NOT EXISTS ims_summary (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    total_stock_cost REAL,
    active_qty       REAL,
    active_value     REAL,
    slow_qty         REAL,
    slow_value       REAL,
    dead_qty         REAL,
    dead_value       REAL,
    stock_date       TEXT,
    import_run_id    INTEGER REFERENCES import_runs(id)
);
"""

# ── Import ────────────────────────────────────────────────────────────────────

def import_csv(con):
    if not os.path.exists(CSV_PATH):
        print(f"  ERROR: {CSV_PATH} not found.")
        raise SystemExit(1)

    with open(CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if not rows:
        print("  ERROR: CSV is empty.")
        raise SystemExit(1)

    # ── KPI extraction (cols I–M are at indices 8–12) ────────────────────────
    # Row 1 (index 1): total_stock_cost (col I), stock_date (col M)
    # Row 2 (index 2): Active  — col I label, J = qty, K = value
    # Row 3 (index 3): Slow    — col I label, J = qty, K = value
    # Row 4 (index 4): Dead    — col I label, J = qty, K = value

    def get(row, idx, default=''):
        return row[idx].strip() if len(row) > idx else default

    r1 = rows[1] if len(rows) > 1 else []
    r2 = rows[2] if len(rows) > 2 else []
    r3 = rows[3] if len(rows) > 3 else []
    r4 = rows[4] if len(rows) > 4 else []

    total_stock_cost = clean_num(get(r1, 8))
    stock_date       = get(r1, 12) or None   # e.g. "21/03/2026"

    active_qty   = clean_num(get(r2, 9))
    active_value = clean_num(get(r2, 10))
    slow_qty     = clean_num(get(r3, 9))
    slow_value   = clean_num(get(r3, 10))
    dead_qty     = clean_num(get(r4, 9))
    dead_value   = clean_num(get(r4, 10))

    # ── Register import run ───────────────────────────────────────────────────
    cur = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('Grade_Wise_Stock.csv', 'ims')
    )
    run_id = cur.lastrowid

    # ── Store KPI summary ─────────────────────────────────────────────────────
    con.execute(
        """INSERT INTO ims_summary
           (total_stock_cost, active_qty, active_value,
            slow_qty, slow_value, dead_qty, dead_value, stock_date, import_run_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (total_stock_cost, active_qty, active_value,
         slow_qty, slow_value, dead_qty, dead_value, stock_date, run_id)
    )

    # ── Import product rows ───────────────────────────────────────────────────
    # Skip row 0 (header), row 1 (blank/total), row 2 (B='-' placeholder).
    # Product rows start at CSV index 3.
    # Grade column is sparse — forward-fill from the most recent non-empty grade.

    skip_products = {'', '-', '—'}
    current_grade = ''
    rows_inserted = 0

    for csv_idx in range(3, len(rows)):
        row = rows[csv_idx]

        product = get(row, 1)
        if not product or product in skip_products:
            continue

        # Forward-fill grade
        raw_grade = get(row, 0)
        if raw_grade:
            current_grade = raw_grade
        grade = current_grade or None

        qty_unit          = get(row, 2) or None
        total_available   = clean_num(get(row, 3))
        price_per_kg      = clean_num(get(row, 4))
        rm_cost           = clean_num(get(row, 5))
        last_stock_update = get(row, 6) or None
        status            = norm_status(get(row, 7))

        con.execute(
            """INSERT INTO inventory_stock
               (grade, product, qty_unit, total_available, price_per_kg,
                rm_cost, last_stock_update, status, import_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (grade, product, qty_unit, total_available, price_per_kg,
             rm_cost, last_stock_update, status, run_id)
        )
        rows_inserted += 1

    # ── Finalise ──────────────────────────────────────────────────────────────
    con.execute(
        "UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?",
        (rows_inserted, run_id)
    )
    con.commit()

    return run_id, rows_inserted, {
        'total_stock_cost': total_stock_cost,
        'stock_date':       stock_date,
        'active_qty':       active_qty,
        'active_value':     active_value,
        'slow_qty':         slow_qty,
        'slow_value':       slow_value,
        'dead_qty':         dead_qty,
        'dead_value':       dead_value,
    }

# ── Master CSV import ─────────────────────────────────────────────────────────

def import_master_csv(con):
    """Import Master.csv into inventory_master table.

    Uses only columns A (SKU CODE), B (ITEM NAME), C (Category),
    K (Qty Unit), L (Grade). All other columns are ignored.
    """
    if not os.path.exists(MASTER_CSV_PATH):
        print(f"  ERROR: {MASTER_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(MASTER_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if not rows:
        print("  ERROR: Master.csv is empty.")
        raise SystemExit(1)

    def get(row, idx, default=''):
        return row[idx].strip() if len(row) > idx else default

    # Register import run
    cur = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('Master.csv', 'ims_master')
    )
    run_id = cur.lastrowid

    rows_inserted = 0
    for csv_idx in range(1, len(rows)):   # skip header row 0
        row = rows[csv_idx]

        item_name = get(row, 1)
        if not item_name or item_name in ('', '-', '—'):
            continue

        sku_code = get(row, 0) or None
        category = get(row, 2) or None
        qty_unit = get(row, 10) or None
        grade    = get(row, 11) or None

        con.execute(
            """INSERT INTO inventory_master
               (sku_code, item_name, category, qty_unit, grade, import_run_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sku_code, item_name, category, qty_unit, grade, run_id)
        )
        rows_inserted += 1

    con.execute(
        "UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?",
        (rows_inserted, run_id)
    )
    con.commit()
    return run_id, rows_inserted


# ── In CSV import ─────────────────────────────────────────────────────────────

def import_in_csv(con):
    """Import In.csv into inventory_in table.

    Uses columns B(1)=product_name, C(2)=product, D(3)=qty,
    E(4)=party_name, F(5)=invoice_number, G(6)=inc_date, H(7)=received_date.
    Column A (S.No.) is ignored.
    Runs a Master item_name check: product_name vs inventory_master.item_name.
    """
    if not os.path.exists(IN_CSV_PATH):
        print(f"  ERROR: {IN_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(IN_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if not rows:
        print("  ERROR: In.csv is empty.")
        raise SystemExit(1)

    def get(row, idx, default=''):
        return row[idx].strip() if len(row) > idx else default

    # Build Master item_name lookup set (latest ims_master import run)
    cur = con.execute(
        """SELECT item_name FROM inventory_master
           WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_master')
             AND item_name IS NOT NULL"""
    )
    master_item_names = {r[0] for r in cur.fetchall()}

    # Register import run
    cur = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('In.csv', 'ims_in')
    )
    run_id = cur.lastrowid

    rows_inserted = 0
    matched = 0
    for csv_idx in range(1, len(rows)):   # skip header row 0
        row = rows[csv_idx]

        product_name = get(row, 1)
        if not product_name or product_name in ('', '-', '—'):
            continue

        product        = get(row, 2) or None
        qty            = clean_num(get(row, 3))
        party_name     = get(row, 4) or None
        invoice_number = get(row, 5) or None
        inc_date       = get(row, 6) or None
        received_date  = get(row, 7) or None
        is_valid       = 1 if product_name in master_item_names else 0
        if is_valid:
            matched += 1

        con.execute(
            """INSERT INTO inventory_in
               (product_name, product, qty, party_name, invoice_number,
                inc_date, received_date, is_valid_master, import_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (product_name, product, qty, party_name, invoice_number,
             inc_date, received_date, is_valid, run_id)
        )
        rows_inserted += 1

    con.execute(
        "UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?",
        (rows_inserted, run_id)
    )
    con.commit()
    return run_id, rows_inserted, matched


# ── Out CSV import ────────────────────────────────────────────────────────────

def import_out_csv(con):
    """Import Out.csv into inventory_out table.

    Uses columns B(1)=product_name, C(2)=sku_code, D(3)=dispatch_qty,
    E(4)=handover_to, F(5)=indent_no, G(6)=output_product, I(8)=date.
    Columns A (S.No.), H (empty), J+ are ignored.
    Validates product_name against inventory_master.item_name.
    """
    if not os.path.exists(OUT_CSV_PATH):
        print(f"  ERROR: {OUT_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(OUT_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if not rows:
        print("  ERROR: Out.csv is empty.")
        raise SystemExit(1)

    def get(row, idx, default=''):
        return row[idx].strip() if len(row) > idx else default

    # Build Master item_name lookup set (latest ims_master import run)
    cur = con.execute(
        """SELECT item_name FROM inventory_master
           WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_master')
             AND item_name IS NOT NULL"""
    )
    master_item_names = {r[0] for r in cur.fetchall()}

    # Register import run
    cur = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('Out.csv', 'ims_out')
    )
    run_id = cur.lastrowid

    rows_inserted = 0
    matched = 0
    source_row = 0
    for csv_idx in range(1, len(rows)):   # skip header row 0
        row = rows[csv_idx]

        product_name = get(row, 1)
        if not product_name or product_name in ('', '-', '—'):
            continue

        source_row    += 1
        sku_code       = get(row, 2) or None
        dispatch_qty   = clean_num(get(row, 3))
        handover_to    = get(row, 4) or None
        indent_no      = get(row, 5) or None
        output_product = get(row, 6) or None
        date           = get(row, 8) or None   # column I (index 8); column H is blank
        is_valid       = 1 if product_name in master_item_names else 0
        if is_valid:
            matched += 1

        con.execute(
            """INSERT INTO inventory_out
               (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                output_product, date, is_valid_master, source_row, import_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (product_name, sku_code, dispatch_qty, handover_to, indent_no,
             output_product, date, is_valid, source_row, run_id)
        )
        rows_inserted += 1

    con.execute(
        "UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?",
        (rows_inserted, run_id)
    )
    con.commit()
    return run_id, rows_inserted, matched


# ── Inventory opening stock import ───────────────────────────────────────────

def import_opening_stock_csv(con):
    """Import opening stock values from Inventory.csv.

    Row 0 is a meta-header (ignored). Row 1 is the column header.
    Data starts at row 2.
    Uses only:
      - index 2  (Product)       → item_name
      - index 10 (Opening Stock) → opening_stock
    All other columns are ignored.
    Upserts: if item_name already exists, updates opening_stock.
    """
    if not os.path.exists(INVENTORY_CSV_PATH):
        print(f"  ERROR: {INVENTORY_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(INVENTORY_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if len(rows) < 3:
        print("  ERROR: Inventory.csv has no data rows.")
        raise SystemExit(1)

    def get(row, idx, default=''):
        return row[idx].strip() if len(row) > idx else default

    rows_upserted = 0
    for csv_idx in range(2, len(rows)):   # skip row 0 (meta) and row 1 (header)
        row = rows[csv_idx]

        item_name     = get(row, 2)
        opening_stock = get(row, 10)

        if not item_name or item_name in ('', '-', '—'):
            continue

        opening_stock_val = None
        if opening_stock:
            try:
                opening_stock_val = float(opening_stock.replace(',', ''))
            except ValueError:
                opening_stock_val = None

        if opening_stock_val is None:
            continue

        con.execute(
            """INSERT INTO inventory_opening_stock (item_name, opening_stock)
               VALUES (?, ?)
               ON CONFLICT(item_name) DO UPDATE SET opening_stock = excluded.opening_stock""",
            (item_name, opening_stock_val)
        )
        rows_upserted += 1

    con.commit()
    return rows_upserted


def import_dropdown_csv(con):
    """Import Dropdown.csv into inventory_dropdown_values table.

    The CSV has two independent columns:
      - 'Handover Detail': one dropdown source (up to 43 entries)
      - 'Grade': another dropdown source (up to 14 entries)
    Each column is read independently; blank cells are skipped;
    duplicates within each list are removed (preserving first occurrence).
    """
    if not os.path.exists(DROPDOWN_CSV_PATH):
        print(f"  ERROR: {DROPDOWN_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(DROPDOWN_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        print("  ERROR: Dropdown.csv is empty.")
        raise SystemExit(1)

    # Collect each column independently, deduplicate while preserving order.
    seen_hd, seen_grade = set(), set()
    handover_details, grades = [], []
    for row in rows:
        hd    = (row.get('Handover Detail') or '').strip()
        grade = (row.get('Grade')           or '').strip()
        if hd and hd not in seen_hd:
            handover_details.append(hd)
            seen_hd.add(hd)
        if grade and grade not in seen_grade:
            grades.append(grade)
            seen_grade.add(grade)

    cur = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('Dropdown.csv', 'ims_dropdown')
    )
    run_id = cur.lastrowid

    count = 0
    for value in handover_details:
        con.execute(
            "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) VALUES (?, ?, ?)",
            ('handover_detail', value, run_id)
        )
        count += 1
    for value in grades:
        con.execute(
            "INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id) VALUES (?, ?, ?)",
            ('grade', value, run_id)
        )
        count += 1

    con.execute("UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?", (count, run_id))
    con.commit()
    return run_id, count, len(handover_details), len(grades)


# ── RM fuzzy matching helper ──────────────────────────────────────────────────

def _compute_rm_match(product, master_skus):
    """
    Compute match status for an RM product against a list of master SKU strings.

    Strategy:
      1. Exact match  — case-insensitive equality          → ('exact',  sku, 1.0)
      2. Fuzzy match  — difflib SequenceMatcher ratio ≥ 0.75 → ('fuzzy',  sku, score)
      3. Unmatched    — best score < 0.75                  → ('unmatched', None, best_score)

    Threshold 0.75 chosen to catch spelling/spacing variants (e.g. "Calcuim Stearate"
    vs "Calcium Stearate" ≈ 0.93) while avoiding loose coincidences.
    """
    from difflib import SequenceMatcher

    norm = lambda s: ' '.join(str(s).lower().split())
    p_norm = norm(product)

    best_score = 0.0
    best_sku   = None

    for sku in master_skus:
        s_norm = norm(sku)
        # Exact (case-insensitive)
        if p_norm == s_norm:
            return ('exact', sku, 1.0)
        ratio = SequenceMatcher(None, p_norm, s_norm).ratio()
        if ratio > best_score:
            best_score = ratio
            best_sku   = sku

    if best_score >= 0.75:
        return ('fuzzy', best_sku, round(best_score, 4))
    return ('unmatched', None, round(best_score, 4))


def import_rm_csv(con):
    if not os.path.exists(RM_CSV_PATH):
        print(f"  ERROR: {RM_CSV_PATH} not found.")
        raise SystemExit(1)

    with open(RM_CSV_PATH, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))

    if not rows:
        print("  ERROR: RM.csv is empty.")
        raise SystemExit(1)

    # ── Load master SKUs for matching ────────────────────────────────────────
    cur = con.execute("""
        SELECT sku_code FROM inventory_master
        WHERE import_run_id = (SELECT MAX(id) FROM import_runs WHERE module = 'ims_master')
          AND sku_code IS NOT NULL AND sku_code != ''
    """)
    master_skus = [r[0] for r in cur.fetchall()]

    # ── Forward-fill Grade and parse primary table (cols 0-5) ────────────────
    run_id = con.execute(
        "INSERT INTO import_runs (source_file, module, row_count, status) VALUES (?, ?, 0, 'pending')",
        ('RM.csv', 'ims_rm')
    ).lastrowid

    count        = 0
    exact_count  = 0
    fuzzy_count  = 0
    current_grade = None

    for row in rows[1:]:          # skip header
        # pad short rows
        while len(row) < 6:
            row.append('')

        product = row[1].strip()
        if not product:
            continue              # skip blank/separator rows

        # forward-fill grade
        if row[0].strip():
            current_grade = row[0].strip()

        qty_unit        = row[2].strip() or None
        total_available = clean_num(row[3])
        price_per_kg    = clean_num(row[4])
        rm_cost         = clean_num(row[5])

        match_status, matched_sku, match_score = _compute_rm_match(product, master_skus)
        if match_status == 'exact':
            exact_count += 1
        elif match_status == 'fuzzy':
            fuzzy_count += 1

        con.execute(
            """INSERT INTO inventory_rm
               (grade, product, qty_unit, total_available, price_per_kg, rm_cost,
                match_status, matched_sku, match_score, import_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (current_grade, product, qty_unit, total_available, price_per_kg, rm_cost,
             match_status, matched_sku, match_score, run_id)
        )
        count += 1

    con.execute("UPDATE import_runs SET row_count = ?, status = 'success' WHERE id = ?", (count, run_id))
    con.commit()
    return run_id, count, exact_count, fuzzy_count, count - exact_count - fuzzy_count


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    if os.path.exists(DB_PATH):
        print("  Note: database exists — adding new import run (existing data preserved).")

    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    con.commit()

    # Schema migration: add source_row to inventory_out if not already present
    try:
        con.execute("ALTER TABLE inventory_out ADD COLUMN source_row INTEGER")
        con.commit()
    except Exception:
        pass  # column already exists

    run_id, count, kpi = import_csv(con)
    master_run_id, master_count = import_master_csv(con)
    in_run_id, in_count, in_matched = import_in_csv(con)
    out_run_id, out_count, out_matched = import_out_csv(con)
    inv_upserted = import_opening_stock_csv(con)
    dropdown_run_id, dropdown_count, hd_count, grade_count = import_dropdown_csv(con)
    rm_run_id, rm_count, rm_exact, rm_fuzzy, rm_unmatched = import_rm_csv(con)
    con.close()

    print()
    print("  Import complete")
    print("  " + "─" * 47)
    print(f"  [IMS Grade Wise Stock]")
    print(f"  Source          : Grade_Wise_Stock.csv")
    print(f"  Module          : ims")
    print(f"  Import run #    : {run_id}")
    print(f"  Rows imported   : {count}")
    print(f"  Total stock cost: {kpi['total_stock_cost']}")
    print(f"  Stock date      : {kpi['stock_date']}")
    print(f"  Active qty/val  : {kpi['active_qty']} / {kpi['active_value']}")
    print(f"  Slow   qty/val  : {kpi['slow_qty']} / {kpi['slow_value']}")
    print(f"  Dead   qty/val  : {kpi['dead_qty']} / {kpi['dead_value']}")
    print()
    print(f"  [IMS Master]")
    print(f"  Source          : Master.csv")
    print(f"  Module          : ims_master")
    print(f"  Import run #    : {master_run_id}")
    print(f"  Rows imported   : {master_count}")
    print()
    print(f"  [IMS In]")
    print(f"  Source          : In.csv")
    print(f"  Module          : ims_in")
    print(f"  Import run #    : {in_run_id}")
    print(f"  Rows imported   : {in_count}")
    print(f"  Master matched  : {in_matched} / {in_count}")
    print()
    print(f"  [IMS Out]")
    print(f"  Source          : Out.csv")
    print(f"  Module          : ims_out")
    print(f"  Import run #    : {out_run_id}")
    print(f"  Rows imported   : {out_count}")
    print(f"  Master matched  : {out_matched} / {out_count}")
    print()
    print(f"  [IMS Inventory Opening Stock]")
    print(f"  Source          : Inventory.csv")
    print(f"  Rows upserted   : {inv_upserted}")
    print()
    print(f"  [IMS Dropdown]")
    print(f"  Source          : Dropdown.csv")
    print(f"  Module          : ims_dropdown")
    print(f"  Import run #    : {dropdown_run_id}")
    print(f"  Total rows      : {dropdown_count}")
    print(f"  Handover Details: {hd_count}")
    print(f"  Grades          : {grade_count}")
    print()
    print(f"  [IMS RM]")
    print(f"  Source          : RM.csv")
    print(f"  Module          : ims_rm")
    print(f"  Import run #    : {rm_run_id}")
    print(f"  Rows imported   : {rm_count}")
    print(f"  Exact match     : {rm_exact}")
    print(f"  Fuzzy match     : {rm_fuzzy}")
    print(f"  Unmatched       : {rm_unmatched}")
    print()
    print(f"  Database        : {DB_PATH}")
    print()

"""
invoice_in_suggestions.py
=========================
Invoice → IMS In verification workflow.

Pending suggestions are created when invoices are saved; approval creates
real inventory_in rows using the same insert pattern as manual IMS In entry.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import invoice_db
import po_fulfillment
import psycopg
from psycopg.rows import dict_row

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_NEEDS_REVIEW = "needs_review"

VALID_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_NEEDS_REVIEW}
)

_SCHEMA_ENSURED = False


def _get_conn():
    import os

    return psycopg.connect(os.environ["SUPABASE_DB_URL"], row_factory=dict_row)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_float(v) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def to_dmy(date_str: Optional[str]) -> Optional[str]:
    """Normalize invoice date to DD/MM/YYYY for IMS In."""
    if not date_str:
        return None
    s = str(date_str).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        y, m, d = s[:10].split("-")
        return f"{d}/{m}/{y}"
    if re.match(r"^\d{2}/\d{2}/\d{4}$", s):
        return s
    return s


def ensure_invoice_in_suggestions_table(con=None) -> None:
    global _SCHEMA_ENSURED
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS invoice_in_suggestions (
                id SERIAL PRIMARY KEY,
                invoice_id INTEGER NOT NULL,
                invoice_line_id INTEGER NOT NULL,
                line_sort_order INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                product_name TEXT,
                ci_name TEXT,
                matched_master_id INTEGER,
                party_name TEXT,
                invoice_number TEXT,
                invoice_date TEXT,
                quantity DOUBLE PRECISION,
                uom TEXT,
                batch_number TEXT,
                number_of_packs DOUBLE PRECISION,
                pack_unit TEXT,
                price_per_uom DOUBLE PRECISION,
                amount DOUBLE PRECISION,
                source_snapshot JSONB,
                rejection_reason TEXT,
                approved_ims_in_id INTEGER,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                approved_at TIMESTAMPTZ,
                approved_by TEXT,
                UNIQUE (invoice_id, invoice_line_id)
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_invoice_in_suggestions_status
            ON invoice_in_suggestions (status)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_invoice_in_suggestions_invoice
            ON invoice_in_suggestions (invoice_id)
            """
        )
        for col_ddl in (
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS matched_po_id INTEGER",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS matched_po_line_id INTEGER",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS po_ci_name TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS match_status TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS match_reason TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS received_date TEXT",
        ):
            cur.execute(col_ddl)
        if own:
            con.commit()
        _SCHEMA_ENSURED = True
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


def _norm_ci_name(s: Optional[str]) -> str:
    """Normalize CI Name for exact comparison only."""
    if not s:
        return ""
    return re.sub(r"\s+", " ", str(s).strip()).casefold()


def _invoice_received_dmy(header: dict) -> Optional[str]:
    """ERP receipt date (immutable created_at) as DD/MM/YYYY for IMS In."""
    ts = header.get("received_at") or header.get("created_at")
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts.strftime("%d/%m/%Y")
    raw = str(ts).strip()
    try:
        normalized = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt.strftime("%d/%m/%Y")
    except ValueError:
        return to_dmy(raw[:10] if len(raw) >= 10 else raw)


def _match_master_by_ci_name(cur, ci_name: Optional[str]):
    """
    Exact normalized CI Name -> inventory_master.item_name.
    Returns (master_id, item_name, match_reason_if_unmatched).
    """
    norm = _norm_ci_name(ci_name)
    if not norm:
        return None, None, "CI Name missing in PO"

    cur.execute(
        """
        SELECT id, item_name FROM inventory_master
        WHERE import_run_id = (
            SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
        )
        """
    )
    for row in cur.fetchall():
        if _norm_ci_name(row.get("item_name")) == norm:
            return row["id"], row["item_name"], None
    return None, None, "CI Name not found in IMS Master"


def _compute_line_match(cur, header: dict, line: dict, po_matches: dict) -> dict:
    """Derive PO line, CI Name, and IMS master match for one invoice line."""
    line_id = line.get("id")
    pm = po_matches.get(line_id) or {}
    po_ci_raw = pm.get("po_ci_name")
    if po_ci_raw:
        po_ci_raw = str(po_ci_raw).strip()

    received_dmy = _invoice_received_dmy(header)
    match_reason = pm.get("match_reason") or "No matched PO"
    matched_po_id = pm.get("matched_po_id")
    matched_po_line_id = pm.get("matched_po_line_id")
    master_id = None
    match_status = "unmatched"

    if matched_po_id and matched_po_line_id:
        if not po_ci_raw:
            match_reason = "CI Name missing in PO"
        else:
            master_id, _master_name, master_reason = _match_master_by_ci_name(cur, po_ci_raw)
            if master_id:
                match_status = "matched"
                match_reason = None
            else:
                match_reason = master_reason or "CI Name not found in IMS Master"
    elif matched_po_id and not matched_po_line_id:
        match_reason = pm.get("match_reason") or "PO line not matched"

    return {
        "matched_po_id": matched_po_id,
        "matched_po_line_id": matched_po_line_id,
        "po_ci_name": po_ci_raw or None,
        "ci_name": po_ci_raw or None,
        "matched_master_id": master_id,
        "match_status": match_status,
        "match_reason": match_reason,
        "received_date": received_dmy,
    }


def _line_product_name(line: dict) -> Optional[str]:
    for key in ("description_of_goods", "ci_name", "product_no", "product_name"):
        val = line.get(key)
        if val and str(val).strip():
            return str(val).strip()
    return None


def _build_line_snapshot(header: dict, line: dict, match_fields: Optional[dict] = None) -> dict:
    qty = line.get("total_qty")
    if qty is None:
        qty = line.get("quantity")
    uom = line.get("uom") or line.get("unit")
    ppu = line.get("price_per_uom")
    if ppu is None:
        ppu = line.get("rate")
    mf = match_fields or {}
    return _json_safe(
        {
            "invoice_id": header.get("id"),
            "invoice_line_id": line.get("id"),
            "line_sort_order": line.get("sort_order", 0),
            "product_name": _line_product_name(line),
            "ci_name": mf.get("ci_name") or line.get("ci_name"),
            "po_ci_name": mf.get("po_ci_name"),
            "matched_po_id": mf.get("matched_po_id"),
            "matched_po_line_id": mf.get("matched_po_line_id"),
            "matched_master_id": mf.get("matched_master_id"),
            "match_status": mf.get("match_status"),
            "match_reason": mf.get("match_reason"),
            "party_name": header.get("supplier_name"),
            "invoice_number": header.get("supplier_invoice_number"),
            "invoice_date": header.get("invoice_date"),
            "received_date": mf.get("received_date") or _invoice_received_dmy(header),
            "quantity": _to_float(qty),
            "uom": uom,
            "batch_number": line.get("batch_no"),
            "number_of_packs": _to_float(line.get("no_of_packs")),
            "pack_unit": line.get("pack_unit"),
            "price_per_uom": _to_float(ppu),
            "amount": _to_float(line.get("amount")),
        }
    )


def _snapshots_differ(a: dict, b: dict) -> bool:
    keys = (
        "product_name",
        "ci_name",
        "po_ci_name",
        "matched_po_id",
        "matched_po_line_id",
        "matched_master_id",
        "match_status",
        "match_reason",
        "party_name",
        "invoice_number",
        "invoice_date",
        "received_date",
        "quantity",
        "uom",
        "batch_number",
        "number_of_packs",
        "pack_unit",
        "price_per_uom",
        "amount",
    )
    for k in keys:
        if (a or {}).get(k) != (b or {}).get(k):
            return True
    return False


def _resolve_master_item_name(cur, matched_master_id: Optional[int]) -> Optional[str]:
    if not matched_master_id:
        return None
    cur.execute(
        """
        SELECT item_name FROM inventory_master
        WHERE id = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
          )
        LIMIT 1
        """,
        (matched_master_id,),
    )
    row = cur.fetchone()
    return row["item_name"] if row else None


def _check_master_sku(cur, product_name: Optional[str]) -> int:
    if not product_name:
        return 0
    cur.execute(
        """
        SELECT 1 FROM inventory_master
        WHERE item_name = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master'
          )
        LIMIT 1
        """,
        (product_name,),
    )
    return 1 if cur.fetchone() else 0


def _sync_breakdown_delta(cur, product_name, party_name, received_date_str, delta_qty):
    """Same logic as api_server._sync_breakdown_delta."""
    if not product_name or not party_name or not received_date_str:
        return
    try:
        breakdown_date = datetime.strptime(received_date_str.strip(), "%d/%m/%Y").date()
    except ValueError:
        return
    cur.execute(
        """
        INSERT INTO ims_product_wise_breakdown (product_name, party_name, breakdown_date, qty)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (product_name, party_name, breakdown_date)
        DO UPDATE SET qty = ims_product_wise_breakdown.qty + EXCLUDED.qty
        """,
        (product_name, party_name, breakdown_date, delta_qty),
    )
    cur.execute(
        """
        DELETE FROM ims_product_wise_breakdown
        WHERE product_name = %s AND party_name = %s AND breakdown_date = %s AND qty <= 0
        """,
        (product_name, party_name, breakdown_date),
    )


def _insert_ims_in(cur, data: dict) -> tuple[int, int]:
    """Insert inventory_in row; returns (new_id, is_valid_master)."""
    cur.execute(
        "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_in'"
    )
    run_row = cur.fetchone()
    run_id = run_row["run_id"] if run_row else None
    if not run_id:
        raise ValueError("No IMS In import run found — cannot create inbound entry")

    product_name = data.get("product_name")
    is_valid = _check_master_sku(cur, product_name)
    cur.execute(
        """
        INSERT INTO inventory_in
            (product_name, product, qty, party_name, invoice_number,
             inc_date, received_date, is_valid_master, import_run_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            product_name,
            data.get("product"),
            data.get("qty"),
            data.get("party_name"),
            data.get("invoice_number"),
            data.get("inc_date"),
            data.get("received_date"),
            is_valid,
            run_id,
        ),
    )
    new_id = cur.fetchone()["id"]
    _sync_breakdown_delta(
        cur,
        product_name,
        data.get("party_name"),
        data.get("received_date"),
        float(data.get("qty") or 0),
    )
    return new_id, is_valid


def _row_to_dict(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, datetime):
            out[k] = v.isoformat()
        else:
            out[k] = v
    if isinstance(out.get("source_snapshot"), str):
        try:
            out["source_snapshot"] = json.loads(out["source_snapshot"])
        except json.JSONDecodeError:
            pass
    return out


def sync_invoice_in_suggestions(invoice_id: int) -> None:
    """
    Upsert pending suggestions for every line on an invoice.
    Preserves approved/rejected history; marks approved rows needs_review when source changes.
    """
    ensure_invoice_in_suggestions_table()
    inv = invoice_db.get_invoice_by_id(invoice_id)
    if not inv:
        return

    con = _get_conn()
    cur = con.cursor()
    try:
        ensure_invoice_in_suggestions_table(con)
        cur.execute(
            """
            SELECT l.id, l.sort_order
            FROM invoice_line_items l
            WHERE l.invoice_id = %s
            ORDER BY l.sort_order ASC, l.id ASC
            """,
            (invoice_id,),
        )
        line_meta = {r["id"]: r["sort_order"] for r in cur.fetchall()}

        lines = inv.get("lines") or []
        for i, ln in enumerate(lines):
            if ln.get("sort_order") is None:
                ln["sort_order"] = line_meta.get(ln.get("id"), i)

        invoice_db._attach_received_at(inv)
        po_matches = po_fulfillment.get_invoice_po_line_matches(invoice_id)

        cur.execute(
            "SELECT * FROM invoice_in_suggestions WHERE invoice_id = %s",
            (invoice_id,),
        )
        existing = cur.fetchall()
        by_line_id = {r["invoice_line_id"]: r for r in existing}
        by_sort = {r["line_sort_order"]: r for r in existing}

        current_line_ids = set()
        current_sort_orders = set()
        now = _now_iso()

        for line in lines:
            line_id = line.get("id")
            if not line_id:
                continue
            sort_order = line.get("sort_order", 0)
            current_line_ids.add(line_id)
            current_sort_orders.add(sort_order)

            match_fields = _compute_line_match(cur, inv, line, po_matches)
            snap = _build_line_snapshot(inv, line, match_fields)
            sug = by_line_id.get(line_id) or by_sort.get(sort_order)

            if sug is None:
                cur.execute(
                    """
                    INSERT INTO invoice_in_suggestions (
                        invoice_id, invoice_line_id, line_sort_order, status,
                        product_name, ci_name, matched_master_id,
                        matched_po_id, matched_po_line_id, po_ci_name,
                        match_status, match_reason, received_date,
                        party_name, invoice_number, invoice_date,
                        quantity, uom, batch_number, number_of_packs, pack_unit,
                        price_per_uom, amount, source_snapshot,
                        created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s::jsonb,
                        %s, %s
                    )
                    """,
                    (
                        invoice_id,
                        line_id,
                        sort_order,
                        STATUS_PENDING,
                        snap.get("product_name"),
                        match_fields.get("ci_name"),
                        match_fields.get("matched_master_id"),
                        match_fields.get("matched_po_id"),
                        match_fields.get("matched_po_line_id"),
                        match_fields.get("po_ci_name"),
                        match_fields.get("match_status"),
                        match_fields.get("match_reason"),
                        match_fields.get("received_date"),
                        snap.get("party_name"),
                        snap.get("invoice_number"),
                        snap.get("invoice_date"),
                        snap.get("quantity"),
                        snap.get("uom"),
                        snap.get("batch_number"),
                        snap.get("number_of_packs"),
                        snap.get("pack_unit"),
                        snap.get("price_per_uom"),
                        snap.get("amount"),
                        json.dumps(snap),
                        now,
                        now,
                    ),
                )
                continue

            status = sug["status"]
            prev_snap = sug.get("source_snapshot")
            if isinstance(prev_snap, str):
                try:
                    prev_snap = json.loads(prev_snap)
                except json.JSONDecodeError:
                    prev_snap = {}

            if status == STATUS_APPROVED:
                compare_snap = prev_snap
                if isinstance(prev_snap, dict) and "current" in prev_snap:
                    compare_snap = prev_snap.get("current") or prev_snap
                if _snapshots_differ(compare_snap or {}, snap):
                    merged = {
                        "previous": compare_snap,
                        "current": snap,
                        "changed_at": now,
                    }
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            status = %s,
                            invoice_line_id = %s,
                            line_sort_order = %s,
                            ci_name = %s,
                            matched_master_id = %s,
                            matched_po_id = %s,
                            matched_po_line_id = %s,
                            po_ci_name = %s,
                            match_status = %s,
                            match_reason = %s,
                            received_date = %s,
                            source_snapshot = %s::jsonb,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            STATUS_NEEDS_REVIEW,
                            line_id,
                            sort_order,
                            match_fields.get("ci_name"),
                            match_fields.get("matched_master_id"),
                            match_fields.get("matched_po_id"),
                            match_fields.get("matched_po_line_id"),
                            match_fields.get("po_ci_name"),
                            match_fields.get("match_status"),
                            match_fields.get("match_reason"),
                            match_fields.get("received_date"),
                            json.dumps(merged),
                            now,
                            sug["id"],
                        ),
                    )
                elif sug["invoice_line_id"] != line_id:
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            invoice_line_id = %s,
                            line_sort_order = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (line_id, sort_order, now, sug["id"]),
                    )
                continue

            if status == STATUS_REJECTED:
                if sug["invoice_line_id"] != line_id:
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            invoice_line_id = %s,
                            line_sort_order = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (line_id, sort_order, now, sug["id"]),
                    )
                continue

            matched_id = match_fields.get("matched_master_id")
            cur.execute(
                """
                UPDATE invoice_in_suggestions SET
                    invoice_line_id = %s,
                    line_sort_order = %s,
                    product_name = %s,
                    ci_name = %s,
                    matched_master_id = %s,
                    matched_po_id = %s,
                    matched_po_line_id = %s,
                    po_ci_name = %s,
                    match_status = %s,
                    match_reason = %s,
                    received_date = %s,
                    party_name = %s,
                    invoice_number = %s,
                    invoice_date = %s,
                    quantity = %s,
                    uom = %s,
                    batch_number = %s,
                    number_of_packs = %s,
                    pack_unit = %s,
                    price_per_uom = %s,
                    amount = %s,
                    source_snapshot = %s::jsonb,
                    updated_at = %s
                WHERE id = %s
                """,
                (
                    line_id,
                    sort_order,
                    snap.get("product_name"),
                    match_fields.get("ci_name"),
                    matched_id,
                    match_fields.get("matched_po_id"),
                    match_fields.get("matched_po_line_id"),
                    match_fields.get("po_ci_name"),
                    match_fields.get("match_status"),
                    match_fields.get("match_reason"),
                    match_fields.get("received_date"),
                    snap.get("party_name"),
                    snap.get("invoice_number"),
                    snap.get("invoice_date"),
                    snap.get("quantity"),
                    snap.get("uom"),
                    snap.get("batch_number"),
                    snap.get("number_of_packs"),
                    snap.get("pack_unit"),
                    snap.get("price_per_uom"),
                    snap.get("amount"),
                    json.dumps(snap),
                    now,
                    sug["id"],
                ),
            )

        for sug in existing:
            if sug["status"] != STATUS_PENDING:
                continue
            lid = sug["invoice_line_id"]
            sort_order = sug["line_sort_order"]
            if lid not in current_line_ids and sort_order not in current_sort_orders:
                cur.execute(
                    "DELETE FROM invoice_in_suggestions WHERE id = %s",
                    (sug["id"],),
                )

        con.commit()
        print(
            f"[invoice_in_suggestions] synced invoice_id={invoice_id} "
            f"({len(lines)} line(s))"
        )
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def handle_invoice_deleted(invoice_id: int) -> None:
    """Remove pending suggestions when an invoice is deleted."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            DELETE FROM invoice_in_suggestions
            WHERE invoice_id = %s AND status = %s
            """,
            (invoice_id, STATUS_PENDING),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def list_suggestions(status_filter: Optional[list[str]] = None) -> list:
    ensure_invoice_in_suggestions_table()
    if not status_filter:
        status_filter = [STATUS_PENDING, STATUS_NEEDS_REVIEW]

    con = _get_conn()
    cur = con.cursor()
    try:
        if status_filter == ["all"]:
            cur.execute(
                """
                SELECT s.*, h.supplier_name AS invoice_supplier_name
                FROM invoice_in_suggestions s
                LEFT JOIN invoice_headers h ON h.id = s.invoice_id
                ORDER BY s.created_at DESC, s.id DESC
                """
            )
        else:
            cur.execute(
                """
                SELECT s.*, h.supplier_name AS invoice_supplier_name
                FROM invoice_in_suggestions s
                LEFT JOIN invoice_headers h ON h.id = s.invoice_id
                WHERE s.status = ANY(%s)
                ORDER BY s.created_at DESC, s.id DESC
                """,
                (status_filter,),
            )
        rows = [_row_to_dict(r) for r in cur.fetchall()]
        for row in rows:
            mid = row.get("matched_master_id")
            if mid:
                row["matched_master_name"] = _resolve_master_item_name(cur, mid)
            else:
                row["matched_master_name"] = None
        return rows
    finally:
        con.close()


def get_suggestion_by_id(suggestion_id: int) -> Optional[dict]:
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT s.*, h.supplier_name AS invoice_supplier_name
            FROM invoice_in_suggestions s
            LEFT JOIN invoice_headers h ON h.id = s.invoice_id
            WHERE s.id = %s
            """,
            (suggestion_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        out = _row_to_dict(row)
        mid = out.get("matched_master_id")
        out["matched_master_name"] = _resolve_master_item_name(cur, mid) if mid else None
        return out
    finally:
        con.close()


_EDITABLE_FIELDS = frozenset(
    {
        "product_name",
        "ci_name",
        "matched_master_id",
        "party_name",
        "invoice_number",
        "invoice_date",
        "quantity",
        "uom",
        "batch_number",
        "number_of_packs",
        "pack_unit",
        "price_per_uom",
        "amount",
    }
)


def update_suggestion(suggestion_id: int, data: dict) -> dict:
    ensure_invoice_in_suggestions_table()
    sug = get_suggestion_by_id(suggestion_id)
    if not sug:
        raise ValueError("Suggestion not found")
    if sug["status"] == STATUS_APPROVED:
        raise ValueError("Approved suggestions cannot be edited")
    if sug["status"] == STATUS_REJECTED:
        raise ValueError("Rejected suggestions cannot be edited")

    updates = {}
    for k in _EDITABLE_FIELDS:
        if k in data:
            updates[k] = data[k]

    if "quantity" in updates and updates["quantity"] is not None:
        q = _to_float(updates["quantity"])
        if q is None or q <= 0:
            raise ValueError("Quantity must be a positive number")
        updates["quantity"] = q

    if "matched_master_id" in updates and updates["matched_master_id"] is not None:
        try:
            updates["matched_master_id"] = int(updates["matched_master_id"])
        except (TypeError, ValueError):
            raise ValueError("Invalid matched_master_id")

    con = _get_conn()
    cur = con.cursor()
    try:
        if updates.get("matched_master_id"):
            name = _resolve_master_item_name(cur, updates["matched_master_id"])
            if not name:
                raise ValueError("Matched master item not found")

        set_parts = []
        vals = []
        for k, v in updates.items():
            set_parts.append(f"{k} = %s")
            vals.append(v)
        if not set_parts:
            return get_suggestion_by_id(suggestion_id)

        set_parts.append("updated_at = %s")
        vals.append(_now_iso())
        vals.append(suggestion_id)

        cur.execute(
            f"""
            UPDATE invoice_in_suggestions
            SET {', '.join(set_parts)}
            WHERE id = %s AND status IN (%s, %s)
            """,
            (*vals, STATUS_PENDING, STATUS_NEEDS_REVIEW),
        )
        if cur.rowcount == 0:
            raise ValueError("Suggestion not found or not editable")
        con.commit()
        return get_suggestion_by_id(suggestion_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def reject_suggestion(suggestion_id: int, reason: Optional[str] = None) -> dict:
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                rejection_reason = %s,
                updated_at = %s
            WHERE id = %s AND status IN (%s, %s)
            RETURNING id
            """,
            (
                STATUS_REJECTED,
                reason or None,
                _now_iso(),
                suggestion_id,
                STATUS_PENDING,
                STATUS_NEEDS_REVIEW,
            ),
        )
        if not cur.fetchone():
            raise ValueError("Suggestion not found or cannot be rejected")
        con.commit()
        return get_suggestion_by_id(suggestion_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _validate_for_approval(sug: dict, cur) -> tuple[str, dict]:
    """Return (resolved_item_name, ims_in_payload)."""
    master_id = sug.get("matched_master_id")
    item_name = _resolve_master_item_name(cur, master_id) if master_id else None
    if not item_name:
        raise ValueError(
            "Product match required — select an IMS master item (matched via PO CI Name)"
        )

    qty = _to_float(sug.get("quantity"))
    if qty is None or qty <= 0:
        raise ValueError("Valid quantity is required")

    inc_dmy = to_dmy(sug.get("invoice_date")) or to_dmy(datetime.now().strftime("%Y-%m-%d"))
    rec_dmy = to_dmy(sug.get("received_date")) or inc_dmy

    payload = {
        "product_name": item_name,
        "product": item_name,
        "qty": qty,
        "party_name": (sug.get("party_name") or "").strip() or None,
        "invoice_number": (sug.get("invoice_number") or "").strip() or None,
        "inc_date": inc_dmy,
        "received_date": rec_dmy,
    }
    return item_name, payload


def approve_suggestion(suggestion_id: int, approved_by: Optional[str] = None) -> dict:
    """Approve one suggestion; idempotent if already approved."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT * FROM invoice_in_suggestions
            WHERE id = %s
            FOR UPDATE
            """,
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")

        if sug["status"] == STATUS_APPROVED:
            if sug.get("approved_ims_in_id"):
                con.commit()
                return {
                    "ok": True,
                    "id": suggestion_id,
                    "ims_in_id": sug["approved_ims_in_id"],
                    "already_approved": True,
                }
            raise ValueError("Suggestion already approved but missing IMS In link")

        if sug["status"] not in (STATUS_PENDING, STATUS_NEEDS_REVIEW):
            raise ValueError(f"Cannot approve suggestion with status '{sug['status']}'")

        if sug["status"] == STATUS_NEEDS_REVIEW and sug.get("approved_ims_in_id"):
            raise ValueError(
                f"This line was already approved (IMS In #{sug['approved_ims_in_id']}). "
                "The source invoice changed — review the existing stock entry manually, "
                "then reject this alert."
            )

        sug_dict = _row_to_dict(sug)
        _, ims_payload = _validate_for_approval(sug_dict, cur)
        ims_in_id, is_valid = _insert_ims_in(cur, ims_payload)
        now = _now_iso()

        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                approved_ims_in_id = %s,
                approved_at = %s,
                approved_by = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_APPROVED,
                ims_in_id,
                now,
                approved_by,
                now,
                suggestion_id,
            ),
        )
        con.commit()
        return {
            "ok": True,
            "id": suggestion_id,
            "ims_in_id": ims_in_id,
            "is_valid_master": is_valid,
            "already_approved": False,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def bulk_approve_suggestions(
    suggestion_ids: list[int], approved_by: Optional[str] = None
) -> dict:
    results = []
    for sid in suggestion_ids:
        try:
            sid_int = int(sid)
        except (TypeError, ValueError):
            results.append({"id": sid, "ok": False, "error": "Invalid suggestion id"})
            continue
        try:
            r = approve_suggestion(sid_int, approved_by=approved_by)
            results.append(
                {
                    "id": sid_int,
                    "ok": True,
                    "ims_in_id": r.get("ims_in_id"),
                    "already_approved": r.get("already_approved", False),
                }
            )
        except Exception as exc:
            results.append({"id": sid_int, "ok": False, "error": str(exc)})

    ok_count = sum(1 for r in results if r.get("ok"))
    return {
        "ok": ok_count == len(results),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "results": results,
    }

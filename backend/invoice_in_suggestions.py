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
import invoice_supplier_match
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


class SupplierNotVerifiedError(ValueError):
    """Raised when IMS In approval is blocked due to unresolved supplier."""

    error_code = "supplier_not_verified"

    def __init__(self, message: Optional[str] = None):
        super().__init__(
            message
            or "Fix the invoice supplier before approving this IMS In suggestion."
        )


REVIEW_RESOLUTION_KEPT = "kept_existing"
REVIEW_RESOLUTION_UPDATED = "updated_existing"
REVIEW_RESOLUTION_INVOICE = "invoice_corrected"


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
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS invoice_supplier_raw TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS party_name_id BIGINT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS invoice_party_name_id BIGINT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS invoice_party_name TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS po_party_name_id BIGINT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS po_party_name TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS effective_party_name_id BIGINT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS effective_party_name TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS party_match_status TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS party_match_reason TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS review_resolution TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS review_resolved_at TIMESTAMPTZ",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS review_resolved_by TEXT",
            "ALTER TABLE invoice_in_suggestions ADD COLUMN IF NOT EXISTS needs_review_at TIMESTAMPTZ",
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


def sync_invoice_pipeline(invoice_id: int, *, manual_party_id: Optional[int] = None) -> None:
    """Run supplier matching then refresh IMS In suggestions."""
    invoice_supplier_match.sync_invoice_supplier_match(
        invoice_id, manual_party_id=manual_party_id
    )
    sync_invoice_in_suggestions(invoice_id)


def _party_fields_for_invoice(inv: dict) -> dict:
    """Compute effective supplier fields for suggestion sync."""
    inv = dict(inv)
    if not inv.get("supplier_party_name") and inv.get("supplier_party_name_id"):
        con = _get_conn()
        cur = con.cursor()
        try:
            cur.execute(
                """
                SELECT value FROM inventory_dropdown_values
                WHERE id = %s AND dropdown_type = 'party_name'
                LIMIT 1
                """,
                (inv["supplier_party_name_id"],),
            )
            row = cur.fetchone()
            if row:
                inv["supplier_party_name"] = row["value"]
        finally:
            con.close()
    po_info = {
        "matched_po_id": inv.get("matched_po_id"),
        "supplier_party_name_id": inv.get("po_party_name_id"),
        "supplier_name": inv.get("po_party_name"),
    }
    if not po_info.get("matched_po_id"):
        po_info = po_fulfillment.get_invoice_matched_po(inv.get("id"))
    return invoice_supplier_match.compute_effective_party(inv, po_info)


def _build_line_snapshot(header: dict, line: dict, match_fields: Optional[dict] = None, party_fields: Optional[dict] = None) -> dict:
    qty = line.get("total_qty")
    if qty is None:
        qty = line.get("quantity")
    uom = line.get("uom") or line.get("unit")
    ppu = line.get("price_per_uom")
    if ppu is None:
        ppu = line.get("rate")
    mf = match_fields or {}
    pf = party_fields or {}
    effective_party = pf.get("effective_party_name") or pf.get("invoice_party_name")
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
            "party_name": effective_party or header.get("supplier_name"),
            "invoice_supplier_raw": pf.get("invoice_supplier_raw") or header.get("supplier_name"),
            "invoice_party_name_id": pf.get("invoice_party_name_id"),
            "invoice_party_name": pf.get("invoice_party_name"),
            "po_party_name_id": pf.get("po_party_name_id"),
            "po_party_name": pf.get("po_party_name"),
            "effective_party_name_id": pf.get("effective_party_name_id"),
            "effective_party_name": pf.get("effective_party_name"),
            "party_match_status": pf.get("party_match_status"),
            "party_match_reason": pf.get("party_match_reason"),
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
        "invoice_supplier_raw",
        "invoice_party_name_id",
        "invoice_party_name",
        "po_party_name_id",
        "po_party_name",
        "effective_party_name_id",
        "effective_party_name",
        "party_match_status",
        "party_match_reason",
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
        party_fields = _party_fields_for_invoice(inv)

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
            snap = _build_line_snapshot(inv, line, match_fields, party_fields)
            sug = by_line_id.get(line_id) or by_sort.get(sort_order)

            party_vals = (
                party_fields.get("invoice_supplier_raw"),
                party_fields.get("invoice_party_name_id"),
                party_fields.get("invoice_party_name"),
                party_fields.get("po_party_name_id"),
                party_fields.get("po_party_name"),
                party_fields.get("effective_party_name_id"),
                party_fields.get("effective_party_name"),
                party_fields.get("party_match_status"),
                party_fields.get("party_match_reason"),
            )

            if sug is None:
                cur.execute(
                    """
                    INSERT INTO invoice_in_suggestions (
                        invoice_id, invoice_line_id, line_sort_order, status,
                        product_name, ci_name, matched_master_id,
                        matched_po_id, matched_po_line_id, po_ci_name,
                        match_status, match_reason, received_date,
                        invoice_supplier_raw, invoice_party_name_id, invoice_party_name,
                        po_party_name_id, po_party_name,
                        effective_party_name_id, effective_party_name,
                        party_match_status, party_match_reason,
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
                        %s, %s,
                        %s, %s,
                        %s, %s,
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
                        *party_vals,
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
                            invoice_supplier_raw = %s,
                            invoice_party_name_id = %s,
                            invoice_party_name = %s,
                            po_party_name_id = %s,
                            po_party_name = %s,
                            effective_party_name_id = %s,
                            effective_party_name = %s,
                            party_match_status = %s,
                            party_match_reason = %s,
                            party_name = %s,
                            product_name = %s,
                            invoice_number = %s,
                            invoice_date = %s,
                            quantity = %s,
                            uom = %s,
                            batch_number = %s,
                            source_snapshot = %s::jsonb,
                            needs_review_at = COALESCE(needs_review_at, %s),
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
                            *party_vals,
                            snap.get("party_name"),
                            snap.get("product_name"),
                            snap.get("invoice_number"),
                            snap.get("invoice_date"),
                            snap.get("quantity"),
                            snap.get("uom"),
                            snap.get("batch_number"),
                            json.dumps(merged),
                            now,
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
                    invoice_supplier_raw = %s,
                    invoice_party_name_id = %s,
                    invoice_party_name = %s,
                    po_party_name_id = %s,
                    po_party_name = %s,
                    effective_party_name_id = %s,
                    effective_party_name = %s,
                    party_match_status = %s,
                    party_match_reason = %s,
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
                    *party_vals,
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
    """Remove pending suggestions; mark approved rows for review."""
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
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                party_match_reason = COALESCE(
                    party_match_reason, 'Source invoice was deleted'
                ),
                needs_review_at = COALESCE(needs_review_at, NOW()),
                updated_at = NOW()
            WHERE invoice_id = %s AND status = %s
            """,
            (STATUS_NEEDS_REVIEW, invoice_id, STATUS_APPROVED),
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
            row["supplier_verified"] = (
                row.get("party_match_status") == invoice_supplier_match.STATUS_MATCHED
                and bool(row.get("effective_party_name_id"))
                and bool((row.get("effective_party_name") or "").strip())
            )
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
        out["supplier_verified"] = (
            out.get("party_match_status") == invoice_supplier_match.STATUS_MATCHED
            and bool(out.get("effective_party_name_id"))
            and bool((out.get("effective_party_name") or "").strip())
        )
        return out
    finally:
        con.close()


_EDITABLE_FIELDS = frozenset(
    {
        "product_name",
        "ci_name",
        "matched_master_id",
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


def _get_official_party_name(cur, party_name_id) -> tuple[int, str]:
    """Validate an ID against the same active IMS Party Names source as the UI."""
    try:
        party_id = int(party_name_id)
    except (TypeError, ValueError):
        raise ValueError("Select a valid Party Name from the IMS Party Names list")
    cur.execute(
        """
        SELECT id, value
        FROM inventory_dropdown_values
        WHERE id = %s
          AND dropdown_type = 'party_name'
          AND (
              import_run_id IS NULL
              OR import_run_id = (
                  SELECT MAX(id)::text
                  FROM import_runs
                  WHERE module = 'ims_dropdown'
              )
          )
        LIMIT 1
        """,
        (party_id,),
    )
    row = cur.fetchone()
    if not row:
        raise ValueError("Selected Party Name is not in the official IMS Party Names list")
    return int(row["id"]), str(row["value"]).strip()


def _supplier_update_for_selection(sug: dict, party_id: int, party_name: str) -> dict:
    """Build canonical supplier fields, preserving a real PO supplier conflict."""
    matched_po_id = sug.get("matched_po_id")
    po_party_id = sug.get("po_party_name_id")
    po_party_name = (sug.get("po_party_name") or "").strip()

    conflicts = False
    if matched_po_id:
        if po_party_id:
            conflicts = int(po_party_id) != party_id
        elif po_party_name:
            conflicts = (
                invoice_supplier_match.normalize_supplier_name(po_party_name)
                != invoice_supplier_match.normalize_supplier_name(party_name)
            )

    if conflicts:
        return {
            "party_name_id": party_id,
            "party_name": party_name,
            "invoice_party_name_id": party_id,
            "invoice_party_name": party_name,
            "effective_party_name_id": None,
            "effective_party_name": None,
            "party_match_status": invoice_supplier_match.STATUS_PO_MISMATCH,
            "party_match_reason": "Invoice supplier differs from PO supplier",
        }

    # If a PO is matched and agrees, its canonical ID is authoritative. The
    # selected official text is still canonical and is safe to persist.
    effective_id = int(po_party_id) if matched_po_id and po_party_id else party_id
    effective_name = party_name
    return {
        "party_name_id": party_id,
        "party_name": party_name,
        "invoice_party_name_id": party_id,
        "invoice_party_name": party_name,
        "effective_party_name_id": effective_id,
        "effective_party_name": effective_name,
        "party_match_status": invoice_supplier_match.STATUS_MATCHED,
        "party_match_reason": None,
    }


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
        selected_supplier = None
        if "party_name_id" in data:
            party_id, party_name = _get_official_party_name(cur, data["party_name_id"])
            selected_supplier = _supplier_update_for_selection(
                sug, party_id, party_name
            )
            updates.update(selected_supplier)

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

        if selected_supplier:
            invoice_status = selected_supplier["party_match_status"]
            invoice_reason = selected_supplier["party_match_reason"]
            cur.execute(
                """
                UPDATE invoice_headers SET
                    supplier_party_name_id = %s,
                    supplier_match_status = %s,
                    supplier_match_reason = %s,
                    supplier_match_updated_at = %s
                WHERE id = %s
                """,
                (
                    selected_supplier["invoice_party_name_id"],
                    invoice_status,
                    invoice_reason,
                    _now_iso(),
                    sug["invoice_id"],
                ),
            )
            # Supplier verification is invoice-level. Keep sibling pending
            # suggestions synchronized without touching raw OCR supplier text.
            cur.execute(
                """
                UPDATE invoice_in_suggestions SET
                    party_name_id = %s,
                    party_name = %s,
                    invoice_party_name_id = %s,
                    invoice_party_name = %s,
                    effective_party_name_id = %s,
                    effective_party_name = %s,
                    party_match_status = %s,
                    party_match_reason = %s,
                    updated_at = %s
                WHERE invoice_id = %s
                  AND id <> %s
                  AND status IN (%s, %s)
                """,
                (
                    selected_supplier["party_name_id"],
                    selected_supplier["party_name"],
                    selected_supplier["invoice_party_name_id"],
                    selected_supplier["invoice_party_name"],
                    selected_supplier["effective_party_name_id"],
                    selected_supplier["effective_party_name"],
                    selected_supplier["party_match_status"],
                    selected_supplier["party_match_reason"],
                    _now_iso(),
                    sug["invoice_id"],
                    suggestion_id,
                    STATUS_PENDING,
                    STATUS_NEEDS_REVIEW,
                ),
            )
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


def _validate_supplier_for_approval(sug: dict) -> None:
    status = sug.get("party_match_status")
    eff_id = sug.get("effective_party_name_id")
    eff_name = (sug.get("effective_party_name") or "").strip()
    if (
        status != invoice_supplier_match.STATUS_MATCHED
        or not eff_id
        or not eff_name
    ):
        reason = sug.get("party_match_reason") or "Supplier not verified"
        raise SupplierNotVerifiedError(reason)


def _validate_for_approval(sug: dict, cur) -> tuple[str, dict]:
    """Return (resolved_item_name, ims_in_payload)."""
    _validate_supplier_for_approval(sug)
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
    party = (sug.get("effective_party_name") or "").strip() or None

    payload = {
        "product_name": item_name,
        "product": item_name,
        "qty": qty,
        "party_name": party,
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

        if sug["status"] not in (STATUS_PENDING,):
            if sug["status"] == STATUS_NEEDS_REVIEW:
                raise ValueError(
                    "Source invoice changed after approval. Use Review Changes to resolve."
                )
            raise ValueError(f"Cannot approve suggestion with status '{sug['status']}'")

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
        except SupplierNotVerifiedError as exc:
            results.append(
                {
                    "id": sid_int,
                    "ok": False,
                    "error": exc.error_code,
                    "message": str(exc),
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


_REVIEW_FIELD_LABELS = {
    "party_name": "Party Name",
    "effective_party_name": "Party Name",
    "quantity": "Quantity",
    "matched_master_id": "IMS Product",
    "product_name": "Description",
    "invoice_number": "Invoice Number",
    "invoice_date": "Invoice Date",
    "received_date": "Received Date",
    "uom": "UOM",
    "batch_number": "Batch",
    "matched_po_id": "Matched PO",
    "po_ci_name": "PO CI Name",
}


def _parse_snapshot(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _review_snaps(sug: dict) -> tuple[dict, dict]:
    snap = _parse_snapshot(sug.get("source_snapshot"))
    if "previous" in snap and "current" in snap:
        return snap.get("previous") or {}, snap.get("current") or {}
    return snap, snap


def get_review_diff(suggestion_id: int) -> dict:
    """Return field-level diff for a needs_review suggestion."""
    ensure_invoice_in_suggestions_table()
    sug = get_suggestion_by_id(suggestion_id)
    if not sug:
        raise ValueError("Suggestion not found")
    if sug["status"] != STATUS_NEEDS_REVIEW:
        raise ValueError("Suggestion is not in needs_review state")

    prev, current = _review_snaps(sug)
    ims_row = None
    con = _get_conn()
    cur = con.cursor()
    try:
        ims_id = sug.get("approved_ims_in_id")
        if ims_id:
            cur.execute(
                """
                SELECT id, product_name, product, qty, party_name,
                       invoice_number, inc_date, received_date
                FROM inventory_in WHERE id = %s
                """,
                (ims_id,),
            )
            row = cur.fetchone()
            ims_row = _row_to_dict(row) if row else None

        changes = []
        keys = set(_REVIEW_FIELD_LABELS) | set(prev.keys()) | set(current.keys())
        for key in sorted(keys):
            if key not in _REVIEW_FIELD_LABELS:
                continue
            old_val = prev.get(key)
            new_val = current.get(key)
            if old_val == new_val:
                continue
            ims_val = None
            if ims_row:
                if key in ("party_name", "effective_party_name"):
                    ims_val = ims_row.get("party_name")
                elif key == "quantity":
                    ims_val = ims_row.get("qty")
                elif key == "invoice_number":
                    ims_val = ims_row.get("invoice_number")
                elif key == "invoice_date":
                    ims_val = ims_row.get("inc_date")
                elif key == "received_date":
                    ims_val = ims_row.get("received_date")
                elif key == "matched_master_id":
                    ims_val = ims_row.get("product_name")
            label = _REVIEW_FIELD_LABELS.get(key, key)
            if key == "matched_master_id":
                old_val = _resolve_master_item_name(cur, old_val) if old_val else old_val
                new_val = _resolve_master_item_name(cur, new_val) if new_val else new_val
            changes.append(
                {
                    "field": key,
                    "label": label,
                    "approved_value": old_val,
                    "current_value": new_val,
                    "ims_in_value": ims_val,
                }
            )

        product_changed = prev.get("matched_master_id") != current.get("matched_master_id")
        return {
            "suggestion_id": suggestion_id,
            "invoice_id": sug.get("invoice_id"),
            "ims_in_id": ims_id,
            "ims_in_row": ims_row,
            "changes": changes,
            "product_change_blocked": product_changed,
            "quantity_changed": prev.get("quantity") != current.get("quantity"),
            "party_changed": (
                prev.get("effective_party_name") != current.get("effective_party_name")
                or prev.get("party_name") != current.get("party_name")
            ),
            "needs_review_at": sug.get("needs_review_at"),
            "approved_at": sug.get("approved_at"),
            "approved_by": sug.get("approved_by"),
        }
    finally:
        con.close()


def acknowledge_current(
    suggestion_id: int, resolved_by: Optional[str] = None
) -> dict:
    """Keep existing IMS In row; refresh approved snapshot to current invoice state."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT * FROM invoice_in_suggestions WHERE id = %s FOR UPDATE
            """,
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")
        if sug["status"] != STATUS_NEEDS_REVIEW:
            raise ValueError("Suggestion is not in needs_review state")
        if not sug.get("approved_ims_in_id"):
            raise ValueError("No linked IMS In entry to keep")

        _, current = _review_snaps(_row_to_dict(sug))
        now = _now_iso()
        audit = {
            "resolution": REVIEW_RESOLUTION_KEPT,
            "resolved_at": now,
            "resolved_by": resolved_by,
            "previous_snapshot": _parse_snapshot(sug.get("source_snapshot")).get(
                "previous"
            ),
        }
        merged = dict(current)
        merged["_review_audit"] = audit

        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                source_snapshot = %s::jsonb,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_APPROVED,
                json.dumps(_json_safe(merged)),
                REVIEW_RESOLUTION_KEPT,
                now,
                resolved_by,
                now,
                suggestion_id,
            ),
        )
        con.commit()
        return get_suggestion_by_id(suggestion_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def update_approved_entry(
    suggestion_id: int,
    *,
    resolved_by: Optional[str] = None,
    confirm_quantity: bool = False,
) -> dict:
    """Update the existing approved inventory_in row from current suggestion values."""
    ensure_invoice_in_suggestions_table()
    sug = get_suggestion_by_id(suggestion_id)
    if not sug:
        raise ValueError("Suggestion not found")
    if sug["status"] != STATUS_NEEDS_REVIEW:
        raise ValueError("Suggestion is not in needs_review state")
    ims_id = sug.get("approved_ims_in_id")
    if not ims_id:
        raise ValueError("No linked IMS In entry to update")

    prev, current = _review_snaps(sug)
    if prev.get("matched_master_id") != current.get("matched_master_id"):
        raise ValueError(
            "Product/CI match changed — update the invoice or use Keep Existing Entry. "
            "Changing IMS product requires a controlled reversal workflow."
        )

    qty_changed = prev.get("quantity") != current.get("quantity")
    if qty_changed and not confirm_quantity:
        raise ValueError(
            "Quantity changed — set confirm_quantity=true to update stock totals."
        )

    _validate_supplier_for_approval(sug)

    master_id = sug.get("matched_master_id")
    con = _get_conn()
    cur = con.cursor()
    try:
        item_name = _resolve_master_item_name(cur, master_id) if master_id else None
        if not item_name:
            raise ValueError("Matched master item not found")

        cur.execute(
            """
            SELECT product_name, party_name, received_date, qty
            FROM inventory_in WHERE id = %s FOR UPDATE
            """,
            (ims_id,),
        )
        old = cur.fetchone()
        if not old:
            raise ValueError(f"IMS In row #{ims_id} not found")

        party = (sug.get("effective_party_name") or "").strip() or None
        qty = _to_float(sug.get("quantity"))
        inc_dmy = to_dmy(sug.get("invoice_date"))
        rec_dmy = to_dmy(sug.get("received_date")) or inc_dmy
        inv_no = (sug.get("invoice_number") or "").strip() or None
        is_valid = _check_master_sku(cur, item_name)

        cur.execute(
            """
            UPDATE inventory_in SET
                product_name = %s,
                product = %s,
                qty = %s,
                party_name = %s,
                invoice_number = %s,
                inc_date = %s,
                received_date = %s,
                is_valid_master = %s
            WHERE id = %s
            """,
            (
                item_name,
                item_name,
                qty,
                party,
                inv_no,
                inc_dmy,
                rec_dmy,
                is_valid,
                ims_id,
            ),
        )

        _sync_breakdown_delta(
            cur,
            old["product_name"],
            old["party_name"],
            old["received_date"],
            -(float(old["qty"]) or 0),
        )
        _sync_breakdown_delta(cur, item_name, party, rec_dmy, float(qty or 0))

        now = _now_iso()
        audit = {
            "resolution": REVIEW_RESOLUTION_UPDATED,
            "resolved_at": now,
            "resolved_by": resolved_by,
            "updated_fields": [
                k
                for k in _REVIEW_FIELD_LABELS
                if prev.get(k) != current.get(k)
            ],
        }
        merged = dict(current)
        merged["_review_audit"] = audit

        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                party_name = %s,
                effective_party_name = %s,
                quantity = %s,
                source_snapshot = %s::jsonb,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_APPROVED,
                party,
                party,
                qty,
                json.dumps(_json_safe(merged)),
                REVIEW_RESOLUTION_UPDATED,
                now,
                resolved_by,
                now,
                suggestion_id,
            ),
        )
        con.commit()
        return {
            "ok": True,
            "suggestion": get_suggestion_by_id(suggestion_id),
            "ims_in_id": ims_id,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

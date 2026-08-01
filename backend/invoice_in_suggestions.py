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
import schema_once
from psycopg.rows import dict_row

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_SOURCE_DELETED = "source_deleted"
STATUS_APPROVED_ENTRY_MISSING = "approved_entry_missing"
STATUS_DISMISSED = "dismissed"

VALID_STATUSES = frozenset(
    {
        STATUS_PENDING,
        STATUS_APPROVED,
        STATUS_REJECTED,
        STATUS_NEEDS_REVIEW,
        STATUS_SOURCE_DELETED,
        STATUS_APPROVED_ENTRY_MISSING,
        STATUS_DISMISSED,
    }
)

# Shown in Pending Verification (pre-approval / missing entry only).
PENDING_QUEUE_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_APPROVED_ENTRY_MISSING}
)

# Linked IMS In rows that should be yellow-highlighted.
ROW_REVIEW_STATUSES = frozenset({STATUS_NEEDS_REVIEW, STATUS_SOURCE_DELETED})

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
REVIEW_RESOLUTION_DELETED_ENTRY = "deleted_ims_entry"
REVIEW_RESOLUTION_RECREATED = "recreated_entry"
REVIEW_RESOLUTION_DISMISSED = "dismissed"


def _get_conn():
    import tenancy

    return tenancy.get_conn()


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


@schema_once.once_per_process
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
        WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          AND import_run_id = (
            SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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


_MATERIAL_COMPARE_KEYS = (
    "product_name",
    "ci_name",
    "po_ci_name",
    "matched_po_id",
    "matched_po_line_id",
    "matched_master_id",
    "party_name",
    "invoice_party_name_id",
    "invoice_party_name",
    "effective_party_name_id",
    "effective_party_name",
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


def _norm_text(v) -> str:
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v).strip()).casefold()


def _norm_compare_value(key: str, v):
    """Normalize a snapshot value for material comparison."""
    if v is None:
        return None
    if key in ("invoice_date", "received_date"):
        dmy = to_dmy(str(v))
        return _norm_text(dmy) if dmy else _norm_text(v)
    if key in (
        "quantity",
        "number_of_packs",
        "price_per_uom",
        "amount",
        "matched_po_id",
        "matched_po_line_id",
        "matched_master_id",
        "invoice_party_name_id",
        "effective_party_name_id",
        "po_party_name_id",
    ):
        num = _to_float(v)
        if num is not None:
            return round(num, 6)
        return _norm_text(v)
    return _norm_text(v)


def _values_materially_equal(key: str, a, b) -> bool:
    return _norm_compare_value(key, a) == _norm_compare_value(key, b)


def _snapshots_differ(a: dict, b: dict) -> bool:
    """True when any material business field differs (ignores formatting-only noise)."""
    for k in _MATERIAL_COMPARE_KEYS:
        if not _values_materially_equal(k, (a or {}).get(k), (b or {}).get(k)):
            return True
    return False


def _baseline_snapshot(prev_snap) -> dict:
    """Last approved/acknowledged snapshot used as the review baseline."""
    snap = prev_snap if isinstance(prev_snap, dict) else {}
    if "previous" in snap and "current" in snap:
        # Keep comparing against the last approved baseline, not the prior current.
        return snap.get("previous") or {}
    if "_review_audit" in snap:
        out = dict(snap)
        out.pop("_review_audit", None)
        return out
    return snap


def _ims_row_exists(cur, ims_in_id: Optional[int]) -> bool:
    if not ims_in_id:
        return False
    cur.execute("SELECT 1 FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT LIMIT 1", (ims_in_id,))
    return cur.fetchone() is not None


def _mark_needs_review_update(
    cur,
    *,
    sug_id: int,
    line_id: int,
    sort_order: int,
    match_fields: dict,
    party_vals: tuple,
    snap: dict,
    baseline: dict,
    now: str,
    status: str = STATUS_NEEDS_REVIEW,
) -> None:
    merged = {
        "previous": baseline,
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
            status,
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
            sug_id,
        ),
    )


def _resolve_master_item_name(cur, matched_master_id: Optional[int]) -> Optional[str]:
    if not matched_master_id:
        return None
    cur.execute(
        """
        SELECT item_name FROM inventory_master
        WHERE id = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          )
        LIMIT 1
        """,
        (matched_master_id,),
    )
    row = cur.fetchone()
    return row["item_name"] if row else None


def _resolve_master_id_by_item_name(cur, item_name: Optional[str]) -> Optional[int]:
    name = (item_name or "").strip()
    if not name:
        return None
    cur.execute(
        """
        SELECT id FROM inventory_master
        WHERE item_name = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          )
        LIMIT 1
        """,
        (name,),
    )
    row = cur.fetchone()
    return int(row["id"]) if row else None


def _fetch_ims_in_row(cur, ims_in_id: Optional[int]) -> Optional[dict]:
    if not ims_in_id:
        return None
    cur.execute(
        """
        SELECT id, product_name, product, qty, party_name,
               invoice_number, inc_date, received_date, is_valid_master
        FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
        """,
        (ims_in_id,),
    )
    row = cur.fetchone()
    return _row_to_dict(row) if row else None


def _ims_row_as_review_values(cur, ims_row: Optional[dict]) -> dict:
    """Map inventory_in columns onto suggestion/review field keys."""
    if not ims_row:
        return {}
    product = (ims_row.get("product_name") or ims_row.get("product") or "").strip() or None
    party = (ims_row.get("party_name") or "").strip() or None
    master_id = _resolve_master_id_by_item_name(cur, product)
    return {
        "product_name": product,
        "matched_master_id": master_id,
        "quantity": ims_row.get("qty"),
        "party_name": party,
        "effective_party_name": party,
        "invoice_party_name": party,
        "invoice_number": ims_row.get("invoice_number"),
        "invoice_date": ims_row.get("inc_date"),
        "received_date": ims_row.get("received_date"),
        # UOM / batch are not stored on inventory_in.
        "uom": None,
        "batch_number": None,
        "number_of_packs": None,
        "price_per_uom": None,
        "matched_po_id": None,
        "po_ci_name": None,
    }


def _display_review_value(cur, key: str, value):
    if key == "matched_master_id":
        if value in (None, ""):
            return None
        name = _resolve_master_item_name(cur, value)
        return name if name else value
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _proposed_invoice_value_usable(cur, key: str, snap: dict) -> bool:
    """True when the latest invoice snapshot can supply a valid replacement."""
    snap = snap or {}
    if key == "matched_master_id":
        mid = snap.get("matched_master_id")
        return bool(_resolve_master_item_name(cur, mid) if mid else None)
    if key == "product_name":
        # Prefer master match; bare description alone is not a product replacement.
        return _proposed_invoice_value_usable(cur, "matched_master_id", snap)
    if key in ("party_name", "effective_party_name", "invoice_party_name"):
        if snap.get("party_match_status") != invoice_supplier_match.STATUS_MATCHED:
            return False
        return bool(
            snap.get("effective_party_name_id")
            and (snap.get("effective_party_name") or snap.get("party_name") or "").strip()
        )
    if key == "quantity":
        qty = _to_float(snap.get("quantity"))
        return qty is not None and qty > 0
    if key in ("invoice_number", "invoice_date", "received_date", "uom", "batch_number",
               "po_ci_name", "pack_unit"):
        val = snap.get(key)
        return val is not None and str(val).strip() != ""
    if key in ("number_of_packs", "price_per_uom", "amount", "matched_po_id", "matched_po_line_id"):
        return snap.get(key) is not None and str(snap.get(key)).strip() != ""
    val = snap.get(key)
    return val is not None and str(val).strip() != ""


def _party_display_from_snap(snap: dict):
    snap = snap or {}
    return (
        snap.get("effective_party_name")
        or snap.get("party_name")
        or snap.get("invoice_party_name")
    )


def _check_master_sku(cur, product_name: Optional[str]) -> int:
    if not product_name:
        return 0
    cur.execute(
        """
        SELECT 1 FROM inventory_master
        WHERE item_name = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
        "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = 'ims_in' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT"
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
             inc_date, received_date, is_valid_master, import_run_id,
             location, txn_type)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
            data.get("location") or "store",
            data.get("txn_type") or "receipt",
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
            JOIN invoice_headers h ON h.id = l.invoice_id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND l.invoice_id = %s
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
            "SELECT * FROM invoice_in_suggestions WHERE invoice_id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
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

            if status in (STATUS_APPROVED, STATUS_NEEDS_REVIEW, STATUS_SOURCE_DELETED):
                baseline = _baseline_snapshot(prev_snap)
                ims_id = sug.get("approved_ims_in_id")
                ims_exists = _ims_row_exists(cur, ims_id) if ims_id else False

                if ims_id and not ims_exists:
                    # Approved IMS In was deleted — do not recreate automatically.
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            status = %s,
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
                            source_snapshot = %s::jsonb,
                            needs_review_at = COALESCE(needs_review_at, %s),
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            STATUS_APPROVED_ENTRY_MISSING,
                            line_id,
                            sort_order,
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
                            json.dumps(
                                {
                                    "previous": baseline,
                                    "current": snap,
                                    "changed_at": now,
                                    "note": "Previously approved IMS In entry was deleted",
                                }
                            ),
                            now,
                            now,
                            sug["id"],
                        ),
                    )
                    continue

                if status == STATUS_SOURCE_DELETED:
                    # Invoice already deleted; keep flag until user resolves.
                    continue

                if _snapshots_differ(baseline or {}, snap):
                    _mark_needs_review_update(
                        cur,
                        sug_id=sug["id"],
                        line_id=line_id,
                        sort_order=sort_order,
                        match_fields=match_fields,
                        party_vals=party_vals,
                        snap=snap,
                        baseline=baseline or {},
                        now=now,
                        status=STATUS_NEEDS_REVIEW,
                    )
                elif status == STATUS_NEEDS_REVIEW:
                    # Values returned to the last approved baseline — clear highlight.
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            status = %s,
                            source_snapshot = %s::jsonb,
                            needs_review_at = NULL,
                            updated_at = %s
                        WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                        """,
                        (STATUS_APPROVED, json.dumps(snap), now, sug["id"]),
                    )
                elif sug["invoice_line_id"] != line_id:
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            invoice_line_id = %s,
                            line_sort_order = %s,
                            updated_at = %s
                        WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                        """,
                        (line_id, sort_order, now, sug["id"]),
                    )
                continue

            if status == STATUS_APPROVED_ENTRY_MISSING:
                # Keep missing-entry state; refresh current invoice values for explicit recreate.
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
                        source_snapshot = %s::jsonb,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        line_id,
                        sort_order,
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
                        json.dumps(
                            {
                                "previous": _baseline_snapshot(prev_snap),
                                "current": snap,
                                "changed_at": now,
                                "note": "Previously approved IMS In entry was deleted",
                            }
                        ),
                        now,
                        sug["id"],
                    ),
                )
                continue

            if status in (STATUS_REJECTED, STATUS_DISMISSED):
                if sug["invoice_line_id"] != line_id:
                    cur.execute(
                        """
                        UPDATE invoice_in_suggestions SET
                            invoice_line_id = %s,
                            line_sort_order = %s,
                            updated_at = %s
                        WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
                    "DELETE FROM invoice_in_suggestions WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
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
    """Remove pending suggestions; flag approved rows without deleting inventory."""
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
        # Invoice + IMS both gone → audit-only (no active pending item).
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                review_resolution = %s,
                review_resolved_at = NOW(),
                updated_at = NOW()
            WHERE invoice_id = %s AND status = %s
            """,
            (
                STATUS_DISMISSED,
                REVIEW_RESOLUTION_DISMISSED,
                invoice_id,
                STATUS_APPROVED_ENTRY_MISSING,
            ),
        )
        # Approved / needs_review with an IMS entry → yellow "source deleted".
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                party_match_reason = COALESCE(
                    party_match_reason, 'Source invoice was deleted'
                ),
                needs_review_at = COALESCE(needs_review_at, NOW()),
                updated_at = NOW()
            WHERE invoice_id = %s
              AND status IN (%s, %s)
              AND approved_ims_in_id IS NOT NULL
            """,
            (
                STATUS_SOURCE_DELETED,
                invoice_id,
                STATUS_APPROVED,
                STATUS_NEEDS_REVIEW,
            ),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def handle_ims_in_deleted(ims_in_id: int) -> None:
    """When an approved IMS In row is manually deleted, mark linked suggestions."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, invoice_id, status
            FROM invoice_in_suggestions
            WHERE approved_ims_in_id = %s
              AND status IN (%s, %s, %s)
            FOR UPDATE
            """,
            (
                ims_in_id,
                STATUS_APPROVED,
                STATUS_NEEDS_REVIEW,
                STATUS_SOURCE_DELETED,
            ),
        )
        rows = cur.fetchall()
        now = _now_iso()
        for row in rows:
            # Invoice already gone → audit only.
            if row["status"] == STATUS_SOURCE_DELETED:
                new_status = STATUS_DISMISSED
                resolution = REVIEW_RESOLUTION_DISMISSED
            else:
                # Check invoice still exists
                cur.execute(
                    "SELECT 1 FROM invoice_headers WHERE id = %s LIMIT 1",
                    (row["invoice_id"],),
                )
                if cur.fetchone():
                    new_status = STATUS_APPROVED_ENTRY_MISSING
                    resolution = None
                else:
                    new_status = STATUS_DISMISSED
                    resolution = REVIEW_RESOLUTION_DISMISSED
            cur.execute(
                """
                UPDATE invoice_in_suggestions SET
                    status = %s,
                    review_resolution = COALESCE(%s, review_resolution),
                    review_resolved_at = CASE
                        WHEN %s = %s THEN NOW() ELSE review_resolved_at END,
                    needs_review_at = COALESCE(needs_review_at, %s),
                    updated_at = %s
                WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                """,
                (
                    new_status,
                    resolution,
                    new_status,
                    STATUS_DISMISSED,
                    now,
                    now,
                    row["id"],
                ),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def list_row_review_flags() -> list:
    """Return suggestion flags for yellow-highlighting IMS In table rows."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT
                s.id AS suggestion_id,
                s.approved_ims_in_id AS ims_in_id,
                s.invoice_id,
                s.invoice_number,
                s.status,
                s.party_match_reason,
                s.needs_review_at,
                h.supplier_invoice_number AS invoice_supplier_invoice_number
            FROM invoice_in_suggestions s
            LEFT JOIN invoice_headers h ON h.id = s.invoice_id
            WHERE s.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND s.status = ANY(%s)
              AND s.approved_ims_in_id IS NOT NULL
            ORDER BY s.updated_at DESC
            """,
            (list(ROW_REVIEW_STATUSES),),
        )
        out = []
        for r in cur.fetchall():
            status = r["status"]
            badge = (
                "Source invoice deleted"
                if status == STATUS_SOURCE_DELETED
                else "Invoice changed"
            )
            out.append(
                {
                    "suggestion_id": r["suggestion_id"],
                    "ims_in_id": r["ims_in_id"],
                    "invoice_id": r["invoice_id"],
                    "invoice_number": r["invoice_number"]
                    or r["invoice_supplier_invoice_number"],
                    "status": status,
                    "badge": badge,
                    "reason": r["party_match_reason"],
                    "needs_review_at": r["needs_review_at"].isoformat()
                    if isinstance(r["needs_review_at"], datetime)
                    else r["needs_review_at"],
                }
            )
        return out
    finally:
        con.close()


def list_suggestions(status_filter: Optional[list[str]] = None) -> list:
    ensure_invoice_in_suggestions_table()
    if not status_filter:
        status_filter = list(PENDING_QUEUE_STATUSES)

    con = _get_conn()
    cur = con.cursor()
    try:
        if status_filter == ["all"]:
            cur.execute(
                """
                SELECT s.*, h.supplier_name AS invoice_supplier_name
                FROM invoice_in_suggestions s
                LEFT JOIN invoice_headers h ON h.id = s.invoice_id
                WHERE s.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                ORDER BY s.created_at DESC, s.id DESC
                """
            )
        else:
            cur.execute(
                """
                SELECT s.*, h.supplier_name AS invoice_supplier_name
                FROM invoice_in_suggestions s
                LEFT JOIN invoice_headers h ON h.id = s.invoice_id
                WHERE s.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
                  AND s.status = ANY(%s)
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
            WHERE s.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND s.id = %s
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
                  WHERE module = 'ims_dropdown' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND status IN (%s, %s)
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
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
    "invoice_party_name": "Party Name",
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
    "number_of_packs": "No. of Packs",
    "price_per_uom": "Price / UOM",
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
    """Return 3-way field-level diff for a post-approval review suggestion."""
    ensure_invoice_in_suggestions_table()
    sug = get_suggestion_by_id(suggestion_id)
    if not sug:
        raise ValueError("Suggestion not found")
    if sug["status"] not in (
        STATUS_NEEDS_REVIEW,
        STATUS_SOURCE_DELETED,
        STATUS_APPROVED_ENTRY_MISSING,
    ):
        raise ValueError(
            f"Suggestion is not in a reviewable state (status={sug['status']})"
        )

    original, new_invoice = _review_snaps(sug)
    con = _get_conn()
    cur = con.cursor()
    try:
        ims_id = sug.get("approved_ims_in_id")
        ims_row = _fetch_ims_in_row(cur, ims_id)
        ims_vals = _ims_row_as_review_values(cur, ims_row)

        # Carry party_match_status onto the new-invoice snap for usability checks.
        new_invoice_with_party = dict(new_invoice or {})
        if "party_match_status" not in new_invoice_with_party:
            new_invoice_with_party["party_match_status"] = sug.get("party_match_status")
            new_invoice_with_party["effective_party_name_id"] = sug.get(
                "effective_party_name_id"
            )

        changes = []
        seen_labels = set()
        for key in _REVIEW_FIELD_LABELS:
            label = _REVIEW_FIELD_LABELS[key]
            if label in seen_labels and key in (
                "party_name",
                "effective_party_name",
                "invoice_party_name",
            ):
                continue

            if key in ("party_name", "effective_party_name", "invoice_party_name"):
                orig_val = _party_display_from_snap(original)
                new_val = _party_display_from_snap(new_invoice)
                ims_val = ims_vals.get("party_name")
                compare_key = "effective_party_name"
            else:
                orig_val = (original or {}).get(key)
                new_val = (new_invoice or {}).get(key)
                ims_val = ims_vals.get(key)
                compare_key = key

            same_orig_ims = _values_materially_equal(compare_key, orig_val, ims_val)
            same_ims_new = _values_materially_equal(compare_key, ims_val, new_val)
            same_orig_new = _values_materially_equal(compare_key, orig_val, new_val)
            if same_orig_ims and same_ims_new and same_orig_new:
                continue

            seen_labels.add(label)

            invoice_changed = not same_orig_new
            usable = True
            note = None
            if invoice_changed and not _proposed_invoice_value_usable(
                cur, compare_key, new_invoice_with_party
            ):
                usable = False
                if ims_val not in (None, ""):
                    note = (
                        "Invoice could not provide a valid replacement; "
                        "current IMS In value will be kept"
                    )

            display_orig = _display_review_value(cur, key, orig_val)
            display_ims = _display_review_value(cur, key, ims_val)
            display_new = _display_review_value(cur, key, new_val)

            changes.append(
                {
                    "field": key,
                    "label": label,
                    "original_invoice_value": display_orig,
                    "current_ims_in_value": display_ims,
                    "new_invoice_value": display_new,
                    # Backward-compatible aliases for older UI clients.
                    "approved_value": display_orig,
                    "current_value": display_new,
                    "ims_in_value": display_ims,
                    "invoice_changed": invoice_changed,
                    "proposed_usable": usable,
                    "note": note,
                }
            )

        master_invoice_changed = not _values_materially_equal(
            "matched_master_id",
            (original or {}).get("matched_master_id"),
            (new_invoice or {}).get("matched_master_id"),
        )
        master_proposed_usable = _proposed_invoice_value_usable(
            cur, "matched_master_id", new_invoice_with_party
        )
        qty_invoice_changed = not _values_materially_equal(
            "quantity",
            (original or {}).get("quantity"),
            (new_invoice or {}).get("quantity"),
        )
        qty_will_apply = qty_invoice_changed and _proposed_invoice_value_usable(
            cur, "quantity", new_invoice_with_party
        )

        return {
            "suggestion_id": suggestion_id,
            "invoice_id": sug.get("invoice_id"),
            "invoice_number": sug.get("invoice_number"),
            "ims_in_id": ims_id,
            "ims_in_row": ims_row,
            "status": sug.get("status"),
            "changes": changes,
            # No longer hard-block approve on product changes; merge preserves valid IMS.
            "product_change_blocked": False,
            "product_will_keep_current": master_invoice_changed
            and not master_proposed_usable
            and bool(ims_vals.get("matched_master_id") or ims_vals.get("product_name")),
            "quantity_changed": qty_will_apply,
            "party_changed": not _values_materially_equal(
                "effective_party_name",
                _party_display_from_snap(original),
                _party_display_from_snap(new_invoice),
            ),
            "needs_review_at": sug.get("needs_review_at"),
            "approved_at": sug.get("approved_at"),
            "approved_by": sug.get("approved_by"),
            "source_deleted": sug.get("status") == STATUS_SOURCE_DELETED,
            "approved_entry_missing": sug.get("status")
            == STATUS_APPROVED_ENTRY_MISSING,
        }
    finally:
        con.close()


def acknowledge_current(
    suggestion_id: int, resolved_by: Optional[str] = None
) -> dict:
    """Reject changes: keep existing IMS In row; refresh approved snapshot."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT * FROM invoice_in_suggestions WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE
            """,
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")
        if sug["status"] not in (STATUS_NEEDS_REVIEW, STATUS_SOURCE_DELETED):
            if sug["status"] == STATUS_APPROVED:
                con.commit()
                return get_suggestion_by_id(suggestion_id)
            raise ValueError("Suggestion is not in a reviewable state")
        if not sug.get("approved_ims_in_id"):
            raise ValueError("No linked IMS In entry to keep")
        if not _ims_row_exists(cur, sug["approved_ims_in_id"]):
            raise ValueError("Linked IMS In entry is missing")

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
        # Baseline becomes the latest invoice so the warning does not immediately return.
        merged = dict(current) if current else {}
        merged["_review_audit"] = audit

        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                source_snapshot = %s::jsonb,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                needs_review_at = NULL,
                updated_at = %s
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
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
    """
    Approve changes: merge latest invoice deltas onto the existing inventory_in row.

    Starts from the current IMS In values and applies only fields that actually
    changed on the invoice when a valid replacement exists. Never creates a
    duplicate IMS In row and never replaces a valid master/product with null.
    """
    ensure_invoice_in_suggestions_table()
    sug = get_suggestion_by_id(suggestion_id)
    if not sug:
        raise ValueError("Suggestion not found")
    if sug["status"] != STATUS_NEEDS_REVIEW:
        if sug["status"] == STATUS_APPROVED and sug.get("approved_ims_in_id"):
            return {
                "ok": True,
                "suggestion": sug,
                "ims_in_id": sug["approved_ims_in_id"],
                "already_resolved": True,
            }
        raise ValueError("Suggestion is not in needs_review state")
    ims_id = sug.get("approved_ims_in_id")
    if not ims_id:
        raise ValueError("No linked IMS In entry to update")

    original, new_invoice = _review_snaps(sug)
    original = original or {}
    new_invoice = new_invoice or {}
    new_invoice_with_party = dict(new_invoice)
    new_invoice_with_party.setdefault("party_match_status", sug.get("party_match_status"))
    new_invoice_with_party.setdefault(
        "effective_party_name_id", sug.get("effective_party_name_id")
    )

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT product_name, product, party_name, received_date, qty,
                   invoice_number, inc_date, is_valid_master
            FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE
            """,
            (ims_id,),
        )
        old = cur.fetchone()
        if not old:
            raise ValueError(f"IMS In row #{ims_id} not found")

        # Base = current approved IMS In row (includes prior manual corrections).
        product_name = (old.get("product_name") or old.get("product") or "").strip() or None
        party = (old.get("party_name") or "").strip() or None
        qty = _to_float(old.get("qty"))
        inv_no = (old.get("invoice_number") or "").strip() or None
        inc_dmy = to_dmy(old.get("inc_date")) or old.get("inc_date")
        rec_dmy = to_dmy(old.get("received_date")) or old.get("received_date")

        applied_fields: list[str] = []
        preserved_fields: list[str] = []
        notes: list[str] = []

        def _invoice_changed(key: str) -> bool:
            if key in ("party_name", "effective_party_name", "invoice_party_name"):
                return not _values_materially_equal(
                    "effective_party_name",
                    _party_display_from_snap(original),
                    _party_display_from_snap(new_invoice),
                )
            return not _values_materially_equal(
                key, original.get(key), new_invoice.get(key)
            )

        # Product / master — only replace when invoice changed AND has a valid master.
        if _invoice_changed("matched_master_id") or _invoice_changed("product_name"):
            if _proposed_invoice_value_usable(cur, "matched_master_id", new_invoice_with_party):
                resolved = _resolve_master_item_name(
                    cur, new_invoice.get("matched_master_id")
                )
                if resolved and not _values_materially_equal(
                    "product_name", product_name, resolved
                ):
                    product_name = resolved
                    applied_fields.append("matched_master_id")
                elif resolved:
                    preserved_fields.append("matched_master_id")
            else:
                preserved_fields.append("matched_master_id")
                if product_name:
                    notes.append(
                        "IMS Product: invoice could not provide a valid replacement; "
                        "kept current IMS In value"
                    )

        # Party / supplier
        if _invoice_changed("effective_party_name") or _invoice_changed("party_name"):
            if _proposed_invoice_value_usable(
                cur, "effective_party_name", new_invoice_with_party
            ):
                proposed_party = (
                    _party_display_from_snap(new_invoice) or ""
                ).strip() or None
                if proposed_party and not _values_materially_equal(
                    "party_name", party, proposed_party
                ):
                    party = proposed_party
                    applied_fields.append("party_name")
                else:
                    preserved_fields.append("party_name")
            else:
                preserved_fields.append("party_name")
                if party:
                    notes.append(
                        "Party Name: invoice could not provide a valid replacement; "
                        "kept current IMS In value"
                    )

        # Quantity
        qty_will_change = False
        if _invoice_changed("quantity"):
            if _proposed_invoice_value_usable(cur, "quantity", new_invoice_with_party):
                proposed_qty = _to_float(new_invoice.get("quantity"))
                if proposed_qty is not None and proposed_qty != float(qty or 0):
                    qty_will_change = True
                    if not confirm_quantity:
                        raise ValueError(
                            "Quantity changed — set confirm_quantity=true to update stock totals."
                        )
                    qty = proposed_qty
                    applied_fields.append("quantity")
                else:
                    preserved_fields.append("quantity")
            else:
                preserved_fields.append("quantity")
                notes.append(
                    "Quantity: invoice could not provide a valid replacement; "
                    "kept current IMS In value"
                )

        # Invoice number / dates
        if _invoice_changed("invoice_number"):
            if _proposed_invoice_value_usable(cur, "invoice_number", new_invoice_with_party):
                proposed = (new_invoice.get("invoice_number") or "").strip() or None
                if not _values_materially_equal("invoice_number", inv_no, proposed):
                    inv_no = proposed
                    applied_fields.append("invoice_number")
            else:
                preserved_fields.append("invoice_number")

        if _invoice_changed("invoice_date"):
            if _proposed_invoice_value_usable(cur, "invoice_date", new_invoice_with_party):
                proposed = to_dmy(new_invoice.get("invoice_date")) or new_invoice.get(
                    "invoice_date"
                )
                if not _values_materially_equal("invoice_date", inc_dmy, proposed):
                    inc_dmy = proposed
                    applied_fields.append("invoice_date")
            else:
                preserved_fields.append("invoice_date")

        if _invoice_changed("received_date"):
            if _proposed_invoice_value_usable(cur, "received_date", new_invoice_with_party):
                proposed = to_dmy(new_invoice.get("received_date")) or new_invoice.get(
                    "received_date"
                )
                if not _values_materially_equal("received_date", rec_dmy, proposed):
                    rec_dmy = proposed
                    applied_fields.append("received_date")
            else:
                preserved_fields.append("received_date")

        if not product_name:
            raise ValueError(
                "Matched master item not found — current IMS In has no product "
                "and the invoice did not provide a valid master"
            )
        if qty is None or float(qty) <= 0:
            raise ValueError("Valid quantity is required on the IMS In entry")
        if not party:
            raise ValueError(
                "Party name is required — current IMS In has no party "
                "and the invoice did not provide a valid supplier"
            )

        is_valid = _check_master_sku(cur, product_name)
        final_master_id = _resolve_master_id_by_item_name(cur, product_name)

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
                product_name,
                product_name,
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
        _sync_breakdown_delta(cur, product_name, party, rec_dmy, float(qty or 0))

        now = _now_iso()
        audit = {
            "resolution": REVIEW_RESOLUTION_UPDATED,
            "resolved_at": now,
            "resolved_by": resolved_by,
            "applied_fields": applied_fields,
            "preserved_fields": preserved_fields,
            "notes": notes,
            "quantity_confirmed": bool(qty_will_change and confirm_quantity),
        }
        # Comparison baseline = latest invoice (not the merged IMS values),
        # so a preserved master does not immediately re-trigger needs_review.
        merged_snap = dict(new_invoice)
        merged_snap["_review_audit"] = audit

        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                party_name = %s,
                effective_party_name = %s,
                quantity = %s,
                invoice_number = %s,
                invoice_date = %s,
                received_date = %s,
                matched_master_id = COALESCE(%s, matched_master_id),
                product_name = COALESCE(%s, product_name),
                source_snapshot = %s::jsonb,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                needs_review_at = NULL,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_APPROVED,
                party,
                party,
                qty,
                inv_no,
                inc_dmy,
                rec_dmy,
                final_master_id,
                product_name,
                json.dumps(_json_safe(merged_snap)),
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
            "applied_fields": applied_fields,
            "preserved_fields": preserved_fields,
            "notes": notes,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_approved_entry_for_source_deleted(
    suggestion_id: int, *, resolved_by: Optional[str] = None
) -> dict:
    """Explicitly delete the IMS In entry after its source invoice was deleted."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM invoice_in_suggestions WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE",
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")
        if sug["status"] != STATUS_SOURCE_DELETED:
            raise ValueError("Suggestion is not marked source_deleted")
        ims_id = sug.get("approved_ims_in_id")
        if not ims_id:
            raise ValueError("No linked IMS In entry")

        cur.execute(
            """
            SELECT product_name, party_name, received_date, qty
            FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE
            """,
            (ims_id,),
        )
        old = cur.fetchone()
        if old:
            cur.execute("DELETE FROM inventory_in WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (ims_id,))
            _sync_breakdown_delta(
                cur,
                old["product_name"],
                old["party_name"],
                old["received_date"],
                -(float(old["qty"]) or 0),
            )

        now = _now_iso()
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                needs_review_at = NULL,
                updated_at = %s
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            """,
            (
                STATUS_DISMISSED,
                REVIEW_RESOLUTION_DELETED_ENTRY,
                now,
                resolved_by,
                now,
                suggestion_id,
            ),
        )
        con.commit()
        return {"ok": True, "deleted_ims_in_id": ims_id}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def recreate_approved_entry(
    suggestion_id: int, *, approved_by: Optional[str] = None
) -> dict:
    """Explicitly recreate a missing approved IMS In entry (idempotent)."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM invoice_in_suggestions WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE",
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")

        if sug["status"] == STATUS_APPROVED and sug.get("approved_ims_in_id"):
            if _ims_row_exists(cur, sug["approved_ims_in_id"]):
                con.commit()
                return {
                    "ok": True,
                    "ims_in_id": sug["approved_ims_in_id"],
                    "already_recreated": True,
                }

        if sug["status"] != STATUS_APPROVED_ENTRY_MISSING:
            raise ValueError(
                "Suggestion is not in approved_entry_missing state"
            )

        sug_dict = _row_to_dict(sug)
        _, ims_payload = _validate_for_approval(sug_dict, cur)
        ims_in_id, is_valid = _insert_ims_in(cur, ims_payload)
        now = _now_iso()
        _, current = _review_snaps(sug_dict)
        snap = current or {
            k: sug_dict.get(k)
            for k in (
                "product_name",
                "quantity",
                "party_name",
                "effective_party_name",
                "invoice_number",
                "invoice_date",
                "received_date",
                "matched_master_id",
            )
        }
        snap["_review_audit"] = {
            "resolution": REVIEW_RESOLUTION_RECREATED,
            "resolved_at": now,
            "resolved_by": approved_by,
        }
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                approved_ims_in_id = %s,
                approved_at = %s,
                approved_by = %s,
                source_snapshot = %s::jsonb,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                needs_review_at = NULL,
                updated_at = %s
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            """,
            (
                STATUS_APPROVED,
                ims_in_id,
                now,
                approved_by,
                json.dumps(_json_safe(snap)),
                REVIEW_RESOLUTION_RECREATED,
                now,
                approved_by,
                now,
                suggestion_id,
            ),
        )
        con.commit()
        return {
            "ok": True,
            "ims_in_id": ims_in_id,
            "is_valid_master": is_valid,
            "already_recreated": False,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def dismiss_suggestion(
    suggestion_id: int, *, resolved_by: Optional[str] = None
) -> dict:
    """Dismiss an approved_entry_missing suggestion (audit only)."""
    ensure_invoice_in_suggestions_table()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM invoice_in_suggestions WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE",
            (suggestion_id,),
        )
        sug = cur.fetchone()
        if not sug:
            raise ValueError("Suggestion not found")
        if sug["status"] == STATUS_DISMISSED:
            con.commit()
            return get_suggestion_by_id(suggestion_id)
        if sug["status"] != STATUS_APPROVED_ENTRY_MISSING:
            raise ValueError("Only missing-entry suggestions can be dismissed")
        now = _now_iso()
        cur.execute(
            """
            UPDATE invoice_in_suggestions SET
                status = %s,
                review_resolution = %s,
                review_resolved_at = %s,
                review_resolved_by = %s,
                needs_review_at = NULL,
                updated_at = %s
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            """,
            (
                STATUS_DISMISSED,
                REVIEW_RESOLUTION_DISMISSED,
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

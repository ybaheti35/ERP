"""
invoice_supplier_match.py
=========================
Match incoming invoice supplier text to canonical IMS Party Names and
validate against matched PO supplier.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

import po_db
import po_fulfillment
import psycopg
from psycopg.rows import dict_row

STATUS_MATCHED = "matched"
STATUS_UNMATCHED = "unmatched"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_PO_MISMATCH = "po_supplier_mismatch"

VALID_SUPPLIER_STATUSES = frozenset(
    {STATUS_MATCHED, STATUS_UNMATCHED, STATUS_AMBIGUOUS, STATUS_PO_MISMATCH}
)

_LEGAL_SUFFIXES = (
    " private limited",
    " private ltd",
    " pvt ltd",
    " pvt. ltd.",
    " pvt. ltd",
    " ltd.",
    " ltd",
    " limited",
    " inc",
    " co.",
    " co",
)


def _get_conn():
    import os

    return psycopg.connect(os.environ["SUPABASE_DB_URL"], row_factory=dict_row)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_supplier_name(name: Optional[str]) -> str:
    """Normalize supplier text for exact comparison only."""
    if not name:
        return ""
    t = str(name).strip().lower()
    t = re.sub(r"[.,\-/]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    changed = True
    while changed:
        changed = False
        for suf in _LEGAL_SUFFIXES:
            if t.endswith(suf):
                t = t[: -len(suf)].strip()
                changed = True
    return re.sub(r"\s+", " ", t).strip()


def _load_party_names(cur) -> list[dict]:
    run_id = po_db._current_dropdown_run_id(cur)
    cur.execute(
        """
        SELECT DISTINCT ON (value) id, value
        FROM inventory_dropdown_values
        WHERE dropdown_type = 'party_name'
          AND (import_run_id IS NULL OR import_run_id = %s)
        ORDER BY value, id
        """,
        (run_id,),
    )
    return cur.fetchall()


def _party_name_by_id(cur, party_id: Optional[int]) -> Optional[str]:
    if not party_id:
        return None
    cur.execute(
        """
        SELECT value FROM inventory_dropdown_values
        WHERE id = %s AND dropdown_type = 'party_name'
        LIMIT 1
        """,
        (party_id,),
    )
    row = cur.fetchone()
    return row["value"] if row else None


def match_supplier_to_party_names(raw_name: Optional[str], parties: list[dict]):
    """
    Returns (party_name_id, status, reason).
    Only exact normalized matches are auto-confirmed.
    """
    norm_raw = normalize_supplier_name(raw_name)
    if not norm_raw:
        return None, STATUS_UNMATCHED, "No Party Name match found"

    matches = []
    for p in parties:
        if normalize_supplier_name(p.get("value")) == norm_raw:
            matches.append(p)

    if len(matches) == 1:
        return int(matches[0]["id"]), STATUS_MATCHED, None
    if len(matches) > 1:
        return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"
    return None, STATUS_UNMATCHED, "No Party Name match found"


def _validate_against_po(
    invoice_raw: Optional[str],
    invoice_party_id: Optional[int],
    po_info: Optional[dict],
) -> tuple[Optional[int], str, Optional[str]]:
    """
    Compare invoice supplier to matched PO supplier.
    Returns (final_party_id, status, reason).
    """
    if not po_info or not po_info.get("matched_po_id"):
        if invoice_party_id:
            return invoice_party_id, STATUS_MATCHED, None
        return None, STATUS_UNMATCHED, "No Party Name match found"

    po_party_id = po_info.get("supplier_party_name_id")
    po_party_name = po_info.get("supplier_name")

    if not invoice_party_id:
        return (
            None,
            STATUS_PO_MISMATCH,
            "Invoice has no verified Party Name match and PO supplier differs",
        )

    if po_party_id and int(invoice_party_id) != int(po_party_id):
        return (
            invoice_party_id,
            STATUS_PO_MISMATCH,
            "Invoice supplier differs from PO supplier",
        )

    raw_norm = normalize_supplier_name(invoice_raw)
    po_norm = normalize_supplier_name(po_party_name)
    inv_party_name = po_info.get("_invoice_party_name")
    inv_norm = normalize_supplier_name(inv_party_name)

    if po_norm and raw_norm and raw_norm != po_norm and inv_norm != po_norm:
        if int(invoice_party_id) == int(po_party_id):
            return invoice_party_id, STATUS_MATCHED, None

    if po_party_id and int(invoice_party_id) == int(po_party_id):
        return invoice_party_id, STATUS_MATCHED, None

    return (
        invoice_party_id,
        STATUS_PO_MISMATCH,
        "Invoice supplier differs from PO supplier",
    )


def rematch_unlinked_invoices(max_n: int = 300) -> int:
    """
    For invoices with no canonical party ID, run exact normalized auto-match.
    Safe for older rows that never went through sync_invoice_supplier_match.
    Returns how many invoices were processed.
    """
    import invoice_db

    invoice_db.migrate_invoice_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id
            FROM invoice_headers
            WHERE supplier_party_name_id IS NULL
            ORDER BY id DESC
            LIMIT %s
            """,
            (max_n,),
        )
        ids = [int(r["id"]) for r in cur.fetchall()]
    finally:
        con.close()

    for inv_id in ids:
        try:
            sync_invoice_supplier_match(inv_id)
        except Exception as exc:
            print(f"[invoice_supplier_match] rematch failed id={inv_id}: {exc}", flush=True)
    return len(ids)


def sync_invoice_supplier_match(invoice_id: int, *, manual_party_id: Optional[int] = None) -> dict:
    """
    Recompute invoice supplier match fields and persist on invoice_headers.
    manual_party_id: user-selected canonical Party Name (overrides auto-match).
    """
    import invoice_db

    invoice_db.migrate_invoice_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, supplier_name, supplier_party_name_id, our_po_number
            FROM invoice_headers WHERE id = %s
            """,
            (invoice_id,),
        )
        inv = cur.fetchone()
        if not inv:
            return {}

        parties = _load_party_names(cur)
        po_info = po_fulfillment.get_invoice_matched_po(invoice_id)
        if po_info:
            po_info = dict(po_info)

        if manual_party_id is not None:
            party_id = int(manual_party_id)
            pname = _party_name_by_id(cur, party_id)
            if not pname:
                raise ValueError(f"Party Name id {party_id} not found")
            po_info = po_info or {}
            po_info["_invoice_party_name"] = pname
            party_id, status, reason = _validate_against_po(
                inv["supplier_name"], party_id, po_info
            )
            if status == STATUS_MATCHED:
                reason = None
        else:
            auto_id, auto_status, auto_reason = match_supplier_to_party_names(
                inv["supplier_name"], parties
            )
            # Prefer exact auto-match; otherwise keep an existing canonical link
            # (manual verify must not be cleared on later pipeline syncs).
            existing_id = inv.get("supplier_party_name_id")
            try:
                existing_id = int(existing_id) if existing_id is not None else None
            except (TypeError, ValueError):
                existing_id = None
            if existing_id and not _party_name_by_id(cur, existing_id):
                existing_id = None

            party_id = auto_id if auto_id is not None else existing_id
            po_info = po_info or {}
            if party_id:
                po_info["_invoice_party_name"] = _party_name_by_id(cur, party_id)
            party_id, status, reason = _validate_against_po(
                inv["supplier_name"], party_id, po_info
            )
            if status == STATUS_UNMATCHED and auto_status == STATUS_AMBIGUOUS and not party_id:
                status = STATUS_AMBIGUOUS
                reason = auto_reason
            elif status == STATUS_UNMATCHED and not party_id:
                status = auto_status
                reason = auto_reason or reason
            elif status == STATUS_MATCHED:
                reason = None

        now = _now_iso()
        cur.execute(
            """
            UPDATE invoice_headers SET
                supplier_party_name_id = %s,
                supplier_match_status = %s,
                supplier_match_reason = %s,
                supplier_match_updated_at = %s
            WHERE id = %s
            """,
            (party_id, status, reason, now, invoice_id),
        )
        con.commit()

        canonical = _party_name_by_id(cur, party_id) if party_id else None
        result = {
            "invoice_id": invoice_id,
            "supplier_name": inv["supplier_name"],
            "supplier_party_name_id": party_id,
            "supplier_party_name": canonical,
            "supplier_match_status": status,
            "supplier_match_reason": reason,
            "matched_po_id": (po_info or {}).get("matched_po_id"),
            "po_party_name_id": (po_info or {}).get("supplier_party_name_id"),
            "po_party_name": (po_info or {}).get("supplier_name"),
        }
        print(f"[invoice_supplier_match] invoice_id={invoice_id} status={status!r}")
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def compute_effective_party(invoice: dict, po_info: Optional[dict] = None) -> dict:
    """
    Effective canonical supplier for IMS In suggestions.
    Priority: verified match consistent with PO when PO exists; else verified invoice match.
    """
    status = invoice.get("supplier_match_status")
    party_id = invoice.get("supplier_party_name_id")
    party_name = invoice.get("supplier_party_name")

    if not party_name and party_id:
        con = _get_conn()
        cur = con.cursor()
        try:
            party_name = _party_name_by_id(cur, party_id)
        finally:
            con.close()

    if po_info is None:
        po_info = po_fulfillment.get_invoice_matched_po(invoice.get("id"))

    po_party_id = (po_info or {}).get("supplier_party_name_id")
    po_party_name = (po_info or {}).get("supplier_name")
    matched_po_id = (po_info or {}).get("matched_po_id")

    inv_raw = invoice.get("supplier_name")
    inv_party_id = party_id

    effective_id = None
    effective_name = None
    party_status = status or STATUS_UNMATCHED
    party_reason = invoice.get("supplier_match_reason")

    if status == STATUS_MATCHED and inv_party_id and party_name:
        if matched_po_id:
            if po_party_id and int(inv_party_id) == int(po_party_id):
                effective_id = inv_party_id
                effective_name = party_name
                party_status = STATUS_MATCHED
                party_reason = None
            else:
                party_status = STATUS_PO_MISMATCH
                party_reason = party_reason or "Invoice supplier differs from PO supplier"
        else:
            effective_id = inv_party_id
            effective_name = party_name
            party_status = STATUS_MATCHED
            party_reason = None
    elif matched_po_id and not inv_party_id:
        party_status = STATUS_PO_MISMATCH
        party_reason = party_reason or (
            "Invoice has no verified Party Name match and PO supplier differs"
        )
    elif status in (STATUS_UNMATCHED, STATUS_AMBIGUOUS):
        party_status = status
        party_reason = party_reason or "No Party Name match found"

    return {
        "invoice_supplier_raw": inv_raw,
        "invoice_party_name_id": inv_party_id,
        "invoice_party_name": party_name,
        "po_party_name_id": po_party_id,
        "po_party_name": po_party_name,
        "matched_po_id": matched_po_id,
        "effective_party_name_id": effective_id,
        "effective_party_name": effective_name,
        "party_match_status": party_status,
        "party_match_reason": party_reason,
        "supplier_verified": bool(
            effective_id and party_status == STATUS_MATCHED
        ),
    }

"""
ims_transfers.py
================
Store ↔ WIP transfer workflow.

Store → WIP:
  1. requested  — WIP request; no stock change
  2. dispatched — Store Out created; Store stock reduced, and the WIP In is
                  created in the same action (see AUTO_RECEIVE_STORE_TO_WIP),
                  so the transfer goes straight to received.

  The separate WIP-receipt confirmation step was removed: material handed over
  internally arrives immediately, and making WIP acknowledge it left stock
  sitting in neither location until someone clicked. Because dispatch and
  receipt now use the same quantities, a Store → WIP transfer can no longer end
  in `discrepancy` — that only remains reachable for WIP → Store returns, which
  still confirm on receipt.

WIP → Store return:
  1. requested
  2. dispatched — WIP Out created
  3. received   — Store In created

Normal returns require bag_count × kg_per_bag = quantity (complete bags).
Discrepancies between dispatched and received require manager resolution.

Future production linking:
  ims_transfer_lines.production_ref_type / production_ref_id are reserved for
  formulation sheets, Production Sheets, job cards, or batches. WIP production
  consumption is entered manually via WIP Out for now (see inventory_out
  production_ref_* columns).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import ims_locations as loc
import psycopg
from psycopg.rows import dict_row

import audit

DIR_STORE_TO_WIP = "store_to_wip"
DIR_WIP_TO_STORE = "wip_to_store"
VALID_DIRECTIONS = frozenset({DIR_STORE_TO_WIP, DIR_WIP_TO_STORE})

# Store → WIP completes in one action: dispatching creates the Store Out and
# the WIP In together. Set False to restore the two-step dispatch-then-receive
# flow (WIP → Store returns always keep their separate receipt step).
AUTO_RECEIVE_STORE_TO_WIP = True

STATUS_REQUESTED = "requested"
STATUS_DISPATCHED = "dispatched"
STATUS_RECEIVED = "received"
STATUS_CANCELLED = "cancelled"
STATUS_DISCREPANCY = "discrepancy"
STATUS_REJECTED = "rejected"
VALID_STATUSES = frozenset(
    {
        STATUS_REQUESTED,
        STATUS_DISPATCHED,
        STATUS_RECEIVED,
        STATUS_CANCELLED,
        STATUS_DISCREPANCY,
        STATUS_REJECTED,
    }
)

TRANSFER_PARTY_STORE_TO_WIP = "Transfer Store → WIP"
TRANSFER_PARTY_WIP_TO_STORE = "Transfer WIP → Store"
TRANSFER_HANDOVER_STORE_TO_WIP = "WIP Transfer"
TRANSFER_HANDOVER_WIP_TO_STORE = "Store Return"



def _get_conn():
    import tenancy
    return tenancy.get_conn()


def _now():
    return datetime.now(timezone.utc)


def _now_iso():
    return _now().isoformat()


def _to_float(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _row(row) -> dict:
    return _json_safe(dict(row)) if row else {}


def _today_dmy() -> str:
    return datetime.now().strftime("%d/%m/%Y")


def _qty_from_bags(bag_count, kg_per_bag) -> Optional[float]:
    b = _to_float(bag_count)
    k = _to_float(kg_per_bag)
    if b is None or k is None:
        return None
    return round(b * k, 6)


def _bags_match_qty(qty, bag_count, kg_per_bag, *, tol: float = 0.001) -> bool:
    expected = _qty_from_bags(bag_count, kg_per_bag)
    q = _to_float(qty)
    if expected is None or q is None:
        return False
    return abs(expected - q) <= tol


def _run_id(cur, module: str):
    cur.execute(
        "SELECT MAX(id)::text AS run_id FROM import_runs WHERE module = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
        (module,),
    )
    row = cur.fetchone()
    return row["run_id"] if row else None


def _check_master(cur, product_name: str) -> int:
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


def _resolve_master_id(cur, product_name: str) -> Optional[int]:
    cur.execute(
        """
        SELECT id FROM inventory_master
        WHERE item_name = %s
          AND import_run_id = (
              SELECT MAX(id)::text FROM import_runs WHERE module = 'ims_master' AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          )
        LIMIT 1
        """,
        (product_name,),
    )
    row = cur.fetchone()
    return int(row["id"]) if row else None


def _clean_lines(raw_lines: list) -> list[dict]:
    cleaned = []
    for i, ln in enumerate(raw_lines or []):
        name = (ln.get("product_name") or "").strip()
        if not name:
            continue
        req = _to_float(ln.get("requested_qty"))
        bags = _to_float(ln.get("bag_count"))
        kpb = _to_float(ln.get("kg_per_bag"))
        if req is None and bags is not None and kpb is not None:
            req = _qty_from_bags(bags, kpb)
        if req is None or req <= 0:
            raise ValueError(f"Line {i + 1}: requested quantity must be > 0")
        cleaned.append(
            {
                "master_id": ln.get("master_id"),
                "product_name": name,
                "requested_qty": req,
                "bag_count": bags,
                "kg_per_bag": kpb,
                "notes": (ln.get("notes") or "").strip() or None,
                "sort_order": int(ln.get("sort_order") or i),
                "production_ref_type": (ln.get("production_ref_type") or "").strip()
                or None,
                "production_ref_id": (ln.get("production_ref_id") or "").strip() or None,
            }
        )
    if not cleaned:
        raise ValueError("At least one product line is required")
    return cleaned


def create_transfer(
    *,
    direction: str,
    lines: list,
    notes: Optional[str] = None,
    requested_by: Optional[str] = None,
    require_complete_bags: bool = False,
    output_product: Optional[str] = None,
    indent_no: Optional[str] = None,
    requested_date: Optional[str] = None,
    shift: Optional[str] = None,
    source: Optional[str] = None,
) -> dict:
    """Create a transfer in requested status (no stock movement)."""
    loc.ensure_location_schema()
    direction = (direction or "").strip().lower()
    if direction not in VALID_DIRECTIONS:
        raise ValueError("direction must be store_to_wip or wip_to_store")

    cleaned = _clean_lines(lines)
    if require_complete_bags or direction == DIR_WIP_TO_STORE:
        for ln in cleaned:
            if not _bags_match_qty(ln["requested_qty"], ln["bag_count"], ln["kg_per_bag"]):
                raise ValueError(
                    f"{ln['product_name']}: return quantity must equal "
                    "bag count × kg per bag (complete bags only)"
                )

    con = _get_conn()
    cur = con.cursor()
    try:
        now = _now()
        cur.execute(
            """
            INSERT INTO ims_transfers
                (direction, status, notes, requested_by, requested_at, created_at, updated_at,
                 output_product, indent_no, requested_date, shift, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                direction,
                STATUS_REQUESTED,
                (notes or "").strip() or None,
                requested_by,
                now,
                now,
                now,
                (output_product or "").strip() or None,
                (indent_no or "").strip() or None,
                (requested_date or "").strip() or None,
                (shift or "").strip() or None,
                (source or "").strip() or None,
            ),
        )
        transfer_id = cur.fetchone()["id"]
        for ln in cleaned:
            mid = ln.get("master_id") or _resolve_master_id(cur, ln["product_name"])
            cur.execute(
                """
                INSERT INTO ims_transfer_lines
                    (transfer_id, sort_order, master_id, product_name,
                     requested_qty, bag_count, kg_per_bag, notes,
                     production_ref_type, production_ref_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    transfer_id,
                    ln["sort_order"],
                    mid,
                    ln["product_name"],
                    ln["requested_qty"],
                    ln["bag_count"],
                    ln["kg_per_bag"],
                    ln["notes"],
                    ln["production_ref_type"],
                    ln["production_ref_id"],
                ),
            )
        con.commit()
        return get_transfer(transfer_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def list_transfers(
    *,
    direction: Optional[str] = None,
    status: Optional[str] = None,
    include_lines: bool = False,
) -> list[dict]:
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        clauses = []
        params: list[Any] = []
        if direction:
            d = direction.strip().lower()
            if d not in VALID_DIRECTIONS:
                raise ValueError("Invalid direction")
            clauses.append("t.direction = %s")
            params.append(d)
        if status:
            s = status.strip().lower()
            if s not in VALID_STATUSES:
                raise ValueError("Invalid status")
            clauses.append("t.status = %s")
            params.append(s)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        cur.execute(
            f"""
            SELECT t.*,
                   (SELECT COUNT(*) FROM ims_transfer_lines l WHERE l.transfer_id = t.id)
                     AS line_count,
                   (SELECT COALESCE(SUM(requested_qty), 0)
                      FROM ims_transfer_lines l WHERE l.transfer_id = t.id)
                     AS total_requested_qty,
                   (SELECT COALESCE(SUM(dispatched_qty), 0)
                      FROM ims_transfer_lines l WHERE l.transfer_id = t.id)
                     AS total_dispatched_qty
            FROM ims_transfers t
            {where}
            ORDER BY t.created_at DESC, t.id DESC
            """,
            params,
        )
        rows = [_row(r) for r in cur.fetchall()]
        if include_lines and rows:
            ids = [r["id"] for r in rows]
            cur.execute(
                """
                SELECT * FROM ims_transfer_lines
                WHERE transfer_id = ANY(%s)
                ORDER BY transfer_id ASC, sort_order ASC, id ASC
                """,
                (ids,),
            )
            by_tid: dict[int, list] = {}
            for ln in cur.fetchall():
                by_tid.setdefault(ln["transfer_id"], []).append(_row(ln))
            for r in rows:
                r["lines"] = by_tid.get(r["id"], [])
        return rows
    finally:
        con.close()


def get_transfer(transfer_id: int) -> dict:
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute("SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT", (transfer_id,))
        header = cur.fetchone()
        if not header:
            raise ValueError("Transfer not found")
        cur.execute(
            """
            SELECT * FROM ims_transfer_lines
            WHERE transfer_id = %s
            ORDER BY sort_order ASC, id ASC
            """,
            (transfer_id,),
        )
        lines = [_row(r) for r in cur.fetchall()]
        out = _row(header)
        out["lines"] = lines
        return out
    finally:
        con.close()


def update_transfer_request(
    transfer_id: int,
    *,
    output_product: Optional[str] = None,
    indent_no: Optional[str] = None,
    requested_date: Optional[str] = None,
    lines: Optional[list] = None,
) -> dict:
    """Update a requested transfer before dispatch. Product names on lines are immutable."""
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] != STATUS_REQUESTED:
            raise ValueError("Only requested transfers can be edited")

        now = _now()
        hdr_sets = []
        hdr_vals: list[Any] = []
        if output_product is not None:
            hdr_sets.append("output_product = %s")
            hdr_vals.append((output_product or "").strip() or None)
        if indent_no is not None:
            hdr_sets.append("indent_no = %s")
            hdr_vals.append((indent_no or "").strip() or None)
        if requested_date is not None:
            hdr_sets.append("requested_date = %s")
            hdr_vals.append((requested_date or "").strip() or None)
        if hdr_sets:
            hdr_sets.append("updated_at = %s")
            hdr_vals.append(now)
            hdr_vals.append(transfer_id)
            cur.execute(
                f"UPDATE ims_transfers SET {', '.join(hdr_sets)} WHERE id = %s",
                hdr_vals,
            )

        if lines:
            cur.execute(
                """
                SELECT id, product_name FROM ims_transfer_lines
                WHERE transfer_id = %s
                """,
                (transfer_id,),
            )
            existing = {r["id"]: r for r in cur.fetchall()}
            for ov in lines:
                lid = ov.get("line_id")
                if lid is None:
                    continue
                lid = int(lid)
                if lid not in existing:
                    raise ValueError(f"Transfer line {lid} not found")
                req = _to_float(ov.get("requested_qty"))
                bags = _to_float(ov.get("bag_count"))
                kpb = _to_float(ov.get("kg_per_bag"))
                if req is None and bags is not None and kpb is not None:
                    req = _qty_from_bags(bags, kpb)
                if req is None or req <= 0:
                    raise ValueError(
                        f"{existing[lid]['product_name']}: quantity must be > 0"
                    )
                cur.execute(
                    """
                    UPDATE ims_transfer_lines SET
                        requested_qty = %s,
                        bag_count = %s,
                        kg_per_bag = %s,
                        updated_at = %s
                    WHERE id = %s AND transfer_id = %s
                    """,
                    (req, bags, kpb, now, lid, transfer_id),
                )

        con.commit()
        return get_transfer(transfer_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def reject_transfer(
    transfer_id: int,
    *,
    rejected_by: Optional[str] = None,
    reason: Optional[str] = None,
) -> dict:
    """Reject a requested transfer — no stock movement."""
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] != STATUS_REQUESTED:
            raise ValueError("Only requested transfers can be rejected")
        now = _now()
        cur.execute(
            """
            UPDATE ims_transfers SET
                status = %s,
                reject_reason = %s,
                rejected_by = %s,
                rejected_at = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_REJECTED,
                (reason or "").strip() or None,
                rejected_by,
                now,
                now,
                transfer_id,
            ),
        )
        con.commit()
        return get_transfer(transfer_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_transfer(transfer_id: int, *, deleted_by: Optional[str] = None) -> dict:
    """
    Delete a transfer and everything it wrote to inventory.

    Unlike cancel_transfer (which only applies to a still-`requested` transfer
    and moves no stock), this is a hard cleanup for a transfer that should never
    have existed: it removes the Store/WIP inventory_out AND inventory_in rows
    the dispatch and receipt created, then the transfer lines and the transfer.

    Stock therefore returns to where it was before the transfer was raised, and
    the operator can re-enter the movement correctly. Irreversible — the caller
    is expected to confirm first.

    Returns a summary of what was removed so the UI can report it honestly.
    """
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE",
            (transfer_id,),
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")

        audit.capture(cur, "ims_transfers", transfer_id)
        cur.execute(
            "DELETE FROM inventory_out WHERE transfer_id = %s RETURNING id", (transfer_id,)
        )
        removed_out = [int(r["id"]) for r in (cur.fetchall() or [])]
        cur.execute(
            "DELETE FROM inventory_in WHERE transfer_id = %s RETURNING id", (transfer_id,)
        )
        removed_in = [int(r["id"]) for r in (cur.fetchall() or [])]

        cur.execute("DELETE FROM ims_transfer_lines WHERE transfer_id = %s", (transfer_id,))
        removed_lines = cur.rowcount
        cur.execute("DELETE FROM ims_transfers WHERE id = %s", (transfer_id,))

        con.commit()
        print(
            f"[transfers] deleted #{transfer_id} ({t['direction']}, {t['status']}) "
            f"by {deleted_by or 'unknown'}: removed out={removed_out} in={removed_in}",
            flush=True,
        )
        return {
            "id": transfer_id,
            "direction": t["direction"],
            "status": t["status"],
            "removed_out_ids": removed_out,
            "removed_in_ids": removed_in,
            "removed_lines": removed_lines,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def cancel_transfer(
    transfer_id: int,
    *,
    cancelled_by: Optional[str] = None,
    reason: Optional[str] = None,
) -> dict:
    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] != STATUS_REQUESTED:
            raise ValueError("Only requested transfers can be cancelled")
        now = _now()
        cur.execute(
            """
            UPDATE ims_transfers SET
                status = %s,
                cancelled_by = %s,
                cancel_reason = %s,
                cancelled_at = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_CANCELLED,
                cancelled_by,
                (reason or "").strip() or None,
                now,
                now,
                transfer_id,
            ),
        )
        con.commit()
        return get_transfer(transfer_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _line_dispatch_qty(ln: dict, override: Optional[dict]) -> tuple[float, Optional[float], Optional[float]]:
    ov = override or {}
    bags = _to_float(ov.get("bag_count", ln.get("bag_count")))
    kpb = _to_float(ov.get("kg_per_bag", ln.get("kg_per_bag")))
    qty = _to_float(ov.get("qty", ov.get("dispatched_qty")))
    if qty is None and bags is not None and kpb is not None:
        qty = _qty_from_bags(bags, kpb)
    if qty is None:
        qty = _to_float(ln.get("requested_qty"))
    if qty is None or qty <= 0:
        raise ValueError(f"{ln['product_name']}: dispatch quantity must be > 0")
    return qty, bags, kpb


def _line_receive_qty(ln: dict, override: Optional[dict]) -> tuple[float, Optional[float], Optional[float]]:
    ov = override or {}
    bags = _to_float(ov.get("bag_count", ln.get("received_bag_count") or ln.get("dispatched_bag_count") or ln.get("bag_count")))
    kpb = _to_float(ov.get("kg_per_bag", ln.get("received_kg_per_bag") or ln.get("dispatched_kg_per_bag") or ln.get("kg_per_bag")))
    qty = _to_float(ov.get("qty", ov.get("received_qty")))
    if qty is None and bags is not None and kpb is not None:
        qty = _qty_from_bags(bags, kpb)
    if qty is None:
        qty = _to_float(ln.get("dispatched_qty") or ln.get("requested_qty"))
    if qty is None or qty < 0:
        raise ValueError(f"{ln['product_name']}: received quantity is invalid")
    return qty, bags, kpb


def dispatch_transfer(
    transfer_id: int,
    *,
    line_overrides: Optional[list] = None,
    dispatched_by: Optional[str] = None,
) -> dict:
    """
    Dispatch a requested transfer.
    Store→WIP: creates Store Out (reduces Store), then immediately receives into
               WIP using the same quantities — see AUTO_RECEIVE_STORE_TO_WIP.
    WIP→Store: creates WIP Out (reduces WIP); Store confirms receipt separately.
    Idempotent if already dispatched.
    """
    loc.ensure_location_schema()
    overrides_by_id = {}
    for ov in line_overrides or []:
        if ov.get("line_id") is not None:
            overrides_by_id[int(ov["line_id"])] = ov

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] == STATUS_DISPATCHED:
            con.commit()
            return get_transfer(transfer_id)
        if t["status"] in (STATUS_RECEIVED, STATUS_CANCELLED, STATUS_DISCREPANCY):
            raise ValueError(f"Cannot dispatch transfer in status '{t['status']}'")
        if t["status"] != STATUS_REQUESTED:
            raise ValueError(f"Cannot dispatch transfer in status '{t['status']}'")

        cur.execute(
            """
            SELECT * FROM ims_transfer_lines
            WHERE transfer_id = %s
            ORDER BY sort_order ASC, id ASC
            FOR UPDATE
            """,
            (transfer_id,),
        )
        lines = cur.fetchall()
        if not lines:
            raise ValueError("Transfer has no lines")

        direction = t["direction"]
        out_location = loc.LOC_STORE if direction == DIR_STORE_TO_WIP else loc.LOC_WIP
        out_run = _run_id(cur, "ims_out")
        if not out_run:
            raise ValueError("No IMS Out import run found")

        hdr_output = (t.get("output_product") or "").strip() or None
        hdr_indent = (t.get("indent_no") or "").strip() or f"TR-{transfer_id}"
        hdr_shift = (t.get("shift") or "").strip() or None

        now = _now()
        date_dmy = (t.get("requested_date") or "").strip() or _today_dmy()

        for ln in lines:
            if ln.get("store_out_id") or ln.get("wip_out_id"):
                raise ValueError("Transfer line already has an Out entry — aborting")
            qty, bags, kpb = _line_dispatch_qty(ln, overrides_by_id.get(ln["id"]))

            if direction == DIR_WIP_TO_STORE:
                if not _bags_match_qty(qty, bags, kpb):
                    raise ValueError(
                        f"{ln['product_name']}: return dispatch must equal "
                        "bag count × kg per bag"
                    )

            available = loc.get_location_stock(cur, ln["product_name"], out_location)
            if qty > available + 1e-6:
                raise ValueError(
                    f"{ln['product_name']}: cannot dispatch {qty} — "
                    f"only {available} available in {out_location}"
                )

            is_valid = _check_master(cur, ln["product_name"])
            if direction == DIR_STORE_TO_WIP:
                handover = hdr_shift or TRANSFER_HANDOVER_STORE_TO_WIP
            else:
                handover = TRANSFER_HANDOVER_WIP_TO_STORE
            cur.execute(
                """
                INSERT INTO inventory_out
                    (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                     output_product, date, is_valid_master, import_run_id,
                     location, transfer_id, transfer_line_id, transfer_direction,
                     bag_count, kg_per_bag, txn_type, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    ln["product_name"],
                    None,
                    qty,
                    handover,
                    hdr_indent,
                    hdr_output,
                    date_dmy,
                    is_valid,
                    out_run,
                    out_location,
                    transfer_id,
                    ln["id"],
                    direction,
                    bags,
                    kpb,
                    loc.TXN_TRANSFER_OUT,
                    ln.get("notes"),
                ),
            )
            out_id = cur.fetchone()["id"]

            if direction == DIR_STORE_TO_WIP:
                cur.execute(
                    """
                    UPDATE ims_transfer_lines SET
                        dispatched_qty = %s,
                        dispatched_bag_count = %s,
                        dispatched_kg_per_bag = %s,
                        store_out_id = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (qty, bags, kpb, out_id, now, ln["id"]),
                )
            else:
                cur.execute(
                    """
                    UPDATE ims_transfer_lines SET
                        dispatched_qty = %s,
                        dispatched_bag_count = %s,
                        dispatched_kg_per_bag = %s,
                        wip_out_id = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (qty, bags, kpb, out_id, now, ln["id"]),
                )

        cur.execute(
            """
            UPDATE ims_transfers SET
                status = %s,
                dispatched_by = %s,
                dispatched_at = %s,
                updated_at = %s
            WHERE id = %s AND status = %s
            """,
            (
                STATUS_DISPATCHED,
                dispatched_by,
                now,
                now,
                transfer_id,
                STATUS_REQUESTED,
            ),
        )
        if cur.rowcount != 1:
            raise ValueError("Transfer was modified concurrently — dispatch aborted")

        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    # `direction` is still bound from the top of the try block above.
    # Store → WIP has no separate receipt step: book it into WIP now, with the
    # quantities that were just dispatched. Deliberately after the commit above
    # and on its own connection, so the Store Out is already durable — if the
    # receive fails, the transfer is left cleanly in `dispatched` and the
    # existing "Awaiting WIP Receipt" card can finish it by hand.
    if AUTO_RECEIVE_STORE_TO_WIP and direction == DIR_STORE_TO_WIP:
        return receive_transfer(transfer_id, received_by=dispatched_by)

    return get_transfer(transfer_id)


def receive_transfer(
    transfer_id: int,
    *,
    line_overrides: Optional[list] = None,
    received_by: Optional[str] = None,
    role: Optional[str] = None,
) -> dict:
    """
    Receive a dispatched transfer.
    Store→WIP: creates WIP In.
    WIP→Store: creates Store In.
    Quantity mismatch → discrepancy status (requires manager resolution).
    """
    loc.ensure_location_schema()
    overrides_by_id = {}
    for ov in line_overrides or []:
        if ov.get("line_id") is not None:
            overrides_by_id[int(ov["line_id"])] = ov

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] == STATUS_RECEIVED:
            con.commit()
            return get_transfer(transfer_id)
        if t["status"] != STATUS_DISPATCHED:
            raise ValueError(
                f"Cannot receive transfer in status '{t['status']}' "
                "(must be dispatched first)"
            )

        cur.execute(
            """
            SELECT * FROM ims_transfer_lines
            WHERE transfer_id = %s
            ORDER BY sort_order ASC, id ASC
            FOR UPDATE
            """,
            (transfer_id,),
        )
        lines = cur.fetchall()
        direction = t["direction"]
        in_location = loc.LOC_WIP if direction == DIR_STORE_TO_WIP else loc.LOC_STORE
        in_run = _run_id(cur, "ims_in")
        if not in_run:
            raise ValueError("No IMS In import run found")

        hdr_output = (t.get("output_product") or "").strip() or None
        hdr_indent = (t.get("indent_no") or "").strip() or f"TR-{transfer_id}"
        date_dmy = (t.get("requested_date") or "").strip() or _today_dmy()

        now = _now()
        has_discrepancy = False

        for ln in lines:
            if ln.get("wip_in_id") or ln.get("store_in_id"):
                raise ValueError("Transfer line already has an In entry — aborting")
            qty, bags, kpb = _line_receive_qty(ln, overrides_by_id.get(ln["id"]))
            dispatched = _to_float(ln.get("dispatched_qty")) or 0.0
            if abs(qty - dispatched) > 0.001:
                has_discrepancy = True

            if direction == DIR_WIP_TO_STORE:
                if not _bags_match_qty(qty, bags, kpb):
                    raise ValueError(
                        f"{ln['product_name']}: return receipt must equal "
                        "bag count × kg per bag"
                    )

            is_valid = _check_master(cur, ln["product_name"])
            party = (
                TRANSFER_PARTY_STORE_TO_WIP
                if direction == DIR_STORE_TO_WIP
                else TRANSFER_PARTY_WIP_TO_STORE
            )
            cur.execute(
                """
                INSERT INTO inventory_in
                    (product_name, product, qty, party_name, invoice_number,
                     inc_date, received_date, is_valid_master, import_run_id,
                     location, transfer_id, transfer_line_id, transfer_direction,
                     bag_count, kg_per_bag, txn_type, notes,
                     output_product, indent_no,
                     production_ref_type, production_ref_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    ln["product_name"],
                    ln["product_name"],
                    qty,
                    party,
                    f"TR-{transfer_id}",
                    date_dmy,
                    date_dmy,
                    is_valid,
                    in_run,
                    in_location,
                    transfer_id,
                    ln["id"],
                    direction,
                    bags,
                    kpb,
                    loc.TXN_TRANSFER_IN,
                    ln.get("notes"),
                    hdr_output,
                    hdr_indent,
                    ln.get("production_ref_type"),
                    ln.get("production_ref_id"),
                ),
            )
            in_id = cur.fetchone()["id"]

            if direction == DIR_STORE_TO_WIP:
                cur.execute(
                    """
                    UPDATE ims_transfer_lines SET
                        received_qty = %s,
                        received_bag_count = %s,
                        received_kg_per_bag = %s,
                        wip_in_id = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (qty, bags, kpb, in_id, now, ln["id"]),
                )
            else:
                cur.execute(
                    """
                    UPDATE ims_transfer_lines SET
                        received_qty = %s,
                        received_bag_count = %s,
                        received_kg_per_bag = %s,
                        store_in_id = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (qty, bags, kpb, in_id, now, ln["id"]),
                )

        new_status = STATUS_DISCREPANCY if has_discrepancy else STATUS_RECEIVED
        cur.execute(
            """
            UPDATE ims_transfers SET
                status = %s,
                received_by = %s,
                received_at = %s,
                discrepancy = %s,
                updated_at = %s
            WHERE id = %s AND status = %s
            """,
            (
                new_status,
                received_by,
                now,
                has_discrepancy,
                now,
                transfer_id,
                STATUS_DISPATCHED,
            ),
        )
        if cur.rowcount != 1:
            raise ValueError("Transfer was modified concurrently — receive aborted")

        con.commit()
        result = get_transfer(transfer_id)
        if has_discrepancy:
            result["warning"] = (
                "Dispatched and received quantities differ — "
                "manager resolution required"
            )
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def create_and_dispatch_transfer(
    *,
    direction: str,
    lines: list,
    notes: Optional[str] = None,
    requested_by: Optional[str] = None,
    dispatched_by: Optional[str] = None,
    require_complete_bags: bool = False,
    output_product: Optional[str] = None,
    indent_no: Optional[str] = None,
    requested_date: Optional[str] = None,
    shift: Optional[str] = None,
    source: Optional[str] = None,
    line_overrides: Optional[list] = None,
) -> dict:
    """Create a transfer and dispatch it in one transaction (Store shift out / WIP return)."""
    created = create_transfer(
        direction=direction,
        lines=lines,
        notes=notes,
        requested_by=requested_by,
        require_complete_bags=require_complete_bags,
        output_product=output_product,
        indent_no=indent_no,
        requested_date=requested_date,
        shift=shift,
        source=source,
    )
    tid = created.get("id")
    if tid is None:
        raise ValueError("Transfer creation did not return an id")
    return dispatch_transfer(
        int(tid),
        line_overrides=line_overrides,
        dispatched_by=dispatched_by or requested_by,
    )


def resolve_discrepancy(
    transfer_id: int,
    *,
    note: str,
    resolved_by: Optional[str] = None,
    role: Optional[str] = None,
) -> dict:
    """Mark a discrepancy as acknowledged by a manager. Does not alter stock."""
    if not loc.can_use_location_action(role, "resolve_transfer_discrepancy"):
        raise PermissionError("Manager required to resolve transfer discrepancy")
    if not (note or "").strip():
        raise ValueError("Resolution note is required")

    loc.ensure_location_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT * FROM ims_transfers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT FOR UPDATE", (transfer_id,)
        )
        t = cur.fetchone()
        if not t:
            raise ValueError("Transfer not found")
        if t["status"] != STATUS_DISCREPANCY and not t.get("discrepancy"):
            raise ValueError("Transfer has no open discrepancy")
        now = _now()
        cur.execute(
            """
            UPDATE ims_transfers SET
                status = %s,
                discrepancy_resolved = TRUE,
                discrepancy_note = %s,
                discrepancy_resolved_by = %s,
                updated_at = %s
            WHERE id = %s
            """,
            (
                STATUS_RECEIVED,
                note.strip(),
                resolved_by,
                now,
                transfer_id,
            ),
        )
        con.commit()
        return get_transfer(transfer_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

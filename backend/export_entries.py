"""
SPL export entries — the persisted dispatch rows behind exports.html.

Until now that page was entirely in-memory: a hardcoded array plus an Add Entry
modal that pushed into it, with nothing saved. This module gives it real
storage, and ties each row back to the order bundle it came from:

    export_entries.pi_upload_id       -> customer_pi_uploads.id
    export_entries.pi_line_id         -> customer_pi_upload_lines.id   (exact line)
    export_entries.buyer_po_upload_id -> buyer_po_uploads.id
    export_entries.invoice_upload_id  -> final_invoice_uploads.id
    export_entries.invoice_line_id    -> final_invoice_upload_lines.id
    export_entries.party_name_id      -> inventory_dropdown_values.id  (party master)

Remaining quantity is computed per PI LINE, never per product name, because one
PI can carry the same product on more than one line and each is dispatched
independently.
"""

from __future__ import annotations

from typing import Any

import carrier_lookup
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Vocabularies the exports.html badge helpers already render. Validated here so
# a bad value cannot reach the table and fall through to a blank badge.
PAYMENT_STATUSES = frozenset({"received", "partial", "pending", "advance"})
BRC_STATUSES = frozenset({"applied", "in-process", "not-applied"})
RODTEP_STATUSES = frozenset({"applicable", "not-applicable", "claimed"})


def _get_conn():
    return tenancy.get_conn()


def _safe(v: Any):
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _row(r) -> dict:
    return {k: _safe(v) for k, v in dict(r).items()}


def _num(v, default=0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS export_entries (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                pi_upload_id BIGINT REFERENCES customer_pi_uploads(id) ON DELETE SET NULL,
                pi_line_id BIGINT,
                buyer_po_upload_id BIGINT,
                invoice_upload_id BIGINT,
                invoice_line_id BIGINT,
                party_name_id BIGINT,
                party TEXT,
                pi TEXT,
                pi_date TEXT,
                po TEXT,
                invoice TEXT,
                inv_date TEXT,
                sea_port TEXT,
                unit TEXT,
                product TEXT,
                description TEXT,
                order_qty NUMERIC DEFAULT 0,
                dispatch_qty NUMERIC DEFAULT 0,
                pending_qty NUMERIC DEFAULT 0,
                rate NUMERIC DEFAULT 0,
                currency TEXT,
                bl_number TEXT,
                etd TEXT,
                eta TEXT,
                container TEXT,
                final_docs_sent TEXT,
                courier TEXT,
                docket TEXT,
                payment_received NUMERIC DEFAULT 0,
                balance_payment NUMERIC DEFAULT 0,
                payment_date TEXT,
                payment_status TEXT,
                brc_status TEXT,
                advance_lic TEXT,
                rodtep TEXT,
                created_by_user_id BIGINT,
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS pi_line_id BIGINT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS invoice_line_id BIGINT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS party_name_id BIGINT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS currency TEXT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS pi_date TEXT",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS carrier_name TEXT",
        ):
            cur.execute(ddl)
        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_export_entries_pi ON export_entries(pi_upload_id)",
            "CREATE INDEX IF NOT EXISTS idx_export_entries_pi_line ON export_entries(pi_line_id)",
            "CREATE INDEX IF NOT EXISTS idx_export_entries_invoice ON export_entries(invoice_upload_id)",
        ):
            cur.execute(ddl)
        # ensure_tenant_schema() short-circuits on an already-migrated database
        # and never reaches this table, so apply isolation here too. Without it
        # inserts leave company_id NULL and every row is invisible to the
        # tenant-scoped reads below.
        tenancy.ensure_table_isolation(cur, "export_entries")
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Dependent lookups for the Add Entry flow
# ─────────────────────────────────────────────────────────────────────────────

def list_export_parties() -> list[dict]:
    """
    Parties selectable on an export entry — active Buyer Master records only.

    This is the single indirection point the modal reads. It is deliberately
    NOT the supplier party list (inventory_dropdown_values / party_name), not
    the export rows already recorded, and not raw text off a PI. Buyers reach
    this list by being extracted from an uploaded PI or entered by hand in the
    Buyer Master panel on the PI Upload page.

    Reads only; the export flow never writes to the buyer master.
    """
    ensure_schema()
    import export_buyers

    return export_buyers.list_active_buyers_for_export()


def list_open_pis_for_party(party: str | None = None, buyer_id: int | None = None) -> list[dict]:
    """
    Approved PIs for a buyer that still have quantity left to dispatch.

    Selection is by Buyer Master id whenever the caller has one — that is the
    confirmed relationship, so it beats comparing display names. The `party`
    name path is kept only as a fallback for a caller that has no buyer id.

    Only approved PIs are offered: an export row is a real dispatch, so it must
    not be raised against a draft. Fully-dispatched PIs are filtered out. An
    empty list is a normal, expected result and is not an error.
    """
    ensure_schema()

    con = _get_conn()
    try:
        cur = con.cursor()
        if buyer_id:
            cur.execute(
                f"""
                SELECT h.id, h.pi_no, h.pi_date, h.party_name, h.currency, h.port,
                       h.buyer_po_upload_id, h.final_invoice_upload_id
                FROM customer_pi_uploads h
                WHERE h.approval_status = 'approved'
                  AND h.buyer_id = %s
                  AND {tenancy.tenant_pred('h')}
                ORDER BY h.pi_date DESC NULLS LAST, h.id DESC
                """,
                (int(buyer_id),),
            )
            candidates = [_row(r) for r in (cur.fetchall() or [])]
        else:
            from pi_uploads import _norm_key

            cur.execute(
                f"""
                SELECT h.id, h.pi_no, h.pi_date, h.party_name, h.currency, h.port,
                       h.buyer_po_upload_id, h.final_invoice_upload_id
                FROM customer_pi_uploads h
                WHERE h.approval_status = 'approved' AND {tenancy.tenant_pred('h')}
                ORDER BY h.pi_date DESC NULLS LAST, h.id DESC
                """
            )
            wanted = _norm_key(party)
            candidates = [
                c for c in (_row(r) for r in (cur.fetchall() or []))
                if _norm_key(c.get("party_name")) == wanted
            ]
        if not candidates:
            return []

        pi_ids = [int(c["id"]) for c in candidates]
        cur.execute(
            """
            SELECT id, upload_id, line_no, product_name, quantity, unit, rate
            FROM customer_pi_upload_lines
            WHERE upload_id = ANY(%s)
            ORDER BY upload_id, line_no ASC NULLS LAST, id ASC
            """,
            (pi_ids,),
        )
        lines_by_pi: dict[int, list[dict]] = {}
        for r in cur.fetchall() or []:
            row = _row(r)
            lines_by_pi.setdefault(int(row["upload_id"]), []).append(row)

        dispatched = _dispatched_by_line(cur, pi_ids)

        out = []
        for c in candidates:
            pid = int(c["id"])
            lines = []
            pi_remaining = 0.0
            for ln in lines_by_pi.get(pid, []):
                ordered = _num(ln.get("quantity"))
                done = dispatched.get(int(ln["id"]), 0.0)
                remaining = round(ordered - done, 6)
                pi_remaining += max(remaining, 0.0)
                lines.append({
                    "id": int(ln["id"]),
                    "line_no": ln.get("line_no"),
                    "product_name": ln.get("product_name"),
                    "unit": ln.get("unit"),
                    "rate": _num(ln.get("rate"), 0.0),
                    "order_qty": ordered,
                    "dispatched_qty": done,
                    "remaining_qty": remaining,
                })
            if pi_remaining <= 0 and lines:
                continue  # fully dispatched / closed
            c["lines"] = lines
            c["remaining_qty"] = round(pi_remaining, 6)
            out.append(c)
        return out
    finally:
        con.close()


def _dispatched_by_line(cur, pi_ids: list[int]) -> dict[int, float]:
    """Total already-confirmed dispatch per PI line id."""
    if not pi_ids:
        return {}
    cur.execute(
        f"""
        SELECT pi_line_id, COALESCE(SUM(dispatch_qty), 0) AS qty
        FROM export_entries
        WHERE pi_upload_id = ANY(%s) AND pi_line_id IS NOT NULL AND {_TENANT_PRED}
        GROUP BY pi_line_id
        """,
        (pi_ids,),
    )
    return {int(r["pi_line_id"]): _num(r["qty"]) for r in (cur.fetchall() or [])}


def dispatch_summary_for_pis(pi_ids: list[int]) -> dict[int, dict]:
    """
    Ordered vs dispatched totals per PI, for the readiness chip on each PI card.

    Returns {pi_id: {ordered, dispatched, entry_count, state}} where state is
    none | partial | full.
    """
    ensure_schema()
    if not pi_ids:
        return {}
    pi_ids = [int(p) for p in pi_ids]
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            SELECT upload_id, COALESCE(SUM(quantity), 0) AS qty
            FROM customer_pi_upload_lines WHERE upload_id = ANY(%s)
            GROUP BY upload_id
            """,
            (pi_ids,),
        )
        ordered = {int(r["upload_id"]): _num(r["qty"]) for r in (cur.fetchall() or [])}

        cur.execute(
            f"""
            SELECT pi_upload_id, COALESCE(SUM(dispatch_qty), 0) AS qty, COUNT(*) AS n
            FROM export_entries
            WHERE pi_upload_id = ANY(%s) AND {_TENANT_PRED}
            GROUP BY pi_upload_id
            """,
            (pi_ids,),
        )
        sent = {int(r["pi_upload_id"]): (_num(r["qty"]), int(r["n"])) for r in (cur.fetchall() or [])}
    finally:
        con.close()

    out = {}
    for pid in pi_ids:
        total = ordered.get(pid, 0.0)
        done, count = sent.get(pid, (0.0, 0))
        if count == 0 or done <= 0:
            state = "none"
        elif total > 0 and done >= total - 1e-9:
            state = "full"
        else:
            state = "partial"
        out[pid] = {
            "ordered": round(total, 6),
            "dispatched": round(done, 6),
            "entry_count": count,
            "state": state,
        }
    return out


def pi_dispatch_context(pi_upload_id: int) -> dict:
    """
    Everything the Add Entry modal needs once a PI is chosen: the PI header, its
    lines with remaining quantities, and the linked Buyer PO / Final Invoice.
    """
    ensure_schema()
    import order_docs

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT * FROM customer_pi_uploads WHERE id = %s AND {_TENANT_PRED}",
            (pi_upload_id,),
        )
        pi = cur.fetchone()
        if not pi:
            return {}
        pi = _row(pi)
        cur.execute(
            """
            SELECT id, line_no, product_name, raw_product_description, quantity, unit, rate, amount
            FROM customer_pi_upload_lines WHERE upload_id = %s
            ORDER BY line_no ASC NULLS LAST, id ASC
            """,
            (pi_upload_id,),
        )
        raw_lines = [_row(r) for r in (cur.fetchall() or [])]
        dispatched = _dispatched_by_line(cur, [pi_upload_id])
    finally:
        con.close()

    bundle = order_docs.bundles_for_pis([pi_upload_id]).get(pi_upload_id, {})
    invoice_summary = bundle.get("final_invoice")
    invoice_lines = []
    if invoice_summary:
        full = order_docs.get_final_invoice(int(invoice_summary["id"])) or {}
        invoice_lines = full.get("lines") or []
    inv_line_by_pi_line = {
        int(l["pi_line_id"]): l for l in invoice_lines if l.get("pi_line_id")
    }

    lines = []
    for ln in raw_lines:
        ordered = _num(ln.get("quantity"))
        done = dispatched.get(int(ln["id"]), 0.0)
        inv_line = inv_line_by_pi_line.get(int(ln["id"])) or {}
        lines.append({
            "id": int(ln["id"]),
            "line_no": ln.get("line_no"),
            "product_name": ln.get("product_name") or ln.get("raw_product_description"),
            "description": ln.get("raw_product_description"),
            "unit": ln.get("unit"),
            "order_qty": ordered,
            "dispatched_qty": done,
            "remaining_qty": round(ordered - done, 6),
            # Invoice values win when the line has been invoiced — the export row
            # documents what was actually shipped and billed.
            "rate": _num(inv_line.get("rate"), _num(ln.get("rate"), 0.0)),
            "invoice_qty": inv_line.get("quantity"),
            "invoice_line_id": inv_line.get("id"),
            "hs_code": inv_line.get("hs_code"),
        })

    return {
        "pi": {
            "id": pi["id"],
            "pi_no": pi.get("pi_no"),
            "pi_date": pi.get("pi_date"),
            "party_name": pi.get("party_name"),
            "party_name_id": pi.get("matched_party_name_id"),
            "currency": pi.get("currency"),
            "port": pi.get("port"),
            "approval_status": pi.get("approval_status"),
        },
        "lines": lines,
        "buyer_po": bundle.get("buyer_po"),
        "final_invoice": invoice_summary,
    }


# ─────────────────────────────────────────────────────────────────────────────
# CRUD
# ─────────────────────────────────────────────────────────────────────────────

_SELECT_COLS = """
    id, pi_upload_id, pi_line_id, buyer_po_upload_id, invoice_upload_id, invoice_line_id,
    party_name_id, party, pi, pi_date, po, invoice, inv_date, sea_port, unit, product,
    description, order_qty, dispatch_qty, pending_qty, rate, currency, bl_number, carrier_name,
    etd, eta, container, final_docs_sent, courier, docket, payment_received, balance_payment,
    payment_date, payment_status, brc_status, advance_lic, rodtep,
    created_by_username, created_at
"""


def list_entries() -> list[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_SELECT_COLS} FROM export_entries WHERE {_TENANT_PRED} "
            f"ORDER BY created_at DESC, id DESC"
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def _validate_enums(data: dict) -> str | None:
    checks = (
        ("payment_status", PAYMENT_STATUSES),
        ("brc_status", BRC_STATUSES),
        ("rodtep", RODTEP_STATUSES),
    )
    for field, allowed in checks:
        value = (data.get(field) or "").strip()
        if value and value not in allowed:
            return f"{field} must be one of: {', '.join(sorted(allowed))}"
    return None


def create_entry(data: dict, actor: dict | None) -> dict:
    """
    Create one export dispatch row.

    Runs in a single transaction and re-derives the authoritative numbers under
    that transaction rather than trusting the client:
      * order_qty comes from the PI line, not the form;
      * previously-confirmed dispatches are re-summed at write time, so two
        concurrent submissions cannot both pass a stale remaining-quantity check;
      * pending_qty = order_qty - previous dispatches - this dispatch.

    Source PI / PO / Invoice records are only read here; creating an export
    entry never mutates them.
    """
    ensure_schema()

    err = _validate_enums(data)
    if err:
        raise ValueError(err)

    pi_upload_id = data.get("pi_upload_id")
    pi_line_id = data.get("pi_line_id")
    dispatch_qty = _num(data.get("dispatch_qty"))
    if dispatch_qty <= 0:
        raise ValueError("Dispatch Quantity must be greater than zero.")

    con = _get_conn()
    cur = con.cursor()
    try:
        order_qty = _num(data.get("order_qty"))
        previously = 0.0
        invoice_upload_id = data.get("invoice_upload_id")

        if pi_upload_id and pi_line_id:
            # Lock the PI line for the duration so a concurrent dispatch of the
            # same line cannot interleave between the check and the insert.
            cur.execute(
                """
                SELECT l.id, l.quantity, l.product_name, l.unit, h.pi_no, h.approval_status
                FROM customer_pi_upload_lines l
                JOIN customer_pi_uploads h ON h.id = l.upload_id
                WHERE l.id = %s AND l.upload_id = %s
                FOR UPDATE OF l
                """,
                (pi_line_id, pi_upload_id),
            )
            line = cur.fetchone()
            if not line:
                raise ValueError("Selected PI line was not found on that PI.")
            if str(line.get("approval_status") or "").strip().lower() != "approved":
                raise ValueError("Export entries can only be raised against an approved PI.")

            order_qty = _num(line.get("quantity"))

            cur.execute(
                f"""
                SELECT COALESCE(SUM(dispatch_qty), 0) AS qty
                FROM export_entries
                WHERE pi_line_id = %s AND {_TENANT_PRED}
                """,
                (pi_line_id,),
            )
            previously = _num((cur.fetchone() or {}).get("qty"))

            remaining_before = order_qty - previously
            if dispatch_qty > remaining_before + 1e-9:
                raise ValueError(
                    f"Dispatch Quantity {dispatch_qty:g} exceeds the {remaining_before:g} "
                    f"remaining on this PI line "
                    f"(ordered {order_qty:g}, already dispatched {previously:g})."
                )

            # Idempotency: the same PI line dispatched off the same invoice for
            # the same quantity is almost certainly a double submit.
            if invoice_upload_id:
                cur.execute(
                    f"""
                    SELECT id FROM export_entries
                    WHERE pi_line_id = %s AND invoice_upload_id = %s
                      AND dispatch_qty = %s AND {_TENANT_PRED}
                    """,
                    (pi_line_id, invoice_upload_id, dispatch_qty),
                )
                dup = cur.fetchone()
                if dup:
                    raise ValueError(
                        "This dispatch has already been recorded for that PI line and invoice "
                        f"(entry #{dup['id']})."
                    )

        pending_qty = round(order_qty - previously - dispatch_qty, 6)

        # Balance is derived, not accepted from the client: the invoice amount
        # for this dispatch (rate x qty) less what has actually been received.
        rate = _num(data.get("rate"))
        payment_received = _num(data.get("payment_received"))
        balance_payment = round(rate * dispatch_qty - payment_received, 2)
        # Carrier is derived from the B/L number's SCAC prefix — an industry
        # convention, not a guess — never entered by hand and never invented
        # when the prefix isn't recognized (stays NULL).
        carrier_name = carrier_lookup.detect_carrier(data.get("bl_number"))

        cur.execute(
            """
            INSERT INTO export_entries (
                company_id,
                pi_upload_id, pi_line_id, buyer_po_upload_id, invoice_upload_id, invoice_line_id,
                party_name_id, party, pi, pi_date, po, invoice, inv_date, sea_port, unit,
                product, description, order_qty, dispatch_qty, pending_qty, rate, currency,
                bl_number, carrier_name, etd, eta, container, final_docs_sent, courier, docket,
                payment_received, balance_payment, payment_date, payment_status, brc_status,
                advance_lic, rodtep, created_by_user_id, created_by_username
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                      %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (
                # Set explicitly rather than relying on the BEFORE INSERT trigger.
                # A row that lands with company_id NULL saves fine and is then
                # invisible to every tenant-scoped read — saved but unreachable.
                (actor or {}).get("company_id") or tenancy.get_request_company_id(),
                pi_upload_id, pi_line_id, data.get("buyer_po_upload_id"), invoice_upload_id,
                data.get("invoice_line_id"), data.get("party_name_id"),
                data.get("party"), data.get("pi"), data.get("pi_date"), data.get("po"),
                data.get("invoice"), data.get("inv_date"), data.get("sea_port"), data.get("unit"),
                data.get("product"), data.get("description"),
                order_qty, dispatch_qty, pending_qty, rate, data.get("currency"),
                data.get("bl_number"), carrier_name, data.get("etd"), data.get("eta"), data.get("container"),
                data.get("final_docs_sent"), data.get("courier"), data.get("docket"),
                payment_received, balance_payment,
                data.get("payment_date"), (data.get("payment_status") or "pending").strip(),
                (data.get("brc_status") or "not-applied").strip(),
                data.get("advance_lic"), (data.get("rodtep") or "applicable").strip(),
                (actor or {}).get("user_id"), (actor or {}).get("username"),
            ),
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    return get_entry(new_id)


def get_entry(entry_id: int) -> dict | None:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_SELECT_COLS} FROM export_entries WHERE id = %s AND {_TENANT_PRED}",
            (entry_id,),
        )
        row = cur.fetchone()
        return _row(row) if row else None
    finally:
        con.close()


# Fields a user may edit after creation. Deliberately excludes the bundle links
# and the derived quantities — changing those would silently desynchronise the
# remaining-quantity ledger.
_EDITABLE = (
    "bl_number", "etd", "eta", "container", "final_docs_sent", "courier", "docket",
    "payment_received", "payment_date", "payment_status",
    "brc_status", "advance_lic", "rodtep", "sea_port", "unit",
)
# balance_payment is intentionally absent above — it is derived from the
# invoice amount less payment_received, never accepted from the caller.
_EDITABLE_NUMERIC = frozenset({"payment_received"})


def update_entry(entry_id: int, data: dict, actor: dict | None) -> dict:
    ensure_schema()
    err = _validate_enums(data)
    if err:
        raise ValueError(err)

    sets, params = [], []
    for field in _EDITABLE:
        if field not in data:
            continue
        sets.append(f"{field} = %s")
        params.append(_num(data.get(field)) if field in _EDITABLE_NUMERIC else data.get(field))
    if not sets:
        raise ValueError("No editable fields supplied.")
    if "bl_number" in data:
        sets.append("carrier_name = %s")
        params.append(carrier_lookup.detect_carrier(data.get("bl_number")))
    if "payment_received" in data:
        # Recompute from the row's own stored rate/qty so the balance can never
        # drift out of step with what was received.
        sets.append("balance_payment = ROUND((rate * dispatch_qty) - %s::NUMERIC, 2)")
        params.append(_num(data.get("payment_received")))
    sets.append("updated_at = NOW()")
    params.append(entry_id)

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"UPDATE export_entries SET {', '.join(sets)} WHERE id = %s AND {_TENANT_PRED}",
            params,
        )
        if cur.rowcount == 0:
            raise ValueError("Export entry not found")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_entry(entry_id)


def delete_entry(entry_id: int) -> bool:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"DELETE FROM export_entries WHERE id = %s AND {_TENANT_PRED}", (entry_id,)
        )
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

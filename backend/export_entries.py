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

import audit
import carrier_lookup
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Vocabularies the exports.html badge helpers already render. Validated here so
# a bad value cannot reach the table and fall through to a blank badge.
PAYMENT_STATUSES = frozenset({"received", "partial", "pending", "advance"})
BRC_STATUSES = frozenset({"applied", "in-process", "not-applied"})
RODTEP_STATUSES = frozenset({"applicable", "not-applicable", "claimed"})

# Shipping 1.26 against an order of 1.25 is the order being filled, not an
# over-shipment worth anyone's attention — it is how the goods round out to
# whole bags. Only an excess beyond this fraction of the ordered quantity gets
# called out. Mirrors order_docs._QTY_TOLERANCE_RATIO, which draws the same
# line when reconciling an invoice against its PI, and exports.html, which uses
# it to decide whether a row reads as fully dispatched.
QTY_TOLERANCE_RATIO = 0.01


def is_material_excess(order_qty, excess: float) -> bool:
    """Is this overage real, or just the ordered quantity rounding out?"""
    if excess <= 1e-9:
        return False
    return excess > (abs(_num(order_qty)) or 1.0) * QTY_TOLERANCE_RATIO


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


def _num_or_none(v):
    """
    Same coercion as _num but blank stays blank.

    Used for the freight and handling charges, where "not costed yet" and
    "genuinely zero" are different facts and collapsing the first into 0.00
    would report a cost that nobody has established.
    """
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError("Freight and handling charges must be numbers.")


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
                sea_freight NUMERIC,
                ihc NUMERIC,
                thc NUMERIC,
                bl_charges NUMERIC,
                agency_charges NUMERIC,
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
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS auto_created BOOLEAN NOT NULL DEFAULT FALSE",
            # Freight and handling costs for the sailing. NULL, not 0, when
            # nothing has been entered — a charge that has not been costed yet
            # is not the same fact as a charge that really is zero, and the
            # table renders the two differently.
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS sea_freight NUMERIC",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS ihc NUMERIC",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS thc NUMERIC",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS bl_charges NUMERIC",
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS agency_charges NUMERIC",
            # The Advance Authorisation this dispatch draws on. advance_lic
            # keeps the printed number; this is the link the balance is summed
            # over. Declared here as well as in advance_licenses.ensure_schema
            # so neither module depends on the other's startup order.
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS advance_license_id BIGINT",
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
    PIs for a buyer that still have quantity left to dispatch.

    Selection is by Buyer Master id whenever the caller has one — that is the
    confirmed relationship, so it beats comparing display names. The `party`
    name path is kept only as a fallback for a caller that has no buyer id.

    Rejected PIs are excluded; PENDING ones are not. Approval is an internal
    sign-off that routinely lags the goods, and an export row records a real
    dispatch that already happened — waiting for the click would mean the
    tracker misses the shipment. Each PI reports its approval_status so the
    caller can flag the unapproved ones.

    Fully-dispatched PIs are filtered out. An empty list is a normal, expected
    result and is not an error.
    """
    ensure_schema()

    con = _get_conn()
    try:
        cur = con.cursor()
        if buyer_id:
            cur.execute(
                f"""
                SELECT h.id, h.pi_no, h.pi_date, h.party_name, h.currency, h.port,
                       h.approval_status, h.buyer_po_upload_id, h.final_invoice_upload_id
                FROM customer_pi_uploads h
                WHERE COALESCE(h.approval_status, 'pending') <> 'rejected'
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
                       h.approval_status, h.buyer_po_upload_id, h.final_invoice_upload_id
                FROM customer_pi_uploads h
                WHERE COALESCE(h.approval_status, 'pending') <> 'rejected'
                  AND {tenancy.tenant_pred('h')}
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
    etd, eta, container, sea_freight, ihc, thc, bl_charges, agency_charges,
    final_docs_sent, courier, docket, payment_received, balance_payment,
    payment_date, payment_status, brc_status, advance_lic, advance_license_id, rodtep,
    created_by_username, created_at
"""

# Costs of the sailing rather than of the line: one B/L, one set of terminal
# and agency charges, however many PI lines rode in the box. Kept NULL unless
# entered, and mirrored across the invoice's other rows like the other
# shipment-level fields (see SHIPMENT_SHARED_FIELDS).
CHARGE_FIELDS = ("sea_freight", "ihc", "thc", "bl_charges", "agency_charges")


def entries_for_buyer(buyer_id: int) -> list[dict]:
    """
    Every dispatch row belonging to one buyer, newest first.

    Selection runs through the buyer's PIs by Buyer Master id — the confirmed
    relationship — never by comparing export_entries.party, which is a display
    copy taken when the row was created and can drift from the master name.

    An empty list is an ordinary result: a buyer on record with nothing shipped
    yet is not an error.
    """
    ensure_schema()
    import export_buyers

    pi_ids = export_buyers.pi_ids_for_buyer(int(buyer_id))
    if not pi_ids:
        return []
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_SELECT_COLS} FROM export_entries "
            f"WHERE pi_upload_id = ANY(%s) AND {_TENANT_PRED} "
            f"ORDER BY created_at DESC, id DESC",
            (pi_ids,),
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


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
            # Only a REJECTED PI blocks. Approval is an internal sign-off that
            # can lag the goods by days; the invoice is issued and the container
            # sails regardless, and refusing the row until someone clicks
            # Approve just meant a real shipment went unrecorded. A PI still
            # pending is fine — if it is later rejected, its export rows are
            # removed with it (see pi_uploads.reject_upload).
            if str(line.get("approval_status") or "").strip().lower() == "rejected":
                raise ValueError("This PI was rejected — no export entry can be raised against it.")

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

            # Over-shipping is NOT rejected. A container is filled to capacity,
            # so a line ordered at 1000 routinely goes out at 1020, and the
            # invoice — which is what the buyer actually pays against — says
            # 1020. Refusing the entry did not prevent the over-shipment, it
            # only kept the shipment out of the tracker after the fact.
            #
            # pending_qty goes negative and the exports table reports it as an
            # excess rather than hiding it. The duplicate check below is the
            # real double-entry guard and it stays.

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
        # Checked against the master inside this transaction, so a dispatch can
        # only ever point at a licence that exists for this tenant.
        import advance_licenses
        licence = advance_licenses.resolve(cur, data.get("advance_license_id"))

        cur.execute(
            """
            INSERT INTO export_entries (
                company_id,
                pi_upload_id, pi_line_id, buyer_po_upload_id, invoice_upload_id, invoice_line_id,
                party_name_id, party, pi, pi_date, po, invoice, inv_date, sea_port, unit,
                product, description, order_qty, dispatch_qty, pending_qty, rate, currency,
                bl_number, carrier_name, etd, eta, container,
                sea_freight, ihc, thc, bl_charges, agency_charges,
                final_docs_sent, courier, docket,
                payment_received, balance_payment, payment_date, payment_status, brc_status,
                advance_lic, advance_license_id, rodtep,
                created_by_user_id, created_by_username, auto_created
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                      %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
                *(_num_or_none(data.get(f)) for f in CHARGE_FIELDS),
                data.get("final_docs_sent"), data.get("courier"), data.get("docket"),
                payment_received, balance_payment,
                data.get("payment_date"), (data.get("payment_status") or "pending").strip(),
                (data.get("brc_status") or "not-applied").strip(),
                # The printed number comes from the master whenever a licence is
                # picked, so it cannot disagree with the link the balance is
                # summed over. Free text stays allowed for legacy rows.
                (licence["license_no"] if licence else data.get("advance_lic")),
                (licence["id"] if licence else None),
                (data.get("rodtep") or "applicable").strip(),
                (actor or {}).get("user_id"), (actor or {}).get("username"),
                bool(data.get("auto_created")),
            ),
        )
        new_id = int(cur.fetchone()["id"])
        # This dispatch changed the line's outstanding balance, so the earlier
        # instalments' rows are now stale. Same transaction as the insert.
        _resync_pending(cur, pi_line_id)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    return get_entry(new_id)


# Fields that describe the SHIPMENT rather than the line. Every export entry
# cut from one invoice ships in the same container on the same vessel, so these
# are entered once and mirrored across that invoice's other entries.
SHIPMENT_SHARED_FIELDS = (
    "bl_number", "carrier_name", "etd", "eta", "final_docs_sent",
    "courier", "docket", "brc_status", "rodtep", "unit",
    # Freight and handling are billed once per shipment, not per line, so they
    # mirror the same way the B/L and the vessel dates do.
    *CHARGE_FIELDS,
)


def _invoice_key(invoice_no) -> str:
    """
    Identity of a physical invoice document, for tying together the separate
    upload rows the same invoice produces when it is uploaded against more than
    one PI. Case and punctuation folded; nothing else.
    """
    import re
    return re.sub(r"[^A-Z0-9]", "", str(invoice_no or "").upper())


# Mirrors _invoice_key in SQL, for matching against the stored invoice number.
_INVOICE_KEY_SQL = "regexp_replace(UPPER(COALESCE(invoice, '')), '[^A-Z0-9]', '', 'g')"

# Copied onto a newly auto-created entry from an existing entry of the same
# invoice. Everything here describes the shipment, so it is already known once
# any one line of that invoice has been filled in.
_SEED_FROM_SIBLING = ("bl_number", "etd", "eta", "final_docs_sent", "courier",
                      "docket", "brc_status", "rodtep", "container", *CHARGE_FIELDS)


def _entries_for_invoice_no(cur, invoice_no) -> list[dict]:
    """Every export entry already recorded against this invoice NUMBER."""
    key = _invoice_key(invoice_no)
    if not key:
        return []
    cur.execute(
        f"SELECT {_SELECT_COLS} FROM export_entries "
        f"WHERE {_INVOICE_KEY_SQL} = %s AND {_TENANT_PRED} "
        f"ORDER BY updated_at DESC, id DESC",
        (key,),
    )
    return [_row(r) for r in (cur.fetchall() or [])]


def create_entries_from_invoice(invoice_upload_id: int, actor: dict | None) -> dict:
    """
    Raise one export entry per line on a freshly linked Final Invoice.

    The invoice already states the party, the PI, the products and the
    quantities actually shipped, so re-keying them by hand is pure duplication.
    One entry is created per INVOICE line — not per PI line — because a PI of
    five products can ship as an invoice of four.

    Multi-PI invoices
    -----------------
    A buyer often places two PIs and takes delivery of both in one container on
    one invoice. That invoice is uploaded against each PI in turn, and each
    upload raises entries for ONLY the lines that PI actually ordered:

        upload #1 (vs PI-A) -> entries for the PI-A lines; the rest deferred
        upload #2 (vs PI-B) -> entries for the PI-B lines, deferred ones now land

    Two consequences are handled here. Deferred lines are reported apart from
    genuine failures, because "wait for the other PI" is the expected path and
    not an error. And a product ordered on BOTH PIs would otherwise be
    dispatched twice — once per upload — so an existing entry for the same
    invoice number, product and quantity blocks the second.

    Per-line failures (quantity exceeding what is left, duplicate submissions)
    are collected and reported rather than aborting the batch: a partial result
    with an explanation beats losing the whole thing over one bad line.
    """
    ensure_schema()
    import order_docs

    # Re-derive the invoice-line -> PI-line mapping FIRST. It is a cache written
    # at upload time by whatever matcher existed then, so an invoice uploaded
    # under an older rule carries stale NULLs and every retry would otherwise
    # re-read them and defer the same lines again — a retry that recomputes
    # nothing cannot fix anything.
    try:
        order_docs.remap_invoice_lines(invoice_upload_id)
    except Exception as exc:
        # Never fatal: fall through and use whatever mapping is already stored.
        print(f'[export-entries] remap failed for invoice {invoice_upload_id}: {exc}', flush=True)

    invoice = order_docs.get_final_invoice(invoice_upload_id)
    if not invoice:
        raise ValueError("Final Invoice not found")
    pi_upload_id = invoice.get("pi_upload_id")
    if not pi_upload_id:
        raise ValueError("Final Invoice is not linked to a PI")

    ctx = pi_dispatch_context(int(pi_upload_id))
    if not ctx:
        raise ValueError("Parent PI not found")
    pi = ctx["pi"]
    lines_by_id = {int(l["id"]): l for l in ctx["lines"]}

    # What this invoice has already produced — under ANY upload row, so an
    # earlier upload against a sibling PI is visible here.
    con = _get_conn()
    try:
        prior = _entries_for_invoice_no(con.cursor(), invoice.get("invoice_no"))
    finally:
        con.close()

    # Shipment details a user may already have typed on the first batch. Same
    # container, same vessel — no reason to make them retype it for the lines
    # that arrive with the second PI.
    seed: dict = {}
    for field in _SEED_FROM_SIBLING:
        for row in prior:
            value = row.get(field)
            if value not in (None, ""):
                seed[field] = value
                break

    created, skipped, deferred, over_shipped = [], [], [], []
    consumed: set[int] = set()   # prior entries already accounted for, by identity

    # An invoice whose extraction found no product lines produced a silent zero:
    # the loop below ran no iterations, so nothing landed in created, deferred or
    # skipped and the page reported "0 export entries created" with no reason at
    # all. Say it plainly instead — this is the single most likely explanation
    # for lines not appearing, and it is fixable by re-uploading a clearer PDF
    # or entering the rows by hand.
    invoice_lines = invoice.get("lines") or []
    if not invoice_lines:
        skipped.append(
            f"Invoice {invoice.get('invoice_no') or '(no number read)'} has no product "
            f"lines — the PDF text could not be read well enough to extract them. "
            f"Replace the invoice with a clearer copy, or add the export rows by hand."
        )

    for inv_line in invoice_lines:
        label = inv_line.get("product_name") or inv_line.get("product_description") or "line"
        pi_line_id = inv_line.get("pi_line_id")
        if not pi_line_id or int(pi_line_id) not in lines_by_id:
            deferred.append(f"{label}: not ordered on PI {pi.get('pi_no')}")
            continue
        qty = _num(inv_line.get("quantity"))
        if qty <= 0:
            skipped.append(f"{label}: invoice shows no quantity")
            continue

        pi_line = lines_by_id[int(pi_line_id)]
        product = pi_line.get("product_name")

        # Same invoice, same product, same quantity — already dispatched under
        # the sibling PI's upload. create_entry's own duplicate check cannot see
        # this: it keys on invoice_upload_id, and each upload has its own.
        #
        # A prior entry may only block ONE invoice line, then it is spent. Two
        # PIs can each order the same product at the same quantity and the
        # invoice then carries two lines for it — one per PI — and the second
        # of those must still go through.
        clash = next(
            (r for r in prior
             if id(r) not in consumed
             and abs(_num(r.get("dispatch_qty")) - qty) < 1e-6
             and order_docs.products_match(r.get("product"), product)),
            None,
        )
        if clash:
            consumed.add(id(clash))
            skipped.append(
                f"{label}: already dispatched on invoice {invoice.get('invoice_no')} "
                f"under PI {clash.get('pi')} (entry #{clash.get('id')})"
            )
            continue

        try:
            entry = create_entry(
                {
                    **seed,
                    "pi_upload_id": pi_upload_id,
                    "pi_line_id": int(pi_line_id),
                    "buyer_po_upload_id": (ctx.get("buyer_po") or {}).get("id"),
                    "invoice_upload_id": invoice_upload_id,
                    "invoice_line_id": inv_line.get("id"),
                    "party_name_id": pi.get("party_name_id"),
                    "party": pi.get("party_name"),
                    "pi": pi.get("pi_no"),
                    "pi_date": pi.get("pi_date"),
                    "po": (ctx.get("buyer_po") or {}).get("po_no"),
                    "invoice": invoice.get("invoice_no"),
                    "inv_date": invoice.get("invoice_date"),
                    "sea_port": invoice.get("port_of_loading") or pi.get("port"),
                    "unit": _unit_digit(invoice.get("exporting_unit")),
                    "product": product,
                    "description": inv_line.get("product_description") or pi_line.get("description"),
                    "order_qty": pi_line.get("order_qty"),
                    "dispatch_qty": qty,
                    "rate": _num(inv_line.get("rate"), _num(pi_line.get("rate"))),
                    "currency": invoice.get("currency") or pi.get("currency"),
                    "container": seed.get("container") or invoice.get("container_numbers"),
                    "auto_created": True,
                },
                actor,
            )
            created.append(entry)
            prior.append(entry)  # guard the rest of this batch too
            excess = -_num(entry.get("pending_qty"))
            if is_material_excess(pi_line.get("order_qty"), excess):
                over_shipped.append(f"{label}: {excess:g} more than PI {pi.get('pi_no')} ordered")
        except ValueError as exc:
            # Over-dispatch, duplicate, bad enum — all readable, all per-line.
            skipped.append(f"{label}: {exc}")
        except Exception as exc:
            # Anything else — a driver or constraint error — used to escape this
            # loop, abort the whole batch and reach only the server log, so a
            # single bad line silently cost every other line on the invoice.
            # Report it against the line that caused it and keep going.
            skipped.append(f"{label}: could not be created ({exc.__class__.__name__}: {exc})")

    return {
        "invoice_upload_id": invoice_upload_id,
        "created": created,
        "created_count": len(created),
        "skipped": skipped,
        # Not failures: these lines belong to another PI from the same buyer and
        # are raised when that PI is uploaded and this invoice re-uploaded to it.
        "deferred": deferred,
        # Also not failures — the entry WAS created. A container loaded to
        # capacity ships past the ordered quantity and the invoice says so.
        "over_shipped": over_shipped,
        "seeded_shipment": bool(seed),
    }


def entry_counts_by_invoice(invoice_ids: list[int]) -> dict[int, int]:
    """How many export entries each invoice has produced. For the PI card."""
    ensure_schema()
    if not invoice_ids:
        return {}
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT invoice_upload_id, COUNT(*) AS n
            FROM export_entries
            WHERE invoice_upload_id = ANY(%s) AND {_TENANT_PRED}
            GROUP BY invoice_upload_id
            """,
            ([int(i) for i in invoice_ids],),
        )
        return {int(r["invoice_upload_id"]): int(r["n"]) for r in (cur.fetchall() or [])}
    finally:
        con.close()


def _unit_digit(exporting_unit) -> str | None:
    """'SATYAM PLASTFAB PVT. LTD. UNIT-II' -> '2'; the table stores 1/2/3."""
    import re
    raw = str(exporting_unit or "")
    roman = re.search(r"unit\s*[-–]?\s*(III|II|I)\b", raw, re.I)
    if roman:
        return {"i": "1", "ii": "2", "iii": "3"}[roman.group(1).lower()]
    digit = re.search(r"unit\s*[-–]?\s*([123])\b", raw, re.I)
    return digit.group(1) if digit else None


def _resync_pending(cur, pi_line_id) -> None:
    """
    Recompute pending_qty on EVERY entry of a PI line.

    A large order ships in instalments, one invoice each, so a PI line
    accumulates several entries over time. pending_qty is computed when a row is
    written, which froze each row at the balance as it stood that day — the
    first invoice's row would still claim the full outstanding quantity months
    after the last shipment closed the line out.

    The line has one outstanding balance, not one per row, so all of its rows
    are re-derived together from the current sum whenever that sum changes.
    """
    if not pi_line_id:
        return
    cur.execute(
        f"""
        UPDATE export_entries e
           SET pending_qty = ROUND(e.order_qty - t.total, 6), updated_at = NOW()
          FROM (
                SELECT COALESCE(SUM(dispatch_qty), 0) AS total
                  FROM export_entries
                 WHERE pi_line_id = %s AND {_TENANT_PRED}
               ) t
         WHERE e.pi_line_id = %s AND {tenancy.tenant_pred('e')}
        """,
        (pi_line_id, pi_line_id),
    )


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
    "bl_number", "etd", "eta", "container", *CHARGE_FIELDS,
    "final_docs_sent", "courier", "docket",
    "payment_received", "payment_date", "payment_status",
    "brc_status", "advance_lic", "rodtep", "sea_port", "unit",
)
# balance_payment is intentionally absent above — it is derived from the
# invoice amount less payment_received, never accepted from the caller.
_EDITABLE_NUMERIC = frozenset({"payment_received"})
# Cleared to NULL rather than 0 when the field is submitted empty.
_EDITABLE_NULLABLE_NUMERIC = frozenset(CHARGE_FIELDS)


def update_entry(entry_id: int, data: dict, actor: dict | None) -> dict:
    ensure_schema()
    err = _validate_enums(data)
    if err:
        raise ValueError(err)

    sets, params = [], []
    for field in _EDITABLE:
        if field not in data:
            continue
        # advance_lic is derived from the chosen licence when one is supplied;
        # taking it from the body too would put the column in the SET twice.
        if field == "advance_lic" and "advance_license_id" in data:
            continue
        sets.append(f"{field} = %s")
        if field in _EDITABLE_NUMERIC:
            params.append(_num(data.get(field)))
        elif field in _EDITABLE_NULLABLE_NUMERIC:
            params.append(_num_or_none(data.get(field)))
        else:
            params.append(data.get(field))
    if not sets and "advance_license_id" not in data:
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

    # Shipment details entered on one line apply to every line on the same
    # invoice — same container, same vessel, same courier — so mirror them
    # instead of making the user retype identical values N times.
    shared = {
        k: (_num_or_none(data[k]) if k in _EDITABLE_NULLABLE_NUMERIC else data[k])
        for k in SHIPMENT_SHARED_FIELDS if k in data
    }

    con = _get_conn()
    cur = con.cursor()
    try:
        # Advance licence: the link and the printed number move together, both
        # validated against the master, so the two can never disagree. Absent
        # from the request means "leave it alone"; present-but-empty clears it.
        if "advance_license_id" in data:
            import advance_licenses
            licence = advance_licenses.resolve(cur, data.get("advance_license_id"))
            sets.insert(0, "advance_license_id = %s")
            params.insert(0, licence["id"] if licence else None)
            sets.insert(1, "advance_lic = %s")
            params.insert(1, licence["license_no"] if licence else None)

        cur.execute(
            f"UPDATE export_entries SET {', '.join(sets)} WHERE id = %s AND {_TENANT_PRED}",
            params,
        )
        if cur.rowcount == 0:
            raise ValueError("Export entry not found")

        propagated = 0
        if shared:
            cur.execute(
                f"SELECT invoice_upload_id, invoice FROM export_entries WHERE id = %s AND {_TENANT_PRED}",
                (entry_id,),
            )
            row = cur.fetchone() or {}
            inv_id = row.get("invoice_upload_id")
            inv_key = _invoice_key(row.get("invoice"))
            if inv_id or inv_key:
                sib_sets = [f"{k} = %s" for k in shared]
                sib_params = list(shared.values())
                if "bl_number" in shared:
                    sib_sets.append("carrier_name = %s")
                    sib_params.append(carrier_lookup.detect_carrier(shared["bl_number"]))
                sib_sets.append("updated_at = NOW()")
                # Scope by invoice NUMBER as well as upload id. One physical
                # invoice covering two PIs is uploaded once per PI and so has
                # two upload rows; its entries still ship in the same container
                # and must all take the same B/L, ETD, courier and so on.
                scope, scope_params = [], []
                if inv_id:
                    scope.append("invoice_upload_id = %s")
                    scope_params.append(inv_id)
                if inv_key:
                    scope.append(f"{_INVOICE_KEY_SQL} = %s")
                    scope_params.append(inv_key)
                cur.execute(
                    f"""
                    UPDATE export_entries SET {', '.join(sib_sets)}
                     WHERE ({' OR '.join(scope)}) AND id <> %s AND {_TENANT_PRED}
                    """,
                    sib_params + scope_params + [entry_id],
                )
                propagated = cur.rowcount or 0

        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    result = get_entry(entry_id)
    if result is not None:
        result["propagated_to"] = propagated
    return result


def delete_for_pi(cur, pi_upload_id: int) -> int:
    """
    Drop every export entry raised against a PI. Returns how many went.

    Takes a cursor rather than opening its own connection so the caller can run
    it inside the transaction that rejects or deletes the PI — a half-applied
    rejection that leaves dispatch rows pointing at a dead PI is worse than
    either outcome on its own.

    Entries are allowed against a PI that is still pending approval, because
    export work cannot wait on the sign-off. This is the other half of that
    bargain: if the sign-off goes the other way, the rows go too.
    """
    # Archived here rather than as a child of the PI, because reject_upload
    # clears these rows too and that path would otherwise leave no record.
    audit.capture_where(
        cur, "export_entries", f"pi_upload_id = %s AND {_TENANT_PRED}", (pi_upload_id,)
    )
    cur.execute(
        f"DELETE FROM export_entries WHERE pi_upload_id = %s AND {_TENANT_PRED}",
        (pi_upload_id,),
    )
    return cur.rowcount or 0


def delete_entry(entry_id: int) -> bool:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"SELECT pi_line_id FROM export_entries WHERE id = %s AND {_TENANT_PRED}",
            (entry_id,),
        )
        pi_line_id = (cur.fetchone() or {}).get("pi_line_id")
        audit.capture(cur, "export_entries", entry_id)
        cur.execute(
            f"DELETE FROM export_entries WHERE id = %s AND {_TENANT_PRED}", (entry_id,)
        )
        deleted = cur.rowcount > 0
        if deleted:
            # Removing a dispatch gives the quantity back to the line.
            _resync_pending(cur, pi_line_id)
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

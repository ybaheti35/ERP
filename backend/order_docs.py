"""
Order-bundle documents: Buyer PO and Final Invoice, both hung off a customer PI.

    PI (customer_pi_uploads)
    ├── Buyer PO      (buyer_po_uploads)        — the PO the buyer sends back
    └── Final Invoice (final_invoice_uploads)   — the commercial invoice we issue

Scope note: this is the OUTBOUND/export order bundle. It has nothing to do with
po_db.py (supplier procurement POs) or invoice_db.py (incoming supplier
invoices); those inbound workflows are untouched by this module.

Design decisions worth knowing before editing:

* The PI is the parent. customer_pi_uploads gains two nullable pointers,
  buyer_po_upload_id / final_invoice_upload_id, naming the CURRENT document of
  each kind. Replaced documents are not deleted — they stay in their table with
  superseded_by_id set, so the original upload and its extracted values remain
  auditable and the PDF stays downloadable.

* Extracted values are stored twice: a *_raw copy of what the document actually
  said, and a curated copy a reviewer may correct. Re-extraction never
  overwrites the raw copy of an earlier document because a replacement is a new
  row, not an update.

* Linking is never automatic on a weak name similarity alone. compare_to_pi()
  returns linked / review / mismatch, and only an explicit user confirmation
  moves a document to 'linked'. See link_status below.
"""

from __future__ import annotations

import json
from typing import Any

import schema_once
import tenancy
from pi_uploads import _norm_key

# Extraction lifecycle (mirrors pi_uploads): the parse either produced something
# reviewable or it did not.
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"

# Link lifecycle between a document and its PI.
#   review   — uploaded, extraction compared, but a human has not confirmed it
#   linked   — a user (or an exact match on every signal) confirmed the link
#   mismatch — comparison found materially different values; needs confirmation
LINK_REVIEW = "review"
LINK_LINKED = "linked"
LINK_MISMATCH = "mismatch"

DOC_BUYER_PO = "buyer_po"
DOC_FINAL_INVOICE = "final_invoice"

_TENANT_PRED = tenancy.TENANT_PRED

# Quantities rarely tie to the last decimal across a PI/PO/invoice set; treat a
# sub-percent difference as agreement rather than flagging every shipment.
_QTY_TOLERANCE_RATIO = 0.01


def _get_conn():
    return tenancy.get_conn()


def _safe(v: Any):
    """JSON-safe scalar: Decimal -> float, date/datetime -> ISO string."""
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _row(r) -> dict:
    return {k: _safe(v) for k, v in dict(r).items()}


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
        # ── Buyer PO ──
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS buyer_po_uploads (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                pi_upload_id BIGINT REFERENCES customer_pi_uploads(id) ON DELETE CASCADE,
                source_file_name TEXT,
                source_saved_name TEXT,
                extracted_text TEXT,
                po_no_raw TEXT,
                po_date_raw TEXT,
                buyer_raw_name TEXT,
                buyer_raw_address TEXT,
                referenced_pi_no_raw TEXT,
                currency_raw TEXT,
                port_raw TEXT,
                delivery_terms_raw TEXT,
                payment_terms_raw TEXT,
                total_value_raw NUMERIC,
                po_no TEXT,
                po_date TEXT,
                party_name TEXT,
                referenced_pi_no TEXT,
                currency TEXT,
                port TEXT,
                delivery_terms TEXT,
                payment_terms TEXT,
                total_value NUMERIC,
                extraction_status TEXT NOT NULL DEFAULT 'pending',
                link_status TEXT NOT NULL DEFAULT 'review',
                link_reasons TEXT,
                warnings TEXT,
                superseded_by_id BIGINT,
                confirmed_by_user_id BIGINT,
                confirmed_by_username TEXT,
                confirmed_at TIMESTAMPTZ,
                uploaded_by_user_id BIGINT,
                uploaded_by_username TEXT,
                uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS buyer_po_upload_lines (
                id BIGSERIAL PRIMARY KEY,
                po_upload_id BIGINT NOT NULL REFERENCES buyer_po_uploads(id) ON DELETE CASCADE,
                line_no INTEGER,
                raw_product_description TEXT,
                raw_hs_code TEXT,
                raw_quantity NUMERIC,
                raw_unit TEXT,
                raw_rate NUMERIC,
                raw_amount NUMERIC,
                product_description TEXT,
                hs_code TEXT,
                quantity NUMERIC,
                unit TEXT,
                rate NUMERIC,
                amount NUMERIC,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

        # ── Final Invoice ──
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS final_invoice_uploads (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                pi_upload_id BIGINT REFERENCES customer_pi_uploads(id) ON DELETE CASCADE,
                buyer_po_upload_id BIGINT,
                source_file_name TEXT,
                source_saved_name TEXT,
                extracted_text TEXT,
                invoice_no TEXT,
                invoice_date TEXT,
                referenced_pi_no TEXT,
                referenced_pi_date TEXT,
                referenced_po_no TEXT,
                exporting_unit TEXT,
                party_name TEXT,
                consignee_name TEXT,
                consignee_address TEXT,
                notify_party TEXT,
                buyer_address TEXT,
                country TEXT,
                country_of_origin TEXT,
                shipment_type TEXT,
                pre_carriage_by TEXT,
                vessel_or_flight TEXT,
                place_of_receipt TEXT,
                port_of_loading TEXT,
                port_of_discharge TEXT,
                final_destination TEXT,
                delivery_terms TEXT,
                payment_terms TEXT,
                container_numbers TEXT,
                line_seal_numbers TEXT,
                unit_seal_numbers TEXT,
                truck_numbers TEXT,
                pallet_marks TEXT,
                number_of_bags NUMERIC,
                number_of_pallets NUMERIC,
                net_weight NUMERIC,
                gross_weight NUMERIC,
                currency TEXT,
                subtotal NUMERIC,
                total_amount NUMERIC,
                amount_in_words TEXT,
                raw_extract TEXT,
                extraction_status TEXT NOT NULL DEFAULT 'pending',
                link_status TEXT NOT NULL DEFAULT 'review',
                link_reasons TEXT,
                warnings TEXT,
                superseded_by_id BIGINT,
                confirmed_by_user_id BIGINT,
                confirmed_by_username TEXT,
                confirmed_at TIMESTAMPTZ,
                uploaded_by_user_id BIGINT,
                uploaded_by_username TEXT,
                uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS final_invoice_upload_lines (
                id BIGSERIAL PRIMARY KEY,
                invoice_upload_id BIGINT NOT NULL REFERENCES final_invoice_uploads(id) ON DELETE CASCADE,
                line_no INTEGER,
                pi_line_id BIGINT,
                product_name TEXT,
                product_description TEXT,
                hs_code TEXT,
                quantity NUMERIC,
                unit TEXT,
                rate NUMERIC,
                amount NUMERIC,
                packing_details TEXT,
                number_of_bags NUMERIC,
                net_weight NUMERIC,
                gross_weight NUMERIC,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

        # Converge databases created before a column existed. Mirrors the
        # pi_uploads.ensure_schema convention.
        for ddl in (
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_po_upload_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS final_invoice_upload_id BIGINT",
            "ALTER TABLE buyer_po_uploads ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE buyer_po_uploads ADD COLUMN IF NOT EXISTS link_reasons TEXT",
            "ALTER TABLE buyer_po_uploads ADD COLUMN IF NOT EXISTS warnings TEXT",
            "ALTER TABLE buyer_po_uploads ADD COLUMN IF NOT EXISTS superseded_by_id BIGINT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS buyer_po_upload_id BIGINT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS link_reasons TEXT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS warnings TEXT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS superseded_by_id BIGINT",
            "ALTER TABLE final_invoice_uploads ADD COLUMN IF NOT EXISTS raw_extract TEXT",
            "ALTER TABLE final_invoice_upload_lines ADD COLUMN IF NOT EXISTS pi_line_id BIGINT",
        ):
            cur.execute(ddl)

        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_buyer_po_uploads_pi ON buyer_po_uploads(pi_upload_id)",
            "CREATE INDEX IF NOT EXISTS idx_buyer_po_upload_lines_parent ON buyer_po_upload_lines(po_upload_id)",
            "CREATE INDEX IF NOT EXISTS idx_final_invoice_uploads_pi ON final_invoice_uploads(pi_upload_id)",
            "CREATE INDEX IF NOT EXISTS idx_final_invoice_upload_lines_parent ON final_invoice_upload_lines(invoice_upload_id)",
        ):
            cur.execute(ddl)

        # ensure_tenant_schema() short-circuits on an already-migrated database
        # and never walks TENANT_TABLES, so these would otherwise never get RLS.
        # Both inserts here pass company_id explicitly, so this closes the
        # isolation gap rather than fixing a visibility bug.
        tenancy.ensure_table_isolation(cur, "buyer_po_uploads")
        tenancy.ensure_table_isolation(cur, "final_invoice_uploads")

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
# Link validation
# ─────────────────────────────────────────────────────────────────────────────

def product_tokens(name: str | None) -> frozenset[str]:
    """
    Comparable word set for a product name.

    _norm_key collapses a name to one string, which makes it order-sensitive:
    a PI saying "POLYCHEM CALCIUM CARBONATE" and an invoice saying "CALCIUM
    CARBONATE POLYCHEM" are the same product but produce different keys. Split
    into tokens so word order stops mattering.
    """
    import re as _re
    raw = (name or "").lower()
    return frozenset(t for t in _re.split(r"[^a-z0-9]+", raw) if t)


def product_codes(name: str | None) -> frozenset[str]:
    """
    The product/SKU codes inside a name — RAI1000, ST91A0142, 10B004S.

    A code is a token carrying BOTH letters and digits. That is what
    distinguishes an identifier from a word, and it excludes pure numbers so an
    HS code (32041900) or a quantity can never be read as one.
    """
    return frozenset(t for t in product_tokens(name)
                     if len(t) >= 5 and any(c.isdigit() for c in t) and any(c.isalpha() for c in t))


def products_match(a: str | None, b: str | None) -> bool:
    """
    Are these two names the same product?

    Codes decide it when both sides have them, because a code is an exact
    identifier and beats any amount of word overlap:

      "HIGH GLOSS BLACK MASTERBATCH RAI1000 E (ST91A0142)"   <- PI
      "HIGH GLOSS BLACK MASTERBATCH RAI1000 E"               <- invoice

    The PI carries the internal SKU and the invoice does not, so requiring
    identical word sets — as this used to — rejected an obvious match on the
    strength of one extra token. Both share RAI1000, so they are the same
    product. Equally, two names sharing every word but holding DIFFERENT codes
    (RAI1000 vs RAI2000) are different products, and codes settle that too.

    With no codes to go on it falls back to word-set equality, order-insensitive
    but not subset-tolerant. That last part still matters: "CALCIUM CARBONATE
    POLYCHEM" and "CALCIUM CARBONATE CC PARA EXTRUSION RAFFIA 10B004S" share
    two words and are different products, so a subset or overlap rule would
    wrongly fuse them.
    """
    if not a or not b:
        return False
    if _norm_key(a) == _norm_key(b):
        return True

    ca, cb = product_codes(a), product_codes(b)
    if ca and cb:
        # Both identified. Sharing a code settles it; not sharing one settles it
        # the other way — do not fall through to word comparison, or two
        # different codes with the same descriptive words would match.
        return bool(ca & cb)

    # At most one side is coded, so strip codes and compare what is left. That
    # is what lets a bare invoice name meet a PI name that carries the SKU.
    ta = product_tokens(a) - ca
    tb = product_tokens(b) - cb
    return bool(ta) and ta == tb


def product_similarity(a: str | None, b: str | None) -> float:
    """Jaccard overlap, used only to explain a near-miss in the review notes."""
    ta, tb = product_tokens(a), product_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def match_pi_line(pi_lines: list[dict], name: str | None,
                  description: str | None = None) -> dict | None:
    """
    First PI line that is the same product, else None.

    The description is tried after the name because an invoice often abbreviates
    the product but spells the SKU out in the line description — "(ST91A0142)"
    appears there even when the name omits it. Name first, so the more precise
    field wins when both would match.
    """
    for candidate in (name, description):
        if not candidate:
            continue
        for ln in pi_lines or []:
            if products_match(ln.get("product_name") or ln.get("raw_product_description"), candidate):
                return ln
    return None


def _qty_matches(a, b) -> bool:
    try:
        a = float(a)
        b = float(b)
    except (TypeError, ValueError):
        return False
    if a == b:
        return True
    scale = max(abs(a), abs(b)) or 1.0
    return abs(a - b) / scale <= _QTY_TOLERANCE_RATIO


def compare_to_pi(pi: dict, doc: dict, doc_kind: str) -> tuple[str, list[str]]:
    """
    Compare a Buyer PO / Final Invoice extraction against its PI.

    Returns (link_status, reasons). Normalisation for names and PI numbers is
    _norm_key from pi_uploads — it already folds case, punctuation, whitespace
    and company suffixes (LTD/LIMITED/PVT/INC...), which is exactly the
    comparison rule this workflow needs, so it is reused rather than restated.

    A hard contradiction (different PI number, different buyer, quantities that
    disagree beyond tolerance) is a mismatch. Merely absent evidence is only
    ever 'review' — never an auto-link, and never a mismatch.
    """
    reasons: list[str] = []
    hard_mismatch = False
    positive_signals = 0
    # Findings that are not contradictions but that a person should still look
    # at before the link is treated as settled: lines belonging to a sibling PI
    # on a combined shipment, quantities shipped over what was ordered. They
    # block the auto-link without ever forcing a mismatch.
    needs_review = False

    # ── Referenced PI number ──
    pi_no_key = _norm_key(pi.get("pi_no"))
    ref_pi_key = _norm_key(doc.get("referenced_pi_no"))
    if ref_pi_key and pi_no_key:
        if ref_pi_key == pi_no_key:
            positive_signals += 1
            reasons.append(f"PI number matches ({pi.get('pi_no')}).")
        else:
            hard_mismatch = True
            reasons.append(
                f"Document references PI {doc.get('referenced_pi_no')!r} "
                f"but is being attached to PI {pi.get('pi_no')!r}."
            )
    else:
        reasons.append("Document does not state a PI number — confirm the link manually.")

    # ── Party / buyer ──
    pi_party_key = _norm_key(pi.get("party_name"))
    doc_party_key = _norm_key(doc.get("party_name"))
    if pi_party_key and doc_party_key:
        if pi_party_key == doc_party_key:
            positive_signals += 1
            reasons.append(f"Buyer matches ({pi.get('party_name')}).")
        else:
            hard_mismatch = True
            reasons.append(
                f"Buyer differs — PI says {pi.get('party_name')!r}, "
                f"document says {doc.get('party_name')!r}."
            )
    else:
        reasons.append("Buyer name could not be compared.")

    # ── Currency ──
    pi_ccy = (pi.get("currency") or "").strip().upper()
    doc_ccy = (doc.get("currency") or "").strip().upper()
    if pi_ccy and doc_ccy:
        if pi_ccy == doc_ccy:
            positive_signals += 1
        else:
            hard_mismatch = True
            reasons.append(f"Currency differs — PI {pi_ccy}, document {doc_ccy}.")

    # ── Buyer PO number corroboration (invoice only, and only when present) ──
    if doc_kind == DOC_FINAL_INVOICE:
        ref_po = _norm_key(doc.get("referenced_po_no"))
        linked_po = _norm_key(pi.get("buyer_po_no"))
        if ref_po and linked_po:
            if ref_po == linked_po:
                positive_signals += 1
                reasons.append(f"Buyer PO number matches ({pi.get('buyer_po_no')}).")
            else:
                reasons.append(
                    f"Invoice cites buyer PO {doc.get('referenced_po_no')!r} but the linked "
                    f"PO is {pi.get('buyer_po_no')!r} — verify before confirming."
                )
        elif not ref_po:
            # Expected: the Buyer Order Number box is blank on most of these.
            reasons.append("Invoice does not cite a buyer PO number (common) — linking via PI.")

    # ── Product lines / quantities ──
    pi_lines = pi.get("lines") or []
    doc_lines = doc.get("lines") or []
    if pi_lines and doc_lines:
        # Group PI quantities by product identity. Names are compared with
        # products_match (order-insensitive), so a PI "POLYCHEM CALCIUM
        # CARBONATE" reconciles against an invoice "CALCIUM CARBONATE POLYCHEM".
        pi_groups: list[dict] = []
        for ln in pi_lines:
            nm = ln.get("product_name") or ln.get("raw_product_description")
            if not nm:
                continue
            try:
                qty = float(ln.get("quantity") or ln.get("raw_quantity") or 0)
            except (TypeError, ValueError):
                qty = 0.0
            hit = next((g for g in pi_groups if products_match(g["name"], nm)), None)
            if hit:
                hit["qty"] += qty
            else:
                pi_groups.append({"name": nm, "qty": qty})

        unmatched_products = []
        qty_conflicts = []
        over_shipped = []
        for ln in doc_lines:
            nm = (ln.get("product_name") or ln.get("product_description")
                  or ln.get("raw_product_description"))
            if not nm:
                continue
            group = next((g for g in pi_groups if products_match(g["name"], nm)), None)
            if group is None:
                near = max((product_similarity(g["name"], nm) for g in pi_groups), default=0.0)
                unmatched_products.append(
                    f"{nm} (closest PI line {near:.0%} similar)" if near >= 0.5 else nm
                )
                continue
            key, pi_by_product = group["name"], {group["name"]: group["qty"]}
            doc_qty = ln.get("quantity") if ln.get("quantity") is not None else ln.get("raw_quantity")
            # An invoice legitimately ships a partial quantity. It also, just as
            # legitimately, ships slightly MORE: a container is loaded to
            # capacity, so a line ordered at 1000 goes out at 1020 and the
            # invoice the buyer pays against says 1020. Worth pointing out —
            # never a contradiction, because the invoice records what physically
            # left, and the PI is only what was asked for.
            if doc_kind == DOC_FINAL_INVOICE:
                try:
                    if doc_qty is not None and float(doc_qty) > pi_by_product[key] * (1 + _QTY_TOLERANCE_RATIO):
                        over_shipped.append(
                            f"{key}: invoice {doc_qty} vs PI {pi_by_product[key]}"
                        )
                except (TypeError, ValueError):
                    pass
            elif doc_qty is not None and not _qty_matches(doc_qty, pi_by_product[key]):
                qty_conflicts.append(f"{key}: PO {doc_qty} vs PI {pi_by_product[key]}")

        if unmatched_products:
            shown = ", ".join(str(p) for p in unmatched_products[:5])
            more = "…" if len(unmatched_products) > 5 else ""
            if doc_kind == DOC_FINAL_INVOICE:
                needs_review = True
                # One invoice routinely covers several PIs from the same buyer —
                # they order twice and we ship it all in one container. Products
                # this PI never ordered therefore belong to a SIBLING PI, not to
                # a mistake, so this is review, never mismatch. They are picked
                # up when that PI is uploaded and this same invoice is uploaded
                # against it; see export_entries.create_entries_from_invoice.
                reasons.append(
                    f"Not ordered on this PI, deferred to a sibling PI from the same buyer: "
                    f"{shown}{more}. Upload that PI and re-upload this invoice against it."
                )
            else:
                hard_mismatch = True
                reasons.append(f"Products not on this PI: {shown}{more}.")
        if qty_conflicts:
            hard_mismatch = True
            reasons.append("Quantity conflict — " + "; ".join(qty_conflicts[:5]) + ".")
        if over_shipped:
            needs_review = True
            reasons.append(
                "Ships more than the PI ordered (over-shipment, recorded as-is) — "
                + "; ".join(over_shipped[:5]) + "."
            )
        if not unmatched_products and not qty_conflicts and not over_shipped:
            positive_signals += 1
            reasons.append("All product lines reconcile with the PI.")
    else:
        reasons.append("Product lines could not be compared.")

    if hard_mismatch:
        return LINK_MISMATCH, reasons
    # Auto-link only on strong, unambiguous agreement: the document names this
    # exact PI, names this exact buyer, and its lines reconcile. Anything less
    # waits for a person.
    if positive_signals >= 3 and ref_pi_key and pi_party_key == doc_party_key \
            and not needs_review:
        return LINK_LINKED, reasons
    return LINK_REVIEW, reasons


# ─────────────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_lines(cur, table: str, fk: str, parent_id: int) -> list[dict]:
    cur.execute(
        f"SELECT * FROM {table} WHERE {fk} = %s ORDER BY line_no ASC NULLS LAST, id ASC",
        (parent_id,),
    )
    return [_row(r) for r in (cur.fetchall() or [])]


def get_buyer_po(po_id: int) -> dict | None:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT * FROM buyer_po_uploads WHERE id = %s AND {_TENANT_PRED}", (po_id,))
        row = cur.fetchone()
        if not row:
            return None
        out = _row(row)
        out["lines"] = _fetch_lines(cur, "buyer_po_upload_lines", "po_upload_id", po_id)
        out["link_reasons"] = json.loads(out.get("link_reasons") or "[]")
        out["warnings"] = json.loads(out.get("warnings") or "[]")
        return out
    finally:
        con.close()


def get_final_invoice(invoice_id: int) -> dict | None:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT * FROM final_invoice_uploads WHERE id = %s AND {_TENANT_PRED}", (invoice_id,))
        row = cur.fetchone()
        if not row:
            return None
        out = _row(row)
        out["lines"] = _fetch_lines(cur, "final_invoice_upload_lines", "invoice_upload_id", invoice_id)
        out["link_reasons"] = json.loads(out.get("link_reasons") or "[]")
        out["warnings"] = json.loads(out.get("warnings") or "[]")
        return out
    finally:
        con.close()


def bundles_for_pis(pi_ids: list[int]) -> dict[int, dict]:
    """
    Current Buyer PO + Final Invoice summaries for each PI id, keyed by PI id.

    Returns compact summaries only (identifiers, status, totals, line count) —
    the PI Upload cards render these directly and fetch the full extraction
    lazily via get_buyer_po / get_final_invoice when a user opens Show Details.

    `final_invoices` is the full list of live invoices on the PI, oldest first,
    because a large order ships in instalments and each instalment has its own
    invoice. `final_invoice` remains the single most recent one so existing
    readers keep working.
    """
    ensure_schema()
    if not pi_ids:
        return {}
    con = _get_conn()
    try:
        cur = con.cursor()
        out: dict[int, dict] = {
            int(p): {"buyer_po": None, "final_invoice": None, "final_invoices": []}
            for p in pi_ids
        }

        cur.execute(
            f"""
            SELECT p.*, (
                SELECT COUNT(*) FROM buyer_po_upload_lines l WHERE l.po_upload_id = p.id
            ) AS line_count
            FROM buyer_po_uploads p
            WHERE p.pi_upload_id = ANY(%s) AND p.superseded_by_id IS NULL AND {tenancy.tenant_pred('p')}
            ORDER BY p.id DESC
            """,
            (list(pi_ids),),
        )
        for r in cur.fetchall() or []:
            row = _row(r)
            pid = int(row["pi_upload_id"])
            if pid in out and out[pid]["buyer_po"] is None:
                out[pid]["buyer_po"] = {
                    "id": row["id"],
                    "po_no": row.get("po_no"),
                    "po_date": row.get("po_date"),
                    "party_name": row.get("party_name"),
                    "referenced_pi_no": row.get("referenced_pi_no"),
                    "currency": row.get("currency"),
                    "port": row.get("port"),
                    "total_value": row.get("total_value"),
                    "line_count": int(row.get("line_count") or 0),
                    "extraction_status": row.get("extraction_status"),
                    "link_status": row.get("link_status"),
                    "link_reasons": json.loads(row.get("link_reasons") or "[]"),
                    "source_file_name": row.get("source_file_name"),
                    "uploaded_by_username": row.get("uploaded_by_username"),
                }

        cur.execute(
            f"""
            SELECT i.*, (
                SELECT COUNT(*) FROM final_invoice_upload_lines l WHERE l.invoice_upload_id = i.id
            ) AS line_count
            FROM final_invoice_uploads i
            WHERE i.pi_upload_id = ANY(%s) AND i.superseded_by_id IS NULL AND {tenancy.tenant_pred('i')}
            ORDER BY i.id ASC
            """,
            (list(pi_ids),),
        )
        for r in cur.fetchall() or []:
            row = _row(r)
            pid = int(row["pi_upload_id"])
            if pid in out:
                summary = {
                    "id": row["id"],
                    "invoice_no": row.get("invoice_no"),
                    "invoice_date": row.get("invoice_date"),
                    "referenced_pi_no": row.get("referenced_pi_no"),
                    "referenced_po_no": row.get("referenced_po_no"),
                    "party_name": row.get("party_name"),
                    "port_of_loading": row.get("port_of_loading"),
                    "total_amount": row.get("total_amount"),
                    "currency": row.get("currency"),
                    "container_numbers": row.get("container_numbers"),
                    "exporting_unit": row.get("exporting_unit"),
                    "line_count": int(row.get("line_count") or 0),
                    "extraction_status": row.get("extraction_status"),
                    "link_status": row.get("link_status"),
                    "link_reasons": json.loads(row.get("link_reasons") or "[]"),
                    "source_file_name": row.get("source_file_name"),
                    "uploaded_by_username": row.get("uploaded_by_username"),
                }
                out[pid]["final_invoices"].append(summary)
                # Oldest-first above, so the last one seen is the newest.
                out[pid]["final_invoice"] = summary
        return out
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

def _load_pi_for_compare(cur, pi_upload_id: int) -> dict:
    cur.execute(
        f"SELECT * FROM customer_pi_uploads WHERE id = %s AND {_TENANT_PRED}",
        (pi_upload_id,),
    )
    pi = cur.fetchone()
    if not pi:
        raise ValueError("Parent PI not found")
    pi = _row(pi)
    cur.execute(
        "SELECT * FROM customer_pi_upload_lines WHERE upload_id = %s ORDER BY line_no ASC NULLS LAST, id ASC",
        (pi_upload_id,),
    )
    pi["lines"] = [_row(r) for r in (cur.fetchall() or [])]
    if pi.get("buyer_po_upload_id"):
        cur.execute(
            "SELECT po_no FROM buyer_po_uploads WHERE id = %s",
            (pi["buyer_po_upload_id"],),
        )
        po = cur.fetchone()
        if po:
            pi["buyer_po_no"] = po.get("po_no")
    return pi


def _supersede(cur, table: str, pi_upload_id: int, new_id: int,
               target_id: int | None = None) -> None:
    """
    Mark a previously-current document of this kind as replaced.

    The old row and its PDF are kept deliberately: 'Replace' must not destroy
    the original document or the values that were extracted from it.

    `target_id` names the ONE document being replaced. A PI can legitimately
    carry several live final invoices — 500 t ships in four or five parts, each
    with its own invoice — so replacing one of them must not retire its
    siblings. Without a target the old whole-PI behaviour applies, which is
    still what a Buyer PO wants and what a first invoice's Replace means.
    """
    if target_id is not None:
        cur.execute(
            f"""
            UPDATE {table} SET superseded_by_id = %s, updated_at = NOW()
            WHERE id = %s AND pi_upload_id = %s AND superseded_by_id IS NULL
            """,
            (new_id, target_id, pi_upload_id),
        )
        return
    cur.execute(
        f"""
        UPDATE {table} SET superseded_by_id = %s, updated_at = NOW()
        WHERE pi_upload_id = %s AND id <> %s AND superseded_by_id IS NULL
        """,
        (new_id, pi_upload_id, new_id),
    )


def create_buyer_po(pi_upload_id: int, source_file_name: str, source_saved_name: str,
                    extracted_text: str, parsed: dict, actor: dict | None) -> dict:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        pi = _load_pi_for_compare(cur, pi_upload_id)
        link_status, reasons = compare_to_pi(pi, parsed, DOC_BUYER_PO)

        cur.execute(
            """
            INSERT INTO buyer_po_uploads (
                company_id, pi_upload_id, source_file_name, source_saved_name, extracted_text,
                po_no_raw, po_date_raw, buyer_raw_name, buyer_raw_address, referenced_pi_no_raw,
                currency_raw, port_raw, delivery_terms_raw, payment_terms_raw, total_value_raw,
                po_no, po_date, party_name, referenced_pi_no, currency, port,
                delivery_terms, payment_terms, total_value,
                extraction_status, link_status, link_reasons, warnings,
                uploaded_by_user_id, uploaded_by_username
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (
                (actor or {}).get("company_id") or tenancy.get_request_company_id(),
                pi_upload_id, source_file_name, source_saved_name, extracted_text,
                parsed.get("po_no_raw"), parsed.get("po_date_raw"), parsed.get("buyer_raw_name"),
                parsed.get("buyer_raw_address"), parsed.get("referenced_pi_no_raw"),
                parsed.get("currency_raw"), parsed.get("port_raw"), parsed.get("delivery_terms_raw"),
                parsed.get("payment_terms_raw"), parsed.get("total_value_raw"),
                parsed.get("po_no"), parsed.get("po_date"), parsed.get("party_name"),
                parsed.get("referenced_pi_no"), parsed.get("currency"), parsed.get("port"),
                parsed.get("delivery_terms"), parsed.get("payment_terms"), parsed.get("total_value"),
                parsed.get("extraction_status") or STATUS_PENDING, link_status,
                json.dumps(reasons), json.dumps(parsed.get("warnings") or []),
                (actor or {}).get("user_id"), (actor or {}).get("username"),
            ),
        )
        po_id = int(cur.fetchone()["id"])

        for idx, line in enumerate(parsed.get("lines") or [], start=1):
            cur.execute(
                """
                INSERT INTO buyer_po_upload_lines (
                    po_upload_id, line_no, raw_product_description, raw_hs_code, raw_quantity,
                    raw_unit, raw_rate, raw_amount,
                    product_description, hs_code, quantity, unit, rate, amount
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    po_id, idx,
                    line.get("raw_product_description"), line.get("raw_hs_code"), line.get("raw_quantity"),
                    line.get("raw_unit"), line.get("raw_rate"), line.get("raw_amount"),
                    line.get("product_description"), line.get("hs_code"), line.get("quantity"),
                    line.get("unit"), line.get("rate"), line.get("amount"),
                ),
            )

        _supersede(cur, "buyer_po_uploads", pi_upload_id, po_id)
        cur.execute(
            "UPDATE customer_pi_uploads SET buyer_po_upload_id = %s, updated_at = NOW() WHERE id = %s",
            (po_id, pi_upload_id),
        )
        con.commit()
        return get_buyer_po(po_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def create_final_invoice(pi_upload_id: int, source_file_name: str, source_saved_name: str,
                         extracted_text: str, parsed: dict, actor: dict | None,
                         *, replaces_id: int | None = None, add: bool = False) -> dict:
    """
    Store a Final Invoice against a PI.

    Three dispositions, because one PI can ship in instalments:
      add=True                 — an ADDITIONAL invoice; nothing is superseded
      replaces_id=<id>         — replaces that one invoice; siblings survive
      neither                  — replaces every live invoice on the PI (legacy)
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        pi = _load_pi_for_compare(cur, pi_upload_id)
        link_status, reasons = compare_to_pi(pi, parsed, DOC_FINAL_INVOICE)

        cur.execute(
            """
            INSERT INTO final_invoice_uploads (
                company_id, pi_upload_id, buyer_po_upload_id, source_file_name, source_saved_name,
                extracted_text, invoice_no, invoice_date, referenced_pi_no, referenced_pi_date,
                referenced_po_no, exporting_unit, party_name, consignee_name, consignee_address,
                notify_party, buyer_address, country, country_of_origin, shipment_type,
                pre_carriage_by, vessel_or_flight, place_of_receipt, port_of_loading,
                port_of_discharge, final_destination, delivery_terms, payment_terms,
                container_numbers, line_seal_numbers, unit_seal_numbers, truck_numbers,
                pallet_marks, number_of_bags, number_of_pallets, net_weight, gross_weight,
                currency, subtotal, total_amount, amount_in_words, raw_extract,
                extraction_status, link_status, link_reasons, warnings,
                uploaded_by_user_id, uploaded_by_username
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                      %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (
                (actor or {}).get("company_id") or tenancy.get_request_company_id(),
                pi_upload_id, pi.get("buyer_po_upload_id"), source_file_name, source_saved_name,
                extracted_text, parsed.get("invoice_no"), parsed.get("invoice_date"),
                parsed.get("referenced_pi_no"), parsed.get("referenced_pi_date"),
                parsed.get("referenced_po_no"), parsed.get("exporting_unit"), parsed.get("party_name"),
                parsed.get("consignee_name"), parsed.get("consignee_address"), parsed.get("notify_party"),
                parsed.get("buyer_address"), parsed.get("country"), parsed.get("country_of_origin"),
                parsed.get("shipment_type"), parsed.get("pre_carriage_by"), parsed.get("vessel_or_flight"),
                parsed.get("place_of_receipt"), parsed.get("port_of_loading"), parsed.get("port_of_discharge"),
                parsed.get("final_destination"), parsed.get("delivery_terms"), parsed.get("payment_terms"),
                parsed.get("container_numbers"), parsed.get("line_seal_numbers"),
                parsed.get("unit_seal_numbers"), parsed.get("truck_numbers"), parsed.get("pallet_marks"),
                parsed.get("number_of_bags"), parsed.get("number_of_pallets"), parsed.get("net_weight"),
                parsed.get("gross_weight"), parsed.get("currency"), parsed.get("subtotal"),
                parsed.get("total_amount"), parsed.get("amount_in_words"), json.dumps(parsed, default=str),
                parsed.get("extraction_status") or STATUS_PENDING, link_status,
                json.dumps(reasons), json.dumps(parsed.get("warnings") or []),
                (actor or {}).get("user_id"), (actor or {}).get("username"),
            ),
        )
        inv_id = int(cur.fetchone()["id"])

        # Map each invoice line onto the PI line it dispatches against, by
        # normalised product name. Export entries need this to compute remaining
        # quantity per PI line rather than per product string.
        # Same order-insensitive matching as compare_to_pi, so an invoice line
        # still resolves to its PI line when the wording is reordered.
        pi_lines_for_match = pi.get("lines") or []

        for idx, line in enumerate(parsed.get("lines") or [], start=1):
            matched = match_pi_line(
                pi_lines_for_match,
                line.get("product_name"),
                line.get("product_description"),
            )
            cur.execute(
                """
                INSERT INTO final_invoice_upload_lines (
                    invoice_upload_id, line_no, pi_line_id, product_name, product_description,
                    hs_code, quantity, unit, rate, amount, packing_details,
                    number_of_bags, net_weight, gross_weight
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    inv_id, idx, int(matched["id"]) if matched else None,
                    line.get("product_name"), line.get("product_description"), line.get("hs_code"),
                    line.get("quantity"), line.get("unit"), line.get("rate"), line.get("amount"),
                    line.get("packing_details"), line.get("number_of_bags"),
                    line.get("net_weight"), line.get("gross_weight"),
                ),
            )

        if not add:
            _supersede(cur, "final_invoice_uploads", pi_upload_id, inv_id, replaces_id)
        # The pointer names the most recent invoice. It is no longer "the"
        # invoice — see bundles_for_pis().final_invoices for the full set — but
        # readers that want a single representative still get a live one.
        cur.execute(
            "UPDATE customer_pi_uploads SET final_invoice_upload_id = %s, updated_at = NOW() WHERE id = %s",
            (inv_id, pi_upload_id),
        )
        con.commit()
        return get_final_invoice(inv_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def remap_invoice_lines(invoice_upload_id: int) -> dict:
    """
    Re-derive which PI line each invoice line dispatches against, and save it.

    pi_line_id is written once, by create_final_invoice, using whatever matching
    logic existed the day the PDF was uploaded. That makes it a CACHE, and it
    goes stale the moment the matcher improves: an invoice stored under an older
    rule keeps its NULLs forever, and re-running export-entry creation just
    re-reads the same NULL and defers the line again. Retrying could not fix
    what it was not recomputing.

    So the mapping is recomputed here from the current rules before entries are
    raised. Only lines whose answer actually changes are written.

    Returns {linked, unlinked, changed} for the caller to report.
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"SELECT id, pi_upload_id FROM final_invoice_uploads "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (invoice_upload_id,),
        )
        header = cur.fetchone()
        if not header or not header.get("pi_upload_id"):
            return {"linked": 0, "unlinked": 0, "changed": 0}
        pi_upload_id = int(header["pi_upload_id"])

        cur.execute(
            "SELECT * FROM customer_pi_upload_lines WHERE upload_id = %s "
            "ORDER BY line_no ASC NULLS LAST, id ASC",
            (pi_upload_id,),
        )
        pi_lines = [_row(r) for r in (cur.fetchall() or [])]

        cur.execute(
            "SELECT id, pi_line_id, product_name, product_description "
            "FROM final_invoice_upload_lines WHERE invoice_upload_id = %s",
            (invoice_upload_id,),
        )
        inv_lines = [_row(r) for r in (cur.fetchall() or [])]

        linked = unlinked = changed = 0
        for line in inv_lines:
            matched = match_pi_line(
                pi_lines, line.get("product_name"), line.get("product_description")
            )
            new_id = int(matched["id"]) if matched else None
            old_id = int(line["pi_line_id"]) if line.get("pi_line_id") else None
            if new_id != old_id:
                cur.execute(
                    "UPDATE final_invoice_upload_lines SET pi_line_id = %s, updated_at = NOW() "
                    "WHERE id = %s AND invoice_upload_id = %s",
                    (new_id, line["id"], invoice_upload_id),
                )
                changed += 1
            if new_id:
                linked += 1
            else:
                unlinked += 1
        con.commit()
        return {"linked": linked, "unlinked": unlinked, "changed": changed}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def confirm_link(doc_kind: str, doc_id: int, actor: dict | None) -> dict:
    """
    Record an explicit human confirmation that this document belongs to its PI.

    This is the only path from 'review'/'mismatch' to 'linked' — extraction
    alone never promotes a weak match.
    """
    ensure_schema()
    table = "buyer_po_uploads" if doc_kind == DOC_BUYER_PO else "final_invoice_uploads"
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(f"SELECT id FROM {table} WHERE id = %s AND {_TENANT_PRED}", (doc_id,))
        if not cur.fetchone():
            raise ValueError("Document not found")
        cur.execute(
            f"""
            UPDATE {table}
            SET link_status = %s, confirmed_by_user_id = %s, confirmed_by_username = %s,
                confirmed_at = NOW(), updated_at = NOW()
            WHERE id = %s AND {_TENANT_PRED}
            """,
            (LINK_LINKED, (actor or {}).get("user_id"), (actor or {}).get("username"), doc_id),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_buyer_po(doc_id) if doc_kind == DOC_BUYER_PO else get_final_invoice(doc_id)

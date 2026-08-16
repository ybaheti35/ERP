from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import audit
import schema_once
import tenancy

STATUS_PROCESSING = "processing"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"

ORDER_CONFIRM_VALUE = "Confirm"


def _get_conn():
    return tenancy.get_conn()


def _safe(v: Any):
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _norm_key(text: str | None) -> str:
    s = (text or "").strip().lower()
    s = re.sub(r"\b(s\.?a\.?|limited|ltd|private|pvt|company|co|corp|corporation|inc)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def _parse_date(text: str | None) -> str | None:
    raw = (text or "").strip()
    if not raw:
        return None
    raw = raw.replace(".", "/").replace("-", "/")
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if not m:
        return None
    dd, mm, yy = m.groups()
    year = int(yy)
    if year < 100:
        year += 2000
    try:
        return datetime(year, int(mm), int(dd)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _lead_time_to_finished_date(pi_date: str | None, lead_time_text: str | None) -> str | None:
    if not pi_date or not lead_time_text:
        return None
    base = _parse_date(pi_date) or pi_date
    try:
        start = datetime.strptime(base[:10], "%Y-%m-%d")
    except Exception:
        return None
    raw = lead_time_text.lower()
    m = re.search(r"(\d+)\s*(day|days|week|weeks|month|months)", raw)
    if not m:
        return None
    count = int(m.group(1))
    unit = m.group(2)
    days = count
    if "week" in unit:
        days = count * 7
    elif "month" in unit:
        days = count * 30
    return (start + timedelta(days=days)).strftime("%Y-%m-%d")


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_pi_uploads (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                source_file_name TEXT,
                source_saved_name TEXT,
                extracted_text TEXT,
                pi_no_raw TEXT,
                pi_date_raw TEXT,
                buyer_raw_name TEXT,
                buyer_raw_address TEXT,
                buyer_country_raw TEXT,
                buyer_phone_raw TEXT,
                buyer_email_raw TEXT,
                buyer_tax_no_raw TEXT,
                buyer_website_raw TEXT,
                currency_raw TEXT,
                port_of_loading_raw TEXT,
                port_of_discharge_raw TEXT,
                final_destination_raw TEXT,
                delivery_terms_raw TEXT,
                payment_terms_raw TEXT,
                freight_raw TEXT,
                net_amount_raw TEXT,
                lead_time_raw TEXT,
                remarks_raw TEXT,
                pi_no TEXT,
                pi_date DATE,
                party_name TEXT,
                matched_party_name_id BIGINT,
                currency TEXT,
                port TEXT,
                finished_date_suggestion DATE,
                finished_date DATE,
                order_confirm TEXT,
                sign_pi_order_by TEXT,
                remark TEXT,
                delivery_terms TEXT,
                payment_terms TEXT,
                lead_time TEXT,
                extraction_status TEXT NOT NULL DEFAULT 'processing',
                approval_status TEXT NOT NULL DEFAULT 'pending',
                duplicate_of_upload_id BIGINT,
                uploaded_by_user_id BIGINT,
                uploaded_by_username TEXT,
                uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                approved_by_user_id BIGINT,
                approved_by_username TEXT,
                approved_at TIMESTAMPTZ,
                resulting_order_sheet_id BIGINT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_pi_upload_lines (
                id BIGSERIAL PRIMARY KEY,
                upload_id BIGINT NOT NULL REFERENCES customer_pi_uploads(id) ON DELETE CASCADE,
                line_no INTEGER,
                raw_product_description TEXT,
                raw_quantity NUMERIC,
                raw_unit TEXT,
                raw_rate NUMERIC,
                raw_amount NUMERIC,
                raw_packing_info TEXT,
                raw_label_text TEXT,
                product_name TEXT,
                matched_product_id BIGINT,
                quantity NUMERIC,
                unit TEXT,
                rate NUMERIC,
                amount NUMERIC,
                packing_info TEXT,
                packing_type TEXT,
                label TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_pi_upload_history (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                upload_id BIGINT NOT NULL,
                event_type TEXT NOT NULL,
                actor_user_id BIGINT,
                actor_username TEXT,
                notes TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE customer_pi_upload_history ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS source_file_name TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS source_saved_name TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS extracted_text TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS pi_no_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS pi_date_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_raw_name TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_raw_address TEXT",
            # Stable buyer facts read off the PI. These feed the Buyer Master and,
            # like every other *_raw column, are never overwritten by curation.
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_country_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_phone_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_email_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_tax_no_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_website_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS currency_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS port_of_loading_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS port_of_discharge_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS final_destination_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS delivery_terms_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS payment_terms_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS freight_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS net_amount_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS lead_time_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS remarks_raw TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS pi_no TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS pi_date DATE",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS party_name TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS matched_party_name_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS currency TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS port TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS finished_date_suggestion DATE",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS finished_date DATE",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS order_confirm TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS sign_pi_order_by TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS remark TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS delivery_terms TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS payment_terms TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS lead_time TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS extraction_status TEXT DEFAULT 'processing'",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS approval_status TEXT DEFAULT 'pending'",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS duplicate_of_upload_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS uploaded_by_user_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS uploaded_by_username TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS uploaded_at TIMESTAMPTZ DEFAULT NOW()",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS approved_by_user_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS approved_by_username TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS resulting_order_sheet_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()",
        ):
            cur.execute(ddl)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_customer_pi_uploads_status ON customer_pi_uploads(approval_status, extraction_status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_customer_pi_upload_lines_upload_id ON customer_pi_upload_lines(upload_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_customer_pi_upload_history_upload_id ON customer_pi_upload_history(upload_id)")
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


def _history(cur, upload_id: int, event_type: str, actor: dict | None, notes: str | None = None) -> None:
    cur.execute(
        """
        INSERT INTO customer_pi_upload_history (company_id, upload_id, event_type, actor_user_id, actor_username, notes)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            actor.get("company_id") if actor else tenancy.get_request_company_id(),
            upload_id,
            event_type,
            actor.get("user_id") if actor else None,
            actor.get("username") if actor else None,
            notes,
        ),
    )


def _resolve_buyer(cur, upload_id: int, actor: dict | None) -> None:
    """
    Point this PI at its Buyer Master record, creating the buyer when it is new.

    Deliberately non-fatal. A buyer-master problem must never fail a PI upload
    or a draft save — the PI simply stays unlinked, shows "Buyer not linked" on
    its card, and is picked up by the next backfill or a manual match.
    """
    try:
        import export_buyers

        export_buyers.resolve_pi_buyer(cur, upload_id, actor)
    except Exception as exc:
        print(f"[pi_uploads] buyer link skipped for PI {upload_id}: {exc}", flush=True)


def _match_party(cur, raw_name: str | None) -> tuple[int | None, str | None]:
    raw_key = _norm_key(raw_name)
    if not raw_key:
        return None, None
    cur.execute(
        """
        SELECT id, value
        FROM inventory_dropdown_values
        WHERE dropdown_type = 'party_name'
          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
        ORDER BY id DESC
        """
    )
    for row in cur.fetchall() or []:
        if _norm_key(row.get("value")) == raw_key:
            return int(row["id"]), row.get("value")
    return None, None


def _match_product(cur, raw_name: str | None) -> tuple[int | None, str | None]:
    raw_key = _norm_key(raw_name)
    if not raw_key:
        return None, None
    cur.execute(
        """
        SELECT id, item_name, category
        FROM inventory_master
        WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          AND COALESCE(category, '') ILIKE 'Finished Goods'
        ORDER BY id DESC
        """
    )
    for row in cur.fetchall() or []:
        if _norm_key(row.get("item_name")) == raw_key:
            return int(row["id"]), row.get("item_name")
    return None, None


def extract_structured_data(text: str) -> dict:
    clean = text.replace("\r", "")
    lines = [ln.strip() for ln in clean.split("\n") if ln.strip()]
    upper = "\n".join(lines).upper()

    def pick(pattern: str) -> str | None:
      m = re.search(pattern, clean, re.IGNORECASE)
      return m.group(1).strip() if m else None

    pi_no = None
    for pattern in (
        r"\b(SPPL/\d+)\b",
        r"PI\s*NO\.?\s*[:\-]?\s*([A-Z0-9/\-]+)",
        r"PRO\s*FORMA\s*INVOICE\s*NO\.?\s*[:\-]?\s*([A-Z0-9/\-]+)",
    ):
        m = re.search(pattern, clean, re.IGNORECASE)
        if m:
            pi_no = m.group(1).strip()
            break

    pi_date = None
    m_date = re.search(r"(?:PI\s*DATE|DATE)\s*[:\-]?\s*(\d{1,2}[./-]\d{1,2}[./-]\d{2,4})", clean, re.IGNORECASE)
    if m_date:
        pi_date = _parse_date(m_date.group(1))

    buyer = None
    buyer_addr = None
    for idx, line in enumerate(lines):
        if re.search(r"\b(CONSIGNEE|BUYER)\b", line, re.IGNORECASE):
            if idx + 1 < len(lines):
                buyer = lines[idx + 1]
            if idx + 2 < len(lines):
                buyer_addr = lines[idx + 2]
            break

    currency = "USD" if "USD" in upper else ("INR" if "INR" in upper else None)
    port_loading = pick(r"PORT\s+OF\s+LOADING\s*[:\-]?\s*([^\n]+)")
    port_discharge = pick(r"PORT\s+OF\s+DISCHARGE\s*[:\-]?\s*([^\n]+)")
    final_destination = pick(r"FINAL\s+DESTINATION\s*[:\-]?\s*([^\n]+)")
    delivery_terms = pick(r"DELIVERY\s+TERMS?\s*[:\-]?\s*([^\n]+)")
    payment_terms = pick(r"PAYMENT\s+TERMS?\s*[:\-]?\s*([^\n]+)")
    freight = pick(r"FREIGHT\s*[:\-]?\s*([^\n]+)")
    net_amount = pick(r"(?:NET\s+AMOUNT|TOTAL\s+AMOUNT)\s*[:\-]?\s*([^\n]+)")
    lead_time = pick(r"(?:LEAD\s+TIME|DELIVERY)\s*[:\-]?\s*([^\n]+)")
    remarks = pick(r"(?:REMARKS?|INSTRUCTIONS?)\s*[:\-]?\s*([^\n]+)")

    lines_out = []
    line_rx = re.compile(
        r"^(?P<desc>.+?)\s+(?P<qty>\d+(?:\.\d+)?)\s+(?P<unit>MT|KGS?|PCS|LTRS?)\s+(?P<rate>\d+(?:,\d{3})*(?:\.\d+)?)\s+(?P<amount>\d+(?:,\d{3})*(?:\.\d+)?)$",
        re.IGNORECASE,
    )
    for idx, line in enumerate(lines):
        m = line_rx.match(re.sub(r"\s{2,}", " ", line))
        if not m:
            continue
        desc = m.group("desc").strip(" -")
        packing_info = None
        label = None
        context = " ".join(lines[max(0, idx - 1): min(len(lines), idx + 2)])
        if re.search(r"\b(pallet|bag|bags|kg)\b", context, re.IGNORECASE):
            packing_info = context
        if re.search(r"satyam\s+bags", context, re.IGNORECASE):
            label = "Satyam Bags"
        lines_out.append(
            {
                "raw_product_description": desc,
                "raw_quantity": float(m.group("qty")),
                "raw_unit": m.group("unit"),
                "raw_rate": float(m.group("rate").replace(",", "")),
                "raw_amount": float(m.group("amount").replace(",", "")),
                "raw_packing_info": packing_info,
                "raw_label_text": label,
            }
        )

    status = STATUS_PENDING if pi_no and lines_out else STATUS_FAILED
    warnings = []
    if not pi_no:
        warnings.append("PI number could not be extracted confidently.")
    if not lines_out:
        warnings.append("No product lines could be extracted confidently.")

    return {
        "pi_no_raw": pi_no,
        "pi_date_raw": pi_date,
        "buyer_raw_name": buyer,
        "buyer_raw_address": buyer_addr,
        "currency_raw": currency,
        "port_of_loading_raw": port_loading,
        "port_of_discharge_raw": port_discharge,
        "final_destination_raw": final_destination,
        "delivery_terms_raw": delivery_terms,
        "payment_terms_raw": payment_terms,
        "freight_raw": freight,
        "net_amount_raw": net_amount,
        "lead_time_raw": lead_time,
        "remarks_raw": remarks,
        "pi_no": pi_no,
        "pi_date": pi_date,
        "currency": currency,
        "delivery_terms": delivery_terms,
        "payment_terms": payment_terms,
        "lead_time": lead_time,
        "remark": remarks,
        "port": port_discharge or port_loading,
        "finished_date_suggestion": _lead_time_to_finished_date(pi_date, lead_time),
        "extraction_status": status,
        "lines": lines_out,
        "warnings": warnings,
    }


def _check_duplicate(cur, pi_no: str | None, buyer_name: str | None, pi_date: str | None) -> int | None:
    if not pi_no or not buyer_name or not pi_date:
        return None
    cur.execute(
        """
        SELECT id
        FROM customer_pi_uploads
        WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          AND approval_status IN (%s, %s)
          AND COALESCE(pi_no, pi_no_raw) = %s
          AND COALESCE(pi_date::text, pi_date_raw) = %s
        ORDER BY id DESC
        LIMIT 1
        """,
        (STATUS_PENDING, STATUS_APPROVED, pi_no, pi_date),
    )
    rows = cur.fetchall() or []
    buyer_key = _norm_key(buyer_name)
    for row in rows:
        cur.execute(
            "SELECT COALESCE(party_name, buyer_raw_name) AS buyer_name FROM customer_pi_uploads WHERE id = %s",
            (row["id"],),
        )
        hdr = cur.fetchone()
        if hdr and _norm_key(hdr.get("buyer_name")) == buyer_key:
            return int(row["id"])
    return None


def create_uploaded_pi(source_file_name: str, source_saved_name: str, extracted_text: str, actor: dict | None, parsed: dict | None = None) -> dict:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        parsed = parsed or extract_structured_data(extracted_text)
        matched_party_id, matched_party_name = _match_party(cur, parsed.get("buyer_raw_name"))
        duplicate_id = _check_duplicate(cur, parsed.get("pi_no"), matched_party_name or parsed.get("buyer_raw_name"), parsed.get("pi_date"))
        cur.execute(
            """
            INSERT INTO customer_pi_uploads (
                company_id,
                source_file_name, source_saved_name, extracted_text,
                pi_no_raw, pi_date_raw, buyer_raw_name, buyer_raw_address,
                buyer_country_raw, buyer_phone_raw, buyer_email_raw, buyer_tax_no_raw, buyer_website_raw,
                currency_raw, port_of_loading_raw, port_of_discharge_raw, final_destination_raw,
                delivery_terms_raw, payment_terms_raw, freight_raw, net_amount_raw,
                lead_time_raw, remarks_raw,
                pi_no, pi_date, party_name, matched_party_name_id, currency, port,
                finished_date_suggestion, finished_date, order_confirm, sign_pi_order_by,
                remark, delivery_terms, payment_terms, lead_time, extraction_status, approval_status,
                duplicate_of_upload_id, uploaded_by_user_id, uploaded_by_username
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )
            RETURNING id
            """,
            (
                actor.get("company_id") if actor else tenancy.get_request_company_id(),
                source_file_name, source_saved_name, extracted_text,
                parsed.get("pi_no_raw"), parsed.get("pi_date_raw"), parsed.get("buyer_raw_name"), parsed.get("buyer_raw_address"),
                parsed.get("buyer_country_raw"), parsed.get("buyer_phone_raw"), parsed.get("buyer_email_raw"),
                parsed.get("buyer_tax_no_raw"), parsed.get("buyer_website_raw"),
                parsed.get("currency_raw"), parsed.get("port_of_loading_raw"), parsed.get("port_of_discharge_raw"), parsed.get("final_destination_raw"),
                parsed.get("delivery_terms_raw"), parsed.get("payment_terms_raw"), parsed.get("freight_raw"), parsed.get("net_amount_raw"),
                parsed.get("lead_time_raw"), parsed.get("remarks_raw"),
                parsed.get("pi_no"), parsed.get("pi_date"), matched_party_name or parsed.get("buyer_raw_name"), matched_party_id, parsed.get("currency"), parsed.get("port"),
                parsed.get("finished_date_suggestion"), parsed.get("finished_date_suggestion"), "Pending", None,
                parsed.get("remark"), parsed.get("delivery_terms"), parsed.get("payment_terms"), parsed.get("lead_time"),
                parsed.get("extraction_status"),
                STATUS_PENDING if parsed.get("extraction_status") != STATUS_FAILED else STATUS_PENDING,
                duplicate_id,
                actor.get("user_id") if actor else None,
                actor.get("username") if actor else None,
            ),
        )
        upload_id = int(cur.fetchone()["id"])
        for idx, line in enumerate(parsed.get("lines") or [], start=1):
            matched_product_id, matched_product_name = _match_product(cur, line.get("raw_product_description"))
            # Finished-product matching can legitimately fail (product not yet
            # in the master). Fall back to the PI's own extracted text so the
            # line still has a name instead of going blank.
            product_name = matched_product_name or line.get("raw_product_description")
            cur.execute(
                """
                INSERT INTO customer_pi_upload_lines (
                    upload_id, line_no, raw_product_description, raw_quantity, raw_unit,
                    raw_rate, raw_amount, raw_packing_info, raw_label_text,
                    product_name, matched_product_id, quantity, unit, rate, amount,
                    packing_info, label
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    upload_id, idx,
                    line.get("raw_product_description"), line.get("raw_quantity"), line.get("raw_unit"),
                    line.get("raw_rate"), line.get("raw_amount"), line.get("raw_packing_info"), line.get("raw_label_text"),
                    product_name, matched_product_id, line.get("raw_quantity"), line.get("raw_unit"),
                    line.get("raw_rate"), line.get("raw_amount"), line.get("raw_packing_info"), line.get("raw_label_text"),
                ),
            )
        _resolve_buyer(cur, upload_id, actor)
        _history(cur, upload_id, "uploaded", actor, source_file_name)
        _history(cur, upload_id, "extraction_completed" if parsed.get("extraction_status") != STATUS_FAILED else "extraction_failed", actor, json.dumps(parsed.get("warnings") or []))
        con.commit()
        return get_upload_detail(upload_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _rows_to_uploads(rows: list[dict]) -> list[dict]:
    uploads = {}
    order = []
    for row in rows:
        uid = row["upload_id"]
        if uid not in uploads:
            uploads[uid] = {
                "id": uid,
                "source_file_name": row.get("source_file_name"),
                "pi_no_raw": row.get("pi_no_raw"),
                "pi_date_raw": row.get("pi_date_raw"),
                "buyer_raw_name": row.get("buyer_raw_name"),
                "buyer_raw_address": row.get("buyer_raw_address"),
                "buyer_country_raw": row.get("buyer_country_raw"),
                "buyer_phone_raw": row.get("buyer_phone_raw"),
                "buyer_email_raw": row.get("buyer_email_raw"),
                "buyer_tax_no_raw": row.get("buyer_tax_no_raw"),
                "buyer_website_raw": row.get("buyer_website_raw"),
                "buyer_id": row.get("buyer_id"),
                "buyer_link_status": row.get("buyer_link_status"),
                "currency_raw": row.get("currency_raw"),
                "port_of_loading_raw": row.get("port_of_loading_raw"),
                "port_of_discharge_raw": row.get("port_of_discharge_raw"),
                "final_destination_raw": row.get("final_destination_raw"),
                "delivery_terms_raw": row.get("delivery_terms_raw"),
                "payment_terms_raw": row.get("payment_terms_raw"),
                "freight_raw": row.get("freight_raw"),
                "net_amount_raw": row.get("net_amount_raw"),
                "lead_time_raw": row.get("lead_time_raw"),
                "remarks_raw": row.get("remarks_raw"),
                "pi_no": row.get("pi_no"),
                "pi_date": _safe(row.get("pi_date")),
                "party_name": row.get("party_name"),
                "matched_party_name_id": row.get("matched_party_name_id"),
                "currency": row.get("currency"),
                "port": row.get("port"),
                "finished_date_suggestion": _safe(row.get("finished_date_suggestion")),
                "finished_date": _safe(row.get("finished_date")),
                "order_confirm": row.get("order_confirm"),
                "sign_pi_order_by": row.get("sign_pi_order_by"),
                "remark": row.get("remark"),
                "delivery_terms": row.get("delivery_terms"),
                "payment_terms": row.get("payment_terms"),
                "lead_time": row.get("lead_time"),
                "extraction_status": row.get("extraction_status"),
                "approval_status": row.get("approval_status"),
                "duplicate_of_upload_id": row.get("duplicate_of_upload_id"),
                "uploaded_by_user_id": row.get("uploaded_by_user_id"),
                "uploaded_by_username": row.get("uploaded_by_username"),
                "uploaded_at": _safe(row.get("uploaded_at")),
                "approved_by_user_id": row.get("approved_by_user_id"),
                "approved_by_username": row.get("approved_by_username"),
                "approved_at": _safe(row.get("approved_at")),
                "resulting_order_sheet_id": row.get("resulting_order_sheet_id"),
                "lines": [],
            }
            order.append(uid)
        if row.get("line_id") is not None:
            uploads[uid]["lines"].append(
                {
                    "id": row.get("line_id"),
                    "line_no": row.get("line_no"),
                    "raw_product_description": row.get("raw_product_description"),
                    "raw_quantity": row.get("raw_quantity"),
                    "raw_unit": row.get("raw_unit"),
                    "raw_rate": row.get("raw_rate"),
                    "raw_amount": row.get("raw_amount"),
                    "raw_packing_info": row.get("raw_packing_info"),
                    "raw_label_text": row.get("raw_label_text"),
                    "product_name": row.get("product_name"),
                    "matched_product_id": row.get("matched_product_id"),
                    "quantity": row.get("quantity"),
                    "unit": row.get("unit"),
                    "rate": row.get("rate"),
                    "amount": row.get("amount"),
                    "packing_info": row.get("packing_info"),
                    "packing_type": row.get("packing_type"),
                    "label": row.get("label"),
                }
            )
    return [uploads[uid] for uid in order]


def list_uploads() -> list[dict]:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT h.id AS upload_id, h.*, l.id AS line_id, l.line_no, l.raw_product_description,
                   l.raw_quantity, l.raw_unit, l.raw_rate, l.raw_amount, l.raw_packing_info,
                   l.raw_label_text, l.product_name, l.matched_product_id, l.quantity, l.unit,
                   l.rate, l.amount, l.packing_info, l.packing_type, l.label
            FROM customer_pi_uploads h
            LEFT JOIN customer_pi_upload_lines l ON l.upload_id = h.id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            ORDER BY h.created_at DESC, h.id DESC, l.line_no ASC, l.id ASC
            """
        )
        return _rows_to_uploads(cur.fetchall() or [])
    finally:
        con.close()


def get_upload_detail(upload_id: int) -> dict | None:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT h.id AS upload_id, h.*, l.id AS line_id, l.line_no, l.raw_product_description,
                   l.raw_quantity, l.raw_unit, l.raw_rate, l.raw_amount, l.raw_packing_info,
                   l.raw_label_text, l.product_name, l.matched_product_id, l.quantity, l.unit,
                   l.rate, l.amount, l.packing_info, l.packing_type, l.label
            FROM customer_pi_uploads h
            LEFT JOIN customer_pi_upload_lines l ON l.upload_id = h.id
            WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND h.id = %s
            ORDER BY l.line_no ASC, l.id ASC
            """,
            (upload_id,),
        )
        rows = cur.fetchall() or []
        data = _rows_to_uploads(rows)
        return data[0] if data else None
    finally:
        con.close()


def update_upload(upload_id: int, data: dict, actor: dict | None) -> dict:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT id, approval_status FROM customer_pi_uploads WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT",
            (upload_id,),
        )
        existing = cur.fetchone()
        if not existing:
            raise ValueError("Uploaded PI not found")
        if str(existing.get("approval_status") or STATUS_PENDING).strip().lower() == STATUS_APPROVED:
            raise ValueError("Approved uploaded PI cannot be edited")
        matched_party_id = data.get("matched_party_name_id")
        party_name = data.get("party_name")
        if not matched_party_id and party_name:
            matched_party_id, party_name_match = _match_party(cur, party_name)
            if party_name_match:
                party_name = party_name_match
        cur.execute(
            """
            UPDATE customer_pi_uploads
            SET pi_no=%s, pi_date=%s, party_name=%s, matched_party_name_id=%s, currency=%s,
                port=%s, finished_date_suggestion=%s, finished_date=%s, order_confirm=%s,
                sign_pi_order_by=%s, remark=%s, delivery_terms=%s, payment_terms=%s,
                lead_time=%s, updated_at=NOW()
            WHERE id=%s
            """,
            (
                data.get("pi_no"), data.get("pi_date"), party_name, matched_party_id,
                data.get("currency"), data.get("port"), data.get("finished_date_suggestion"), data.get("finished_date"),
                data.get("order_confirm"), data.get("sign_pi_order_by"), data.get("remark"), data.get("delivery_terms"),
                data.get("payment_terms"), data.get("lead_time"), upload_id,
            ),
        )
        # Update lines in place rather than DELETE-then-reinsert.
        #
        # These ids are referenced downstream as stable identity — export entries
        # record the exact PI line they dispatch against (export_entries.pi_line_id),
        # and production_pi_details/production_sheet stamp source_pi_upload_line_id
        # at approval. Recreating the rows on every draft edit reassigned every id
        # and silently turned those references into dangling pointers.
        #
        # Incoming lines are positional (the client sends an ordered array and no
        # ids), so position is the match key: slot N updates the existing row at
        # line_no N, extra slots insert, and removed trailing slots delete.
        cur.execute(
            "SELECT id FROM customer_pi_upload_lines WHERE upload_id=%s ORDER BY line_no ASC NULLS LAST, id ASC",
            (upload_id,),
        )
        existing_line_ids = [int(r["id"]) for r in (cur.fetchall() or [])]
        incoming = data.get("lines") or []

        for idx, line in enumerate(incoming, start=1):
            matched_product_id = line.get("matched_product_id")
            product_name = line.get("product_name")
            if not matched_product_id and product_name:
                matched_product_id, product_name_match = _match_product(cur, product_name)
                if product_name_match:
                    product_name = product_name_match
            values = (
                line.get("raw_product_description"), line.get("raw_quantity"), line.get("raw_unit"),
                line.get("raw_rate"), line.get("raw_amount"), line.get("raw_packing_info"), line.get("raw_label_text"),
                product_name, matched_product_id, line.get("quantity"), line.get("unit"),
                line.get("rate"), line.get("amount"), line.get("packing_info"), line.get("packing_type"), line.get("label"),
            )
            if idx <= len(existing_line_ids):
                cur.execute(
                    """
                    UPDATE customer_pi_upload_lines SET
                        line_no=%s, raw_product_description=%s, raw_quantity=%s, raw_unit=%s,
                        raw_rate=%s, raw_amount=%s, raw_packing_info=%s, raw_label_text=%s,
                        product_name=%s, matched_product_id=%s, quantity=%s, unit=%s,
                        rate=%s, amount=%s, packing_info=%s, packing_type=%s, label=%s,
                        updated_at=NOW()
                    WHERE id=%s
                    """,
                    (idx,) + values + (existing_line_ids[idx - 1],),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO customer_pi_upload_lines (
                        upload_id, line_no, raw_product_description, raw_quantity, raw_unit,
                        raw_rate, raw_amount, raw_packing_info, raw_label_text,
                        product_name, matched_product_id, quantity, unit, rate, amount,
                        packing_info, packing_type, label
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (upload_id, idx) + values,
                )

        stale_ids = existing_line_ids[len(incoming):]
        if stale_ids:
            cur.execute(
                "DELETE FROM customer_pi_upload_lines WHERE upload_id=%s AND id = ANY(%s)",
                (upload_id, stale_ids),
            )
        # A saved draft is a reviewed draft, so this is the second point at
        # which the buyer master is allowed to learn from the document.
        _resolve_buyer(cur, upload_id, actor)
        _history(cur, upload_id, "edited", actor)
        con.commit()
        return get_upload_detail(upload_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def confirm_order_tx(cur, upload_id: int, actor: dict | None) -> None:
    """
    Set order_confirm to the system's confirmed value on the caller's open
    cursor. Does not commit.

    Runs in the same transaction as the approval it unblocks, so an owner's
    "confirm order and approve" action cannot leave the order half-confirmed
    if approval itself later fails. A no-op (no history entry) if the PI is
    already confirmed.
    """
    cur.execute(
        """
        UPDATE customer_pi_uploads
        SET order_confirm=%s, updated_at=NOW()
        WHERE id=%s
          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
          AND COALESCE(order_confirm, '') != %s
        """,
        (ORDER_CONFIRM_VALUE, upload_id, ORDER_CONFIRM_VALUE),
    )
    if cur.rowcount:
        _history(cur, upload_id, "order_confirmed", actor)


def mark_approved_tx(cur, upload_id: int, actor: dict | None, resulting_order_sheet_id: int) -> None:
    """
    Mark a PI approved on the caller's open cursor. Does not commit.

    Used so PI approval, the Buyer Master link, and the Order Sheet inserts it
    produces all land in one transaction — approval cannot end up committed
    while the buyer link (or vice versa) is rolled back.
    """
    cur.execute(
        """
        UPDATE customer_pi_uploads
        SET approval_status=%s, approved_by_user_id=%s, approved_by_username=%s,
            approved_at=NOW(), resulting_order_sheet_id=%s, updated_at=NOW()
        WHERE id=%s
          AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
        """,
        (
            STATUS_APPROVED,
            actor.get("user_id") if actor else None,
            actor.get("username") if actor else None,
            resulting_order_sheet_id,
            upload_id,
        ),
    )
    _history(cur, upload_id, "approved", actor, str(resulting_order_sheet_id))


def mark_approved(upload_id: int, actor: dict | None, resulting_order_sheet_id: int) -> dict:
    """Standalone version of mark_approved_tx for callers outside a shared transaction."""
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        mark_approved_tx(cur, upload_id, actor, resulting_order_sheet_id)
        con.commit()
        return get_upload_detail(upload_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def reject_upload(upload_id: int, actor: dict | None, reason: str | None = None) -> dict:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, approval_status
            FROM customer_pi_uploads
            WHERE id = %s
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            FOR UPDATE
            """,
            (upload_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Uploaded PI not found")
        current = str(row.get("approval_status") or STATUS_PENDING).strip().lower()
        if current == STATUS_APPROVED:
            raise ValueError("Approved uploaded PI cannot be rejected")
        if current != STATUS_REJECTED:
            cur.execute(
                """
                UPDATE customer_pi_uploads
                SET approval_status=%s, approved_by_user_id=NULL, approved_by_username=NULL,
                    approved_at=NULL, updated_at=NOW()
                WHERE id=%s
                """,
                (STATUS_REJECTED, upload_id),
            )
            # Export entries may be raised before approval — the container does
            # not wait for the sign-off — so rejecting the PI has to take them
            # back out. Same transaction: dispatch rows hanging off a rejected
            # PI would count towards its dispatched totals forever.
            import export_entries
            dropped = export_entries.delete_for_pi(cur, upload_id)
            if dropped:
                _history(cur, upload_id, "export_entries_removed", actor,
                         f"{dropped} export entr{'y' if dropped == 1 else 'ies'} removed on rejection")
            _history(cur, upload_id, "rejected", actor, reason)
        con.commit()
        return get_upload_detail(upload_id)
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_upload(upload_id: int, actor: dict | None = None) -> dict:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, approval_status, source_saved_name, source_file_name
            FROM customer_pi_uploads
            WHERE id = %s
              AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            FOR UPDATE
            """,
            (upload_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Uploaded PI not found")
        current = str(row.get("approval_status") or STATUS_PENDING).strip().lower()
        # An approved PI is normally undeletable — approving it is what puts the
        # order into the Order Sheet, so removing the upload afterwards is not a
        # correction, it is a reversal. The owner is the role that signs the
        # approval off, so the owner is the role that may undo it.
        #
        # The Order Sheet row this PI produced is deliberately NOT removed. It is
        # a separate confirmed order that production may already be working
        # against; unpicking it as a side effect of deleting a PDF upload would
        # be far more destructive than the request. The frontend says so before
        # asking for confirmation.
        is_owner = str((actor or {}).get("role") or "").strip().lower() == "owner"
        if current == STATUS_APPROVED and not is_owner:
            raise ValueError(
                "Approved uploaded PI cannot be deleted. Ask an owner if it has to be removed."
            )
        _history(cur, upload_id, "deleted", actor, row.get("source_file_name"))
        # export_entries.pi_upload_id is ON DELETE SET NULL, so without this the
        # dispatch rows would survive the PI as orphans no one can trace back.
        # Same reasoning as reject_upload: entries can exist before approval.
        import export_entries
        export_entries.delete_for_pi(cur, upload_id)
        audit.capture(cur, "customer_pi_uploads", upload_id)
        cur.execute("DELETE FROM customer_pi_uploads WHERE id = %s", (upload_id,))
        con.commit()
        return {
            "id": int(upload_id),
            "source_saved_name": row.get("source_saved_name"),
            "source_file_name": row.get("source_file_name"),
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def get_history(upload_id: int) -> list[dict]:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, upload_id, event_type, actor_user_id, actor_username, notes, created_at
            FROM customer_pi_upload_history
            WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
              AND upload_id = %s
            ORDER BY created_at DESC, id DESC
            """,
            (upload_id,),
        )
        return [{k: _safe(v) for k, v in dict(r).items()} for r in (cur.fetchall() or [])]
    finally:
        con.close()


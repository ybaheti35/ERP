"""
CRM — RAI product management.

Two sheets, reached from the Group Owner Portal via the CRM home page:

    rai_approved_products     the approved RAI product list, with TDS / MSDS
    rai_product_development   development requests and their status

Scoping follows the project's single existing mechanism rather than a new one:
company_id on every row, TENANT_PRED on every read, and ensure_table_isolation()
per table because ensure_tenant_schema() short-circuits on an already-migrated
database and would otherwise leave these without the trigger. There is no
separate "group" tenant in this system — the Satyam tenant IS the group — so
group-level access is the ordinary company scope, not a second access model.

TDS and MSDS reuse the existing document convention: the same UPLOADS_DIR, the
same multipart reader and the same authenticated byte-serving route shape the
PI / Buyer PO / Final Invoice attachments already use. A link may be stored
instead for documents that live elsewhere. No new storage architecture.

Numbers are NUMERIC, never float, and are serialised to JSON as strings so a
quantity comes back exactly as it was entered.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import audit
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Extensible on purpose: adding a value here and to the frontend option list is
# the whole change if the business needs more than these three.
FDA_VALUES = ("YES", "NO", "NA")
FDA_LABELS = {"YES": "Yes", "NO": "No", "NA": "N/A"}

DOC_KINDS = ("tds", "msds")

_MAX_TEXT = 500
_MAX_LONG = 4000


def _get_conn():
    return tenancy.get_conn()


def _company_id() -> int:
    return tenancy.require_tenant_company_id()


# ─────────────────────────────────────────────────────────────────────────────
# Validation. Raises ValueError -> api_server renders a 400 with the message.
# ─────────────────────────────────────────────────────────────────────────────

def _text(value, field: str, *, max_len: int = _MAX_TEXT, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            raise ValueError(f"{field} is required.")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise ValueError(f"{field} is required.")
        return None
    if len(text) > max_len:
        raise ValueError(f"{field} must be {max_len} characters or fewer.")
    return text


def _date(value, field: str) -> Optional[_dt.date]:
    if value in (None, ""):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    try:
        return _dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format.")


def _decimal(value, field: str, *, places: int) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    if isinstance(value, float):
        value = repr(value)
    try:
        parsed = Decimal(str(value).strip().replace(",", "").replace("%", ""))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a number.")
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite number.")
    parsed = parsed.quantize(Decimal(1).scaleb(-places))
    if len(parsed.as_tuple().digits) > 18:
        raise ValueError(f"{field} is too large.")
    return parsed


def _fda(value, field: str = "FDA") -> Optional[str]:
    if value in (None, ""):
        return None
    text = str(value).strip().upper().replace("/", "").replace(".", "")
    if text in ("NA", "N A"):
        text = "NA"
    if text not in FDA_VALUES:
        raise ValueError(f"{field} must be one of: Yes, No, N/A.")
    return text


# Sentinel for "rows with no buyer yet" — rows that predate buyer scoping.
# They stay reachable and reassignable rather than vanishing from the UI.
UNASSIGNED = "unassigned"


def _buyer_id(value, *, required: bool = True) -> Optional[int]:
    """
    A Buyer Master id, checked against the master rather than trusted.

    The buyer list is not duplicated here: export_buyers owns it, and an id
    that does not resolve there is rejected, so a product can never be filed
    under a buyer that does not exist.
    """
    import export_buyers

    if value in (None, "", "null"):
        if required:
            raise ValueError("Select a buyer before saving.")
        return None
    try:
        buyer_key = int(value)
    except (TypeError, ValueError):
        raise ValueError("Buyer must be a valid selection from the Buyer Master.")
    if not export_buyers.get_buyer(buyer_key):
        raise ValueError("That buyer is not on the Buyer Master.")
    return buyer_key


def _buyer_filter(buyer_id) -> tuple[Optional[str], list]:
    """
    Turn a requested buyer scope into a WHERE fragment.

    None            -> no filter (every buyer)
    UNASSIGNED      -> rows not yet linked to a buyer
    an id           -> that buyer, validated against the master
    """
    if buyer_id in (None, ""):
        return None, []
    if str(buyer_id).strip().lower() == UNASSIGNED:
        return "buyer_id IS NULL", []
    return "buyer_id = %s", [_buyer_id(buyer_id)]


def _serialise(value: Any):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _row(record) -> dict:
    return {k: _serialise(v) for k, v in dict(record).items()}


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

_TABLES = ("rai_approved_products", "rai_product_development")


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS rai_approved_products (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                product_code_rai TEXT,
                product_detail TEXT,
                satyam_code TEXT,
                remark TEXT,
                -- Text for now. No formulation structure or calculation is
                -- inferred; the sheet holds free text.
                formulation TEXT,
                -- Either an uploaded PDF (original + on-disk name, same
                -- convention as the PI/PO/invoice attachments) or a link to a
                -- document that lives elsewhere.
                tds_file_name TEXT,
                tds_saved_name TEXT,
                tds_link TEXT,
                msds_file_name TEXT,
                msds_saved_name TEXT,
                msds_link TEXT,
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS rai_product_development (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                entry_date DATE,
                -- Text, not numeric: a CMR reference may carry letters,
                -- slashes or a prefix even if today's values look numeric.
                rai_cmr_no TEXT,
                colour TEXT,
                application TEXT,
                base_resin_required_mb TEXT,
                heat_stability_c NUMERIC(10,2),
                light_fastness TEXT,
                fda TEXT,
                sample_quantity_kg NUMERIC(16,3),
                polymer_to_be_used TEXT,
                -- Text, not a flag: the column carries descriptive matching
                -- instructions, not just yes/no.
                matching_to_be_done TEXT,
                ldr_percent NUMERIC(9,4),
                additional_remarks TEXT,
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            # Both sheets are per-buyer. The tables keep their original names —
            # renaming them would be churn with no gain — but nothing in them is
            # RAI-specific any more; RAI is simply one buyer among several.
            #
            # No FK to export_buyers: deactivating or removing a buyer must not
            # cascade away their product history. The id is validated on write
            # instead (see _buyer_id), so it can only ever point at a real buyer.
            "ALTER TABLE rai_approved_products ADD COLUMN IF NOT EXISTS buyer_id BIGINT",
            "ALTER TABLE rai_product_development ADD COLUMN IF NOT EXISTS buyer_id BIGINT",
            "CREATE INDEX IF NOT EXISTS idx_rai_products_company "
            "ON rai_approved_products(company_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_rai_development_date "
            "ON rai_product_development(company_id, entry_date DESC)",
            "CREATE INDEX IF NOT EXISTS idx_rai_products_buyer "
            "ON rai_approved_products(company_id, buyer_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_rai_development_buyer "
            "ON rai_product_development(company_id, buyer_id, entry_date DESC)",
        ):
            cur.execute(ddl)

        for table in _TABLES:
            tenancy.ensure_table_isolation(cur, table)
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
# RAI Approved Products
# ─────────────────────────────────────────────────────────────────────────────

_PRODUCT_COLS = ("id, buyer_id, product_code_rai, product_detail, satyam_code, remark, formulation, "
                 "tds_file_name, tds_saved_name, tds_link, "
                 "msds_file_name, msds_saved_name, msds_link, "
                 "created_by_username, updated_by_username, updated_at")

_PRODUCT_SEARCH = ("product_code_rai", "product_detail", "satyam_code", "remark", "formulation")


def list_products(search: Optional[str] = None, buyer_id=None) -> list[dict]:
    """
    One buyer's approved product list in creation order — that order IS the
    S. No., so the serial is derived from position rather than stored and kept
    in step. Position is per buyer, so each buyer's list starts at 1.

    buyer_id of None returns every buyer's rows; that is used by callers that
    genuinely want the whole sheet, not by the buyer-scoped pages.
    """
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []
    term = (search or "").strip()
    if term:
        where.append("(" + " OR ".join(
            f"COALESCE({c}, '') ILIKE %s" for c in _PRODUCT_SEARCH) + ")")
        params.extend([f"%{term}%"] * len(_PRODUCT_SEARCH))
    clause, clause_params = _buyer_filter(buyer_id)
    if clause:
        where.append(clause)
        params.extend(clause_params)

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_PRODUCT_COLS} FROM rai_approved_products "
            f"WHERE {' AND '.join(where)} ORDER BY id ASC",
            params,
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def get_product(product_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_PRODUCT_COLS} FROM rai_approved_products "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (product_id,),
        )
        found = cur.fetchone()
        return _row(found) if found else None
    finally:
        con.close()


def _clean_product(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return {
        "buyer_id": _buyer_id(payload.get("buyer_id")),
        "product_code_rai": _text(payload.get("product_code_rai"), "Buyer Product Code", max_len=200),
        "product_detail": _text(payload.get("product_detail"), "Product Detail", max_len=_MAX_LONG),
        "satyam_code": _text(payload.get("satyam_code"), "Satyam Code", max_len=200),
        "remark": _text(payload.get("remark"), "Remark", max_len=_MAX_LONG),
        "formulation": _text(payload.get("formulation"), "Formulation", max_len=_MAX_LONG),
        # Uploaded files are set by the upload route, never by this body.
        "tds_link": _text(payload.get("tds_link"), "TDS link", max_len=1000),
        "msds_link": _text(payload.get("msds_link"), "MSDS link", max_len=1000),
    }


def create_product(payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_product(payload)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            INSERT INTO rai_approved_products
                (company_id, buyer_id, product_code_rai, product_detail, satyam_code, remark,
                 formulation, tds_link, msds_link, created_by_username, updated_by_username)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            # company_id explicitly rather than via the BEFORE INSERT trigger: a
            # row that lands NULL saves fine and is then invisible to every
            # tenant-scoped read.
            (_company_id(), values["buyer_id"],
             values["product_code_rai"], values["product_detail"],
             values["satyam_code"], values["remark"], values["formulation"],
             values["tds_link"], values["msds_link"],
             (actor or {}).get("username"), (actor or {}).get("username")),
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_product(new_id)


def update_product(product_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_product(payload)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            UPDATE rai_approved_products
               SET buyer_id=%s, product_code_rai=%s, product_detail=%s, satyam_code=%s, remark=%s,
                   formulation=%s, tds_link=%s, msds_link=%s,
                   updated_by_username=%s, updated_at=NOW()
             WHERE id=%s AND {_TENANT_PRED}
            """,
            (values["buyer_id"],
             values["product_code_rai"], values["product_detail"], values["satyam_code"],
             values["remark"], values["formulation"], values["tds_link"], values["msds_link"],
             (actor or {}).get("username"), product_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Product not found.")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_product(product_id)


def set_product_document(product_id: int, kind: str, original_name: str,
                         saved_name: str, actor: Optional[dict]) -> dict:
    """
    Attach an uploaded TDS or MSDS. Replacing simply overwrites the pointer —
    the previous file is left on disk rather than deleted, matching how the
    order-bundle attachments treat a replaced document.
    """
    ensure_schema()
    if kind not in DOC_KINDS:
        raise ValueError(f"Document kind must be one of: {', '.join(DOC_KINDS)}.")
    con = _get_conn()
    cur = con.cursor()
    try:
        # Column names come from DOC_KINDS, never from request text.
        cur.execute(
            f"""
            UPDATE rai_approved_products
               SET {kind}_file_name=%s, {kind}_saved_name=%s,
                   updated_by_username=%s, updated_at=NOW()
             WHERE id=%s AND {_TENANT_PRED}
            """,
            (original_name, saved_name, (actor or {}).get("username"), product_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Product not found.")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_product(product_id)


def delete_product(product_id: int) -> bool:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        audit.capture(cur, "rai_approved_products", product_id, module="crm")
        cur.execute(
            f"DELETE FROM rai_approved_products WHERE id = %s AND {_TENANT_PRED}",
            (product_id,),
        )
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# RAI Product Development and Status
# ─────────────────────────────────────────────────────────────────────────────

_DEV_COLS = ("id, buyer_id, entry_date, rai_cmr_no, colour, application, base_resin_required_mb, "
             "heat_stability_c, light_fastness, fda, sample_quantity_kg, "
             "polymer_to_be_used, matching_to_be_done, ldr_percent, additional_remarks, "
             "created_by_username, updated_by_username, updated_at")

_DEV_SEARCH = ("rai_cmr_no", "colour", "application", "base_resin_required_mb",
               "polymer_to_be_used", "matching_to_be_done", "additional_remarks",
               "light_fastness")


def list_development(search: Optional[str] = None, date_from=None, date_to=None,
                     buyer_id=None) -> list[dict]:
    """One buyer's development entries, newest first, optionally within a date
    range. buyer_id of None returns every buyer's rows."""
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []
    term = (search or "").strip()
    if term:
        where.append("(" + " OR ".join(
            f"COALESCE({c}, '') ILIKE %s" for c in _DEV_SEARCH) + ")")
        params.extend([f"%{term}%"] * len(_DEV_SEARCH))
    clause, clause_params = _buyer_filter(buyer_id)
    if clause:
        where.append(clause)
        params.extend(clause_params)
    if date_from:
        where.append("entry_date >= %s")
        params.append(_date(date_from, "From date"))
    if date_to:
        where.append("entry_date <= %s")
        params.append(_date(date_to, "To date"))

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_DEV_COLS} FROM rai_product_development "
            f"WHERE {' AND '.join(where)} "
            # Undated rows last rather than masquerading as the newest.
            f"ORDER BY entry_date DESC NULLS LAST, id DESC",
            params,
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def get_development(entry_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_DEV_COLS} FROM rai_product_development "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (entry_id,),
        )
        found = cur.fetchone()
        return _row(found) if found else None
    finally:
        con.close()


def _clean_development(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return {
        "buyer_id": _buyer_id(payload.get("buyer_id")),
        "entry_date": _date(payload.get("entry_date"), "Date"),
        "rai_cmr_no": _text(payload.get("rai_cmr_no"), "CMR No.", max_len=200),
        "colour": _text(payload.get("colour"), "Colour", max_len=300),
        "application": _text(payload.get("application"), "Application", max_len=_MAX_LONG),
        "base_resin_required_mb": _text(payload.get("base_resin_required_mb"),
                                        "Base Resin Required in MB", max_len=_MAX_LONG),
        "heat_stability_c": _decimal(payload.get("heat_stability_c"), "Heat Stability (°C)", places=2),
        "light_fastness": _text(payload.get("light_fastness"), "Light Fastness", max_len=300),
        "fda": _fda(payload.get("fda")),
        "sample_quantity_kg": _decimal(payload.get("sample_quantity_kg"),
                                       "Quantity of Sample Requirement (KG)", places=3),
        "polymer_to_be_used": _text(payload.get("polymer_to_be_used"), "Polymer to be Used", max_len=_MAX_LONG),
        "matching_to_be_done": _text(payload.get("matching_to_be_done"), "Matching to be Done", max_len=_MAX_LONG),
        # Stored as the bare number; the "%" is display only.
        "ldr_percent": _decimal(payload.get("ldr_percent"), "LDR %", places=4),
        "additional_remarks": _text(payload.get("additional_remarks"), "Additional Remarks", max_len=_MAX_LONG),
    }


_DEV_FIELDS = ("buyer_id", "entry_date", "rai_cmr_no", "colour", "application", "base_resin_required_mb",
               "heat_stability_c", "light_fastness", "fda", "sample_quantity_kg",
               "polymer_to_be_used", "matching_to_be_done", "ldr_percent", "additional_remarks")


def create_development(payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_development(payload)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            INSERT INTO rai_product_development
                (company_id, {', '.join(_DEV_FIELDS)},
                 created_by_username, updated_by_username)
            VALUES ({', '.join(['%s'] * (len(_DEV_FIELDS) + 3))})
            RETURNING id
            """,
            [_company_id()] + [values[f] for f in _DEV_FIELDS]
            + [(actor or {}).get("username"), (actor or {}).get("username")],
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_development(new_id)


def update_development(entry_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_development(payload)
    assignments = ", ".join(f"{f} = %s" for f in _DEV_FIELDS)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            UPDATE rai_product_development
               SET {assignments}, updated_by_username = %s, updated_at = NOW()
             WHERE id = %s AND {_TENANT_PRED}
            """,
            [values[f] for f in _DEV_FIELDS] + [(actor or {}).get("username"), entry_id],
        )
        if cur.rowcount == 0:
            raise ValueError("Development entry not found.")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_development(entry_id)


def delete_development(entry_id: int) -> bool:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        audit.capture(cur, "rai_product_development", entry_id, module="crm")
        cur.execute(
            f"DELETE FROM rai_product_development WHERE id = %s AND {_TENANT_PRED}",
            (entry_id,),
        )
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def unassigned_count(table: str) -> int:
    """
    How many rows predate buyer scoping and are still unfiled.

    Reported alongside every buyer-scoped list so those rows cannot quietly
    disappear behind a filter — the page links to them and they can be
    reassigned from the edit form.
    """
    if table not in _TABLES:
        raise ValueError("Unknown CRM table.")
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        # `table` is checked against the module's own tuple immediately above,
        # so it is a literal from a fixed set, never caller text.
        cur.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE buyer_id IS NULL AND {_TENANT_PRED}"
        )
        return int((cur.fetchone() or {}).get("n") or 0)
    finally:
        con.close()


def options() -> dict:
    """Vocabularies the forms render, so the UI and validation cannot drift."""
    return {
        "fda": [{"value": v, "label": FDA_LABELS[v]} for v in FDA_VALUES],
        # The buyer list every CRM page selects from — one source, the Buyer
        # Master, so the CRM cannot drift from the export module's idea of who
        # the buyers are.
        "buyers": tracking_buyers(),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Tracking — the buyer-facing view
#
# One buyer, three things they care about: what of theirs is approved, what is
# still in development, and what is on the water right now. Nothing here is a
# new store; it composes the two CRM sheets with the export tracker's own rows
# so there is exactly one copy of every fact.
#
# The buyer selector is a development stand-in. There is no buyer login in this
# system yet, so today an internal user picks the buyer; when buyer accounts
# exist, buyer_id comes from the session instead and nothing below changes.
# ─────────────────────────────────────────────────────────────────────────────

def tracking_buyers() -> list[dict]:
    """Approved buyers, from the Buyer Master — the same list the export
    module's Party Name dropdown reads, not a second copy."""
    import export_buyers

    return export_buyers.list_active_buyers_for_export()


def tracking(buyer_id) -> dict:
    """
    Everything one buyer may see: their shipments, plus the RAI product sheets.

    All three sections are scoped to the buyer: shipments through the buyer's
    PIs, and the two product sheets through their own buyer_id.
    """
    ensure_schema()
    import export_buyers
    import export_entries

    try:
        buyer_key = int(buyer_id)
    except (TypeError, ValueError):
        raise ValueError("A buyer must be selected.")

    buyer = export_buyers.get_buyer(buyer_key)
    if not buyer:
        raise ValueError("That buyer is not on the Buyer Master.")

    return {
        "buyer": {
            "id": buyer.get("id"),
            "buyer_name": buyer.get("buyer_name"),
            "country": buyer.get("country"),
        },
        "shipments": export_entries.entries_for_buyer(buyer_key),
        "approved_products": list_products(buyer_id=buyer_key),
        "development": list_development(buyer_id=buyer_key),
    }

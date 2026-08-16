"""
Advance License Master, and the export quantity drawn against each licence.

A licence authorises a quantity of a commodity to be imported and a quantity to
be exported. Every export dispatch recorded against a licence eats into its
export allowance, so the balance is not a number anyone maintains by hand — it
is derived, at read time, by summing the export entries that point at the
licence. That way the balance cannot drift from the shipments it describes, and
deleting a dispatch gives its quantity straight back.

Only the EXPORT side is drawn down today. The import allowance is recorded
because it is on the licence, but nothing in this ERP consumes it yet, so it is
reported as "not tracked" rather than as a fabricated zero.

Units. export_entries.dispatch_qty is in KG, while a licence is commonly issued
in MT. Storing the licence figure raw and subtracting KG from it would be wrong
by a factor of a thousand, silently. So a licence carries its own unit and every
comparison happens in KG.

Scoping follows the project's single mechanism: company_id on every row,
TENANT_PRED on every read, and ensure_table_isolation() because
ensure_tenant_schema() short-circuits on an already-migrated database.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import audit
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Units a licence may be issued in, and what one of them is worth in KG.
# export_entries works in KG, so KG is the settlement unit.
QTY_UNITS = ("KG", "MT")
_UNIT_IN_KG = {"KG": Decimal("1"), "MT": Decimal("1000")}

_MAX_TEXT = 200
_MAX_GRADES = 200


def _get_conn():
    return tenancy.get_conn()


def _company_id() -> int:
    return tenancy.require_tenant_company_id()


# ─────────────────────────────────────────────────────────────────────────────
# Validation. ValueError -> api_server renders a 400 carrying the message.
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


def _decimal(value, field: str, *, places: int = 3) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    if isinstance(value, float):
        value = repr(value)
    try:
        parsed = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a number.")
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite number.")
    if parsed < 0:
        raise ValueError(f"{field} cannot be negative.")
    parsed = parsed.quantize(Decimal(1).scaleb(-places))
    if len(parsed.as_tuple().digits) > 18:
        raise ValueError(f"{field} is too large.")
    return parsed


def _unit(value, field: str = "Quantity Unit") -> str:
    text = str(value or "KG").strip().upper()
    if text in ("MTS", "TON", "TONS", "TONNE", "TONNES", "T"):
        text = "MT"
    if text in ("KGS", "KILOGRAM", "KILOGRAMS"):
        text = "KG"
    if text not in QTY_UNITS:
        raise ValueError(f"{field} must be one of: {', '.join(QTY_UNITS)}.")
    return text


def _grades(value, field: str) -> list[str]:
    """
    A commodity list is several grades, not one. Accepts a list or a
    comma-separated string; blanks and duplicates are dropped, order kept.
    """
    if value in (None, ""):
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    out: list[str] = []
    seen = set()
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > _MAX_TEXT:
            raise ValueError(f"{field} entries must be {_MAX_TEXT} characters or fewer.")
        key = text.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    if len(out) > _MAX_GRADES:
        raise ValueError(f"{field} cannot hold more than {_MAX_GRADES} grades.")
    return out


def _serialise(value: Any):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _row(record) -> dict:
    return {k: _serialise(v) for k, v in dict(record).items()}


def _to_kg(qty, unit) -> Optional[Decimal]:
    """A licence quantity in KG, the unit export_entries settles in."""
    if qty in (None, ""):
        return None
    return Decimal(str(qty)) * _UNIT_IN_KG[_unit(unit)]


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
            CREATE TABLE IF NOT EXISTS advance_licenses (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                license_no TEXT NOT NULL,
                date_of_issue DATE,
                validity DATE,
                -- Separate from `validity` rather than overwriting it: an
                -- extension is a distinct fact, and the original expiry still
                -- matters when reading old shipments.
                validity_extended DATE,
                -- Several grades per side, so an array rather than one text
                -- field with commas in it that every reader has to re-split.
                commodity_import TEXT[] NOT NULL DEFAULT '{}',
                commodity_export TEXT[] NOT NULL DEFAULT '{}',
                hsn TEXT,
                qty_import NUMERIC(18,3),
                qty_export NUMERIC(18,3),
                -- The licence's own unit. Everything is converted to KG before
                -- it meets export_entries.dispatch_qty, which is always KG.
                qty_unit TEXT NOT NULL DEFAULT 'KG',
                remarks TEXT,
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_advance_licenses_company "
            "ON advance_licenses(company_id, license_no)",
            # One licence number per tenant: two rows for the same licence
            # would each show a full remaining balance for the same allowance.
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_advance_licenses_no "
            "ON advance_licenses(company_id, UPPER(license_no))",
            # The link from a dispatch to the licence it draws on. Kept on
            # export_entries because that is where the quantity lives; the
            # existing free-text advance_lic stays as the printed number.
            "ALTER TABLE export_entries ADD COLUMN IF NOT EXISTS advance_license_id BIGINT",
            "CREATE INDEX IF NOT EXISTS idx_export_entries_advance_license "
            "ON export_entries(advance_license_id)",
        ):
            cur.execute(ddl)
        tenancy.ensure_table_isolation(cur, "advance_licenses")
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
# Reads
# ─────────────────────────────────────────────────────────────────────────────

_COLS = ("id, license_no, date_of_issue, validity, validity_extended, "
         "commodity_import, commodity_export, hsn, qty_import, qty_export, "
         "qty_unit, remarks, created_by_username, updated_by_username, updated_at")

_SEARCH = ("license_no", "hsn", "remarks")


def _used_export_kg(cur, license_ids: list[int]) -> dict[int, Decimal]:
    """
    KG already dispatched against each licence.

    Derived by summing the export rows that point at the licence — never stored
    — so it cannot fall out of step with the shipments, and deleting a dispatch
    returns its quantity automatically.
    """
    if not license_ids:
        return {}
    cur.execute(
        f"""
        SELECT advance_license_id AS lid, COALESCE(SUM(dispatch_qty), 0) AS qty
        FROM export_entries
        WHERE advance_license_id = ANY(%s) AND {_TENANT_PRED}
        GROUP BY advance_license_id
        """,
        (license_ids,),
    )
    return {int(r["lid"]): Decimal(str(r["qty"] or 0)) for r in (cur.fetchall() or [])}


def _with_balance(row: dict, used_kg: Decimal) -> dict:
    """Attach the derived export balance to a licence row."""
    allowed_kg = _to_kg(row.get("qty_export"), row.get("qty_unit"))
    out = dict(row)
    out["used_export_kg"] = format(used_kg, "f")
    out["allowed_export_kg"] = None if allowed_kg is None else format(allowed_kg, "f")
    # No recorded allowance means there is nothing to subtract from; that is
    # reported as unknown rather than as a balance of zero.
    out["remaining_export_kg"] = None if allowed_kg is None else format(allowed_kg - used_kg, "f")
    return out


def list_licenses(search: Optional[str] = None) -> list[dict]:
    """Every licence, newest issue first, each carrying its export balance."""
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []
    term = (search or "").strip()
    if term:
        where.append("(" + " OR ".join(
            f"COALESCE({c}, '') ILIKE %s" for c in _SEARCH) + ")")
        params.extend([f"%{term}%"] * len(_SEARCH))

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_COLS} FROM advance_licenses WHERE {' AND '.join(where)} "
            # Undated licences last rather than masquerading as the newest.
            f"ORDER BY date_of_issue DESC NULLS LAST, id DESC",
            params,
        )
        rows = [_row(r) for r in (cur.fetchall() or [])]
        used = _used_export_kg(cur, [int(r["id"]) for r in rows])
        return [_with_balance(r, used.get(int(r["id"]), Decimal(0))) for r in rows]
    finally:
        con.close()


def get_license(license_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_COLS} FROM advance_licenses WHERE id = %s AND {_TENANT_PRED}",
            (license_id,),
        )
        found = cur.fetchone()
        if not found:
            return None
        row = _row(found)
        used = _used_export_kg(cur, [int(row["id"])])
        return _with_balance(row, used.get(int(row["id"]), Decimal(0)))
    finally:
        con.close()


def usage(license_id: int) -> dict:
    """
    What has been shipped against one licence, grouped by invoice.

    One invoice can carry several product lines, each its own export row, so the
    lines are rolled up per invoice — that is the unit a person recognises — and
    the lines are returned alongside for anyone who wants the detail.
    """
    ensure_schema()
    licence = get_license(license_id)
    if not licence:
        raise ValueError("That advance licence is not on record.")

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id, invoice, inv_date, party, pi, product, description,
                   dispatch_qty, rate, currency, bl_number, etd, container
            FROM export_entries
            WHERE advance_license_id = %s AND {_TENANT_PRED}
            ORDER BY inv_date ASC NULLS LAST, invoice ASC, id ASC
            """,
            (license_id,),
        )
        lines = [_row(r) for r in (cur.fetchall() or [])]

        # Rolled up in Python rather than a second GROUP BY query: the rows are
        # already here, and one pass keeps the invoice grouping identical to the
        # line list beneath it.
        invoices: list[dict] = []
        index: dict[str, dict] = {}
        for line in lines:
            key = str(line.get("invoice") or "").strip().upper() or f"#{line['id']}"
            bucket = index.get(key)
            if bucket is None:
                bucket = {
                    "invoice": line.get("invoice"),
                    "inv_date": line.get("inv_date"),
                    "party": line.get("party"),
                    "pi": line.get("pi"),
                    "bl_number": line.get("bl_number"),
                    "etd": line.get("etd"),
                    "container": line.get("container"),
                    "line_count": 0,
                    "qty_kg": Decimal(0),
                }
                index[key] = bucket
                invoices.append(bucket)
            bucket["line_count"] += 1
            bucket["qty_kg"] += Decimal(str(line.get("dispatch_qty") or 0))

        for bucket in invoices:
            bucket["qty_kg"] = format(bucket["qty_kg"], "f")

        return {
            "license": licence,
            "invoices": invoices,
            "lines": lines,
            # Stated rather than left to the reader to infer: nothing in this
            # ERP draws on the import allowance yet.
            "import_tracked": False,
        }
    finally:
        con.close()


def options() -> dict:
    """Vocabularies the form renders, so the UI and validation cannot drift."""
    return {"qty_units": list(QTY_UNITS)}


def for_export_dropdown() -> list[dict]:
    """
    Licences as the Export tracker's Advance LIC No. picker needs them: the
    number, the unit, and how much export allowance is left.
    """
    return [
        {
            "id": row["id"],
            "license_no": row["license_no"],
            "qty_unit": row["qty_unit"],
            "allowed_export_kg": row["allowed_export_kg"],
            "used_export_kg": row["used_export_kg"],
            "remaining_export_kg": row["remaining_export_kg"],
            "validity": row["validity_extended"] or row["validity"],
        }
        for row in list_licenses()
    ]


def resolve(cur, license_id) -> Optional[dict]:
    """
    Confirm a licence id belongs to this tenant and hand back its number.

    Used on the export-entry write path so a dispatch can only ever point at a
    licence that exists here, and so the stored advance_lic text is the master's
    number rather than whatever the client typed.
    """
    if license_id in (None, "", "null"):
        return None
    try:
        key = int(license_id)
    except (TypeError, ValueError):
        raise ValueError("Advance licence must be a valid selection.")
    cur.execute(
        f"SELECT id, license_no FROM advance_licenses WHERE id = %s AND {_TENANT_PRED}",
        (key,),
    )
    found = cur.fetchone()
    if not found:
        raise ValueError("That advance licence is not on record.")
    return {"id": int(found["id"]), "license_no": found["license_no"]}


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

_FIELDS = ("license_no", "date_of_issue", "validity", "validity_extended",
           "commodity_import", "commodity_export", "hsn",
           "qty_import", "qty_export", "qty_unit", "remarks")


def _clean(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    values = {
        "license_no": _text(payload.get("license_no"), "Advance License Number", required=True),
        "date_of_issue": _date(payload.get("date_of_issue"), "Date of Issue"),
        "validity": _date(payload.get("validity"), "Validity"),
        "validity_extended": _date(payload.get("validity_extended"), "Validity Extended"),
        "commodity_import": _grades(payload.get("commodity_import"), "Commodity (Import)"),
        "commodity_export": _grades(payload.get("commodity_export"), "Commodity (Export)"),
        "hsn": _text(payload.get("hsn"), "HSN"),
        "qty_import": _decimal(payload.get("qty_import"), "Commodity Quantity (Import)"),
        "qty_export": _decimal(payload.get("qty_export"), "Commodity Quantity (Export)"),
        "qty_unit": _unit(payload.get("qty_unit")),
        "remarks": _text(payload.get("remarks"), "Remarks", max_len=2000),
    }
    # An extension that lands before the original expiry is a data-entry slip,
    # not a shorter licence.
    if values["validity_extended"] and values["validity"] \
            and values["validity_extended"] < values["validity"]:
        raise ValueError("Validity Extended cannot be earlier than Validity.")
    return values


def _duplicate(exc: Exception) -> bool:
    return "uq_advance_licenses_no" in str(exc)


def create_license(payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean(payload)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            INSERT INTO advance_licenses
                (company_id, {', '.join(_FIELDS)}, created_by_username, updated_by_username)
            VALUES ({', '.join(['%s'] * (len(_FIELDS) + 3))})
            RETURNING id
            """,
            # company_id set explicitly rather than left to the BEFORE INSERT
            # trigger: a row that lands NULL saves fine and is then invisible to
            # every tenant-scoped read.
            [_company_id()] + [values[f] for f in _FIELDS]
            + [(actor or {}).get("username"), (actor or {}).get("username")],
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception as exc:
        con.rollback()
        if _duplicate(exc):
            raise ValueError(f"Advance licence {values['license_no']} is already on record.")
        raise
    finally:
        con.close()
    return get_license(new_id)


def update_license(license_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean(payload)
    assignments = ", ".join(f"{f} = %s" for f in _FIELDS)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            UPDATE advance_licenses
               SET {assignments}, updated_by_username = %s, updated_at = NOW()
             WHERE id = %s AND {_TENANT_PRED}
            """,
            [values[f] for f in _FIELDS] + [(actor or {}).get("username"), license_id],
        )
        if cur.rowcount == 0:
            raise ValueError("Advance licence not found.")
        # The printed number on every dispatch drawn against this licence
        # follows the master, so renaming here cannot leave stale text behind.
        cur.execute(
            f"UPDATE export_entries SET advance_lic = %s, updated_at = NOW() "
            f"WHERE advance_license_id = %s AND {_TENANT_PRED}",
            (values["license_no"], license_id),
        )
        con.commit()
    except Exception as exc:
        con.rollback()
        if _duplicate(exc):
            raise ValueError(f"Advance licence {values['license_no']} is already on record.")
        raise
    finally:
        con.close()
    return get_license(license_id)


def delete_license(license_id: int) -> bool:
    """
    Remove a licence.

    Refused while dispatches still point at it: deleting would either orphan
    those rows or silently rewrite shipping history. Detach them on the Export
    page first, and the reason says so.
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"SELECT COUNT(*) AS n FROM export_entries "
            f"WHERE advance_license_id = %s AND {_TENANT_PRED}",
            (license_id,),
        )
        in_use = int((cur.fetchone() or {}).get("n") or 0)
        if in_use:
            raise ValueError(
                f"{in_use} export entr{'y' if in_use == 1 else 'ies'} still draw on this "
                "licence. Clear the Advance LIC No. on those rows first."
            )
        audit.capture(cur, "advance_licenses", license_id)
        cur.execute(
            f"DELETE FROM advance_licenses WHERE id = %s AND {_TENANT_PRED}", (license_id,)
        )
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

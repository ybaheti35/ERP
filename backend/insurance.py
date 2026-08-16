"""
Satyam Group Insurance Policies — the portfolio behind the Accounts module.

Replaces "SATYAM GROUP INSURANCE  PORTFOLIO.xlsx". The workbook is the initial
source only; nothing here reads it at runtime.

    insurance_policies            one row per policy
    insurance_policy_coverages    the Building / Stock / Plant & Machinery
                                  breakdown that sits under a FIRE policy
    insurance_name_options        the Name dropdown, database-backed

Three decisions worth knowing before editing:

* SUM ASSURED IS TEXT. The workbook holds "10 Lacs", "1 Crore", "15 CRORES",
  "38.65 LAC" and bare numbers in the same column. Forcing that into NUMERIC
  would either reject the entries Accounts actually writes or silently reinvent
  them, so the business-entered value is preserved verbatim. Premium and NCB
  ARE numeric — those are consistently numbers.

* Month is DERIVED from expiry_date. The workbook groups policies under
  FEBRUARY / MARCH / APRIL headings; those are layout, not data, and are never
  imported as rows.

* Names are preserved exactly as written. "SATYAM PLASTFAB LTD" and "Satyam
  Plastfab Ltd" stay distinct, as do the three spellings of RAM RATAN AGARWAL:
  they may be different legal entities or historical usage, and merging them
  would rewrite the record. Only surrounding whitespace is trimmed.

Tenancy is the project's single mechanism — company_id written explicitly,
TENANT_PRED on every read, ensure_table_isolation() per table because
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

# Policies inside this window are flagged as expiring; past it, expired. Derived
# on every read from expiry_date rather than stored, so a row cannot go stale.
EXPIRING_SOON_DAYS = 30

_MAX_TEXT = 500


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
        parsed = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a number.")
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite number.")
    parsed = parsed.quantize(Decimal(1).scaleb(-places))
    if len(parsed.as_tuple().digits) > 18:
        raise ValueError(f"{field} is too large.")
    return parsed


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

_TABLES = ("insurance_policies", "insurance_policy_coverages", "insurance_name_options")


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS insurance_policies (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                name TEXT,
                address TEXT,
                insurance_type TEXT,
                -- TEXT on purpose: "10 Lacs", "1 Crore", "38.65 LAC" and bare
                -- numbers all appear in this column in the source workbook.
                sum_assured TEXT,
                vehicle_no TEXT,
                expiry_date DATE,
                premium NUMERIC(18,2),
                current_ncb NUMERIC(10,4),
                company_name TEXT,
                policy_no TEXT,
                policy_pdf_link TEXT,
                -- The workbook has an unlabelled column carrying "Aquatic
                -- Insurance" on a few rows. No header says what it means, so it
                -- is kept verbatim and not surfaced as though we knew.
                legacy_extra TEXT,
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS insurance_policy_coverages (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                policy_id BIGINT NOT NULL
                    REFERENCES insurance_policies(id) ON DELETE CASCADE,
                coverage_type TEXT,
                sum_assured TEXT,
                display_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS insurance_name_options (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                name TEXT NOT NULL,
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            # policy_no + tenant is the import's idempotency key. All 31 numbers
            # in the workbook are distinct once trimmed. NULLs stay allowed —
            # Postgres does not treat them as equal — so a policy without a
            # number is still insertable.
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_insurance_policy_no "
            "ON insurance_policies(company_id, policy_no) WHERE policy_no IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_insurance_name_option "
            "ON insurance_name_options(company_id, name)",
            "CREATE INDEX IF NOT EXISTS idx_insurance_policies_expiry "
            "ON insurance_policies(company_id, expiry_date)",
            "CREATE INDEX IF NOT EXISTS idx_insurance_coverages_policy "
            "ON insurance_policy_coverages(policy_id, display_order)",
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
# Name dropdown
# ─────────────────────────────────────────────────────────────────────────────

def list_names() -> list[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT id, name FROM insurance_name_options WHERE {_TENANT_PRED} "
            f"ORDER BY name ASC"
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def add_name(value, actor: Optional[dict]) -> dict:
    """
    Add a selectable name.

    Names are never removed when a policy using one is deleted — the dropdown is
    a master list, not a derived view of what happens to be in use today.
    """
    ensure_schema()
    name = _text(value, "Name", max_len=200, required=True)
    company_id = _company_id()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            INSERT INTO insurance_name_options (company_id, name, created_by_username)
            VALUES (%s, %s, %s)
            ON CONFLICT (company_id, name) DO NOTHING
            RETURNING id
            """,
            (company_id, name, (actor or {}).get("username")),
        )
        found = cur.fetchone()
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"name": name, "created": bool(found)}


def _ensure_name_option(cur, company_id: int, name: Optional[str], actor: Optional[dict]) -> None:
    """A name used on a policy is always offered by the dropdown afterwards."""
    if not name:
        return
    cur.execute(
        """
        INSERT INTO insurance_name_options (company_id, name, created_by_username)
        VALUES (%s, %s, %s) ON CONFLICT (company_id, name) DO NOTHING
        """,
        (company_id, name, (actor or {}).get("username")),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────────────

_COLS = ("id, name, address, insurance_type, sum_assured, vehicle_no, expiry_date, "
         "premium, current_ncb, company_name, policy_no, policy_pdf_link, legacy_extra, "
         "created_by_username, updated_by_username, updated_at")


def _status_for(expiry: Optional[_dt.date], today: _dt.date) -> tuple[str, Optional[int]]:
    """
    expired | expiring | active, plus days remaining.

    Derived on read from expiry_date. Deliberately not a stored column: a stored
    status is wrong the morning after it is written and needs a job to maintain.
    """
    if expiry is None:
        return "unknown", None
    days = (expiry - today).days
    if days < 0:
        return "expired", days
    if days <= EXPIRING_SOON_DAYS:
        return "expiring", days
    return "active", days


def list_policies(search: Optional[str] = None, month: Optional[int] = None,
                  year: Optional[int] = None, name: Optional[str] = None,
                  insurance_type: Optional[str] = None) -> list[dict]:
    """
    The portfolio, soonest expiry first, with coverages attached.

    Sorted by expiry ascending so what needs renewing is at the top; policies
    with no expiry date sort last rather than pretending to be urgent.
    """
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []

    term = (search or "").strip()
    if term:
        # The fields a person would actually search by.
        cols = ("name", "vehicle_no", "company_name", "policy_no", "insurance_type",
                "address", "sum_assured")
        where.append("(" + " OR ".join(f"COALESCE({c}, '') ILIKE %s" for c in cols) + ")")
        params.extend([f"%{term}%"] * len(cols))
    if month:
        where.append("EXTRACT(MONTH FROM expiry_date) = %s")
        params.append(int(month))
    if year:
        where.append("EXTRACT(YEAR FROM expiry_date) = %s")
        params.append(int(year))
    if name:
        where.append("name = %s")
        params.append(str(name).strip())
    if insurance_type:
        where.append("COALESCE(insurance_type, '') ILIKE %s")
        params.append(f"%{str(insurance_type).strip()}%")

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_COLS} FROM insurance_policies WHERE {' AND '.join(where)} "
            f"ORDER BY expiry_date ASC NULLS LAST, id ASC",
            params,
        )
        policies = [_row(r) for r in (cur.fetchall() or [])]
        if policies:
            ids = [int(p["id"]) for p in policies]
            cur.execute(
                f"""
                SELECT id, policy_id, coverage_type, sum_assured, display_order
                FROM insurance_policy_coverages
                WHERE policy_id = ANY(%s) AND {_TENANT_PRED}
                ORDER BY policy_id, display_order ASC, id ASC
                """,
                (ids,),
            )
            by_policy: dict[int, list[dict]] = {}
            for r in cur.fetchall() or []:
                row = _row(r)
                by_policy.setdefault(int(row["policy_id"]), []).append(row)
        else:
            by_policy = {}
    finally:
        con.close()

    today = _dt.date.today()
    for p in policies:
        p["coverages"] = by_policy.get(int(p["id"]), [])
        expiry = _dt.date.fromisoformat(p["expiry_date"]) if p.get("expiry_date") else None
        p["status"], p["days_to_expiry"] = _status_for(expiry, today)
    return policies


def filter_options() -> dict:
    """Names, types and expiry years actually present, for the filter controls."""
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT DISTINCT name FROM insurance_policies "
            f"WHERE name IS NOT NULL AND {_TENANT_PRED} ORDER BY name"
        )
        used = [r["name"] for r in (cur.fetchall() or [])]
        cur.execute(
            f"SELECT DISTINCT insurance_type FROM insurance_policies "
            f"WHERE insurance_type IS NOT NULL AND {_TENANT_PRED} ORDER BY insurance_type"
        )
        types = [r["insurance_type"] for r in (cur.fetchall() or [])]
        cur.execute(
            f"SELECT DISTINCT EXTRACT(YEAR FROM expiry_date)::INT AS y FROM insurance_policies "
            f"WHERE expiry_date IS NOT NULL AND {_TENANT_PRED} ORDER BY y"
        )
        years = [int(r["y"]) for r in (cur.fetchall() or [])]
    finally:
        con.close()
    return {"names_in_use": used, "types": types, "years": years,
            "name_options": [n["name"] for n in list_names()]}


def get_policy(policy_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_COLS} FROM insurance_policies WHERE id = %s AND {_TENANT_PRED}",
            (policy_id,),
        )
        found = cur.fetchone()
        if not found:
            return None
        policy = _row(found)
        cur.execute(
            f"""
            SELECT id, coverage_type, sum_assured, display_order
            FROM insurance_policy_coverages
            WHERE policy_id = %s AND {_TENANT_PRED}
            ORDER BY display_order ASC, id ASC
            """,
            (policy_id,),
        )
        policy["coverages"] = [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()
    expiry = _dt.date.fromisoformat(policy["expiry_date"]) if policy.get("expiry_date") else None
    policy["status"], policy["days_to_expiry"] = _status_for(expiry, _dt.date.today())
    return policy


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

def _clean_policy(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return {
        "name": _text(payload.get("name"), "Name", max_len=200, required=True),
        "address": _text(payload.get("address"), "Address", max_len=1000),
        "insurance_type": _text(payload.get("insurance_type"), "Type of Insurance", max_len=200),
        "sum_assured": _text(payload.get("sum_assured"), "Sum Assured", max_len=200),
        "vehicle_no": _text(payload.get("vehicle_no"), "Vehicle No.", max_len=60),
        "expiry_date": _date(payload.get("expiry_date"), "Expiry Date"),
        "premium": _decimal(payload.get("premium"), "Premium", places=2),
        "current_ncb": _decimal(payload.get("current_ncb"), "Current NCB", places=4),
        "company_name": _text(payload.get("company_name"), "Company Name", max_len=300),
        # Text, never numeric: policy numbers carry letters, spaces, slashes,
        # colons and leading zeros.
        "policy_no": _text(payload.get("policy_no"), "Policy No.", max_len=120),
        "policy_pdf_link": _text(payload.get("policy_pdf_link"), "Policy PDF", max_len=1000),
    }


def _clean_coverages(payload: dict) -> list[dict]:
    raw = payload.get("coverages")
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("Coverage Breakdown must be a list.")
    out = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("Each coverage line must be an object.")
        coverage_type = _text(item.get("coverage_type"), "Coverage Type", max_len=200)
        sum_assured = _text(item.get("sum_assured"), "Coverage Sum Assured", max_len=200)
        if not coverage_type and not sum_assured:
            continue      # a blank row the user added and left empty
        out.append({"coverage_type": coverage_type, "sum_assured": sum_assured,
                    "display_order": index})
    return out


def _replace_coverages(cur, company_id: int, policy_id: int, coverages: list[dict]) -> None:
    """
    Coverages are a small ordered list owned entirely by their policy, so the
    edit is a replace rather than a per-line diff. Same transaction as the
    policy write.
    """
    cur.execute(
        f"DELETE FROM insurance_policy_coverages WHERE policy_id = %s AND {_TENANT_PRED}",
        (policy_id,),
    )
    for item in coverages:
        cur.execute(
            """
            INSERT INTO insurance_policy_coverages
                (company_id, policy_id, coverage_type, sum_assured, display_order)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (company_id, policy_id, item["coverage_type"], item["sum_assured"],
             item["display_order"]),
        )


def _duplicate_policy_no(cur, company_id: int, policy_no: Optional[str],
                         exclude_id: Optional[int] = None) -> bool:
    if not policy_no:
        return False
    sql = "SELECT id FROM insurance_policies WHERE company_id = %s AND policy_no = %s"
    params: list[Any] = [company_id, policy_no]
    if exclude_id:
        sql += " AND id <> %s"
        params.append(exclude_id)
    cur.execute(sql, params)
    return cur.fetchone() is not None


def create_policy(payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_policy(payload)
    coverages = _clean_coverages(payload)
    company_id = _company_id()

    con = _get_conn()
    cur = con.cursor()
    try:
        if _duplicate_policy_no(cur, company_id, values["policy_no"]):
            raise ValueError(
                f"Policy No. {values['policy_no']} already exists. Edit that policy instead."
            )
        cur.execute(
            """
            INSERT INTO insurance_policies
                (company_id, name, address, insurance_type, sum_assured, vehicle_no,
                 expiry_date, premium, current_ncb, company_name, policy_no,
                 policy_pdf_link, created_by_username, updated_by_username)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            # company_id explicitly rather than via the trigger: a row that lands
            # NULL saves fine and is then invisible to every tenant-scoped read.
            (company_id, values["name"], values["address"], values["insurance_type"],
             values["sum_assured"], values["vehicle_no"], values["expiry_date"],
             values["premium"], values["current_ncb"], values["company_name"],
             values["policy_no"], values["policy_pdf_link"],
             (actor or {}).get("username"), (actor or {}).get("username")),
        )
        new_id = int(cur.fetchone()["id"])
        _replace_coverages(cur, company_id, new_id, coverages)
        _ensure_name_option(cur, company_id, values["name"], actor)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_policy(new_id)


def update_policy(policy_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_policy(payload)
    coverages = _clean_coverages(payload)
    company_id = _company_id()

    con = _get_conn()
    cur = con.cursor()
    try:
        if _duplicate_policy_no(cur, company_id, values["policy_no"], exclude_id=policy_id):
            raise ValueError(f"Policy No. {values['policy_no']} is already used by another policy.")
        cur.execute(
            f"""
            UPDATE insurance_policies
               SET name=%s, address=%s, insurance_type=%s, sum_assured=%s, vehicle_no=%s,
                   expiry_date=%s, premium=%s, current_ncb=%s, company_name=%s,
                   policy_no=%s, policy_pdf_link=%s, updated_by_username=%s, updated_at=NOW()
             WHERE id=%s AND {_TENANT_PRED}
            """,
            (values["name"], values["address"], values["insurance_type"], values["sum_assured"],
             values["vehicle_no"], values["expiry_date"], values["premium"],
             values["current_ncb"], values["company_name"], values["policy_no"],
             values["policy_pdf_link"], (actor or {}).get("username"), policy_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Policy not found.")
        _replace_coverages(cur, company_id, policy_id, coverages)
        _ensure_name_option(cur, company_id, values["name"], actor)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_policy(policy_id)


def delete_policy(policy_id: int) -> bool:
    """
    Remove a policy. Its coverages go with it via ON DELETE CASCADE — they have
    no meaning apart from their parent. The Name stays in the dropdown.
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        audit.capture(cur, "insurance_policies", policy_id)
        cur.execute(
            f"DELETE FROM insurance_policies WHERE id = %s AND {_TENANT_PRED}", (policy_id,)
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
# One-time import support (scripts/import_insurance_portfolio.py)
# ─────────────────────────────────────────────────────────────────────────────

def import_policy(cur, company_id: int, values: dict, coverages: list[dict],
                  legacy_extra: Optional[str]) -> bool:
    """
    Insert one workbook policy if tenant + policy number is not already present.

    Returns True when a row was written. An existing policy is left completely
    alone — that is what makes re-running the import safe, and it means an edit
    made in the ERP is never overwritten by a second import.
    """
    if values.get("policy_no"):
        cur.execute(
            "SELECT id FROM insurance_policies WHERE company_id = %s AND policy_no = %s",
            (company_id, values["policy_no"]),
        )
        if cur.fetchone():
            return False
    cur.execute(
        """
        INSERT INTO insurance_policies
            (company_id, name, address, insurance_type, sum_assured, vehicle_no,
             expiry_date, premium, current_ncb, company_name, policy_no,
             policy_pdf_link, legacy_extra, created_by_username, updated_by_username)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'import','import')
        RETURNING id
        """,
        (company_id, values.get("name"), values.get("address"), values.get("insurance_type"),
         values.get("sum_assured"), values.get("vehicle_no"), values.get("expiry_date"),
         values.get("premium"), values.get("current_ncb"), values.get("company_name"),
         values.get("policy_no"), values.get("policy_pdf_link"), legacy_extra),
    )
    policy_id = int(cur.fetchone()["id"])
    for index, item in enumerate(coverages):
        cur.execute(
            """
            INSERT INTO insurance_policy_coverages
                (company_id, policy_id, coverage_type, sum_assured, display_order)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (company_id, policy_id, item.get("coverage_type"), item.get("sum_assured"), index),
        )
    _ensure_name_option(cur, company_id, values.get("name"), {"username": "import"})
    return True

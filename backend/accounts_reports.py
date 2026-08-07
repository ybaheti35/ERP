"""
Accounts Reports — the four database-backed sheets behind owner-accounts.html.

    Accounts Checklist      accounts_checklist_definitions + _records
    Plastfab Inward Sheet   accounts_inward_entries
    Payment Due Dates       accounts_payment_due_dates
    Accounts Forward Report accounts_forward_report

Conventions this module follows rather than reinvents:

* Tenancy is the project's single mechanism — tenancy.get_conn() binds the
  request GUC, TENANT_PRED scopes every read, company_id is written explicitly
  on insert, and ensure_table_isolation() installs the RLS policy and trigger.
  That last call matters: ensure_tenant_schema() short-circuits on an
  already-migrated database and never walks TENANT_TABLES, so a new table that
  relies on it alone gets no trigger, lands company_id NULL, and becomes
  invisible to every tenant-scoped read (the export_entries trap).

* Schema runs once per process via @schema_once.once_per_process, and again at
  api_server startup. No DDL on the request path.

MONEY IS NEVER A FLOAT. Every amount and rate is NUMERIC in Postgres and is
serialised to JSON as a STRING, not a float — json.dumps would otherwise round
a NUMERIC(20,8) forex rate through a binary double and hand back a value that
is not what was stored. The frontend formats for display and keeps the string
as the edit value.
"""

from __future__ import annotations

import datetime as _dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Frequency legend carried over from the Excel sheet this replaces.
FREQUENCIES = ("Y", "HF", "Q", "M")
FREQUENCY_LABELS = {"Y": "Annually", "HF": "Half Yearly", "Q": "Quarterly", "M": "Monthly"}

_MAX_TEXT = 500
_MAX_REMARK = 2000


def _get_conn():
    return tenancy.get_conn()


def _company_id() -> int:
    """The tenant this request belongs to. Never taken from the client."""
    return tenancy.require_tenant_company_id()


# ─────────────────────────────────────────────────────────────────────────────
# Validation / coercion
#
# Every one of these raises ValueError, which api_server turns into a 400 with
# the message intact. Nothing here trusts the client for type or range.
# ─────────────────────────────────────────────────────────────────────────────

def _text(value, field: str, *, max_len: int = _MAX_TEXT, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            raise ValueError(f"{field} is required.")
        return None
    if not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"{field} must be text.")
    text = str(value).strip()
    if not text:
        if required:
            raise ValueError(f"{field} is required.")
        return None
    if len(text) > max_len:
        raise ValueError(f"{field} must be {max_len} characters or fewer.")
    return text


def _date(value, field: str) -> Optional[_dt.date]:
    """Accept an ISO yyyy-mm-dd date (what <input type=date> submits) or blank."""
    if value in (None, ""):
        return None
    if isinstance(value, _dt.date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format.")
    try:
        return _dt.date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format.")


def _decimal(value, field: str, *, places: int, max_digits: int) -> Optional[Decimal]:
    """
    Parse into Decimal — never float. Bounds are checked here rather than left
    to Postgres so the user gets a readable message instead of a driver error.
    """
    if value in (None, ""):
        return None
    if isinstance(value, float):
        # A float has already lost precision by the time it reaches us; go via
        # its shortest round-trip repr rather than compounding the error.
        value = repr(value)
    try:
        parsed = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a number.")
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite number.")
    parsed = parsed.quantize(Decimal(1).scaleb(-places))
    if len(parsed.as_tuple().digits) > max_digits:
        raise ValueError(f"{field} is too large.")
    return parsed


def _money(value, field: str) -> Optional[Decimal]:
    return _decimal(value, field, places=2, max_digits=20)


def _rate(value, field: str) -> Optional[Decimal]:
    """Forex rates need more places than money — NUMERIC(20,8)."""
    return _decimal(value, field, places=8, max_digits=20)


def _qty(value, field: str) -> Optional[Decimal]:
    return _decimal(value, field, places=4, max_digits=20)


def _int(value, field: str, *, lo: int, hi: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a whole number.")
    if parsed < lo or parsed > hi:
        raise ValueError(f"{field} must be between {lo} and {hi}.")
    return parsed


def _serialise(value: Any):
    """Decimal -> string (never float), date/datetime -> ISO, else as-is."""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral_value() else format(value, "f")
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _row(record) -> dict:
    return {k: _serialise(v) for k, v in dict(record).items()}


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

_TABLES = (
    "accounts_checklist_definitions",
    "accounts_checklist_records",
    "accounts_inward_entries",
    "accounts_payment_due_dates",
    "accounts_forward_report",
)


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_checklist_definitions (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                person_label TEXT NOT NULL,
                person_order INTEGER NOT NULL DEFAULT 0,
                frequency TEXT NOT NULL,
                last_date_rule TEXT,
                default_day INTEGER,
                particulars TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_checklist_records (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                definition_id BIGINT NOT NULL
                    REFERENCES accounts_checklist_definitions(id) ON DELETE CASCADE,
                period_year INTEGER NOT NULL,
                period_month INTEGER NOT NULL,
                last_date DATE,
                completed_date DATE,
                remark TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_inward_entries (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                received_in_bank TEXT,
                amount_usd NUMERIC(20,2),
                country TEXT,
                amount_euro NUMERIC(20,2),
                inward_ref_no TEXT,
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_payment_due_dates (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                month_label TEXT,
                due_date DATE,
                task TEXT NOT NULL,
                completed_date DATE,
                is_completed BOOLEAN NOT NULL DEFAULT FALSE,
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts_forward_report (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                status TEXT,
                contract_id TEXT,
                contract TEXT,
                booking_date DATE,
                name TEXT,
                currency TEXT,
                buy_amount NUMERIC(20,2),
                rate NUMERIC(20,8),
                option_date DATE,
                maturity_date DATE,
                underlying_exposure NUMERIC(20,4),
                used NUMERIC(20,4),
                balance NUMERIC(20,4),
                close_rate NUMERIC(20,8),
                diff NUMERIC(20,4),
                debit_from_cc_ac NUMERIC(20,2),
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

        for ddl in (
            # One record per task per month. Also the upsert conflict target.
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_checklist_record "
            "ON accounts_checklist_records(definition_id, period_year, period_month)",
            "CREATE INDEX IF NOT EXISTS idx_accounts_checklist_defs_company "
            "ON accounts_checklist_definitions(company_id, person_order, sort_order)",
            "CREATE INDEX IF NOT EXISTS idx_accounts_checklist_records_period "
            "ON accounts_checklist_records(company_id, period_year, period_month)",
            "CREATE INDEX IF NOT EXISTS idx_accounts_inward_company "
            "ON accounts_inward_entries(company_id, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_accounts_due_company "
            "ON accounts_payment_due_dates(company_id, is_completed, due_date)",
            "CREATE INDEX IF NOT EXISTS idx_accounts_forward_company "
            "ON accounts_forward_report(company_id, id DESC)",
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
# Checklist definitions — seed data
#
# Transcribed verbatim from the sheet being replaced. `last_date_rule` keeps the
# original wording as REFERENCE TEXT and is never parsed as a schedule:
# "31-JUL, 30-SEP" and a bare "15" mean different things and the legacy sheet
# does not say what, so no statutory calendar is inferred from them.
#
# default_day is filled in only for MONTHLY tasks whose rule is a plain day
# number — the one case where the intent is unambiguous. It seeds that month's
# Last Date as a convenience and stays editable. Everything else starts blank
# and is dated by hand in the month it actually falls.
# ─────────────────────────────────────────────────────────────────────────────

SEED_DEFINITIONS: tuple[tuple[str, int, str, Optional[str], str], ...] = (
    # (person_label, person_order, frequency, last_date_rule, particulars)
    ("Person 1", 1, "Y", "31-JUL, 30-SEP", "Income Tax Return"),
    ("Person 1", 1, "Q", "15", "Advance Tax Payment"),
    ("Person 1", 1, "M", "7", "TDS/TCS Payment"),
    ("Person 1", 1, "M", "20", "GST Form - 3B"),
    ("Person 1", 1, "M", "11", "GSTR - 1 Outward Supply"),
    ("Person 1", 1, "M", "15", "GSTR - 2 Inward Supply"),
    ("Person 1", 1, "M", "20", "GST Payment - Date for Normal Registered Person"),
    ("Person 1", 1, "M", "20", "GSTR - 3 For Inward And Outward Supply Details"),
    ("Person 1", 1, "Y", None, "GSTR - 9 Annual Return"),
    ("Person 1", 1, "M", "15", "ESI Payment"),
    ("Person 1", 1, "M", "15", "PF Payment"),
    ("Person 1", 1, "M", None, "Electricity Bill Payment"),

    ("Person 2", 2, "HF", "11-MAY, 11-NOV", "ESI Return"),
    ("Person 2", 2, "M", "25", "Monthly PF Return"),
    ("Person 2", 2, "M", None, "Yearly PF Return"),
    ("Person 2", 2, "M", "2", "Raise Invoice"),
    ("Person 2", 2, "M", "25", "Bill Payments"),
    ("Person 2", 2, "M", "5", "Bank-1 Recon."),
    ("Person 2", 2, "M", "5", "Bank-2 Recon."),
    ("Person 2", 2, "M", "10", "Send Tally data & docs to"),
    ("Person 2", 2, "M", "25", "Finalise Trial Balance"),
    ("Person 2", 2, "M", "4", "TDS Deposit"),
    ("Person 2", 2, "Q", "15", "TDS Quarterly Return (collect docs)"),
    ("Person 2", 2, "Y", "15", "TDS Annual Return (send docs)"),

    ("Person 3", 3, "Y", "30", "TDS Annual Return (collect docs)"),
    ("Person 3", 3, "Q", "25", "Issue TDS Certificate"),
    ("Person 3", 3, "Q", "25", "Collect TDS Certificate"),
    ("Person 3", 3, "Y", "15", "ITR Docs"),
    ("Person 3", 3, "Y", "10", "Finalise Balance Sheet"),
    ("Person 3", 3, "Y", "15", "Deposit Income Tax"),
    ("Person 3", 3, "Y", "20", "File Balance Sheet"),
    ("Person 3", 3, "Y", "25", "Collect Balance Sheet"),
)


def _seed_default_day(frequency: str, rule: Optional[str]) -> Optional[int]:
    """A plain day number on a MONTHLY task, or nothing. No schedule inference."""
    if frequency != "M" or not rule:
        return None
    if not re.fullmatch(r"\d{1,2}", rule.strip()):
        return None
    day = int(rule.strip())
    return day if 1 <= day <= 31 else None


def _ensure_seeded(cur, company_id: int) -> None:
    """
    Install the task definitions for a tenant that has none.

    Idempotent by construction: it inserts only when the tenant's definition
    table is empty, so a restart never duplicates. Deleting a definition is a
    soft delete (is_active = FALSE), so the table never becomes empty again and
    a removed task is not silently resurrected on the next page load.
    """
    cur.execute(
        "SELECT 1 FROM accounts_checklist_definitions WHERE company_id = %s LIMIT 1",
        (company_id,),
    )
    if cur.fetchone():
        return
    for index, (person, person_order, freq, rule, particulars) in enumerate(SEED_DEFINITIONS):
        cur.execute(
            """
            INSERT INTO accounts_checklist_definitions
                (company_id, person_label, person_order, frequency, last_date_rule,
                 default_day, particulars, sort_order)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (company_id, person, person_order, freq, rule,
             _seed_default_day(freq, rule), particulars, index),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Checklist — reads
# ─────────────────────────────────────────────────────────────────────────────

def _month_end(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (_dt.date(year, month + 1, 1) - _dt.timedelta(days=1)).day


def _default_last_date(definition: dict, year: int, month: int) -> Optional[_dt.date]:
    """
    Convenience due date for a monthly task with an unambiguous day rule.

    Not persisted — it is a suggestion the user can accept by leaving it or
    override by picking another date, at which point it becomes a real record.
    A day past the end of a short month clamps to the last day rather than
    silently vanishing.
    """
    day = definition.get("default_day")
    if not day:
        return None
    return _dt.date(year, month, min(int(day), _month_end(year, month)))


def _evaluate(last_date: Optional[_dt.date], completed_date: Optional[_dt.date],
              today: _dt.date) -> tuple[int, str]:
    """
    (delayed_by_days, status) for one task-month.

        completed            -> max(completed - due, 0), on_time | delayed
        not completed, overdue -> days since the due date, delayed
        not completed, not due -> 0, pending
        no due date at all     -> 0, not_applicable

    Mirrored in the frontend for instant feedback, but this is the authority:
    the API recomputes it on every read and write.
    """
    if last_date is None:
        if completed_date is not None:
            return 0, "on_time"      # done, with no deadline to miss
        return 0, "not_applicable"
    if completed_date is not None:
        delay = (completed_date - last_date).days
        return (delay, "delayed") if delay > 0 else (0, "on_time")
    if last_date < today:
        return (today - last_date).days, "delayed"
    return 0, "pending"


def _month_stats(rows: list[dict]) -> dict:
    """
    Per-month headline figures, computed from the month's actual records.

    on_time_pct  = completed on/before due / completed          (spec)
    delayed_pct  = (completed late + currently overdue) / due so far

    "Due so far" is what makes the delayed figure honest: a task due at the end
    of the month is not counted against you on the 3rd. Both are None when
    their denominator is zero, and the UI shows an em dash rather than 0%.
    """
    applicable = [r for r in rows if r["status"] != "not_applicable"]
    completed = [r for r in applicable if r["completed_date"]]
    on_time = [r for r in completed if r["status"] == "on_time"]
    delayed = [r for r in applicable if r["status"] == "delayed"]
    pending = [r for r in applicable if r["status"] == "pending"]
    due_so_far = [r for r in applicable if r["completed_date"] or r["status"] == "delayed"]

    def pct(numerator: int, denominator: int):
        if denominator <= 0:
            return None
        return round(numerator * 100.0 / denominator, 2)

    return {
        "total_applicable": len(applicable),
        "completed": len(completed),
        "pending": len(pending),
        "delayed": len(delayed),
        "on_time_pct": pct(len(on_time), len(completed)),
        "delayed_pct": pct(len(delayed), len(due_so_far)),
    }


def get_checklist(year: int, months: list[int]) -> dict:
    """Definitions grouped by person, plus one record per definition per month."""
    ensure_schema()
    year = _int(year, "Year", lo=2000, hi=2100)
    months = [_int(m, "Month", lo=1, hi=12) for m in months]
    if not months:
        raise ValueError("At least one month must be requested.")

    company_id = _company_id()
    today = _dt.date.today()

    con = _get_conn()
    try:
        cur = con.cursor()
        _ensure_seeded(cur, company_id)
        con.commit()

        cur.execute(
            f"""
            SELECT id, person_label, person_order, frequency, last_date_rule,
                   default_day, particulars, sort_order
            FROM accounts_checklist_definitions
            WHERE is_active = TRUE AND {_TENANT_PRED}
            ORDER BY person_order ASC, sort_order ASC, id ASC
            """
        )
        definitions = [_row(r) for r in (cur.fetchall() or [])]

        cur.execute(
            f"""
            SELECT definition_id, period_year, period_month, last_date,
                   completed_date, remark
            FROM accounts_checklist_records
            WHERE period_year = %s AND period_month = ANY(%s) AND {_TENANT_PRED}
            """,
            (year, months),
        )
        stored = {
            (int(r["definition_id"]), int(r["period_month"])): r
            for r in (cur.fetchall() or [])
        }
    finally:
        con.close()

    raw_defs = {int(d["id"]): d for d in definitions}
    cells: dict[str, dict] = {}
    per_month_rows: dict[int, list[dict]] = {m: [] for m in months}

    for definition in definitions:
        def_id = int(definition["id"])
        for month in months:
            record = stored.get((def_id, month))
            if record is not None:
                last_date = record["last_date"]
                completed_date = record["completed_date"]
                remark = record["remark"]
                persisted = True
            else:
                last_date = _default_last_date(raw_defs[def_id], year, month)
                completed_date = None
                remark = None
                persisted = False
            delay, status = _evaluate(last_date, completed_date, today)
            cell = {
                "definition_id": def_id,
                "month": month,
                "last_date": _serialise(last_date),
                "completed_date": _serialise(completed_date),
                "remark": remark,
                "delayed_by_days": delay,
                "status": status,
                "persisted": persisted,
            }
            cells[f"{def_id}:{month}"] = cell
            per_month_rows[month].append(cell)

    # person_label comes from the stored definition, never from render logic, so
    # renaming an accountable person is a data edit and nothing else.
    people: list[dict] = []
    for definition in definitions:
        label = definition["person_label"]
        if not people or people[-1]["label"] != label:
            people.append({"label": label, "order": definition["person_order"], "definitions": []})
        people[-1]["definitions"].append(definition)

    return {
        "year": year,
        "months": months,
        "people": people,
        "cells": cells,
        "stats": {str(m): _month_stats(per_month_rows[m]) for m in months},
        "frequency_labels": FREQUENCY_LABELS,
        "today": today.isoformat(),
    }


def save_checklist_record(payload: dict, actor: Optional[dict]) -> dict:
    """
    Upsert one task-month cell. Returns it with the server's own recomputation
    of delayed_by_days and status, so the UI never keeps a locally-derived value.
    """
    ensure_schema()
    definition_id = _int(payload.get("definition_id"), "Task", lo=1, hi=2 ** 62)
    year = _int(payload.get("period_year"), "Year", lo=2000, hi=2100)
    month = _int(payload.get("period_month"), "Month", lo=1, hi=12)
    last_date = _date(payload.get("last_date"), "Last Date")
    completed_date = _date(payload.get("completed_date"), "Completed Date")
    remark = _text(payload.get("remark"), "Remark", max_len=_MAX_REMARK)

    company_id = _company_id()
    con = _get_conn()
    cur = con.cursor()
    try:
        # The definition must belong to this tenant. Without this check a
        # crafted definition_id would attach a record to another company's task
        # — RLS stops the read but the write would still land.
        cur.execute(
            f"SELECT id FROM accounts_checklist_definitions "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (definition_id,),
        )
        if not cur.fetchone():
            raise ValueError("Checklist task not found.")

        cur.execute(
            """
            INSERT INTO accounts_checklist_records
                (company_id, definition_id, period_year, period_month,
                 last_date, completed_date, remark, updated_by_username)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (definition_id, period_year, period_month) DO UPDATE
               SET last_date = EXCLUDED.last_date,
                   completed_date = EXCLUDED.completed_date,
                   remark = EXCLUDED.remark,
                   updated_by_username = EXCLUDED.updated_by_username,
                   updated_at = NOW()
            RETURNING definition_id, period_month, last_date, completed_date, remark
            """,
            (company_id, definition_id, year, month, last_date, completed_date,
             remark, (actor or {}).get("username")),
        )
        saved = cur.fetchone()
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    delay, status = _evaluate(saved["last_date"], saved["completed_date"], _dt.date.today())
    return {
        "definition_id": int(saved["definition_id"]),
        "month": int(saved["period_month"]),
        "last_date": _serialise(saved["last_date"]),
        "completed_date": _serialise(saved["completed_date"]),
        "remark": saved["remark"],
        "delayed_by_days": delay,
        "status": status,
        "persisted": True,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Generic CRUD for the three flat sheets
#
# One helper set rather than three near-identical copies. Each sheet supplies a
# field spec; nothing about the SQL differs, so nothing about the SQL is
# repeated. Column names come only from these specs and are never taken from
# request keys, so the dynamic SQL cannot be steered by a caller.
# ─────────────────────────────────────────────────────────────────────────────

class _Sheet:
    def __init__(self, table: str, fields: dict, order_by: str, search_columns: tuple[str, ...]):
        self.table = table
        self.fields = fields          # column -> (coercer, label)
        self.order_by = order_by
        self.search_columns = search_columns

    def columns(self) -> tuple[str, ...]:
        return tuple(self.fields.keys())

    def coerce(self, payload: dict, *, partial: bool) -> dict:
        """Validated {column: value}. `partial` keeps an absent key untouched."""
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        out = {}
        for column, (coercer, label) in self.fields.items():
            if partial and column not in payload:
                continue
            out[column] = coercer(payload.get(column), label)
        if not out:
            raise ValueError("No editable fields supplied.")
        return out


_INWARD = _Sheet(
    table="accounts_inward_entries",
    fields={
        "received_in_bank": (lambda v, f: _text(v, f), "Received in Bank"),
        "amount_usd": (_money, "Amount USD"),
        "country": (lambda v, f: _text(v, f, max_len=120), "Country"),
        "amount_euro": (_money, "Amount in Euro"),
        "inward_ref_no": (lambda v, f: _text(v, f, max_len=120), "Inward Ref No"),
    },
    order_by="id DESC",
    search_columns=("received_in_bank", "country", "inward_ref_no"),
)

_FORWARD = _Sheet(
    table="accounts_forward_report",
    fields={
        "status": (lambda v, f: _text(v, f, max_len=80), "Status"),
        # Text, not an integer: contract references carry letters and slashes.
        "contract_id": (lambda v, f: _text(v, f, max_len=120), "ContractID"),
        "contract": (lambda v, f: _text(v, f), "Contract"),
        "booking_date": (_date, "Booking Date"),
        "name": (lambda v, f: _text(v, f), "Name"),
        "currency": (lambda v, f: _text(v, f, max_len=20), "Currency"),
        "buy_amount": (_money, "Buy Amount"),
        "rate": (_rate, "Rate"),
        "option_date": (_date, "Option Date"),
        "maturity_date": (_date, "Maturity Date"),
        "underlying_exposure": (_qty, "Underlying Exposure"),
        "used": (_qty, "Used"),
        "balance": (_qty, "Balance"),
        "close_rate": (_rate, "Close rate"),
        "diff": (_qty, "Diff."),
        "debit_from_cc_ac": (_money, "Debit from CC A/c"),
    },
    order_by="booking_date DESC NULLS LAST, id DESC",
    search_columns=("status", "contract_id", "contract", "name", "currency"),
)

_DUE_DATES = _Sheet(
    table="accounts_payment_due_dates",
    fields={
        "month_label": (lambda v, f: _text(v, f, max_len=40), "Month"),
        "due_date": (_date, "Due Date"),
        "task": (lambda v, f: _text(v, f, max_len=_MAX_TEXT, required=True), "Task"),
        "completed_date": (_date, "Completed Date"),
    },
    # Outstanding work first, soonest deadline at the top; undated tasks last.
    order_by="is_completed ASC, due_date ASC NULLS LAST, id ASC",
    search_columns=("task", "month_label"),
)

SHEETS = {"inward": _INWARD, "forward": _FORWARD, "due-dates": _DUE_DATES}


def _select_columns(sheet: _Sheet) -> str:
    extra = ", is_completed" if sheet.table == "accounts_payment_due_dates" else ""
    return "id, " + ", ".join(sheet.columns()) + extra + ", created_by_username, updated_at"


def list_sheet(key: str, search: Optional[str] = None) -> list[dict]:
    ensure_schema()
    sheet = SHEETS[key]
    where = [_TENANT_PRED]
    params: list[Any] = []
    term = (search or "").strip()
    if term:
        # ILIKE over the sheet's own text columns. Column names are from the
        # spec; only the term is parameterised, which is the only user input.
        clause = " OR ".join(f"COALESCE({c}, '') ILIKE %s" for c in sheet.search_columns)
        where.append(f"({clause})")
        params.extend([f"%{term}%"] * len(sheet.search_columns))
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_select_columns(sheet)} FROM {sheet.table} "
            f"WHERE {' AND '.join(where)} ORDER BY {sheet.order_by}",
            params,
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def create_sheet_row(key: str, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    sheet = SHEETS[key]
    values = sheet.coerce(payload, partial=False)
    if sheet.table == "accounts_payment_due_dates":
        values = _apply_completion(values, payload, existing_completed=None)

    columns = list(values.keys())
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            INSERT INTO {sheet.table}
                (company_id, {', '.join(columns)}, created_by_username)
            VALUES ({', '.join(['%s'] * (len(columns) + 2))})
            RETURNING id
            """,
            # company_id set explicitly rather than left to the BEFORE INSERT
            # trigger: a row that lands NULL saves fine and is then invisible to
            # every tenant-scoped read.
            [_company_id()] + [values[c] for c in columns] + [(actor or {}).get("username")],
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_sheet_row(key, new_id)


def get_sheet_row(key: str, row_id: int) -> Optional[dict]:
    ensure_schema()
    sheet = SHEETS[key]
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_select_columns(sheet)} FROM {sheet.table} "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (row_id,),
        )
        found = cur.fetchone()
        return _row(found) if found else None
    finally:
        con.close()


def update_sheet_row(key: str, row_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    sheet = SHEETS[key]
    values = sheet.coerce(payload, partial=True)
    if sheet.table == "accounts_payment_due_dates":
        current = get_sheet_row(key, row_id)
        if current is None:
            raise ValueError("Row not found.")
        values = _apply_completion(values, payload, existing_completed=current.get("completed_date"))

    assignments = ", ".join(f"{c} = %s" for c in values) + ", updated_at = NOW()"
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"UPDATE {sheet.table} SET {assignments} WHERE id = %s AND {_TENANT_PRED}",
            list(values.values()) + [row_id],
        )
        if cur.rowcount == 0:
            raise ValueError("Row not found.")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_sheet_row(key, row_id)


def delete_sheet_row(key: str, row_id: int) -> bool:
    ensure_schema()
    sheet = SHEETS[key]
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"DELETE FROM {sheet.table} WHERE id = %s AND {_TENANT_PRED}", (row_id,)
        )
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _apply_completion(values: dict, payload: dict, existing_completed) -> dict:
    """
    Keep is_completed and completed_date consistent for a Payment Due Date.

    Ticking the box stamps today only when no completion date is already on
    record — re-ticking a task that was completed last week must not rewrite
    that history. Unticking clears the flag but KEEPS the date, so the record of
    when it was done survives an accidental click and comes back on re-tick.
    """
    if "is_completed" in payload:
        completed = bool(payload.get("is_completed"))
        values["is_completed"] = completed
        if completed:
            supplied = values.get("completed_date", existing_completed)
            if not supplied:
                values["completed_date"] = _dt.date.today()
        # Unticking deliberately leaves completed_date alone.
    elif "completed_date" in values:
        # A date typed directly into the field is itself a completion signal.
        values["is_completed"] = values["completed_date"] is not None
    return values


def due_date_summary() -> dict:
    """The `0/0 completed` counter — derived, never stored."""
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE is_completed) AS completed
            FROM accounts_payment_due_dates WHERE {_TENANT_PRED}
            """
        )
        row = cur.fetchone() or {}
        return {"total": int(row.get("total") or 0), "completed": int(row.get("completed") or 0)}
    finally:
        con.close()

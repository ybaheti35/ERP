"""
Solar Unit Generation & Main Power Supply — daily meter readings.

Replaces the operational workbook "Solar Unit Generation & Main Power Supply
Data For Software.xlsx". The workbook's arithmetic is reproduced exactly; this
module is the only place it is written down.

    PF               = (RSEB KWH - prev RSEB KWH) / (RSEB KVAH - prev RSEB KVAH)
    Solar 1 per day  = (Solar 1 KWH - prev Solar 1 KWH) * 160
    Solar 2 per day  = (Solar 2 KWH - prev Solar 2 KWH) * 60
    Total Unit       = Solar 1 per day + Solar 2 per day     (solar only, no RSEB)

"Previous" is NOT the preceding row. It is the most recent EARLIER date that
actually carries the meter this calculation needs, so Sundays, holidays and
blank days are stepped over — the workbook does exactly this
(D233 = (B233-B231)/(C233-C231), G241 = (E241-E238)*160).

Two consequences worth stating:

* The previous row is resolved PER METRIC, not once per row. A day that
  recorded solar but not RSEB is a valid previous reading for solar and not for
  PF, and find_previous_valid_reading() is asked separately for each.

* Validity is decided by the PRESENCE OF THE READING, never by day_type. That
  is what lets a Sunday the plant actually ran on count normally, while an
  empty weekday is skipped — day_type labels the row for humans, it does not
  drive arithmetic.

PF is not capped at 1. The workbook genuinely produces values above 1 and the
software reproduces the spreadsheet, not an opinion about power factor.

Everything is NUMERIC end to end and is serialised to JSON as a string. A
meter reading routed through a JSON float comes back as something other than
what was typed.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import audit
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Plant constants from the workbook. These are business multipliers, not
# derived physical quantities — they are not to be recomputed from anything.
SOLAR1_MULTIPLIER = Decimal("160")
SOLAR2_MULTIPLIER = Decimal("60")

DAY_NORMAL = "NORMAL"
DAY_SUNDAY = "SUNDAY"
DAY_HOLIDAY = "HOLIDAY"
DAY_NO_READING = "NO_READING"
DAY_TYPES = (DAY_NORMAL, DAY_SUNDAY, DAY_HOLIDAY, DAY_NO_READING)

# Meters a metric needs before it can be computed at all.
PF_FIELDS = ("rseb_kwh", "rseb_kvah")
SOLAR1_FIELDS = ("solar1_kwh",)
SOLAR2_FIELDS = ("solar2_kwh",)

# Accepted from a create/update body. The derived columns are deliberately
# absent: they are computed here and can never be set by a caller.
_INPUT_NUMERIC = ("rseb_kwh", "rseb_kvah", "solar1_kwh", "solar1_kvah",
                  "solar2_kwh", "solar2_kvah")
_DERIVED = ("rseb_pf", "solar1_per_day_unit", "solar2_per_day_unit", "total_unit")

_ALL_COLUMNS = (
    "id, reading_date, day_type, "
    "rseb_kwh, rseb_kvah, rseb_pf, "
    "solar1_kwh, solar1_kvah, solar1_per_day_unit, "
    "solar2_kwh, solar2_kvah, solar2_per_day_unit, "
    "total_unit, note, created_by_username, updated_by_username, updated_at"
)


def _get_conn():
    return tenancy.get_conn()


def _company_id() -> int:
    return tenancy.require_tenant_company_id()


# ─────────────────────────────────────────────────────────────────────────────
# Coercion / validation. Raises ValueError, which api_server renders as a 400.
# ─────────────────────────────────────────────────────────────────────────────

def _decimal(value, field: str, *, places: int = 6) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    if isinstance(value, float):
        value = repr(value)      # shortest round-trip, not the binary expansion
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


def _date(value, field: str = "Date") -> _dt.date:
    if isinstance(value, _dt.date):
        return value
    if not value or not isinstance(value, str):
        raise ValueError(f"{field} is required, in YYYY-MM-DD format.")
    try:
        return _dt.date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format.")


def _day_type(value) -> str:
    text = str(value or DAY_NORMAL).strip().upper().replace(" ", "_").replace("-", "_")
    if text not in DAY_TYPES:
        raise ValueError(f"Day Type must be one of: {', '.join(DAY_TYPES)}.")
    return text


def _serialise(value: Any):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _row(record) -> Optional[dict]:
    return None if record is None else {k: _serialise(v) for k, v in dict(record).items()}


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
            CREATE TABLE IF NOT EXISTS electricity_daily_readings (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                reading_date DATE NOT NULL,
                day_type TEXT NOT NULL DEFAULT 'NORMAL',
                rseb_kwh NUMERIC(18,6),
                rseb_kvah NUMERIC(18,6),
                rseb_pf NUMERIC(18,10),
                solar1_kwh NUMERIC(18,6),
                solar1_kvah NUMERIC(18,6),
                solar1_per_day_unit NUMERIC(18,6),
                solar2_kwh NUMERIC(18,6),
                solar2_kvah NUMERIC(18,6),
                solar2_per_day_unit NUMERIC(18,6),
                total_unit NUMERIC(18,6),
                note TEXT,
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            # One primary record per tenant per day. Also the importer's
            # idempotency key and the upsert conflict target.
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_electricity_reading_day "
            "ON electricity_daily_readings(company_id, reading_date)",
            "CREATE INDEX IF NOT EXISTS idx_electricity_reading_date "
            "ON electricity_daily_readings(company_id, reading_date DESC)",
        ):
            cur.execute(ddl)

        # ensure_tenant_schema() short-circuits on an already-migrated database
        # and never walks TENANT_TABLES, so a new table relying on it alone gets
        # no company_id trigger, inserts NULL, and becomes invisible to every
        # tenant-scoped read.
        tenancy.ensure_table_isolation(cur, "electricity_daily_readings")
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
# The calculations. Written once, here, and called from everywhere else.
# ─────────────────────────────────────────────────────────────────────────────

def find_previous_valid_reading(cur, company_id: int, reading_date: _dt.date,
                                required_fields: tuple[str, ...]) -> Optional[dict]:
    """
    The most recent reading STRICTLY BEFORE reading_date that carries every one
    of `required_fields`.

    Rows that lack them — Sundays, holidays, blank days, or a day where only the
    other plant was read — are stepped over by the NOT NULL test rather than by
    inspecting day_type, so a Sunday the plant genuinely ran on still counts.

    `required_fields` is a fixed module constant (PF_FIELDS / SOLAR1_FIELDS /
    SOLAR2_FIELDS), never caller-supplied text, so interpolating it is safe.
    """
    if not required_fields:
        return None
    not_null = " AND ".join(f"{f} IS NOT NULL" for f in required_fields)
    cur.execute(
        f"""
        SELECT {_ALL_COLUMNS}
        FROM electricity_daily_readings
        WHERE company_id = %s AND reading_date < %s AND {not_null}
        ORDER BY reading_date DESC
        LIMIT 1
        """,
        (company_id, reading_date),
    )
    return cur.fetchone()


def _has(row, fields: tuple[str, ...]) -> bool:
    return bool(row) and all(row.get(f) is not None for f in fields)


def calculate_rseb_pf(current, previous) -> Optional[Decimal]:
    """
    (KWH - prev KWH) / (KVAH - prev KVAH), full precision, never capped.

    None when either side is missing, and None — not an error — when the KVAH
    difference is zero, which is the meter simply not having moved.
    """
    if not _has(current, PF_FIELDS) or not _has(previous, PF_FIELDS):
        return None
    kvah_diff = Decimal(current["rseb_kvah"]) - Decimal(previous["rseb_kvah"])
    if kvah_diff == 0:
        return None
    kwh_diff = Decimal(current["rseb_kwh"]) - Decimal(previous["rseb_kwh"])
    # 10 places matches the rseb_pf column; the workbook's 119/73 keeps every
    # one of them (1.6301369863).
    return (kwh_diff / kvah_diff).quantize(Decimal("0.0000000001"))


def _solar_units(current, previous, field: str, multiplier: Decimal) -> Optional[Decimal]:
    if current is None or previous is None:
        return None
    if current.get(field) is None or previous.get(field) is None:
        return None
    return ((Decimal(current[field]) - Decimal(previous[field])) * multiplier
            ).quantize(Decimal("0.000001"))


def calculate_solar1_units(current, previous) -> Optional[Decimal]:
    return _solar_units(current, previous, "solar1_kwh", SOLAR1_MULTIPLIER)


def calculate_solar2_units(current, previous) -> Optional[Decimal]:
    return _solar_units(current, previous, "solar2_kwh", SOLAR2_MULTIPLIER)


def calculate_total_units(solar1: Optional[Decimal],
                          solar2: Optional[Decimal]) -> Optional[Decimal]:
    """
    Solar generation only — RSEB is deliberately not part of this total.

    Null when neither plant could be calculated. When only one could, that one
    is the total: treating an uncomputable plant as zero would understate the
    day's generation and read as though the plant produced nothing.
    """
    if solar1 is None and solar2 is None:
        return None
    return (solar1 or Decimal(0)) + (solar2 or Decimal(0))


def compute_derived(cur, company_id: int, row: dict) -> dict:
    """
    Every derived figure for one row, each against its own previous valid row.

    The three lookups are separate on purpose — see the module docstring.
    """
    pf_prev = (find_previous_valid_reading(cur, company_id, row["reading_date"], PF_FIELDS)
               if _has(row, PF_FIELDS) else None)
    s1_prev = (find_previous_valid_reading(cur, company_id, row["reading_date"], SOLAR1_FIELDS)
               if _has(row, SOLAR1_FIELDS) else None)
    s2_prev = (find_previous_valid_reading(cur, company_id, row["reading_date"], SOLAR2_FIELDS)
               if _has(row, SOLAR2_FIELDS) else None)

    solar1 = calculate_solar1_units(row, s1_prev)
    solar2 = calculate_solar2_units(row, s2_prev)
    return {
        "rseb_pf": calculate_rseb_pf(row, pf_prev),
        "solar1_per_day_unit": solar1,
        "solar2_per_day_unit": solar2,
        "total_unit": calculate_total_units(solar1, solar2),
        # Echoed back so the UI can show which day each figure was measured
        # against, which is the only way a skipped Sunday is explicable.
        "_basis": {
            "pf": _serialise(pf_prev["reading_date"]) if pf_prev else None,
            "solar1": _serialise(s1_prev["reading_date"]) if s1_prev else None,
            "solar2": _serialise(s2_prev["reading_date"]) if s2_prev else None,
        },
    }


def _store_derived(cur, company_id: int, row_id: int, derived: dict) -> None:
    cur.execute(
        """
        UPDATE electricity_daily_readings
           SET rseb_pf = %s, solar1_per_day_unit = %s, solar2_per_day_unit = %s,
               total_unit = %s, updated_at = NOW()
         WHERE id = %s AND company_id = %s
        """,
        (derived["rseb_pf"], derived["solar1_per_day_unit"],
         derived["solar2_per_day_unit"], derived["total_unit"], row_id, company_id),
    )


def recalculate_row(cur, company_id: int, row_id: int) -> Optional[dict]:
    """Recompute and persist one row's derived figures from its own basis."""
    cur.execute(
        f"SELECT {_ALL_COLUMNS} FROM electricity_daily_readings "
        f"WHERE id = %s AND company_id = %s",
        (row_id, company_id),
    )
    row = cur.fetchone()
    if not row:
        return None
    derived = compute_derived(cur, company_id, row)
    _store_derived(cur, company_id, row_id, derived)
    return derived


def recalculate_next_affected_readings(cur, company_id: int,
                                       from_date: _dt.date) -> list[str]:
    """
    Repair the rows downstream of a create, edit or delete on `from_date`.

    Only the NEXT valid row per metric can be affected. Its own successor is
    measured against it, not against the row that changed, so once that one row
    is corrected the chain is consistent again — no cascade, no full-table
    rewrite. Each metric is followed separately because each has its own idea of
    which later row is the next valid one.

    Returns the dates touched, for the caller to report.
    """
    touched: dict[int, _dt.date] = {}
    for fields in (PF_FIELDS, SOLAR1_FIELDS, SOLAR2_FIELDS):
        not_null = " AND ".join(f"{f} IS NOT NULL" for f in fields)
        cur.execute(
            f"""
            SELECT id, reading_date FROM electricity_daily_readings
            WHERE company_id = %s AND reading_date > %s AND {not_null}
            ORDER BY reading_date ASC
            LIMIT 1
            """,
            (company_id, from_date),
        )
        found = cur.fetchone()
        if found:
            touched[int(found["id"])] = found["reading_date"]

    for row_id in touched:
        recalculate_row(cur, company_id, row_id)
    return sorted(_serialise(d) for d in touched.values())


# ─────────────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────────────

def list_readings(year: Optional[int] = None, month: Optional[int] = None,
                  date_from=None, date_to=None, order: str = "desc") -> list[dict]:
    """
    Readings for a month, or for an explicit range when one is given.

    Never the whole table: this is daily data that will run to years.
    """
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []

    if date_from or date_to:
        if date_from:
            where.append("reading_date >= %s")
            params.append(_date(date_from, "From date"))
        if date_to:
            where.append("reading_date <= %s")
            params.append(_date(date_to, "To date"))
    elif year:
        year = int(year)
        if month:
            month = int(month)
            if not 1 <= month <= 12:
                raise ValueError("Month must be between 1 and 12.")
            where.append("EXTRACT(YEAR FROM reading_date) = %s "
                         "AND EXTRACT(MONTH FROM reading_date) = %s")
            params.extend([year, month])
        else:
            where.append("EXTRACT(YEAR FROM reading_date) = %s")
            params.append(year)

    direction = "ASC" if str(order).lower() == "asc" else "DESC"
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_ALL_COLUMNS} FROM electricity_daily_readings "
            f"WHERE {' AND '.join(where)} ORDER BY reading_date {direction}, id {direction}",
            params,
        )
        return [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()


def latest_reading() -> Optional[dict]:
    """
    The most recent row that actually carries a reading.

    Deliberately not simply the newest row: a trailing Sunday would otherwise
    become "the latest reading" and show a card full of blanks.
    """
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT {_ALL_COLUMNS} FROM electricity_daily_readings
            WHERE {_TENANT_PRED}
              AND (rseb_kwh IS NOT NULL OR solar1_kwh IS NOT NULL OR solar2_kwh IS NOT NULL)
            ORDER BY reading_date DESC LIMIT 1
            """
        )
        return _row(cur.fetchone())
    finally:
        con.close()


def monthly_summary(year: int, month: int) -> dict:
    """
    Month totals, aggregated in the database from the stored daily figures.

    AVG ignores NULL, so no-reading days are excluded from Average PF without
    needing a filter — which is exactly the requirement.
    """
    ensure_schema()
    year = int(year)
    month = int(month)
    if not 1 <= month <= 12:
        raise ValueError("Month must be between 1 and 12.")
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT COALESCE(SUM(solar1_per_day_unit), 0) AS solar1_total,
                   COALESCE(SUM(solar2_per_day_unit), 0) AS solar2_total,
                   COALESCE(SUM(total_unit), 0)          AS total_generated,
                   AVG(rseb_pf)                          AS avg_pf,
                   COUNT(*)                              AS day_count,
                   COUNT(rseb_pf)                        AS pf_day_count,
                   COUNT(*) FILTER (WHERE day_type <> 'NORMAL') AS non_reading_days
            FROM electricity_daily_readings
            WHERE {_TENANT_PRED}
              AND EXTRACT(YEAR FROM reading_date) = %s
              AND EXTRACT(MONTH FROM reading_date) = %s
            """,
            (year, month),
        )
        row = dict(cur.fetchone() or {})
    finally:
        con.close()
    return {
        "year": year,
        "month": month,
        "solar1_total": _serialise(row.get("solar1_total")),
        "solar2_total": _serialise(row.get("solar2_total")),
        "total_generated": _serialise(row.get("total_generated")),
        "avg_pf": _serialise(row.get("avg_pf")),
        "day_count": int(row.get("day_count") or 0),
        "pf_day_count": int(row.get("pf_day_count") or 0),
        "non_reading_days": int(row.get("non_reading_days") or 0),
    }


def preview(reading_date, readings: dict) -> dict:
    """
    What the derived figures WOULD be for these readings on this date.

    Backs the live preview in the Add/Edit form. It is the same code path the
    save uses, so the preview cannot drift from the stored result — and the save
    recomputes regardless, so this is convenience, never authority.
    """
    ensure_schema()
    target = _date(reading_date)
    row = {"reading_date": target}
    for field in _INPUT_NUMERIC:
        row[field] = _decimal(readings.get(field), field)

    company_id = _company_id()
    con = _get_conn()
    try:
        cur = con.cursor()
        derived = compute_derived(cur, company_id, row)
    finally:
        con.close()
    return {k: _serialise(v) if k != "_basis" else v for k, v in derived.items()}


def get_reading(row_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT {_ALL_COLUMNS} FROM electricity_daily_readings "
            f"WHERE id = %s AND {_TENANT_PRED}",
            (row_id,),
        )
        return _row(cur.fetchone())
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

def _clean_input(payload: dict) -> dict:
    """Validated column values. Derived keys in the body are ignored, not honoured."""
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    values: dict[str, Any] = {"day_type": _day_type(payload.get("day_type"))}
    for field in _INPUT_NUMERIC:
        values[field] = _decimal(payload.get(field), field.replace("_", " ").upper())
    note = payload.get("note")
    note = None if note in (None, "") else str(note).strip()[:500]
    values["note"] = note
    return values


def create_reading(payload: dict, actor: Optional[dict]) -> dict:
    """
    Record one day's readings.

    Derived figures are computed inside the transaction, from the database, and
    anything the browser sent for them is discarded — the live preview is a
    convenience and never the source of truth.
    """
    ensure_schema()
    reading_date = _date(payload.get("reading_date"))
    values = _clean_input(payload)
    company_id = _company_id()

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id FROM electricity_daily_readings
            WHERE company_id = %s AND reading_date = %s
            """,
            (company_id, reading_date),
        )
        if cur.fetchone():
            raise ValueError(
                f"A reading for {reading_date.isoformat()} already exists. Edit that row instead."
            )

        cur.execute(
            """
            INSERT INTO electricity_daily_readings
                (company_id, reading_date, day_type, rseb_kwh, rseb_kvah,
                 solar1_kwh, solar1_kvah, solar2_kwh, solar2_kvah, note,
                 created_by_username, updated_by_username)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            # company_id explicitly rather than via the BEFORE INSERT trigger: a
            # row that lands NULL saves fine and is then invisible to every
            # tenant-scoped read.
            (company_id, reading_date, values["day_type"],
             values["rseb_kwh"], values["rseb_kvah"],
             values["solar1_kwh"], values["solar1_kvah"],
             values["solar2_kwh"], values["solar2_kvah"], values["note"],
             (actor or {}).get("username"), (actor or {}).get("username")),
        )
        new_id = int(cur.fetchone()["id"])
        recalculate_row(cur, company_id, new_id)
        # Inserting into the middle of the series changes what the next valid
        # row is measured against, so that row is repaired too.
        affected = recalculate_next_affected_readings(cur, company_id, reading_date)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    result = get_reading(new_id)
    if result is not None:
        result["recalculated"] = affected
    return result


def update_reading(row_id: int, payload: dict, actor: Optional[dict]) -> dict:
    """
    Edit a historical reading and repair what depended on it.

    These figures are sequential, so changing an old row silently invalidates
    the next one. Both the edited row and the next valid row per metric are
    recomputed in the same transaction — including when the edit moves the row
    between NORMAL and a no-reading day type, which changes which rows are
    "previous" and "next" in the first place.
    """
    ensure_schema()
    values = _clean_input(payload)
    company_id = _company_id()

    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT id, reading_date FROM electricity_daily_readings "
            "WHERE id = %s AND company_id = %s FOR UPDATE",
            (row_id, company_id),
        )
        existing = cur.fetchone()
        if not existing:
            raise ValueError("Reading not found.")
        old_date = existing["reading_date"]

        new_date = old_date
        if payload.get("reading_date"):
            new_date = _date(payload.get("reading_date"))
            if new_date != old_date:
                cur.execute(
                    "SELECT id FROM electricity_daily_readings "
                    "WHERE company_id = %s AND reading_date = %s AND id <> %s",
                    (company_id, new_date, row_id),
                )
                if cur.fetchone():
                    raise ValueError(
                        f"A reading for {new_date.isoformat()} already exists."
                    )

        cur.execute(
            """
            UPDATE electricity_daily_readings
               SET reading_date = %s, day_type = %s, rseb_kwh = %s, rseb_kvah = %s,
                   solar1_kwh = %s, solar1_kvah = %s, solar2_kwh = %s, solar2_kvah = %s,
                   note = %s, updated_by_username = %s, updated_at = NOW()
             WHERE id = %s AND company_id = %s
            """,
            (new_date, values["day_type"], values["rseb_kwh"], values["rseb_kvah"],
             values["solar1_kwh"], values["solar1_kvah"],
             values["solar2_kwh"], values["solar2_kvah"], values["note"],
             (actor or {}).get("username"), row_id, company_id),
        )

        recalculate_row(cur, company_id, row_id)
        affected = set(recalculate_next_affected_readings(cur, company_id, new_date))
        if new_date != old_date:
            # Moving a row leaves a hole behind; whatever followed the old
            # position now measures against something else.
            affected |= set(recalculate_next_affected_readings(cur, company_id, old_date))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    result = get_reading(row_id)
    if result is not None:
        result["recalculated"] = sorted(affected)
    return result


def delete_reading(row_id: int) -> dict:
    """
    Remove a day and repair the rows that were measured against it.

    Without the repair the next valid row keeps a PF and a generation figure
    derived from a day that no longer exists.
    """
    ensure_schema()
    company_id = _company_id()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            "SELECT reading_date FROM electricity_daily_readings "
            "WHERE id = %s AND company_id = %s",
            (row_id, company_id),
        )
        found = cur.fetchone()
        if not found:
            raise ValueError("Reading not found.")
        gone_date = found["reading_date"]

        audit.capture(cur, "electricity_daily_readings", row_id)
        cur.execute(
            "DELETE FROM electricity_daily_readings WHERE id = %s AND company_id = %s",
            (row_id, company_id),
        )
        affected = recalculate_next_affected_readings(cur, company_id, gone_date)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"deleted": True, "reading_date": _serialise(gone_date), "recalculated": affected}


def upsert_imported_reading(cur, company_id: int, reading_date: _dt.date,
                            day_type: str, meters: dict, note: Optional[str]) -> bool:
    """
    Insert one historical row if that tenant/date is not already present.

    Used only by scripts/import_solar_readings.py. Returns True when a row was
    written. Existing rows are left completely alone, which is what makes
    re-running the import safe. Derived figures are NOT taken from the
    workbook — the caller recalculates them with this module's own logic once
    the whole series is loaded, so the software's arithmetic is authoritative.
    """
    cur.execute(
        "SELECT id FROM electricity_daily_readings WHERE company_id = %s AND reading_date = %s",
        (company_id, reading_date),
    )
    if cur.fetchone():
        return False
    cur.execute(
        """
        INSERT INTO electricity_daily_readings
            (company_id, reading_date, day_type, rseb_kwh, rseb_kvah,
             solar1_kwh, solar1_kvah, solar2_kwh, solar2_kvah, note,
             created_by_username, updated_by_username)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'import','import')
        """,
        (company_id, reading_date, day_type,
         meters.get("rseb_kwh"), meters.get("rseb_kvah"),
         meters.get("solar1_kwh"), meters.get("solar1_kvah"),
         meters.get("solar2_kwh"), meters.get("solar2_kvah"), note),
    )
    return True


def recalculate_all(cur, company_id: int) -> int:
    """
    Recompute every row's derived figures in date order. Import use only.

    In date order because each row's basis must already be settled when the next
    one is computed.
    """
    cur.execute(
        "SELECT id FROM electricity_daily_readings WHERE company_id = %s "
        "ORDER BY reading_date ASC",
        (company_id,),
    )
    ids = [int(r["id"]) for r in (cur.fetchall() or [])]
    for row_id in ids:
        recalculate_row(cur, company_id, row_id)
    return len(ids)

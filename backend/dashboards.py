"""
Dashboards — read-only aggregation over what the ERP already holds.

Five pages, shaped around the business flow rather than around the tables:

    overview     how the week is going, filtered to what your role can see
    inbound      purchase orders, approvals, supplier spend, receipts
    stock        value and quantity by status and grade, dead stock, movement
    production   planned vs actual, by machine, by shift, RM consumed
    outbound     order book, dispatches, payments, documents, licence use

WHY THE BACKEND DECLARES THE LAYOUT
Every page returns the same envelope — kpis, then a list of sections that are
either charts or tables. The browser has one generic renderer for that envelope,
so adding a panel later is a change here and nowhere else, and five pages do not
drift into five slightly different dialects of the same code.

THREE THINGS THIS MODULE REFUSES TO DO
  * It does not invent an exchange rate. export_entries carries a currency per
    row, so values are grouped BY currency and never summed across them. One
    number blending dollars and rupees is worse than two honest ones.
  * It does not hide bad data. The export date fields are free text (the ETD
    input's own placeholder is "e.g., 12 Jan 2026") so some rows cannot be read;
    the count of those is returned in `notes` and shown on the page. A dashboard
    that silently drops rows under-reports and nobody ever finds out.
  * It does not let one missing table blank a page. Each panel is wrapped, and a
    panel that fails is omitted with a note rather than taking the page down —
    the same approach the system-task generators use, which has already earned
    its keep once.

SNAPSHOTS
The IMS tables are CSV-loaded and versioned by import_runs: inventory_stock is
only meaningful for the newest run of module 'ims', inventory_in for 'ims_in',
and so on. Aggregating without that filter silently sums every import ever done.
_snapshot() is the single place that predicate is written.
"""

from __future__ import annotations

import datetime as _dt
import threading
import time
from decimal import Decimal
from typing import Any, Callable, Optional

import datefmt
import permissions
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED
_num = datefmt.numeric_sql
_ims_date = datefmt.ims_date_sql

PAGES = ("overview", "inbound", "stock", "production", "outbound")

PAGE_TITLES = {
    "overview": ("Overview", "Where the business stands today."),
    "inbound": ("Inbound", "Purchase orders, approvals, suppliers and receipts."),
    "stock": ("Stock", "What is on hand, what it is worth, and what is not moving."),
    "production": ("Production", "Planned against actual, by machine and by shift."),
    "outbound": ("Outbound", "Order book, dispatches, payments and documents."),
}

# Owned by permissions.py so the API route table and this module cannot disagree.
PAGE_MODULE = permissions.DASHBOARD_PAGE_MODULE

# Which IMS import_runs module versions each table.
_SNAPSHOT_MODULE = {
    "inventory_stock": "ims",
    "inventory_master": "ims_master",
    "inventory_in": "ims_in",
    "inventory_out": "ims_out",
    "inventory_rm": "ims_rm",
}

CACHE_TTL_SECONDS = 60
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    """
    Create erp_safe_date(). Read-only otherwise — the dashboards own no tables.
    """
    own = con is None
    if own:
        con = tenancy.get_conn()
    cur = con.cursor()
    try:
        cur.execute(datefmt.SAFE_DATE_FUNCTION)
        con.commit()
    finally:
        if own:
            con.close()


def _snapshot(table: str) -> str:
    """
    Restrict an IMS table to its newest import run.

    import_run_id is TEXT on these tables while import_runs.id is BIGINT, hence
    the ::text on the subquery — comparing them without it fails outright.
    """
    module = _SNAPSHOT_MODULE[table]
    return (
        f"{table}.import_run_id = (SELECT MAX(id)::text FROM import_runs "
        f"WHERE module = '{module}' AND {_TENANT_PRED})"
    )


def _f(value) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _kpi(label: str, value, *, unit: str = "", hint: str = "", tone: str = "") -> dict:
    return {"label": label, "value": value, "unit": unit, "hint": hint, "tone": tone}


def _chart(kind: str, title: str, series: list, *, unit: str = "", hint: str = "") -> dict:
    return {"type": kind, "title": title, "series": series, "unit": unit, "hint": hint}


def _table(title: str, columns: list, rows: list, *, empty: str = "Nothing to show.",
           hint: str = "") -> dict:
    return {"kind": "table", "title": title, "columns": columns, "rows": rows,
            "empty": empty, "hint": hint}


class _Builder:
    """Collects panels, swallowing the failure of any one of them."""

    def __init__(self, cur):
        self.cur = cur
        self.kpis: list[dict] = []
        self.sections: list[dict] = []
        self.notes: list[str] = []

    def safe(self, label: str, fn: Callable) -> Any:
        # A savepoint per panel: without it a failed query poisons the whole
        # transaction and every later panel fails too.
        name = f"dash_{abs(hash(label)) % 10**8}"
        self.cur.execute(f"SAVEPOINT {name}")
        try:
            result = fn()
            self.cur.execute(f"RELEASE SAVEPOINT {name}")
            return result
        except Exception as exc:  # noqa: BLE001
            self.cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
            self.notes.append(f"{label} could not be loaded: {str(exc)[:160]}")
            return None

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        self.cur.execute(sql, params)
        return [dict(r) for r in self.cur.fetchall()]

    def one(self, sql: str, params: tuple = ()) -> dict:
        self.cur.execute(sql, params)
        return dict(self.cur.fetchone() or {})


# ─────────────────────────────────────────────────────────────────────────────
# Stock
# ─────────────────────────────────────────────────────────────────────────────

_STOCK_STATUS_LABEL = {"active": "Active", "slow": "Slow moving", "dead": "Dead"}


def _stock_totals(b: _Builder) -> dict:
    return b.one(
        f"""
        SELECT SUM({_num('total_available')}) AS qty,
               SUM({_num('rm_cost')})         AS value,
               COUNT(*)                        AS items
          FROM inventory_stock
         WHERE {_TENANT_PRED} AND {_snapshot('inventory_stock')}
        """
    )


def _stock_by_status(b: _Builder) -> list[dict]:
    return b.rows(
        f"""
        SELECT COALESCE(NULLIF(status, ''), 'unclassified') AS status,
               SUM({_num('total_available')}) AS qty,
               SUM({_num('rm_cost')})         AS value,
               COUNT(*)                        AS items
          FROM inventory_stock
         WHERE {_TENANT_PRED} AND {_snapshot('inventory_stock')}
         GROUP BY 1 ORDER BY value DESC NULLS LAST
        """
    )


def _stock_by_grade(b: _Builder, limit: int = 10) -> list[dict]:
    return b.rows(
        f"""
        SELECT COALESCE(NULLIF(grade, ''), 'Ungraded') AS grade,
               SUM({_num('total_available')}) AS qty,
               SUM({_num('rm_cost')})         AS value
          FROM inventory_stock
         WHERE {_TENANT_PRED} AND {_snapshot('inventory_stock')}
         GROUP BY 1 ORDER BY qty DESC NULLS LAST LIMIT %s
        """,
        (limit,),
    )


def _stock_worst(b: _Builder, status: str, limit: int = 10) -> list[dict]:
    return b.rows(
        f"""
        SELECT product, grade,
               {_num('total_available')} AS qty,
               {_num('rm_cost')}         AS value,
               last_stock_update
          FROM inventory_stock
         WHERE {_TENANT_PRED} AND {_snapshot('inventory_stock')} AND status = %s
         ORDER BY {_num('rm_cost')} DESC NULLS LAST LIMIT %s
        """,
        (status, limit),
    )


def _movement_by_month(b: _Builder, months: int = 6) -> list[dict]:
    """
    Receipts against issues, by month.

    The IMS sheets store dates as DD/MM/YYYY text; ims_date_sql() parses only
    rows that match that shape and yields NULL for the rest, so a malformed row
    is excluded instead of aborting the query.
    """
    since = (_dt.date.today().replace(day=1)
             - _dt.timedelta(days=31 * (months - 1))).replace(day=1)
    return b.rows(
        f"""
        WITH moves AS (
            SELECT TO_CHAR({_ims_date('received_date')}, 'YYYY-MM') AS month,
                   {_num('qty')} AS qty, 'in' AS direction
              FROM inventory_in
             WHERE {_TENANT_PRED} AND {_snapshot('inventory_in')}
               AND {_ims_date('received_date')} >= %s
            UNION ALL
            SELECT TO_CHAR({_ims_date('date')}, 'YYYY-MM') AS month,
                   {_num('dispatch_qty')} AS qty, 'out' AS direction
              FROM inventory_out
             WHERE {_TENANT_PRED} AND {_snapshot('inventory_out')}
               AND {_ims_date('date')} >= %s
        )
        SELECT month,
               SUM(CASE WHEN direction = 'in'  THEN qty ELSE 0 END) AS qty_in,
               SUM(CASE WHEN direction = 'out' THEN qty ELSE 0 END) AS qty_out
          FROM moves WHERE month IS NOT NULL
         GROUP BY month ORDER BY month
        """,
        (since, since),
    )


def _build_stock(b: _Builder, *, brief: bool = False) -> None:
    totals = b.safe("Stock totals", lambda: _stock_totals(b)) or {}
    by_status = b.safe("Stock by status", lambda: _stock_by_status(b)) or []

    if totals.get("items"):
        b.kpis.append(_kpi("Stock value", _f(totals.get("value")), unit="₹",
                           hint=f"{int(totals.get('items') or 0)} items on hand"))
        b.kpis.append(_kpi("Stock quantity", _f(totals.get("qty")), unit="kg"))
        dead = next((r for r in by_status if r["status"] == "dead"), None)
        if dead:
            share = ((_f(dead.get("value")) or 0) / (_f(totals.get("value")) or 1)) * 100
            b.kpis.append(_kpi("Dead stock", _f(dead.get("value")), unit="₹",
                               tone="bad" if share >= 10 else "warn",
                               hint=f"{share:.0f}% of stock value"))
    else:
        b.notes.append("No stock snapshot found — has an IMS import been run?")

    if brief:
        if by_status:
            b.sections.append({"kind": "charts", "items": [
                _chart("donut", "Stock value by status",
                       [{"label": _STOCK_STATUS_LABEL.get(r["status"], r["status"].title()),
                         "value": _f(r.get("value")) or 0} for r in by_status], unit="₹"),
            ]})
        return

    charts = []
    if by_status:
        charts.append(_chart("donut", "Stock value by status",
                             [{"label": _STOCK_STATUS_LABEL.get(r["status"], r["status"].title()),
                               "value": _f(r.get("value")) or 0} for r in by_status], unit="₹"))
    grades = b.safe("Stock by grade", lambda: _stock_by_grade(b)) or []
    if grades:
        charts.append(_chart("hbars", "Top grades by quantity",
                             [{"label": r["grade"], "value": _f(r.get("qty")) or 0}
                              for r in grades], unit="kg"))
    movement = b.safe("Stock movement", lambda: _movement_by_month(b)) or []
    if movement:
        charts.append(_chart("group", "Receipts against issues",
                             [{"label": r["month"],
                               "values": [_f(r.get("qty_in")) or 0, _f(r.get("qty_out")) or 0]}
                              for r in movement],
                             unit="kg", hint="In / Out"))
    if charts:
        b.sections.append({"kind": "charts", "items": charts})

    for status, title, why in (
        ("dead", "Dead stock — highest value first",
         "Money sitting still. Each row is stock the IMS has classified as dead."),
        ("slow", "Slow moving — highest value first", ""),
    ):
        rows = b.safe(f"{title}", lambda s=status: _stock_worst(b, s)) or []
        b.sections.append(_table(
            title,
            ["Product", "Grade", "Quantity (kg)", "Value (₹)", "Last movement"],
            [[r.get("product"), r.get("grade"), _f(r.get("qty")), _f(r.get("value")),
              r.get("last_stock_update")] for r in rows],
            empty=f"No {status} stock — good.", hint=why))


# ─────────────────────────────────────────────────────────────────────────────
# Inbound
# ─────────────────────────────────────────────────────────────────────────────

def _po_totals(b: _Builder) -> dict:
    return b.one(
        f"""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE COALESCE(LOWER(approval_status), 'pending')
                                      NOT IN ('approved', 'rejected')) AS pending,
               COUNT(*) FILTER (WHERE LOWER(approval_status) = 'approved') AS approved,
               COUNT(*) FILTER (WHERE created_at >= date_trunc('month', NOW())) AS this_month
          FROM po_headers WHERE {_TENANT_PRED}
        """
    )


def _po_value_by_month(b: _Builder, months: int = 6) -> list[dict]:
    return b.rows(
        f"""
        SELECT TO_CHAR(date_trunc('month', h.created_at), 'YYYY-MM') AS month,
               SUM({_num('l.amount')}) AS value,
               COUNT(DISTINCT h.id)     AS orders
          FROM po_headers h
          LEFT JOIN po_line_items l ON l.po_id = h.id
         WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND h.created_at >= date_trunc('month', NOW()) - INTERVAL '%s months'
         GROUP BY 1 ORDER BY 1
        """,
        (months - 1,),
    )


def _po_top_suppliers(b: _Builder, limit: int = 10) -> list[dict]:
    return b.rows(
        f"""
        SELECT COALESCE(NULLIF(h.supplier_name, ''), 'Unnamed') AS supplier,
               SUM({_num('l.amount')}) AS value,
               COUNT(DISTINCT h.id)     AS orders
          FROM po_headers h
          LEFT JOIN po_line_items l ON l.po_id = h.id
         WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
         GROUP BY 1 HAVING SUM({_num('l.amount')}) > 0
         ORDER BY value DESC NULLS LAST LIMIT %s
        """,
        (limit,),
    )


def _po_awaiting(b: _Builder, limit: int = 15) -> list[dict]:
    return b.rows(
        f"""
        SELECT h.voucher_no, h.supplier_name, h.po_date, h.created_at,
               SUM({_num('l.amount')}) AS value
          FROM po_headers h
          LEFT JOIN po_line_items l ON l.po_id = h.id
         WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND COALESCE(LOWER(h.approval_status), 'pending') NOT IN ('approved', 'rejected')
         GROUP BY h.id, h.voucher_no, h.supplier_name, h.po_date, h.created_at
         ORDER BY h.created_at LIMIT %s
        """,
        (limit,),
    )


def _gst_input_this_month(b: _Builder) -> dict:
    return b.one(
        f"""
        SELECT SUM({_num('l.cgst_amount')} + {_num('l.sgst_amount')}
                   + {_num('l.igst_amount')}) AS gst,
               SUM({_num('l.amount')})         AS taxable
          FROM po_headers h
          JOIN po_line_items l ON l.po_id = h.id
         WHERE h.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND h.created_at >= date_trunc('month', NOW())
        """
    )


def _receipts_by_month(b: _Builder, months: int = 6) -> list[dict]:
    since = (_dt.date.today().replace(day=1)
             - _dt.timedelta(days=31 * (months - 1))).replace(day=1)
    return b.rows(
        f"""
        SELECT TO_CHAR({_ims_date('received_date')}, 'YYYY-MM') AS month,
               SUM({_num('qty')}) AS qty,
               COUNT(*)            AS lines
          FROM inventory_in
         WHERE {_TENANT_PRED} AND {_snapshot('inventory_in')}
           AND {_ims_date('received_date')} >= %s
         GROUP BY 1 ORDER BY 1
        """,
        (since,),
    )


def _build_inbound(b: _Builder, *, brief: bool = False) -> None:
    totals = b.safe("Purchase order totals", lambda: _po_totals(b)) or {}
    if totals:
        b.kpis.append(_kpi("PO approvals pending", int(totals.get("pending") or 0),
                           tone="warn" if (totals.get("pending") or 0) else "",
                           hint="Nothing can be received against an unapproved order"))
        if not brief:
            b.kpis.append(_kpi("Purchase orders this month", int(totals.get("this_month") or 0)))
            b.kpis.append(_kpi("Purchase orders on record", int(totals.get("total") or 0)))

    if not brief:
        gst = b.safe("GST input", lambda: _gst_input_this_month(b)) or {}
        if gst.get("taxable"):
            b.kpis.append(_kpi("Purchases this month", _f(gst.get("taxable")), unit="₹",
                               hint=f"GST input ₹{_f(gst.get('gst')) or 0:,.0f}"))

    if brief:
        return

    charts = []
    by_month = b.safe("PO value by month", lambda: _po_value_by_month(b)) or []
    if by_month:
        charts.append(_chart("bars", "Purchase order value by month",
                             [{"label": r["month"], "value": _f(r.get("value")) or 0}
                              for r in by_month], unit="₹"))
    receipts = b.safe("Receipts by month", lambda: _receipts_by_month(b)) or []
    if receipts:
        charts.append(_chart("bars", "Goods received by month",
                             [{"label": r["month"], "value": _f(r.get("qty")) or 0}
                              for r in receipts], unit="kg"))
    suppliers = b.safe("Top suppliers", lambda: _po_top_suppliers(b)) or []
    if suppliers:
        charts.append(_chart("hbars", "Top suppliers by order value",
                             [{"label": r["supplier"], "value": _f(r.get("value")) or 0}
                              for r in suppliers], unit="₹"))
    if charts:
        b.sections.append({"kind": "charts", "items": charts})

    awaiting = b.safe("PO approvals pending", lambda: _po_awaiting(b)) or []
    b.sections.append(_table(
        "Purchase orders awaiting approval",
        ["Voucher", "Supplier", "PO date", "Value (₹)", "Raised"],
        [[r.get("voucher_no"), r.get("supplier_name"), r.get("po_date"),
          _f(r.get("value")),
          r["created_at"].strftime("%d %b %Y") if r.get("created_at") else None]
         for r in awaiting],
        empty="Nothing waiting — the desk is clear.",
        hint="Oldest first. These block receiving."))


# ─────────────────────────────────────────────────────────────────────────────
# Production
# ─────────────────────────────────────────────────────────────────────────────

def _production_totals(b: _Builder) -> dict:
    return b.one(
        f"""
        SELECT COUNT(DISTINCT e.id) AS entries,
               COUNT(DISTINCT e.job_card_id) AS job_cards,
               SUM({_num('m.planned_qty')}) AS planned,
               SUM({_num('m.actual_qty')})  AS actual
          FROM production_job_card_entries e
          JOIN production_job_cards j ON j.id = e.job_card_id
          LEFT JOIN production_job_card_entry_machines m ON m.entry_id = e.id
         WHERE j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND e.job_date >= date_trunc('month', CURRENT_DATE)
        """
    )


def _production_by_month(b: _Builder, months: int = 6) -> list[dict]:
    return b.rows(
        f"""
        SELECT TO_CHAR(date_trunc('month', e.job_date), 'YYYY-MM') AS month,
               SUM({_num('m.planned_qty')}) AS planned,
               SUM({_num('m.actual_qty')})  AS actual
          FROM production_job_card_entries e
          JOIN production_job_cards j ON j.id = e.job_card_id
          LEFT JOIN production_job_card_entry_machines m ON m.entry_id = e.id
         WHERE j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND e.job_date >= date_trunc('month', CURRENT_DATE) - INTERVAL '%s months'
         GROUP BY 1 ORDER BY 1
        """,
        (months - 1,),
    )


def _production_by_shift(b: _Builder) -> list[dict]:
    return b.rows(
        f"""
        SELECT COALESCE(NULLIF(e.shift, ''), 'Unspecified') AS shift,
               SUM({_num('m.actual_qty')}) AS actual
          FROM production_job_card_entries e
          JOIN production_job_cards j ON j.id = e.job_card_id
          LEFT JOIN production_job_card_entry_machines m ON m.entry_id = e.id
         WHERE j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
           AND e.job_date >= CURRENT_DATE - INTERVAL '90 days'
         GROUP BY 1 HAVING SUM({_num('m.actual_qty')}) > 0
         ORDER BY actual DESC
        """
    )


def _production_recent(b: _Builder, limit: int = 15) -> list[dict]:
    return b.rows(
        f"""
        SELECT e.job_date, e.shift, e.operator_name, e.lot_number, e.packing_type,
               SUM({_num('m.actual_qty')}) AS actual
          FROM production_job_card_entries e
          JOIN production_job_cards j ON j.id = e.job_card_id
          LEFT JOIN production_job_card_entry_machines m ON m.entry_id = e.id
         WHERE j.company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
         GROUP BY e.id, e.job_date, e.shift, e.operator_name, e.lot_number, e.packing_type
         ORDER BY e.job_date DESC NULLS LAST, e.id DESC LIMIT %s
        """,
        (limit,),
    )


def _build_production(b: _Builder, *, brief: bool = False) -> None:
    totals = b.safe("Production totals", lambda: _production_totals(b)) or {}
    planned, actual = _f(totals.get("planned")) or 0, _f(totals.get("actual")) or 0
    if totals.get("entries"):
        b.kpis.append(_kpi("Produced this month", actual, unit="kg",
                           hint=(f"{actual / planned * 100:.0f}% of {planned:,.0f} kg planned"
                                 if planned else "No plan recorded")))
        if not brief:
            b.kpis.append(_kpi("Job card entries this month", int(totals.get("entries") or 0),
                               hint=f"{int(totals.get('job_cards') or 0)} job cards"))
    else:
        b.notes.append("No production entries recorded this month.")

    if brief:
        return

    charts = []
    by_month = b.safe("Production by month", lambda: _production_by_month(b)) or []
    if by_month:
        charts.append(_chart("group", "Planned against actual",
                             [{"label": r["month"],
                               "values": [_f(r.get("planned")) or 0, _f(r.get("actual")) or 0]}
                              for r in by_month],
                             unit="kg", hint="Planned / Actual"))
    by_shift = b.safe("Production by shift", lambda: _production_by_shift(b)) or []
    if by_shift:
        charts.append(_chart("donut", "Output by shift (90 days)",
                             [{"label": r["shift"], "value": _f(r.get("actual")) or 0}
                              for r in by_shift], unit="kg"))
    if charts:
        b.sections.append({"kind": "charts", "items": charts})

    recent = b.safe("Recent production", lambda: _production_recent(b)) or []
    b.sections.append(_table(
        "Recent production entries",
        ["Date", "Shift", "Operator", "Lot", "Packing", "Actual (kg)"],
        [[r["job_date"].strftime("%d %b %Y") if r.get("job_date") else None,
          r.get("shift"), r.get("operator_name"), r.get("lot_number"),
          r.get("packing_type"), _f(r.get("actual"))] for r in recent],
        empty="No production entries yet."))


# ─────────────────────────────────────────────────────────────────────────────
# Outbound
# ─────────────────────────────────────────────────────────────────────────────

# Pulled and aggregated in Python rather than SQL: every date on this table is
# free text, so grouping by month has to go through datefmt. The cap is a
# backstop against an unexpectedly large table; if it bites, the page says so.
_EXPORT_ROW_CAP = 20000


def _export_rows(b: _Builder) -> list[dict]:
    return b.rows(
        f"""
        SELECT id, party, product, unit, order_qty, dispatch_qty, pending_qty, rate,
               currency, invoice, inv_date, etd, eta, final_docs_sent, payment_status,
               payment_received, balance_payment, payment_date, brc_status, advance_lic,
               bl_number, container, created_at
          FROM export_entries WHERE {_TENANT_PRED}
         ORDER BY id DESC LIMIT %s
        """,
        (_EXPORT_ROW_CAP,),
    )


def _money_by_currency(rows: list[dict], qty_field: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in rows:
        currency = (r.get("currency") or "").strip().upper() or "—"
        qty = _f(r.get(qty_field)) or 0
        rate = _f(r.get("rate")) or 0
        out[currency] = out.get(currency, 0) + qty * rate
    return {k: v for k, v in out.items() if v}


def _build_outbound(b: _Builder, *, brief: bool = False) -> None:
    rows = b.safe("Export entries", lambda: _export_rows(b))
    if rows is None:
        return
    if len(rows) >= _EXPORT_ROW_CAP:
        b.notes.append(f"Showing the most recent {_EXPORT_ROW_CAP:,} export lines only.")
    if not rows:
        b.notes.append("No export entries recorded yet.")
        return

    datefmt.parse_all(rows, "etd", "inv_date", "payment_date")
    unreadable = sum(1 for r in rows
                     if r.get("etd_d") is None and (r.get("etd") or "").strip())
    if unreadable:
        b.notes.append(
            f"{unreadable} export line(s) have an ETD that could not be read, so they are "
            "missing from the monthly charts. The ETD field accepts free text — switching "
            "it to a date picker would fix this permanently.")

    today = _dt.date.today()
    month_start = today.replace(day=1)

    pending_qty = sum(_f(r.get("pending_qty")) or 0 for r in rows)
    dispatched_month = sum(
        _f(r.get("dispatch_qty")) or 0 for r in rows
        if r.get("etd_d") and r["etd_d"] >= month_start)
    outstanding = {}
    for r in rows:
        balance = _f(r.get("balance_payment")) or 0
        if balance > 0:
            currency = (r.get("currency") or "").strip().upper() or "—"
            outstanding[currency] = outstanding.get(currency, 0) + balance
    docs_pending = [r for r in rows
                    if not (r.get("final_docs_sent") or "").strip()
                    and r.get("etd_d") and (today - r["etd_d"]).days > 21]

    b.kpis.append(_kpi("Pending to dispatch", pending_qty, unit="kg",
                       hint="Ordered but not yet shipped"))
    b.kpis.append(_kpi("Dispatched this month", dispatched_month, unit="kg"))
    if outstanding:
        # One KPI per currency: summing across them would be meaningless.
        for currency, amount in sorted(outstanding.items(), key=lambda x: -x[1])[:2]:
            b.kpis.append(_kpi(f"Payment outstanding ({currency})", amount, unit=currency,
                               tone="warn"))
    b.kpis.append(_kpi("Shipments missing documents", len(docs_pending),
                       tone="bad" if docs_pending else "",
                       hint="Shipped over 21 days ago, final documents not sent"))

    if brief:
        return

    charts = []
    by_month: dict[str, float] = {}
    for r in rows:
        if r.get("etd_d"):
            key = r["etd_d"].strftime("%Y-%m")
            by_month[key] = by_month.get(key, 0) + (_f(r.get("dispatch_qty")) or 0)
    recent_months = sorted(by_month)[-6:]
    if recent_months:
        charts.append(_chart("bars", "Dispatched by month",
                             [{"label": m, "value": by_month[m]} for m in recent_months],
                             unit="kg"))

    by_buyer: dict[str, float] = {}
    for r in rows:
        party = (r.get("party") or "").strip() or "Unnamed"
        by_buyer[party] = by_buyer.get(party, 0) + (_f(r.get("dispatch_qty")) or 0)
    top_buyers = sorted(by_buyer.items(), key=lambda x: -x[1])[:10]
    if top_buyers:
        charts.append(_chart("hbars", "Top buyers by quantity shipped",
                             [{"label": k, "value": v} for k, v in top_buyers if v], unit="kg"))

    by_status: dict[str, int] = {}
    for r in rows:
        status = (r.get("payment_status") or "").strip().title() or "Not set"
        by_status[status] = by_status.get(status, 0) + 1
    if by_status:
        charts.append(_chart("donut", "Lines by payment status",
                             [{"label": k, "value": v} for k, v in
                              sorted(by_status.items(), key=lambda x: -x[1])]))
    if charts:
        b.sections.append({"kind": "charts", "items": charts})

    value_by_currency = _money_by_currency(rows, "dispatch_qty")
    if value_by_currency:
        b.sections.append(_table(
            "Shipped value by currency",
            ["Currency", "Value"],
            [[k, v] for k, v in sorted(value_by_currency.items(), key=lambda x: -x[1])],
            hint="Deliberately not converted to a single total — no exchange rate is "
                 "stored, and a blended number would be fiction."))

    b.sections.append(_table(
        "Shipped, documents still not sent",
        ["Invoice", "Buyer", "Shipped", "Days", "Quantity (kg)", "B/L"],
        [[r.get("invoice"), r.get("party"),
          r["etd_d"].strftime("%d %b %Y"), (today - r["etd_d"]).days,
          _f(r.get("dispatch_qty")), r.get("bl_number")]
         for r in sorted(docs_pending, key=lambda r: r["etd_d"])[:15]],
        empty="Every shipment has its documents away.",
        hint="Over 21 days since shipping."))

    overdue_pay = [r for r in rows
                   if (_f(r.get("balance_payment")) or 0) > 0
                   and r.get("etd_d") and (today - r["etd_d"]).days > 60]
    b.sections.append(_table(
        "Payments outstanding over 60 days",
        ["Invoice", "Buyer", "Shipped", "Days", "Balance", "Currency"],
        [[r.get("invoice"), r.get("party"), r["etd_d"].strftime("%d %b %Y"),
          (today - r["etd_d"]).days, _f(r.get("balance_payment")),
          (r.get("currency") or "").upper()]
         for r in sorted(overdue_pay, key=lambda r: r["etd_d"])[:15]],
        empty="Nothing outstanding beyond 60 days."))


# ─────────────────────────────────────────────────────────────────────────────
# Overview
# ─────────────────────────────────────────────────────────────────────────────

def _expiries(b: _Builder) -> list[dict]:
    """Licences and policies running out, in one list, soonest first."""
    out: list[dict] = []
    licences = b.safe("Licence expiries", lambda: b.rows(
        f"""
        SELECT license_no AS ref, COALESCE(validity_extended, validity) AS expires
          FROM advance_licenses
         WHERE {_TENANT_PRED} AND COALESCE(validity_extended, validity) IS NOT NULL
           AND COALESCE(validity_extended, validity) <= CURRENT_DATE + 90
         ORDER BY 2 LIMIT 10
        """)) or []
    for r in licences:
        out.append({"kind": "Advance licence", "ref": r["ref"], "expires": r["expires"]})
    policies = b.safe("Policy expiries", lambda: b.rows(
        f"""
        SELECT COALESCE(policy_no, insurance_type) AS ref, expiry_date AS expires
          FROM insurance_policies
         WHERE {_TENANT_PRED} AND expiry_date IS NOT NULL
           AND expiry_date <= CURRENT_DATE + 90
         ORDER BY 2 LIMIT 10
        """)) or []
    for r in policies:
        out.append({"kind": "Insurance", "ref": r["ref"], "expires": r["expires"]})
    return sorted(out, key=lambda r: r["expires"])[:12]


def _task_summary(b: _Builder, user_id) -> dict:
    if user_id is None:
        return {}
    return b.one(
        f"""
        SELECT COUNT(*) FILTER (WHERE assignee_user_id = %s) AS mine,
               COUNT(*) FILTER (WHERE assignee_user_id = %s AND due_date < CURRENT_DATE)
                   AS overdue,
               COUNT(*) FILTER (WHERE status = 'review' AND assigned_by_user_id = %s)
                   AS awaiting_review
          FROM tasks
         WHERE {_TENANT_PRED} AND status = ANY(ARRAY['open','in_progress','blocked','review'])
        """,
        (int(user_id), int(user_id), int(user_id)),
    )


def _pi_awaiting(b: _Builder) -> dict:
    return b.one(
        f"""
        SELECT COUNT(*) AS pending FROM customer_pi_uploads
         WHERE {_TENANT_PRED}
           AND COALESCE(LOWER(approval_status), 'pending') <> 'approved'
           AND COALESCE(LOWER(extraction_status), '') <> 'failed'
        """
    )


def _build_overview(b: _Builder, session_user: Optional[dict]) -> None:
    role = permissions.normalize_role((session_user or {}).get("role"))
    is_owner = role == permissions.ROLE_OWNER

    def may_page(page: str) -> bool:
        """
        One rule, shared with visible_pages() and the API route table: a panel
        appears on the overview only if this role could open the page it
        summarises. Otherwise the overview becomes a way to see figures the user
        is blocked from anywhere else.
        """
        return is_owner or permissions.staff_has(role, PAGE_MODULE[page], "view")

    # Personal first — the reason most people open a dashboard is "what is on me".
    tasks_row = b.safe("Your tasks", lambda: _task_summary(b, (session_user or {}).get("user_id"))) or {}
    if tasks_row:
        overdue = int(tasks_row.get("overdue") or 0)
        b.kpis.append(_kpi("Your open tasks", int(tasks_row.get("mine") or 0),
                           tone="bad" if overdue else "",
                           hint=f"{overdue} overdue" if overdue else "None overdue"))
        review = int(tasks_row.get("awaiting_review") or 0)
        if review:
            b.kpis.append(_kpi("Waiting for your sign-off", review, tone="warn"))

    if may_page("stock"):
        _build_stock(b, brief=True)
    if may_page("inbound"):
        _build_inbound(b, brief=True)
    if may_page("production"):
        _build_production(b, brief=True)
    if may_page("outbound"):
        _build_outbound(b, brief=True)

    if is_owner or permissions.staff_has(role, "po_approvals", "view"):
        pi = b.safe("PI approvals pending", lambda: _pi_awaiting(b)) or {}
        if pi:
            b.kpis.append(_kpi("PI approvals pending", int(pi.get("pending") or 0),
                               tone="warn" if (pi.get("pending") or 0) else ""))

    if may_page("outbound"):
        expiries = _expiries(b) or []
        b.sections.append(_table(
            "Expiring within 90 days",
            ["What", "Reference", "Expires", "Days left"],
            [[r["kind"], r["ref"], r["expires"].strftime("%d %b %Y"),
              (r["expires"] - _dt.date.today()).days] for r in expiries],
            empty="Nothing expiring in the next 90 days.",
            hint="Licences and insurance policies. Each one also raises a task."))


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

_BUILDERS = {
    "inbound": lambda b, u: _build_inbound(b),
    "stock": lambda b, u: _build_stock(b),
    "production": lambda b, u: _build_production(b),
    "outbound": lambda b, u: _build_outbound(b),
    "overview": _build_overview,
}


def visible_pages(session_user: Optional[dict]) -> list[dict]:
    """
    The tab strip: only pages whose underlying data this role may see.

    Deliberately computed from PAGE_MODULE alone, with no extra fallbacks. An
    earlier version widened `production` to anyone holding production_sheet and
    `inbound` to anyone holding orders, which offered the export desk a
    Production tab that the API — which gates on job_card — then refused. A tab
    that 403s when clicked is worse than no tab, so the strip mirrors the route
    table exactly and there is one rule, not two.
    """
    role = permissions.normalize_role((session_user or {}).get("role"))
    is_owner = role == permissions.ROLE_OWNER
    out = []
    for page in PAGES:
        module = PAGE_MODULE[page]
        allowed = is_owner or permissions.staff_has(role, module, "view")
        if allowed:
            title, subtitle = PAGE_TITLES[page]
            out.append({"page": page, "title": title, "subtitle": subtitle})
    return out


def build(page: str, session_user: Optional[dict], *, fresh: bool = False) -> dict:
    if page not in PAGES:
        raise ValueError(f"Unknown dashboard: {page}")
    company_id = tenancy.require_tenant_company_id()
    ensure_schema()

    # Cached per company AND per role: the overview's panels depend on the role,
    # so a shared key would serve one role another's figures.
    role = permissions.normalize_role((session_user or {}).get("role"))
    user_id = (session_user or {}).get("user_id")
    key = (company_id, page, role, user_id)

    if not fresh:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and (time.time() - hit[0]) < CACHE_TTL_SECONDS:
                payload = dict(hit[1])
                payload["cached"] = True
                payload["age_seconds"] = int(time.time() - hit[0])
                return payload

    con = tenancy.get_conn()
    try:
        cur = con.cursor()
        b = _Builder(cur)
        _BUILDERS[page](b, session_user)
        # Read-only, but the savepoints opened per panel need closing out.
        con.commit()
    finally:
        con.close()

    title, subtitle = PAGE_TITLES[page]
    payload = {
        "page": page,
        "title": title,
        "subtitle": subtitle,
        "kpis": b.kpis,
        "sections": b.sections,
        "notes": b.notes,
        "pages": visible_pages(session_user),
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "cached": False,
        "age_seconds": 0,
    }
    with _cache_lock:
        _cache[key] = (time.time(), payload)
    return payload

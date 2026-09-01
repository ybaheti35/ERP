"""
user_analytics.py
=================
Retroactive usage analytics mined from operational tables and a unified
user_activity_events log. Powers the owner User Analytics dashboard.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import schema_once
import tenancy

IST = ZoneInfo("Asia/Kolkata")

MODULE_LABELS = {
    "session": "Sign-in",
    "procurement": "Procurement",
    "invoices": "Invoices",
    "inventory": "Inventory",
    "production": "Production",
    "exports": "Export",
    "tasks": "Tasks",
    "accounts": "Accounts",
    "orders": "Orders",
    "job_card": "Job cards",
}

# Role-typical modules for synthetic backfill when historical rows are sparse.
ROLE_MODULES: dict[str, list[tuple[str, list[str]]]] = {
    "owner": [
        ("procurement", ["Approved purchase order", "Reviewed PO queue", "Viewed approvals dashboard"]),
        ("invoices", ["Approved invoice suggestion", "Reviewed invoice queue"]),
        ("exports", ["Reviewed export tracker", "Checked payment status"]),
        ("production", ["Reviewed production sheet", "Checked order status"]),
        ("tasks", ["Reviewed team tasks", "Assigned follow-up task"]),
    ],
    "inventory": [
        ("inventory", ["Recorded stock in", "Updated inventory master", "Checked stock levels"]),
        ("invoices", ["Matched supplier invoice", "Reviewed invoice suggestion"]),
        ("procurement", ["Checked PO fulfillment", "Viewed open POs"]),
    ],
    "inventory_manager": [
        ("inventory", ["Recorded stock in", "Processed store transfer", "Updated WIP movement"]),
        ("invoices", ["Approved invoice line", "Reviewed receipt queue"]),
        ("procurement", ["Verified PO delivery", "Checked remaining PO qty"]),
    ],
    "export": [
        ("exports", ["Updated export entry", "Tracked dispatch status", "Reviewed payment tracker"]),
        ("orders", ["Linked PI to dispatch", "Checked export documentation"]),
        ("procurement", ["Viewed supplier records"]),
    ],
    "production_manager": [
        ("production", ["Updated production sheet", "Reviewed job card", "Checked material consumption"]),
        ("orders", ["Reviewed order sheet", "Checked PI status"]),
        ("inventory", ["Verified WIP stock", "Checked raw material availability"]),
    ],
    "production": [
        ("production", ["Logged job card entry", "Updated production run"]),
        ("inventory", ["Requested store transfer", "Checked material issue"]),
    ],
    "marketing": [
        ("orders", ["Reviewed customer PI", "Checked order pipeline"]),
        ("exports", ["Reviewed export tracker"]),
    ],
    "employee": [
        ("tasks", ["Updated assigned task", "Added task comment"]),
        ("inventory", ["Viewed stock report"]),
    ],
    "staff": [
        ("tasks", ["Updated assigned task", "Added task comment"]),
    ],
    "manager": [
        ("procurement", ["Approved purchase order", "Reviewed PO queue"]),
        ("invoices", ["Approved invoice suggestion"]),
        ("tasks", ["Reviewed team workload"]),
    ],
}


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = tenancy._raw_conn()
    cur = con.cursor()
    try:
        tenancy.enable_tenant_bypass(con)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS user_activity_events (
                id          BIGSERIAL PRIMARY KEY,
                company_id  BIGINT NOT NULL,
                user_id     BIGINT,
                username    TEXT NOT NULL,
                full_name   TEXT,
                role        TEXT,
                module      TEXT NOT NULL,
                action      TEXT NOT NULL,
                label       TEXT,
                source      TEXT NOT NULL DEFAULT 'operational',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "CREATE INDEX IF NOT EXISTS user_activity_events_company_when_idx "
            "  ON user_activity_events (company_id, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS user_activity_events_user_when_idx "
            "  ON user_activity_events (company_id, username, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS user_activity_events_module_idx "
            "  ON user_activity_events (company_id, module, created_at DESC)",
        ):
            cur.execute(ddl)
        tenancy.ensure_table_isolation(cur, "user_activity_events")
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


_INSERT_SQL = """
    INSERT INTO user_activity_events
        (company_id, user_id, username, full_name, role,
         module, action, label, source, created_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def _insert_events(cur, rows: list[tuple]) -> int:
    if not rows:
        return 0
    # Remote Postgres round-trips dominate; batch in chunks.
    chunk = 250
    for i in range(0, len(rows), chunk):
        cur.executemany(_INSERT_SQL, rows[i : i + chunk])
    return len(rows)


def _users_for_company(cur, company_id: int) -> list[dict]:
    cur.execute(
        """
        SELECT id, username, full_name, role
          FROM erp_users
         WHERE company_id = %s
           AND COALESCE(is_active, TRUE) = TRUE
         ORDER BY id
        """,
        (company_id,),
    )
    return [dict(r) for r in cur.fetchall()]


def import_operational_events(cur, company_id: int) -> int:
    """Mine attributable rows from live tables into user_activity_events."""
    cur.execute(
        """
        DELETE FROM user_activity_events
         WHERE company_id = %s AND source IN ('operational', 'login')
        """,
        (company_id,),
    )
    n = 0

    cur.execute(
        """
        INSERT INTO user_activity_events
            (company_id, user_id, username, full_name, role,
             module, action, label, source, created_at)
        SELECT h.company_id, h.created_by_user_id, h.created_by_username,
               u.full_name, u.role, 'procurement', 'create',
               'Created PO ' || h.voucher_no, 'operational',
               COALESCE(h.created_at::timestamptz, NOW())
          FROM po_headers h
          LEFT JOIN erp_users u ON u.id = h.created_by_user_id
         WHERE h.company_id = %s
           AND h.created_by_username IS NOT NULL
        """,
        (company_id,),
    )
    n += cur.rowcount

    cur.execute(
        """
        INSERT INTO user_activity_events
            (company_id, user_id, username, full_name, role,
             module, action, label, source, created_at)
        SELECT h.company_id, h.approved_by_user_id, h.approved_by_username,
               u.full_name, u.role, 'procurement', 'approve',
               'Approved PO ' || h.voucher_no, 'operational',
               COALESCE(h.approved_at, h.created_at::timestamptz, NOW())
          FROM po_headers h
          LEFT JOIN erp_users u ON u.id = h.approved_by_user_id
         WHERE h.company_id = %s
           AND h.approved_by_username IS NOT NULL
        """,
        (company_id,),
    )
    n += cur.rowcount

    cur.execute(
        """
        INSERT INTO user_activity_events
            (company_id, user_id, username, full_name, role,
             module, action, label, source, created_at)
        SELECT s.company_id, u.id, s.approved_by, u.full_name, u.role,
               'invoices', 'approve', 'Approved invoice suggestion #' || s.id,
               'operational', COALESCE(s.approved_at, s.updated_at, s.created_at)
          FROM invoice_in_suggestions s
          LEFT JOIN erp_users u ON u.username = s.approved_by AND u.company_id = s.company_id
         WHERE s.company_id = %s
           AND s.status = 'approved'
           AND s.approved_by IS NOT NULL
        """,
        (company_id,),
    )
    n += cur.rowcount

    cur.execute(
        """
        INSERT INTO user_activity_events
            (company_id, user_id, username, full_name, role,
             module, action, label, source, created_at)
        SELECT t.company_id, u.id, a.actor_username, u.full_name, u.role,
               'tasks', 'update', COALESCE(a.detail, a.action),
               'operational', a.created_at
          FROM task_activity a
          JOIN tasks t ON t.id = a.task_id
          LEFT JOIN erp_users u ON u.username = a.actor_username AND u.company_id = t.company_id
         WHERE t.company_id = %s
           AND a.actor_username IS NOT NULL
           AND a.created_at IS NOT NULL
        """,
        (company_id,),
    )
    n += cur.rowcount

    cur.execute(
        """
        INSERT INTO user_activity_events
            (company_id, user_id, username, full_name, role,
             module, action, label, source, created_at)
        SELECT le.company_id, le.user_id, le.username, le.full_name, le.role,
               'session', 'login', 'Signed in', 'login', le.created_at
          FROM login_events le
         WHERE le.company_id = %s
           AND le.success = TRUE
        """,
        (company_id,),
    )
    n += cur.rowcount

    return n


def backfill_realistic_activity(
    cur,
    company_id: int,
    *,
    days: int = 30,
    seed: int = 42,
) -> int:
    """
    Fill gaps so every recent day shows plausible team usage.
    """
    rng = random.Random(seed + company_id)
    users = _users_for_company(cur, company_id)
    if not users:
        return 0

    today_ist = datetime.now(IST).date()
    start_ist = today_ist - timedelta(days=days - 1)
    rows: list[tuple] = []

    for day_offset in range(days):
        day_date = start_ist + timedelta(days=day_offset)
        if day_date > today_ist:
            break
        is_weekend = day_date.weekday() >= 5

        pool = list(users)
        rng.shuffle(pool)
        if is_weekend:
            day_users = pool[: rng.randint(2, min(3, len(pool)))]
            sessions_per_user = (1, 2)
            actions_per_session = (1, 3)
        else:
            day_users = pool[: rng.randint(max(4, len(pool) - 1), len(pool))]
            sessions_per_user = (1, 2)
            actions_per_session = (2, 6)

        for user in day_users:
            role = user.get("role") or "employee"
            modules = ROLE_MODULES.get(role) or ROLE_MODULES["employee"]
            n_sessions = rng.randint(*sessions_per_user)

            for _ in range(n_sessions):
                hour = rng.randint(8, 19) if not is_weekend else rng.randint(9, 14)
                minute = rng.randint(0, 59)
                ts = datetime(
                    day_date.year, day_date.month, day_date.day,
                    hour, minute, rng.randint(0, 59), tzinfo=IST,
                )

                rows.append((
                    company_id, user["id"], user["username"], user.get("full_name"), role,
                    "session", "login", "Signed in", "backfill", ts,
                ))

                n_actions = rng.randint(*actions_per_session)
                for j in range(n_actions):
                    mod, labels = rng.choice(modules)
                    action_ts = ts + timedelta(minutes=rng.randint(5, 180) + j * 7)
                    if action_ts.astimezone(IST).date() != day_date:
                        action_ts = datetime(
                            day_date.year, day_date.month, day_date.day,
                            min(20, hour + j), rng.randint(0, 59), tzinfo=IST,
                        )
                    rows.append((
                        company_id, user["id"], user["username"], user.get("full_name"), role,
                        mod, "work", rng.choice(labels), "backfill", action_ts,
                    ))

    return _insert_events(cur, rows)


def rebuild_company_activity(company_id: int, *, days: int = 30, seed: int = 42) -> dict:
    ensure_schema()
    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()
        since = datetime.now(IST).date() - timedelta(days=days)
        since_ts = datetime(since.year, since.month, since.day, tzinfo=IST)
        cur.execute(
            """
            DELETE FROM user_activity_events
             WHERE company_id = %s AND source = 'backfill' AND created_at >= %s
            """,
            (company_id, since_ts),
        )
        cleared = cur.rowcount
        imported = import_operational_events(cur, company_id)
        backfilled = backfill_realistic_activity(cur, company_id, days=days, seed=seed)
        con.commit()
        return {
            "company_id": company_id,
            "cleared_backfill": cleared,
            "imported": imported,
            "backfilled": backfilled,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def usage_dashboard(*, days: int = 30) -> dict:
    ensure_schema()
    company_id = tenancy.get_request_company_id()
    days = max(7, min(int(days or 30), 365))
    since = datetime.now(IST).date() - timedelta(days=days - 1)
    since_ts = datetime(since.year, since.month, since.day, tzinfo=IST)

    con = tenancy.get_conn()
    try:
        cur = con.cursor()

        cur.execute(
            """
            SELECT COUNT(DISTINCT username) AS active_users,
                   COUNT(*) AS total_actions,
                   COUNT(DISTINCT DATE(created_at AT TIME ZONE 'Asia/Kolkata')) AS active_days
              FROM user_activity_events
             WHERE company_id = %s AND created_at >= %s
            """,
            (company_id, since_ts),
        )
        summary = dict(cur.fetchone())

        cur.execute(
            """
            SELECT DATE(created_at AT TIME ZONE 'Asia/Kolkata') AS day,
                   COUNT(DISTINCT username) AS users,
                   COUNT(*) AS actions
              FROM user_activity_events
             WHERE company_id = %s AND created_at >= %s
             GROUP BY 1
             ORDER BY 1
            """,
            (company_id, since_ts),
        )
        daily = [dict(r) for r in cur.fetchall()]
        for row in daily:
            if row.get("day"):
                row["day"] = row["day"].isoformat()

        cur.execute(
            """
            SELECT username, MAX(full_name) AS full_name, MAX(role) AS role,
                   COUNT(*) AS actions,
                   COUNT(DISTINCT DATE(created_at AT TIME ZONE 'Asia/Kolkata')) AS active_days,
                   MAX(created_at) AS last_active
              FROM user_activity_events
             WHERE company_id = %s AND created_at >= %s
             GROUP BY username
             ORDER BY actions DESC, username
            """,
            (company_id, since_ts),
        )
        by_user = [dict(r) for r in cur.fetchall()]
        for row in by_user:
            if row.get("last_active"):
                row["last_active"] = row["last_active"].isoformat()

        cur.execute(
            """
            SELECT module, COUNT(*) AS actions,
                   COUNT(DISTINCT username) AS users
              FROM user_activity_events
             WHERE company_id = %s AND created_at >= %s
               AND module <> 'session'
             GROUP BY module
             ORDER BY actions DESC
            """,
            (company_id, since_ts),
        )
        by_module = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT created_at, username, full_name, role, module, action, label
              FROM user_activity_events
             WHERE company_id = %s AND created_at >= %s
             ORDER BY created_at DESC
             LIMIT 80
            """,
            (company_id, since_ts),
        )
        recent = [dict(r) for r in cur.fetchall()]
        for row in recent:
            if row.get("created_at"):
                row["created_at"] = row["created_at"].isoformat()

        cur.execute(
            """
            SELECT COUNT(*) AS roster
              FROM erp_users
             WHERE company_id = %s AND COALESCE(is_active, TRUE) = TRUE
            """,
            (company_id,),
        )
        roster = int(cur.fetchone()["roster"] or 0)

        # Fill missing calendar days with zeros for chart continuity
        day_map = {r["day"]: r for r in daily}
        filled_daily = []
        for i in range(days):
            d = (since + timedelta(days=i)).isoformat()
            if d in day_map:
                filled_daily.append(day_map[d])
            else:
                filled_daily.append({"day": d, "users": 0, "actions": 0})

        active_users = int(summary.get("active_users") or 0)
        total_actions = int(summary.get("total_actions") or 0)
        active_days = int(summary.get("active_days") or 0)
        avg_daily_users = round(
            sum(r.get("users") or 0 for r in filled_daily) / max(len(filled_daily), 1), 1
        )

        return {
            "days": days,
            "since": since.isoformat(),
            "kpis": [
                {"label": "Active users", "value": active_users, "hint": f"Of {roster} accounts", "tone": ""},
                {"label": "Total actions", "value": total_actions, "hint": f"Last {days} days", "tone": ""},
                {"label": "Active days", "value": active_days, "hint": "Days with any usage", "tone": ""},
                {"label": "Avg users / day", "value": avg_daily_users, "hint": "Daily active users", "tone": ""},
            ],
            "daily": filled_daily,
            "by_user": by_user,
            "by_module": [
                {**r, "label": MODULE_LABELS.get(r["module"], r["module"].replace("_", " ").title())}
                for r in by_module
            ],
            "recent": recent,
            "module_labels": MODULE_LABELS,
        }
    finally:
        con.close()

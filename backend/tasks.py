"""
Tasks — assignment, delegation and follow-up.

This is the one module every role reaches, so it deliberately holds no domain
knowledge of plastics, inventory or export. A task is a title, an owner, a date
and a state; everything else here exists to make delegation accountable.

Three ideas shape the schema:

  Delegation is ranked, not free-for-all.
      ROLE_RANK below is the whole hierarchy. You may assign to yourself and to
      anyone ranked strictly below you. Nobody can hand work upward or sideways,
      which is what "assign to a junior" means in practice. There is no org
      chart in this database and this module does not invent one — rank comes
      from the role the user already has. Widening this to peers is a one-line
      change to _may_assign_to().

  Finishing a task is not the same as it being accepted.
      A task raised with requires_verification lands in `review` when the
      assignee marks it done, and only the person who assigned it can close it
      out. The delegator keeps accountability, which is the point of delegating
      rather than abandoning. requires_proof goes further and refuses to accept
      a completion with no note or link attached — for the compliance work where
      "we did it" has to survive an audit.

  Some work nobody should have to remember.
      sync_system_tasks() derives tasks from the ERP's own state: PIs and POs
      waiting at the approval desk, advance licences and insurance policies
      running out of validity, accounts payment dates coming due, shipments
      dispatched without their final documents. These carry source='system' and
      a source_key, are upserted idempotently, and auto-close themselves when
      the underlying condition clears. They are generated on read rather than by
      a scheduler because this app has no scheduler; see SYSTEM_GENERATORS.

System tasks have no individual assignee — they carry a target_role and sit in
an unclaimed queue that everyone holding that role can see and claim. That
avoids guessing which of several owners is meant to act.

Scoping is the project's existing mechanism and no other: company_id on every
row, TENANT_PRED on every read, and ensure_table_isolation() per table because
ensure_tenant_schema() short-circuits on an already-migrated database.
"""

from __future__ import annotations

import calendar
import datetime as _dt
from typing import Any, Optional

import audit
import datefmt
import permissions
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED
# Aliased form for the joined reads below. Built by tenancy.tenant_pred() and
# never by string-replacing TENANT_PRED — that also rewrites the GUC name inside
# current_setting() and the predicate silently matches nothing.
_TENANT_PRED_T = tenancy.tenant_pred("t")

# ─────────────────────────────────────────────────────────────────────────────
# Vocabulary
# ─────────────────────────────────────────────────────────────────────────────

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
STATUS_BLOCKED = "blocked"
STATUS_REVIEW = "review"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"

STATUSES = (STATUS_OPEN, STATUS_IN_PROGRESS, STATUS_BLOCKED,
            STATUS_REVIEW, STATUS_DONE, STATUS_CANCELLED)

STATUS_LABELS = {
    STATUS_OPEN: "To Do",
    STATUS_IN_PROGRESS: "In Progress",
    STATUS_BLOCKED: "Blocked",
    STATUS_REVIEW: "Awaiting Review",
    STATUS_DONE: "Done",
    STATUS_CANCELLED: "Cancelled",
}

# Anything not in here is finished and drops out of the working views and the
# homepage badge.
LIVE_STATUSES = (STATUS_OPEN, STATUS_IN_PROGRESS, STATUS_BLOCKED, STATUS_REVIEW)
CLOSED_STATUSES = (STATUS_DONE, STATUS_CANCELLED)

PRIORITIES = ("low", "normal", "high", "urgent")
PRIORITY_LABELS = {"low": "Low", "normal": "Normal", "high": "High", "urgent": "Urgent"}
DEFAULT_PRIORITY = "normal"

RECURRENCES = ("none", "daily", "weekly", "fortnightly", "monthly", "quarterly", "yearly")
RECURRENCE_LABELS = {
    "none": "Does not repeat",
    "daily": "Daily",
    "weekly": "Weekly",
    "fortnightly": "Every 2 weeks",
    "monthly": "Monthly",
    "quarterly": "Quarterly",
    "yearly": "Yearly",
}

VIEWS = ("mine", "assigned", "team", "unclaimed", "all")

_MAX_TITLE = 300
_MAX_TEXT = 4000
_MAX_LABEL = 40
_MAX_LABELS = 8
_MAX_SUBTASKS = 50


# Delegation hierarchy. The only place seniority is expressed — every
# assignment check reads this and nothing else. Same-rank roles are peers and
# cannot assign to each other; a peer needs their own manager (or the owner) to
# route work to them.
#
# Ranks are spaced so a role can be slotted between two existing ones without
# renumbering.
ROLE_RANK = {
    permissions.ROLE_OWNER: 100,
    permissions.ROLE_INVENTORY_MANAGER: 60,
    permissions.ROLE_PRODUCTION_MANAGER: 60,
    permissions.ROLE_MARKETING: 40,
    permissions.ROLE_EXPORT: 40,
    permissions.ROLE_INVENTORY: 20,
    permissions.ROLE_NONE: 0,
}

ROLE_LABELS = {
    permissions.ROLE_OWNER: "Owner",
    permissions.ROLE_INVENTORY_MANAGER: "Inventory Manager",
    permissions.ROLE_PRODUCTION_MANAGER: "Production Manager",
    permissions.ROLE_MARKETING: "Marketing",
    permissions.ROLE_EXPORT: "Export",
    permissions.ROLE_INVENTORY: "Inventory",
    permissions.ROLE_NONE: "No access",
}


def _rank(role: Optional[str]) -> int:
    return ROLE_RANK.get(permissions.normalize_role(role), 0)


def _is_owner(session_user: Optional[dict]) -> bool:
    return permissions.normalize_role((session_user or {}).get("role")) == permissions.ROLE_OWNER


# ─────────────────────────────────────────────────────────────────────────────
# Connection / tenant
# ─────────────────────────────────────────────────────────────────────────────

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
        return _dt.date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format.")


def _choice(value, allowed, field: str, *, default=None):
    if value in (None, ""):
        if default is not None:
            return default
        raise ValueError(f"{field} is required.")
    text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if text not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}.")
    return text


def _bool(value, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _labels(value) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple)) else str(value).split(",")
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if len(text) > _MAX_LABEL:
            raise ValueError(f"Each label must be {_MAX_LABEL} characters or fewer.")
        if text.lower() not in [existing.lower() for existing in out]:
            out.append(text)
    if len(out) > _MAX_LABELS:
        raise ValueError(f"A task can carry at most {_MAX_LABELS} labels.")
    return out


def _positive_int(value, field: str, *, default: int = 1, maximum: int = 52) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a whole number.")
    if parsed < 1 or parsed > maximum:
        raise ValueError(f"{field} must be between 1 and {maximum}.")
    return parsed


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
            CREATE TABLE IF NOT EXISTS tasks (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                title TEXT NOT NULL,
                description TEXT,

                -- Both the id and the username are stored. The id is the real
                -- reference; the username is what every list renders, and
                -- keeping it means the task history still reads correctly after
                -- an account is deactivated.
                assignee_user_id BIGINT,
                assignee_username TEXT,
                assignee_full_name TEXT,
                assigned_by_user_id BIGINT,
                assigned_by_username TEXT,
                assigned_by_full_name TEXT,

                -- Set instead of an assignee for work owed by a desk rather
                -- than a person: anyone holding the role can see and claim it.
                -- Every system-generated task uses this.
                target_role TEXT,

                status TEXT NOT NULL DEFAULT 'open',
                priority TEXT NOT NULL DEFAULT 'normal',

                -- start_date hides a task from the working views until it is
                -- actually actionable, so a quarterly job raised in advance
                -- does not sit in someone's Today list for two months.
                start_date DATE,
                due_date DATE,

                blocked_reason TEXT,

                -- Delegation with a sign-off step: done -> review -> closed by
                -- whoever assigned it, rather than the assignee closing their
                -- own work.
                requires_verification BOOLEAN NOT NULL DEFAULT FALSE,
                -- Refuses a completion that carries no evidence. For the
                -- filings and renewals where the proof is the deliverable.
                requires_proof BOOLEAN NOT NULL DEFAULT FALSE,
                proof_note TEXT,
                proof_link TEXT,

                completed_at TIMESTAMPTZ,
                completed_by_username TEXT,
                verified_at TIMESTAMPTZ,
                verified_by_username TEXT,

                recurrence TEXT NOT NULL DEFAULT 'none',
                recurrence_interval INT NOT NULL DEFAULT 1,
                -- The task this one was spawned from when the previous
                -- occurrence was completed. Chains an unbroken history rather
                -- than mutating one row forever.
                recurrence_parent_id BIGINT,

                labels TEXT[] NOT NULL DEFAULT '{}',

                -- Optional pointer at the ERP record the task is about, so a
                -- task can be opened from its subject and vice versa.
                link_module TEXT,
                link_record_id TEXT,
                link_label TEXT,
                link_url TEXT,

                -- 'manual' or 'system'. source_key is the idempotency key for
                -- the system generators below.
                source TEXT NOT NULL DEFAULT 'manual',
                source_key TEXT,

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        # Older deployments predate some columns; every one is additive.
        for column, ddl in (
            ("assignee_full_name", "TEXT"),
            ("assigned_by_full_name", "TEXT"),
            ("target_role", "TEXT"),
            ("start_date", "DATE"),
            ("requires_proof", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("proof_note", "TEXT"),
            ("proof_link", "TEXT"),
            ("recurrence_parent_id", "BIGINT"),
            ("link_label", "TEXT"),
        ):
            cur.execute(f"ALTER TABLE tasks ADD COLUMN IF NOT EXISTS {column} {ddl}")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_company ON tasks (company_id)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks (company_id, assignee_user_id, status)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_assigner ON tasks (company_id, assigned_by_user_id, status)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_target_role ON tasks (company_id, target_role, status)"
        )
        # Partial and unique: one live task per generated condition, while
        # manual tasks (source_key NULL) are unconstrained.
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_source_key
                ON tasks (company_id, source_key)
             WHERE source_key IS NOT NULL
            """
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS task_subtasks (
                id BIGSERIAL PRIMARY KEY,
                task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                position INT NOT NULL DEFAULT 0,
                title TEXT NOT NULL,
                is_done BOOLEAN NOT NULL DEFAULT FALSE,
                done_at TIMESTAMPTZ,
                done_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_subtasks_task ON task_subtasks (task_id, position)"
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS task_comments (
                id BIGSERIAL PRIMARY KEY,
                task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                author_user_id BIGINT,
                author_username TEXT,
                author_full_name TEXT,
                body TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments (task_id, created_at)"
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS task_activity (
                id BIGSERIAL PRIMARY KEY,
                task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                actor_username TEXT,
                action TEXT NOT NULL,
                detail TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_activity_task ON task_activity (task_id, created_at)"
        )

        # Mandatory: ensure_tenant_schema() returns early on a migrated database,
        # so without this the table lands company_id NULL and is invisible.
        #
        # The three child tables get their own company_id and policy rather than
        # riding on the parent through CHILD_RLS. CHILD_RLS is only applied by
        # ensure_tenant_schema(), which is exactly the function that
        # short-circuits here — a child added to that tuple today would never
        # actually receive a policy on this database. A real enforced policy per
        # table is worth one redundant column, and the insert trigger fills it
        # from the request GUC with no code change at the call sites.
        for table in ("tasks", "task_subtasks", "task_comments", "task_activity"):
            tenancy.ensure_table_isolation(cur, table)

        con.commit()
    finally:
        if own:
            con.close()


# ─────────────────────────────────────────────────────────────────────────────
# People / delegation
# ─────────────────────────────────────────────────────────────────────────────

def _roster(cur, company_id: int) -> list[dict]:
    """Active accounts in this company. erp_users is global, so filter by hand."""
    cur.execute(
        """
        SELECT id, username, full_name, role
          FROM erp_users
         WHERE company_id = %s AND is_active
         ORDER BY full_name NULLS LAST, username
        """,
        (company_id,),
    )
    return [dict(row) for row in cur.fetchall()]


def _may_assign_to(actor: Optional[dict], target: dict) -> bool:
    """
    True when `actor` may put work on `target`.

    Self-assignment is always allowed — the page doubles as a personal to-do
    list. Otherwise the actor must outrank the target strictly. The owner
    outranks everyone by construction, so no special case is needed.
    """
    # An account whose role normalises to ROLE_NONE is granted nothing and is
    # refused at the API, so it could never open the task. Every real role
    # outranks it numerically, which would otherwise make a retired account the
    # one thing everybody is allowed to dump work on. Excluded even for self.
    if _rank(target.get("role")) <= ROLE_RANK[permissions.ROLE_NONE]:
        return False
    actor_id = (actor or {}).get("user_id")
    if actor_id is not None and int(actor_id) == int(target["id"]):
        return True
    return _rank((actor or {}).get("role")) > _rank(target.get("role"))


def people(session_user: Optional[dict]) -> dict:
    """The assignee picker's contents, split into who you may and may not assign."""
    company_id = _company_id()
    con = _get_conn()
    try:
        cur = con.cursor()
        roster = _roster(cur, company_id)
    finally:
        con.close()

    assignable, others = [], []
    for row in roster:
        entry = {
            "id": row["id"],
            "username": row["username"],
            "full_name": row.get("full_name") or row["username"],
            "role": permissions.normalize_role(row.get("role")),
            "role_label": ROLE_LABELS.get(
                permissions.normalize_role(row.get("role")), "—"),
            "is_self": (session_user or {}).get("user_id") is not None
            and int(session_user["user_id"]) == int(row["id"]),
        }
        (assignable if _may_assign_to(session_user, row) else others).append(entry)
    return {
        "assignable": assignable,
        # Returned so the page can show whose tasks it is able to display
        # without implying they can be assigned to.
        "visible_only": others,
        "roles": [
            {"value": role, "label": ROLE_LABELS.get(role, role), "rank": ROLE_RANK.get(role, 0)}
            for role in permissions.ROLES
        ],
    }


def _resolve_assignee(cur, company_id: int, value, actor: Optional[dict]) -> Optional[dict]:
    if value in (None, "", "unassigned"):
        return None
    try:
        user_id = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("Assignee must be a person from the list.")
    cur.execute(
        """
        SELECT id, username, full_name, role
          FROM erp_users
         WHERE id = %s AND company_id = %s AND is_active
        """,
        (user_id, company_id),
    )
    row = cur.fetchone()
    if not row:
        raise ValueError("That person is not an active user in this company.")
    row = dict(row)
    if not _may_assign_to(actor, row):
        name = row.get("full_name") or row["username"]
        raise ValueError(
            f"You cannot assign work to {name}. Tasks may only be assigned to "
            "yourself or to someone who reports below your role."
        )
    return row


# ─────────────────────────────────────────────────────────────────────────────
# Visibility
# ─────────────────────────────────────────────────────────────────────────────

def _visibility_clause(session_user: Optional[dict]) -> tuple[str, list]:
    """
    Which tasks this user may see at all.

    The owner sees everything. Everyone else sees their own work (assigned to
    or by them), anything queued for their role, and — if they outrank someone
    — that person's tasks, which is what makes the Team view a real supervisor
    view rather than a second copy of My Tasks.
    """
    if _is_owner(session_user):
        return "", []

    user_id = (session_user or {}).get("user_id")
    role = permissions.normalize_role((session_user or {}).get("role"))
    my_rank = _rank(role)

    juniors = [r for r, rank in ROLE_RANK.items() if rank < my_rank and r != permissions.ROLE_NONE]

    parts = ["t.target_role = %s"]
    params: list[Any] = [role]
    if user_id is not None:
        parts.append("t.assignee_user_id = %s")
        params.append(int(user_id))
        parts.append("t.assigned_by_user_id = %s")
        params.append(int(user_id))
    if juniors:
        # Rank is a property of the account, not of the task row, so this joins
        # back to erp_users rather than trusting a copy on the task.
        parts.append(
            "EXISTS (SELECT 1 FROM erp_users u WHERE u.id = t.assignee_user_id "
            "AND u.company_id = t.company_id AND u.role = ANY(%s))"
        )
        params.append(juniors)
    return "(" + " OR ".join(parts) + ")", params


def _can_see(task: dict, session_user: Optional[dict]) -> bool:
    if _is_owner(session_user):
        return True
    user_id = (session_user or {}).get("user_id")
    role = permissions.normalize_role((session_user or {}).get("role"))
    if task.get("target_role") and task["target_role"] == role:
        return True
    if user_id is None:
        return False
    user_id = int(user_id)
    if task.get("assignee_user_id") and int(task["assignee_user_id"]) == user_id:
        return True
    if task.get("assigned_by_user_id") and int(task["assigned_by_user_id"]) == user_id:
        return True
    return _rank(task.get("assignee_role")) < _rank(role) and task.get("assignee_user_id") is not None


def _can_manage(task: dict, session_user: Optional[dict]) -> bool:
    """Edit the definition of a task: title, dates, priority, who holds it."""
    if _is_owner(session_user):
        return True
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        return False
    return bool(task.get("assigned_by_user_id")) and int(task["assigned_by_user_id"]) == int(user_id)


def _can_progress(task: dict, session_user: Optional[dict]) -> bool:
    """Move a task along: status, checklist, comments."""
    if _can_manage(task, session_user):
        return True
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        return False
    if task.get("assignee_user_id") and int(task["assignee_user_id"]) == int(user_id):
        return True
    # An unclaimed queue item is workable by anyone holding the role.
    role = permissions.normalize_role((session_user or {}).get("role"))
    return bool(task.get("target_role")) and task["target_role"] == role


# ─────────────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────────────

_SELECT = """
    SELECT t.*,
           u.role AS assignee_role,
           (SELECT COUNT(*) FROM task_subtasks s WHERE s.task_id = t.id) AS subtask_total,
           (SELECT COUNT(*) FROM task_subtasks s WHERE s.task_id = t.id AND s.is_done) AS subtask_done,
           (SELECT COUNT(*) FROM task_comments c WHERE c.task_id = t.id) AS comment_count
      FROM tasks t
      LEFT JOIN erp_users u ON u.id = t.assignee_user_id AND u.company_id = t.company_id
"""


def _shape(row: dict, session_user: Optional[dict], today: _dt.date) -> dict:
    out = dict(row)
    out["labels"] = list(out.get("labels") or [])
    out["status_label"] = STATUS_LABELS.get(out.get("status"), out.get("status"))
    out["priority_label"] = PRIORITY_LABELS.get(out.get("priority"), out.get("priority"))
    out["recurrence_label"] = RECURRENCE_LABELS.get(out.get("recurrence"), "")
    out["target_role_label"] = ROLE_LABELS.get(out.get("target_role") or "", None)
    out["is_live"] = out.get("status") in LIVE_STATUSES
    out["is_unclaimed"] = out.get("assignee_user_id") is None and bool(out.get("target_role"))

    due = out.get("due_date")
    if isinstance(due, _dt.datetime):
        due = due.date()
    out["days_until_due"] = (due - today).days if due else None
    out["is_overdue"] = bool(due and out["is_live"] and due < today)
    out["is_due_today"] = bool(due and out["is_live"] and due == today)

    start = out.get("start_date")
    if isinstance(start, _dt.datetime):
        start = start.date()
    # Not yet actionable — kept out of Today/Overdue counts.
    out["is_scheduled"] = bool(start and start > today)

    total = int(out.get("subtask_total") or 0)
    done = int(out.get("subtask_done") or 0)
    out["subtask_total"] = total
    out["subtask_done"] = done
    out["progress_percent"] = int(round(done * 100 / total)) if total else None

    out["can_manage"] = _can_manage(out, session_user)
    out["can_progress"] = _can_progress(out, session_user)
    out["can_verify"] = _can_manage(out, session_user)
    return out


def list_tasks(
    session_user: Optional[dict],
    *,
    view: str = "mine",
    status: Optional[str] = None,
    assignee_id: Optional[str] = None,
    q: Optional[str] = None,
    include_closed: bool = False,
) -> list[dict]:
    ensure_schema()
    view = _choice(view, VIEWS, "View", default="mine")
    # Asserts a tenant is in scope before any query runs.
    _company_id()
    user_id = (session_user or {}).get("user_id")
    role = permissions.normalize_role((session_user or {}).get("role"))

    where = [_TENANT_PRED_T]
    params: list[Any] = []

    visibility, vis_params = _visibility_clause(session_user)
    if visibility:
        where.append(visibility)
        params.extend(vis_params)

    if view == "mine":
        if user_id is None:
            return []
        where.append("t.assignee_user_id = %s")
        params.append(int(user_id))
    elif view == "assigned":
        if user_id is None:
            return []
        # Work I handed to someone else — my own tasks are not "delegated".
        where.append("t.assigned_by_user_id = %s AND (t.assignee_user_id IS NULL "
                     "OR t.assignee_user_id <> %s)")
        params.extend([int(user_id), int(user_id)])
    elif view == "unclaimed":
        where.append("t.assignee_user_id IS NULL AND t.target_role IS NOT NULL")
        if not _is_owner(session_user):
            where.append("t.target_role = %s")
            params.append(role)
    elif view == "team":
        if user_id is not None:
            where.append("(t.assignee_user_id IS NULL OR t.assignee_user_id <> %s)")
            params.append(int(user_id))
    # view == "all" adds nothing beyond the visibility clause.

    if status:
        where.append("t.status = %s")
        params.append(_choice(status, STATUSES, "Status"))
    elif not include_closed:
        where.append("t.status = ANY(%s)")
        params.append(list(LIVE_STATUSES))

    if assignee_id:
        where.append("t.assignee_user_id = %s")
        params.append(int(str(assignee_id).strip()))

    if q:
        needle = f"%{str(q).strip().lower()}%"
        where.append("(LOWER(t.title) LIKE %s OR LOWER(COALESCE(t.description, '')) LIKE %s "
                     "OR LOWER(COALESCE(t.assignee_username, '')) LIKE %s)")
        params.extend([needle, needle, needle])

    sql = (
        _SELECT
        + " WHERE " + " AND ".join(where)
        + """
        ORDER BY t.status = ANY(%s),
                 t.due_date IS NULL,
                 t.due_date,
                 CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1
                                 WHEN 'normal' THEN 2 ELSE 3 END,
                 t.id DESC
        """
    )
    params.append(list(CLOSED_STATUSES))

    today = _dt.date.today()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(sql, params)
        rows = [_shape(dict(row), session_user, today) for row in cur.fetchall()]
    finally:
        con.close()
    return rows


def get_task(task_id: int, session_user: Optional[dict]) -> Optional[dict]:
    ensure_schema()
    today = _dt.date.today()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            _SELECT + f" WHERE t.id = %s AND {_TENANT_PRED_T}",
            (task_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        task = _shape(dict(row), session_user, today)
        if not _can_see(task, session_user):
            return None

        cur.execute(
            "SELECT * FROM task_subtasks WHERE task_id = %s ORDER BY position, id",
            (task_id,),
        )
        task["subtasks"] = [dict(r) for r in cur.fetchall()]
        cur.execute(
            "SELECT * FROM task_comments WHERE task_id = %s ORDER BY created_at, id",
            (task_id,),
        )
        task["comments"] = [dict(r) for r in cur.fetchall()]
        cur.execute(
            "SELECT * FROM task_activity WHERE task_id = %s ORDER BY created_at DESC, id DESC LIMIT 100",
            (task_id,),
        )
        task["activity"] = [dict(r) for r in cur.fetchall()]
    finally:
        con.close()
    return task


def counts(session_user: Optional[dict]) -> dict:
    """
    Feeds the homepage badge and the view tabs. One pass, computed in Python
    from the rows the user may see, so a count can never disagree with the list
    behind it.
    """
    ensure_schema()
    today = _dt.date.today()
    user_id = (session_user or {}).get("user_id")
    role = permissions.normalize_role((session_user or {}).get("role"))

    where = [_TENANT_PRED_T, "t.status = ANY(%s)"]
    params: list[Any] = [list(LIVE_STATUSES)]
    visibility, vis_params = _visibility_clause(session_user)
    if visibility:
        where.append(visibility)
        params.extend(vis_params)

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            SELECT t.id, t.status, t.due_date, t.start_date, t.assignee_user_id,
                   t.assigned_by_user_id, t.target_role
              FROM tasks t
             WHERE """ + " AND ".join(where),
            params,
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        con.close()

    mine = overdue = today_count = review = unclaimed = delegated = 0
    for row in rows:
        is_mine = user_id is not None and row.get("assignee_user_id") \
            and int(row["assignee_user_id"]) == int(user_id)
        is_mine_assigned = user_id is not None and row.get("assigned_by_user_id") \
            and int(row["assigned_by_user_id"]) == int(user_id)
        due = row.get("due_date")
        start = row.get("start_date")
        scheduled = bool(start and start > today)

        if is_mine:
            mine += 1
            if due and due < today and not scheduled:
                overdue += 1
            elif due and due == today:
                today_count += 1
        if is_mine_assigned and not is_mine:
            delegated += 1
            if row.get("status") == STATUS_REVIEW:
                review += 1
        if row.get("assignee_user_id") is None and row.get("target_role"):
            if _is_owner(session_user) or row["target_role"] == role:
                unclaimed += 1

    return {
        "mine": mine,
        "overdue": overdue,
        "due_today": today_count,
        "awaiting_my_review": review,
        "delegated": delegated,
        "unclaimed": unclaimed,
        # What the homepage card shows: everything actually needing this person.
        "badge": mine + unclaimed + review,
    }


def workload(session_user: Optional[dict]) -> list[dict]:
    """
    Open task count per person, for whoever can see across the team. Exists to
    make over-loading one person visible before it becomes a missed deadline.
    """
    ensure_schema()
    today = _dt.date.today()
    where = [_TENANT_PRED_T, "t.status = ANY(%s)"]
    params: list[Any] = [list(LIVE_STATUSES)]
    visibility, vis_params = _visibility_clause(session_user)
    if visibility:
        where.append(visibility)
        params.extend(vis_params)

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            SELECT t.assignee_user_id, t.assignee_username, t.assignee_full_name,
                   COUNT(*) AS open_count,
                   COUNT(*) FILTER (WHERE t.due_date IS NOT NULL AND t.due_date < %s) AS overdue_count,
                   COUNT(*) FILTER (WHERE t.priority IN ('high', 'urgent')) AS high_count
              FROM tasks t
             WHERE """ + " AND ".join(where) + """
             GROUP BY t.assignee_user_id, t.assignee_username, t.assignee_full_name
             ORDER BY open_count DESC
            """,
            [today] + params,
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        con.close()
    for row in rows:
        if row.get("assignee_user_id") is None:
            row["assignee_full_name"] = "Unclaimed"
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

def _log(cur, task_id: int, actor: Optional[dict], action: str, detail: Optional[str] = None):
    cur.execute(
        """
        INSERT INTO task_activity (task_id, actor_username, action, detail)
        VALUES (%s, %s, %s, %s)
        """,
        (task_id, (actor or {}).get("username"), action, detail),
    )


def _collect(data: dict, cur, company_id: int, actor: Optional[dict]) -> dict:
    """Validate a create/update payload into column values."""
    values: dict[str, Any] = {}

    if "title" in data:
        values["title"] = _text(data.get("title"), "Title", max_len=_MAX_TITLE, required=True)
    if "description" in data:
        values["description"] = _text(data.get("description"), "Description")
    if "priority" in data:
        values["priority"] = _choice(data.get("priority"), PRIORITIES, "Priority",
                                     default=DEFAULT_PRIORITY)
    if "due_date" in data:
        values["due_date"] = _date(data.get("due_date"), "Due date")
    if "start_date" in data:
        values["start_date"] = _date(data.get("start_date"), "Start date")
    if "labels" in data:
        values["labels"] = _labels(data.get("labels"))
    if "requires_verification" in data:
        values["requires_verification"] = _bool(data.get("requires_verification"))
    if "requires_proof" in data:
        values["requires_proof"] = _bool(data.get("requires_proof"))
    if "recurrence" in data:
        values["recurrence"] = _choice(data.get("recurrence"), RECURRENCES, "Repeat",
                                       default="none")
    if "recurrence_interval" in data:
        values["recurrence_interval"] = _positive_int(
            data.get("recurrence_interval"), "Repeat interval")
    for key, label in (("link_module", "Linked module"), ("link_record_id", "Linked record"),
                       ("link_label", "Link label"), ("link_url", "Link")):
        if key in data:
            values[key] = _text(data.get(key), label, max_len=500)

    start = values.get("start_date")
    due = values.get("due_date")
    if start and due and start > due:
        raise ValueError("Start date cannot be after the due date.")

    if "target_role" in data:
        raw = data.get("target_role")
        if raw in (None, ""):
            values["target_role"] = None
        else:
            target = _choice(raw, permissions.ROLES, "Team")
            # Queuing work for a desk is still delegation: you cannot post to a
            # desk that outranks you.
            if not _is_owner(actor) and _rank(target) >= _rank((actor or {}).get("role")):
                raise ValueError(
                    f"You cannot queue work for {ROLE_LABELS.get(target, target)}.")
            values["target_role"] = target

    if "assignee_user_id" in data:
        assignee = _resolve_assignee(cur, company_id, data.get("assignee_user_id"), actor)
        if assignee:
            values["assignee_user_id"] = assignee["id"]
            values["assignee_username"] = assignee["username"]
            values["assignee_full_name"] = assignee.get("full_name") or assignee["username"]
        else:
            values["assignee_user_id"] = None
            values["assignee_username"] = None
            values["assignee_full_name"] = None
    return values


def create_task(data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    company_id = _company_id()
    con = _get_conn()
    try:
        cur = con.cursor()
        values = _collect(data or {}, cur, company_id, session_user)
        if not values.get("title"):
            raise ValueError("Title is required.")

        # A task with neither an assignee nor a target role belongs to whoever
        # raised it. Defaulting to self is what makes this a personal to-do list
        # without a second code path.
        if not values.get("assignee_user_id") and not values.get("target_role"):
            if (session_user or {}).get("user_id") is None:
                raise ValueError("Choose who this task is for.")
            values["assignee_user_id"] = int(session_user["user_id"])
            values["assignee_username"] = session_user.get("username")
            values["assignee_full_name"] = session_user.get("full_name") or session_user.get("username")

        values.setdefault("priority", DEFAULT_PRIORITY)
        values.setdefault("recurrence", "none")
        values.setdefault("recurrence_interval", 1)
        values.setdefault("labels", [])
        values["status"] = STATUS_OPEN
        values["company_id"] = company_id
        values["source"] = "manual"
        values["assigned_by_user_id"] = (session_user or {}).get("user_id")
        values["assigned_by_username"] = (session_user or {}).get("username")
        values["assigned_by_full_name"] = (session_user or {}).get("full_name") \
            or (session_user or {}).get("username")

        columns = list(values.keys())
        cur.execute(
            f"INSERT INTO tasks ({', '.join(columns)}) "
            f"VALUES ({', '.join(['%s'] * len(columns))}) RETURNING id",
            [values[c] for c in columns],
        )
        task_id = cur.fetchone()["id"]

        for index, raw in enumerate(data.get("subtasks") or []):
            title = _text(
                raw.get("title") if isinstance(raw, dict) else raw,
                "Checklist item", max_len=_MAX_TITLE)
            if not title:
                continue
            if index >= _MAX_SUBTASKS:
                raise ValueError(f"A task can carry at most {_MAX_SUBTASKS} checklist items.")
            cur.execute(
                "INSERT INTO task_subtasks (task_id, position, title) VALUES (%s, %s, %s)",
                (task_id, index, title),
            )

        who = values.get("assignee_full_name") or ROLE_LABELS.get(values.get("target_role") or "", "the team")
        _log(cur, task_id, session_user, "created", f"Assigned to {who}")
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def update_task(task_id: int, data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    company_id = _company_id()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_manage(existing, session_user):
        raise PermissionError(
            "Only the person who assigned this task (or an owner) can change its details.")
    if existing.get("source") == "system":
        raise PermissionError(
            "This task was raised by the system from ERP data. It closes itself when the "
            "underlying record is dealt with.")

    con = _get_conn()
    try:
        cur = con.cursor()
        values = _collect(data or {}, cur, company_id, session_user)
        if not values:
            return existing
        sets = [f"{column} = %s" for column in values]
        params = list(values.values())
        cur.execute(
            f"UPDATE tasks SET {', '.join(sets)}, updated_at = NOW() "
            f"WHERE id = %s AND {_TENANT_PRED}",
            params + [task_id],
        )
        changed = ", ".join(sorted(values.keys()))
        _log(cur, task_id, session_user, "edited", f"Changed: {changed}")
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def _advance(base: _dt.date, recurrence: str, interval: int) -> Optional[_dt.date]:
    """Next occurrence of a repeating task. Month-end safe: 31 Jan -> 28 Feb."""
    if recurrence in (None, "", "none"):
        return None
    if recurrence == "daily":
        return base + _dt.timedelta(days=interval)
    if recurrence == "weekly":
        return base + _dt.timedelta(weeks=interval)
    if recurrence == "fortnightly":
        return base + _dt.timedelta(weeks=2 * interval)
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(recurrence)
    if not months:
        return None
    total = base.month - 1 + months * interval
    year = base.year + total // 12
    month = total % 12 + 1
    return _dt.date(year, month, min(base.day, calendar.monthrange(year, month)[1]))


def _spawn_next_occurrence(cur, task: dict, actor: Optional[dict]) -> Optional[int]:
    recurrence = task.get("recurrence") or "none"
    if recurrence == "none":
        return None
    interval = int(task.get("recurrence_interval") or 1)
    anchor = task.get("due_date") or _dt.date.today()
    if isinstance(anchor, _dt.datetime):
        anchor = anchor.date()
    next_due = _advance(anchor, recurrence, interval)
    if not next_due:
        return None
    next_start = None
    if task.get("start_date") and task.get("due_date"):
        start = task["start_date"]
        if isinstance(start, _dt.datetime):
            start = start.date()
        due = task["due_date"]
        if isinstance(due, _dt.datetime):
            due = due.date()
        next_start = next_due - (due - start)

    cur.execute(
        """
        INSERT INTO tasks (company_id, title, description,
                           assignee_user_id, assignee_username, assignee_full_name,
                           assigned_by_user_id, assigned_by_username, assigned_by_full_name,
                           target_role, status, priority, start_date, due_date,
                           requires_verification, requires_proof,
                           recurrence, recurrence_interval, recurrence_parent_id,
                           labels, link_module, link_record_id, link_label, link_url,
                           source)
        SELECT company_id, title, description,
               assignee_user_id, assignee_username, assignee_full_name,
               assigned_by_user_id, assigned_by_username, assigned_by_full_name,
               target_role, 'open', priority, %s, %s,
               requires_verification, requires_proof,
               recurrence, recurrence_interval, %s,
               labels, link_module, link_record_id, link_label, link_url,
               'manual'
          FROM tasks WHERE id = %s
        RETURNING id
        """,
        (next_start, next_due, task["id"], task["id"]),
    )
    new_id = cur.fetchone()["id"]
    # The checklist is part of the routine, so it comes along unticked.
    cur.execute(
        """
        INSERT INTO task_subtasks (task_id, position, title)
        SELECT %s, position, title FROM task_subtasks WHERE task_id = %s ORDER BY position, id
        """,
        (new_id, task["id"]),
    )
    _log(cur, new_id, actor, "recurred", f"Next occurrence of task #{task['id']}")
    return new_id


def set_status(task_id: int, data: dict, session_user: Optional[dict]) -> dict:
    """
    The state machine. Kept in one place so every rule about who may close what
    is visible at once.
    """
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_progress(existing, session_user):
        raise PermissionError("This task is not yours to move.")

    target = _choice((data or {}).get("status"), STATUSES, "Status")
    is_manager = _can_manage(existing, session_user)
    spawned = None

    con = _get_conn()
    try:
        cur = con.cursor()
        sets = ["status = %s"]
        params: list[Any] = [target]
        detail = None

        if target == STATUS_BLOCKED:
            reason = _text((data or {}).get("blocked_reason"), "Reason", required=True)
            sets.append("blocked_reason = %s")
            params.append(reason)
            detail = reason
        else:
            sets.append("blocked_reason = NULL")

        if target in (STATUS_DONE, STATUS_REVIEW):
            proof_note = _text((data or {}).get("proof_note"), "Completion note")
            proof_link = _text((data or {}).get("proof_link"), "Proof link", max_len=500)
            if existing.get("requires_proof") and not (proof_note or proof_link):
                raise ValueError(
                    "This task needs evidence before it can be completed — add a note "
                    "or a link to the document.")
            if proof_note is not None:
                sets.append("proof_note = %s")
                params.append(proof_note)
            if proof_link is not None:
                sets.append("proof_link = %s")
                params.append(proof_link)

        if target == STATUS_DONE:
            # Verification-gated tasks cannot be closed by the person doing
            # them; they go to review instead and the assigner decides.
            if existing.get("requires_verification") and not is_manager:
                params[0] = STATUS_REVIEW
                target = STATUS_REVIEW
                detail = "Submitted for review"
            if target == STATUS_DONE:
                sets.append("completed_at = NOW()")
                sets.append("completed_by_username = %s")
                params.append((session_user or {}).get("username"))
                if is_manager and existing.get("requires_verification"):
                    sets.append("verified_at = NOW()")
                    sets.append("verified_by_username = %s")
                    params.append((session_user or {}).get("username"))
        elif target == STATUS_REVIEW:
            detail = detail or "Submitted for review"
        else:
            sets.append("completed_at = NULL")
            sets.append("completed_by_username = NULL")
            sets.append("verified_at = NULL")
            sets.append("verified_by_username = NULL")

        if target == STATUS_CANCELLED and not is_manager:
            raise PermissionError("Only the person who assigned this task can cancel it.")

        cur.execute(
            f"UPDATE tasks SET {', '.join(sets)}, updated_at = NOW() "
            f"WHERE id = %s AND {_TENANT_PRED}",
            params + [task_id],
        )
        _log(cur, task_id, session_user, f"status:{target}", detail)

        if target == STATUS_DONE:
            spawned = _spawn_next_occurrence(cur, existing, session_user)
        con.commit()
    finally:
        con.close()

    result = get_task(task_id, session_user)
    if spawned:
        result["spawned_task_id"] = spawned
    return result


def reopen(task_id: int, data: dict, session_user: Optional[dict]) -> dict:
    """Send a reviewed task back. Only the assigner may reject a completion."""
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_manage(existing, session_user):
        raise PermissionError("Only the person who assigned this task can send it back.")
    note = _text((data or {}).get("note"), "Note")
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            UPDATE tasks
               SET status = 'in_progress', completed_at = NULL, completed_by_username = NULL,
                   verified_at = NULL, verified_by_username = NULL, updated_at = NOW()
             WHERE id = %s AND {_TENANT_PRED}
            """,
            (task_id,),
        )
        _log(cur, task_id, session_user, "reopened", note)
        if note:
            cur.execute(
                """
                INSERT INTO task_comments (task_id, author_user_id, author_username,
                                           author_full_name, body)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (task_id, (session_user or {}).get("user_id"),
                 (session_user or {}).get("username"),
                 (session_user or {}).get("full_name"), note),
            )
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def claim(task_id: int, session_user: Optional[dict]) -> dict:
    """Take an unclaimed queue item. Guarded so two people cannot both hold it."""
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if existing.get("assignee_user_id") is not None:
        raise ValueError("Someone has already picked this up.")
    role = permissions.normalize_role((session_user or {}).get("role"))
    if not _is_owner(session_user) and existing.get("target_role") != role:
        raise PermissionError("This task is queued for a different team.")
    if (session_user or {}).get("user_id") is None:
        raise PermissionError("Not authenticated.")

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            UPDATE tasks
               SET assignee_user_id = %s, assignee_username = %s, assignee_full_name = %s,
                   updated_at = NOW()
             WHERE id = %s AND assignee_user_id IS NULL AND {_TENANT_PRED}
            """,
            (int(session_user["user_id"]), session_user.get("username"),
             session_user.get("full_name") or session_user.get("username"), task_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Someone has already picked this up.")
        _log(cur, task_id, session_user, "claimed", None)
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def delete_task(task_id: int, session_user: Optional[dict]) -> bool:
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        return False
    if not _can_manage(existing, session_user):
        raise PermissionError("Only the person who assigned this task can delete it.")
    con = _get_conn()
    try:
        cur = con.cursor()
        audit.capture(cur, "tasks", task_id)
        cur.execute(f"DELETE FROM tasks WHERE id = %s AND {_TENANT_PRED}", (task_id,))
        deleted = cur.rowcount > 0
        con.commit()
    finally:
        con.close()
    return deleted


# ─────────────────────────────────────────────────────────────────────────────
# Comments and checklist
# ─────────────────────────────────────────────────────────────────────────────

def add_comment(task_id: int, data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    # Anyone who can see a task can comment on it — that is how a question from
    # a neighbouring desk reaches the person holding the work.
    body = _text((data or {}).get("body"), "Comment", required=True)
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            INSERT INTO task_comments (task_id, author_user_id, author_username,
                                       author_full_name, body)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (task_id, (session_user or {}).get("user_id"),
             (session_user or {}).get("username"),
             (session_user or {}).get("full_name") or (session_user or {}).get("username"),
             body),
        )
        cur.execute("UPDATE tasks SET updated_at = NOW() WHERE id = %s", (task_id,))
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def add_subtask(task_id: int, data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_progress(existing, session_user):
        raise PermissionError("This task is not yours to change.")
    title = _text((data or {}).get("title"), "Checklist item", max_len=_MAX_TITLE, required=True)
    if len(existing.get("subtasks") or []) >= _MAX_SUBTASKS:
        raise ValueError(f"A task can carry at most {_MAX_SUBTASKS} checklist items.")
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            INSERT INTO task_subtasks (task_id, position, title)
            VALUES (%s, COALESCE((SELECT MAX(position) + 1 FROM task_subtasks WHERE task_id = %s), 0), %s)
            """,
            (task_id, task_id, title),
        )
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def toggle_subtask(task_id: int, subtask_id: int, data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_progress(existing, session_user):
        raise PermissionError("This task is not yours to change.")
    done = _bool((data or {}).get("is_done"), default=True)
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            """
            UPDATE task_subtasks
               SET is_done = %s,
                   done_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                   done_by_username = CASE WHEN %s THEN %s ELSE NULL END
             WHERE id = %s AND task_id = %s
            """,
            (done, done, done, (session_user or {}).get("username"), subtask_id, task_id),
        )
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


def delete_subtask(task_id: int, subtask_id: int, session_user: Optional[dict]) -> dict:
    ensure_schema()
    existing = get_task(task_id, session_user)
    if existing is None:
        raise LookupError("Task not found")
    if not _can_progress(existing, session_user):
        raise PermissionError("This task is not yours to change.")
    con = _get_conn()
    try:
        cur = con.cursor()
        audit.capture(cur, "task_subtasks", subtask_id, module="tasks", children=())
        cur.execute("DELETE FROM task_subtasks WHERE id = %s AND task_id = %s",
                    (subtask_id, task_id))
        con.commit()
    finally:
        con.close()
    return get_task(task_id, session_user)


# ─────────────────────────────────────────────────────────────────────────────
# System tasks — derived from the ERP's own state
# ─────────────────────────────────────────────────────────────────────────────
#
# Each generator returns rows of:
#     (source_key, title, description, target_role, due_date, priority,
#      link_module, link_record_id, link_label, link_url, requires_proof)
#
# Contract every generator must honour:
#   * source_key is stable for the condition and unique per company.
#   * The generator returns ONLY currently-live conditions. Anything previously
#     generated under the same prefix and now absent is auto-completed, so a PI
#     that gets approved closes its own task.
#   * A generator that raises is skipped, not fatal. A missing table on an older
#     deployment must not take the whole page down.

_LICENCE_WARN_DAYS = 60
_INSURANCE_WARN_DAYS = 45
_EXPORT_DOCS_DAYS = 21


def _gen_pi_approvals(cur, today):
    cur.execute(
        f"""
        SELECT id, pi_reference, buyer_name, created_at
          FROM customer_pi_uploads
         WHERE {_TENANT_PRED}
           AND COALESCE(LOWER(approval_status), 'pending') <> 'approved'
           AND COALESCE(LOWER(extraction_status), '') <> 'failed'
        """
    )
    for row in cur.fetchall():
        ref = row.get("pi_reference") or f"#{row['id']}"
        buyer = row.get("buyer_name") or "buyer not identified"
        raised = row.get("created_at")
        due = raised.date() + _dt.timedelta(days=2) if raised else today
        yield (
            f"pi_approval:{row['id']}",
            f"Approve PI {ref}",
            f"Proforma Invoice from {buyer} is waiting at the sales approval desk.",
            permissions.ROLE_OWNER, due, "high",
            "pi_uploads", str(row["id"]), f"PI {ref}",
            "approvals.html?view=sales", False,
        )


def _gen_po_approvals(cur, today):
    cur.execute(
        f"""
        SELECT id, po_number, supplier_name, created_at
          FROM po_headers
         WHERE {_TENANT_PRED}
           AND COALESCE(LOWER(approval_status), 'pending') NOT IN ('approved', 'rejected')
        """
    )
    for row in cur.fetchall():
        number = row.get("po_number") or f"#{row['id']}"
        supplier = row.get("supplier_name") or "supplier not identified"
        raised = row.get("created_at")
        due = raised.date() + _dt.timedelta(days=2) if raised else today
        yield (
            f"po_approval:{row['id']}",
            f"Approve PO {number}",
            f"Purchase Order to {supplier} is waiting at the purchase approval desk.",
            permissions.ROLE_OWNER, due, "high",
            "po", str(row["id"]), f"PO {number}",
            "approvals.html?view=purchases", False,
        )


def _gen_licence_expiry(cur, today):
    horizon = today + _dt.timedelta(days=_LICENCE_WARN_DAYS)
    cur.execute(
        f"""
        SELECT id, license_no, validity, validity_extended,
               COALESCE(validity_extended, validity) AS effective_validity
          FROM advance_licenses
         WHERE {_TENANT_PRED}
           AND COALESCE(validity_extended, validity) IS NOT NULL
           AND COALESCE(validity_extended, validity) <= %s
        """,
        (horizon,),
    )
    for row in cur.fetchall():
        expiry = row["effective_validity"]
        days = (expiry - today).days
        when = "has expired" if days < 0 else f"expires in {days} day{'s' if days != 1 else ''}"
        yield (
            f"licence_expiry:{row['id']}",
            f"Advance licence {row.get('license_no') or row['id']} {when}",
            f"Validity {expiry.isoformat()}. Apply for an extension or stop drawing "
            "exports against this licence.",
            permissions.ROLE_OWNER, expiry, "urgent" if days < 14 else "high",
            "advance_licenses", str(row["id"]),
            f"Licence {row.get('license_no') or row['id']}",
            "advance-license-master.html", True,
        )


def _gen_insurance_expiry(cur, today):
    horizon = today + _dt.timedelta(days=_INSURANCE_WARN_DAYS)
    cur.execute(
        f"""
        SELECT id, policy_no, insurance_type, name, expiry_date
          FROM insurance_policies
         WHERE {_TENANT_PRED}
           AND expiry_date IS NOT NULL
           AND expiry_date <= %s
        """,
        (horizon,),
    )
    for row in cur.fetchall():
        expiry = row["expiry_date"]
        days = (expiry - today).days
        kind = row.get("insurance_type") or "Policy"
        holder = row.get("name") or ""
        yield (
            f"insurance_expiry:{row['id']}",
            f"Renew {kind} policy {row.get('policy_no') or row['id']}",
            f"{kind} {('for ' + holder) if holder else ''} expires {expiry.isoformat()}. "
            "Attach the renewal confirmation when done.",
            permissions.ROLE_OWNER, expiry, "urgent" if days < 14 else "high",
            "insurance", str(row["id"]), f"Policy {row.get('policy_no') or row['id']}",
            "accounts-insurance.html", True,
        )


def _gen_payment_due(cur, today):
    horizon = today + _dt.timedelta(days=14)
    cur.execute(
        f"""
        SELECT id, task, due_date, month_label
          FROM accounts_payment_due_dates
         WHERE {_TENANT_PRED}
           AND NOT is_completed
           AND due_date IS NOT NULL
           AND due_date <= %s
        """,
        (horizon,),
    )
    for row in cur.fetchall():
        due = row["due_date"]
        yield (
            f"payment_due:{row['id']}",
            row.get("task") or "Payment due",
            f"Accounts payment due {due.isoformat()}"
            + (f" ({row['month_label']})" if row.get("month_label") else "") + ".",
            permissions.ROLE_OWNER, due, "urgent" if due <= today else "high",
            "accounts", str(row["id"]), "Payment due dates",
            "accounts-payment-due-dates.html", True,
        )


def _gen_export_docs(cur, today):
    """
    Dispatched a while ago and the final documents still have not gone out.

    export_entries has no DATE columns at all — etd and inv_date are free-text
    inputs whose placeholder is "e.g., 12 Jan 2026", and inv_date can also arrive
    from OCR. So the date cannot be compared in SQL: rows are filtered here,
    after reading each one through datefmt.parse. Anything whose date cannot be
    read is skipped rather than guessed at.
    """
    cutoff = today - _dt.timedelta(days=_EXPORT_DOCS_DAYS)
    cur.execute(
        f"""
        SELECT id, invoice, party, etd, inv_date, bl_number
          FROM export_entries
         WHERE {_TENANT_PRED}
           AND COALESCE(final_docs_sent, '') = ''
           AND (COALESCE(etd, '') <> '' OR COALESCE(inv_date, '') <> '')
        """
    )
    for row in cur.fetchall():
        # ETD is when it actually left; the invoice date is the fallback.
        shipped = datefmt.parse(row.get("etd")) or datefmt.parse(row.get("inv_date"))
        if shipped is None or shipped > cutoff:
            continue
        invoice = row.get("invoice") or f"#{row['id']}"
        buyer = row.get("party") or "buyer"
        days = (today - shipped).days
        yield (
            f"export_docs:{row['id']}",
            f"Send final documents for invoice {invoice}",
            f"Shipped to {buyer} on {shipped.isoformat()} — {days} days ago — and the "
            "final documents are still not marked as sent.",
            permissions.ROLE_EXPORT, today, "high",
            "exports", str(row["id"]), f"Invoice {invoice}",
            "exports.html", False,
        )


# Prefix -> generator. The prefix is what auto-close scans, so it must match the
# source_key the generator emits.
SYSTEM_GENERATORS = (
    ("pi_approval", _gen_pi_approvals),
    ("po_approval", _gen_po_approvals),
    ("licence_expiry", _gen_licence_expiry),
    ("insurance_expiry", _gen_insurance_expiry),
    ("payment_due", _gen_payment_due),
    ("export_docs", _gen_export_docs),
)


def sync_system_tasks(session_user: Optional[dict] = None) -> dict:
    """
    Bring the system-generated tasks in line with current ERP state.

    Idempotent and safe to call on every page load: an unchanged condition
    updates its existing row rather than creating a second one, and a condition
    that has gone away closes its task with a note saying so.
    """
    ensure_schema()
    company_id = _company_id()
    today = _dt.date.today()
    created = updated = closed = 0
    skipped: list[str] = []

    con = _get_conn()
    try:
        cur = con.cursor()
        for prefix, generator in SYSTEM_GENERATORS:
            # Each generator gets a savepoint. A plain rollback() here would
            # discard the whole transaction — including the tasks the generators
            # before it had already written — so one missing source table or one
            # transient error would silently throw away everybody else's work.
            cur.execute(f"SAVEPOINT gen_{prefix}")
            try:
                rows = list(generator(cur, today))
            except Exception as exc:  # noqa: BLE001 - one bad source must not blank the page
                cur.execute(f"ROLLBACK TO SAVEPOINT gen_{prefix}")
                skipped.append(f"{prefix}: {exc}")
                continue

            live_keys = set()
            for (source_key, title, description, target_role, due_date, priority,
                 link_module, link_record_id, link_label, link_url, requires_proof) in rows:
                live_keys.add(source_key)
                cur.execute(
                    """
                    INSERT INTO tasks (company_id, title, description, target_role,
                                       status, priority, due_date, requires_proof,
                                       link_module, link_record_id, link_label, link_url,
                                       source, source_key,
                                       assigned_by_username, assigned_by_full_name)
                    VALUES (%s, %s, %s, %s, 'open', %s, %s, %s, %s, %s, %s, %s,
                            'system', %s, 'system', 'ERP System')
                    ON CONFLICT (company_id, source_key) WHERE source_key IS NOT NULL DO UPDATE
                       SET title = EXCLUDED.title,
                           description = EXCLUDED.description,
                           due_date = EXCLUDED.due_date,
                           priority = EXCLUDED.priority,
                           link_url = EXCLUDED.link_url,
                           updated_at = NOW()
                     WHERE tasks.status = ANY(%s)
                    RETURNING (xmax = 0) AS inserted
                    """,
                    (company_id, title, description, target_role, priority, due_date,
                     requires_proof, link_module, link_record_id, link_label, link_url,
                     source_key, list(LIVE_STATUSES)),
                )
                row = cur.fetchone()
                if row is None:
                    # Conflicted with a row already closed — leave it closed.
                    continue
                if row.get("inserted"):
                    created += 1
                else:
                    updated += 1

            # Auto-close: previously generated, no longer a live condition.
            cur.execute(
                f"""
                UPDATE tasks
                   SET status = 'done', completed_at = NOW(),
                       completed_by_username = 'system',
                       proof_note = COALESCE(proof_note, 'Closed automatically — the '
                                             'underlying record was dealt with.'),
                       updated_at = NOW()
                 WHERE {_TENANT_PRED}
                   AND source = 'system'
                   AND source_key LIKE %s
                   AND status = ANY(%s)
                   AND NOT (source_key = ANY(%s))
                RETURNING id
                """,
                (f"{prefix}:%", list(LIVE_STATUSES), list(live_keys) or [""]),
            )
            closed += len(cur.fetchall())
            cur.execute(f"RELEASE SAVEPOINT gen_{prefix}")
        con.commit()
    finally:
        con.close()

    return {"created": created, "updated": updated, "closed": closed, "skipped": skipped}


def options() -> dict:
    """Everything the form needs to render without hardcoding a second copy."""
    return {
        "statuses": [{"value": s, "label": STATUS_LABELS[s]} for s in STATUSES],
        "live_statuses": list(LIVE_STATUSES),
        "priorities": [{"value": p, "label": PRIORITY_LABELS[p]} for p in PRIORITIES],
        "recurrences": [{"value": r, "label": RECURRENCE_LABELS[r]} for r in RECURRENCES],
        "views": list(VIEWS),
    }

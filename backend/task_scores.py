"""
Task scorecard — how reliably delegated work actually gets done.

Scores people on the tasks they were given: were they finished by the date they
were due, did they come back accepted first time, and how long did they sit
before anyone touched them.

FAIRNESS IS THE WHOLE DESIGN PROBLEM
A scoring system people believe is unfair gets gamed or resented, and then it is
worse than having none. Five rules exist for that reason and each one excludes
something a naive version would have counted:

  1. Only work assigned BY SOMEONE ELSE counts toward a score. Otherwise anyone
     could raise five easy tasks for themselves and finish them. Self-assigned
     work is still counted and shown, in its own column, as context.
  2. System tasks are excluded entirely. They are generated from ERP records and
     closed automatically by the worker, so counting them would score people on
     the scheduler's behaviour rather than their own.
  3. Punctuality is measured only over tasks that HAD a due date. A task with no
     due date cannot be late, and treating it as on-time inflates the score just
     as much as treating it as late deflates it.
  4. Nobody is scored on a handful of tasks. Under MIN_COMPLETED_FOR_SCORE the
     row shows the counts but no score, because a number derived from two tasks
     invites an argument it cannot win.
  5. Cancelled tasks are excluded. A task called off is not a failure to deliver.

WHAT IS DELIBERATELY *NOT* SCORED
Time spent blocked. A task held up waiting on somebody else is not the holder's
fault, and this module has no way to attribute that reliably. Blocked spells are
counted and shown so a manager can see the context, but they do not move the
score. If they did, the incentive would be to never mark anything blocked, which
would destroy the one signal that surfaces bottlenecks.

WHO CAN SEE WHOSE SCORE
The same rank rule as delegation: yourself always, plus anyone ranked below you,
plus everyone if you are the owner. Peers cannot see each other's scores.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Optional

import permissions
import tasks
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# Composite weights. Punctuality dominates because a due date is the promise the
# task was raised on; the other two describe how the work felt to manage.
WEIGHT_PUNCTUALITY = 0.50
WEIGHT_QUALITY = 0.30
WEIGHT_RESPONSIVENESS = 0.20

# Responsiveness scale: picked up within a day scores full marks, untouched for a
# week scores nothing, linear in between. Arbitrary but explicit, and one edit
# changes it everywhere.
RESPONSE_TARGET_DAYS = 1.0
RESPONSE_FLOOR_DAYS = 7.0

# Below this, counts are shown and the score is withheld.
MIN_COMPLETED_FOR_SCORE = 5

PERIODS = {"30": 30, "90": 90, "180": 180, "365": 365}
DEFAULT_PERIOD = "90"

BANDS = (
    (85, "Excellent", "good"),
    (70, "Good", "good"),
    (50, "Needs attention", "warn"),
    (0, "At risk", "bad"),
)


def _unscored_reason(completed: int) -> str:
    if completed == 0:
        return (f"No completed tasks in this period. "
                f"{MIN_COMPLETED_FOR_SCORE} are needed before a score is shown.")
    return (f"{completed} completed task{'' if completed == 1 else 's'} in this period — "
            f"{MIN_COMPLETED_FOR_SCORE} are needed before a score is shown.")


def _band(score: Optional[float]) -> tuple[Optional[str], str]:
    if score is None:
        return None, ""
    for threshold, label, tone in BANDS:
        if score >= threshold:
            return label, tone
    return "At risk", "bad"


def _visible_people(cur, company_id: int, session_user: Optional[dict]) -> list[dict]:
    """
    Whose scores this user may see — the delegation rank rule, reused.

    A retired role (rank 0) is excluded: it cannot be assigned work, so it has
    nothing to score, and listing it would just add a permanently empty row.
    """
    role = permissions.normalize_role((session_user or {}).get("role"))
    is_owner = role == permissions.ROLE_OWNER
    my_rank = tasks.ROLE_RANK.get(role, 0)
    my_id = (session_user or {}).get("user_id")

    cur.execute(
        """
        SELECT id, username, full_name, role FROM erp_users
         WHERE company_id = %s AND is_active
         ORDER BY full_name NULLS LAST, username
        """,
        (company_id,),
    )
    out = []
    for row in cur.fetchall():
        row = dict(row)
        rank = tasks.ROLE_RANK.get(permissions.normalize_role(row.get("role")), 0)
        if rank <= 0:
            continue
        is_self = my_id is not None and int(my_id) == int(row["id"])
        if is_owner or is_self or rank < my_rank:
            row["is_self"] = is_self
            out.append(row)
    return out


def _score_response(avg_days: Optional[float]) -> Optional[float]:
    if avg_days is None:
        return None
    if avg_days <= RESPONSE_TARGET_DAYS:
        return 100.0
    if avg_days >= RESPONSE_FLOOR_DAYS:
        return 0.0
    span = RESPONSE_FLOOR_DAYS - RESPONSE_TARGET_DAYS
    return round((1 - (avg_days - RESPONSE_TARGET_DAYS) / span) * 100, 1)


def _composite(punctuality: Optional[float], quality: Optional[float],
               responsiveness: Optional[float]) -> Optional[float]:
    """
    Weighted mean over whatever components exist.

    A missing component is dropped and the remaining weights are renormalised,
    rather than counted as zero — somebody whose tasks carried no due dates would
    otherwise score 0 for punctuality they were never given a chance to show.
    """
    parts = [(punctuality, WEIGHT_PUNCTUALITY), (quality, WEIGHT_QUALITY),
             (responsiveness, WEIGHT_RESPONSIVENESS)]
    live = [(v, w) for v, w in parts if v is not None]
    if not live:
        return None
    total_weight = sum(w for _, w in live)
    return round(sum(v * w for v, w in live) / total_weight, 1)


def _fetch(cur, company_id: int, since: _dt.date) -> list[dict]:
    """
    One row per relevant task, with the derived timings attached.

    Aggregation happens in Python: the rules above are conditional enough that
    expressing them in SQL would be a single unreadable query, and the row count
    here is tasks-per-quarter, not millions.
    """
    cur.execute(
        f"""
        SELECT t.id, t.assignee_user_id, t.assigned_by_user_id, t.due_date,
               t.status, t.completed_at, t.created_at, t.requires_verification,
               -- First time anybody moved it off the to-do column.
               (SELECT MIN(a.created_at) FROM task_activity a
                 WHERE a.task_id = t.id AND a.action = 'status:in_progress')
                   AS first_touch,
               -- Rejections after review. The quality signal.
               (SELECT COUNT(*) FROM task_activity a
                 WHERE a.task_id = t.id AND a.action = 'reopened') AS sent_back,
               (SELECT COUNT(*) FROM task_activity a
                 WHERE a.task_id = t.id AND a.action = 'status:blocked') AS blocked_spells
          FROM tasks t
         WHERE {_TENANT_PRED}
           AND t.source <> 'system'
           AND t.status <> 'cancelled'
           AND t.assignee_user_id IS NOT NULL
           -- Completed inside the period (for the scored metrics) OR still open
           -- (for "open now"/"overdue now", which describe today and must not be
           -- limited to tasks that happen to have been raised inside the window).
           AND (t.completed_at >= %s OR t.status = ANY(%s))
        """,
        (since, list(tasks.LIVE_STATUSES)),
    )
    return [dict(r) for r in cur.fetchall()]


def _blank(person: dict) -> dict:
    return {
        "user_id": person["id"],
        "username": person["username"],
        "full_name": person.get("full_name") or person["username"],
        "role": permissions.normalize_role(person.get("role")),
        "role_label": tasks.ROLE_LABELS.get(
            permissions.normalize_role(person.get("role")), "—"),
        "is_self": person.get("is_self", False),
        "completed": 0, "on_time": 0, "late": 0, "no_due_date": 0,
        "open_now": 0, "open_overdue": 0, "blocked_spells": 0,
        # sent_back counts rejection EVENTS, for the column. sent_back_tasks
        # counts tasks that were rejected at least once, which is what the score
        # uses — so one task bounced three times costs a person once, not thrice.
        "sent_back": 0, "sent_back_tasks": 0,
        "self_assigned_completed": 0,
        "_response_days": [], "_lateness_days": [],
    }


def build(session_user: Optional[dict], *, period: str = DEFAULT_PERIOD) -> dict:
    if period not in PERIODS:
        raise ValueError(f"Period must be one of: {', '.join(PERIODS)} days.")
    tasks.ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    days = PERIODS[period]
    today = _dt.date.today()
    since = today - _dt.timedelta(days=days)

    con = tenancy.get_conn()
    try:
        cur = con.cursor()
        people = _visible_people(cur, company_id, session_user)
        rows = _fetch(cur, company_id, since)
    finally:
        con.close()

    by_id = {int(p["id"]): _blank(p) for p in people}

    for row in rows:
        assignee = row.get("assignee_user_id")
        if assignee is None or int(assignee) not in by_id:
            continue
        bucket = by_id[int(assignee)]
        assigner = row.get("assigned_by_user_id")
        # Rule 1: only work given by someone else is scored.
        delegated = assigner is not None and int(assigner) != int(assignee)

        completed_at = row.get("completed_at")
        due = row.get("due_date")
        if isinstance(due, _dt.datetime):
            due = due.date()

        if row["status"] == tasks.STATUS_DONE and completed_at:
            done_on = completed_at.date()
            if done_on < since:
                pass
            elif not delegated:
                bucket["self_assigned_completed"] += 1
            else:
                bucket["completed"] += 1
                rejections = int(row.get("sent_back") or 0)
                bucket["sent_back"] += rejections
                if rejections:
                    bucket["sent_back_tasks"] += 1
                bucket["blocked_spells"] += int(row.get("blocked_spells") or 0)
                if due is None:
                    bucket["no_due_date"] += 1
                elif done_on <= due:
                    bucket["on_time"] += 1
                    bucket["_lateness_days"].append((done_on - due).days)
                else:
                    bucket["late"] += 1
                    bucket["_lateness_days"].append((done_on - due).days)
                if row.get("first_touch") and row.get("created_at"):
                    delta = (row["first_touch"] - row["created_at"]).total_seconds() / 86400
                    if delta >= 0:
                        bucket["_response_days"].append(delta)
        elif row["status"] in tasks.LIVE_STATUSES:
            bucket["open_now"] += 1
            if due is not None and due < today:
                bucket["open_overdue"] += 1

    scored: list[dict] = []
    for bucket in by_id.values():
        completed = bucket["completed"]
        punctual_base = bucket["on_time"] + bucket["late"]
        punctuality = (bucket["on_time"] / punctual_base * 100) if punctual_base else None

        # Distinct tasks, not rejection events — see the note in _blank().
        quality = None
        if completed:
            bounced = min(bucket["sent_back_tasks"], completed)
            quality = max(0.0, (completed - bounced) / completed * 100)

        response_days = (sum(bucket["_response_days"]) / len(bucket["_response_days"])
                         if bucket["_response_days"] else None)
        responsiveness = _score_response(response_days)

        enough = completed >= MIN_COMPLETED_FOR_SCORE
        composite = _composite(punctuality, quality, responsiveness) if enough else None
        band, tone = _band(composite)

        lateness = bucket["_lateness_days"]
        entry = {k: v for k, v in bucket.items() if not k.startswith("_")}
        entry.update({
            "punctuality": round(punctuality, 1) if punctuality is not None else None,
            "quality": round(quality, 1) if quality is not None else None,
            "responsiveness": responsiveness,
            "avg_response_days": round(response_days, 1) if response_days is not None else None,
            "avg_days_vs_due": round(sum(lateness) / len(lateness), 1) if lateness else None,
            "score": composite,
            "band": band,
            "tone": tone,
            "scored": enough,
            "why_unscored": (None if enough else _unscored_reason(completed)),
        })
        scored.append(entry)

    # Scored people first, best score first; unscored fall to the bottom
    # alphabetically rather than being ranked by an absent number.
    scored.sort(key=lambda r: (not r["scored"], -(r["score"] or 0), r["full_name"]))

    team_completed = sum(r["completed"] for r in scored)
    team_on_time = sum(r["on_time"] for r in scored)
    team_late = sum(r["late"] for r in scored)
    team_base = team_on_time + team_late
    team_punctuality = round(team_on_time / team_base * 100, 1) if team_base else None

    return {
        "period": period,
        "period_days": days,
        "since": since.isoformat(),
        "people": scored,
        "team": {
            "completed": team_completed,
            "on_time": team_on_time,
            "late": team_late,
            "punctuality": team_punctuality,
            "open_overdue": sum(r["open_overdue"] for r in scored),
            "people_scored": sum(1 for r in scored if r["scored"]),
            "people_total": len(scored),
        },
        "rules": {
            "weights": {"punctuality": WEIGHT_PUNCTUALITY, "quality": WEIGHT_QUALITY,
                        "responsiveness": WEIGHT_RESPONSIVENESS},
            "min_completed": MIN_COMPLETED_FOR_SCORE,
            "response_target_days": RESPONSE_TARGET_DAYS,
            "response_floor_days": RESPONSE_FLOOR_DAYS,
            "excludes": [
                "Work you assigned to yourself (counted separately, not scored)",
                "Tasks the ERP raised automatically",
                "Cancelled tasks",
                "Time spent blocked — shown for context, never scored",
            ],
        },
        "periods": [{"value": k, "label": f"Last {v} days"}
                    for k, v in sorted(PERIODS.items(), key=lambda x: x[1])],
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }

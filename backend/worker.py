"""
Background worker — the clock.

Everything else in this app happens because a human opened a page. This is the
one thing that happens on its own: it wakes up, works out what is due, and does
it. Without it the derived tasks in tasks.py only appear when someone loads the
board, and nothing at all watches a licence expire over a weekend.

WHERE IT RUNS
    A daemon thread inside the existing api_server process. Deliberate: the
    deployment is a single Docker service (CMD python api_server.py), so this
    costs no new service and needs no Dockerfile change. Every tick is wrapped
    in a Postgres advisory lock, so if the service is ever scaled to two
    instances only one of them works and nobody gets two copies of the same
    email. Lifting this into its own Render worker later means calling
    run_forever() from a separate entrypoint — the jobs do not change.

HOW SCHEDULING SURVIVES A RESTART
    There is no in-memory timetable. Whether a job is due is derived from
    worker_runs: the last run that finished 'ok', per company, per job. So a
    deploy in the middle of the afternoon does not re-send the 08:00 digest, and
    a job that failed is retried on the next tick instead of being skipped until
    tomorrow.

THE FIRST RUN IS A SEEDING RUN
    A job that has never completed for a company runs with seed=True: it queues
    its notifications as 'suppressed' rather than sending them. This is the
    difference between a useful alerting system and one that emails everybody
    about three years of history a minute after it is switched on. From the
    second run onwards only genuinely new conditions notify.

WHY COMPLIANCE REMINDERS ARE NOT THEIR OWN GENERATORS
    tasks.sync_system_tasks() already turns a licence nearing expiry, an
    unapproved PI or an overdue payment into a task with a due date and an owning
    desk. Reminders therefore ride on those tasks rather than re-querying
    advance_licenses and insurance_policies here. One definition of "what is
    outstanding", not two that can disagree.
"""

from __future__ import annotations

import datetime as _dt
import os
import threading
import traceback
from typing import Any, Callable, Optional

import notifications
import permissions
import tasks
import tenancy

# One arbitrary but fixed key. Any process holding it is the one doing the work.
_ADVISORY_LOCK_KEY = 8_142_073_915

TICK_SECONDS = int(os.environ.get("WORKER_TICK_SECONDS") or 60)

# Staged lead times, the pattern compliance tooling converges on: tell someone
# early enough to act, then again as it gets close, rather than once.
REMINDER_STAGES = (30, 14, 7, 3, 1, 0)
# How overdue before the person who assigned it is told too.
ESCALATE_AFTER_DAYS = 3

_started = False
_start_lock = threading.Lock()


def enabled() -> bool:
    return str(os.environ.get("WORKER_ENABLED") or "1").strip().lower() not in (
        "0", "false", "no", "off")


# ─────────────────────────────────────────────────────────────────────────────
# Job plumbing
# ─────────────────────────────────────────────────────────────────────────────

class Job:
    """
    One unit of scheduled work.

    every_minutes → run at most that often.
    at_hour       → run once per local day, at or after that hour.
    """

    def __init__(self, name: str, fn: Callable, *, every_minutes: Optional[int] = None,
                 at_hour: Optional[int] = None, seedable: bool = True):
        if (every_minutes is None) == (at_hour is None):
            raise ValueError("A job needs exactly one of every_minutes or at_hour.")
        self.name = name
        self.fn = fn
        self.every_minutes = every_minutes
        self.at_hour = at_hour
        # A job that only moves already-queued rows has nothing to seed.
        self.seedable = seedable


def _last_ok(cur, company_id: int, job_name: str) -> Optional[_dt.datetime]:
    cur.execute(
        f"""
        SELECT MAX(started_at) AS at FROM worker_runs
         WHERE {tenancy.TENANT_PRED} AND job_name = %s AND status = 'ok'
        """,
        (job_name,),
    )
    row = cur.fetchone() or {}
    return row.get("at")


def _is_due(job: Job, last: Optional[_dt.datetime], now_utc: _dt.datetime,
            local: _dt.datetime) -> bool:
    if last is None:
        return True
    if job.every_minutes is not None:
        return (now_utc - last).total_seconds() >= job.every_minutes * 60
    # Daily: due once the local hour is reached, if today has not run yet.
    last_local = last.astimezone(local.tzinfo)
    if last_local.date() >= local.date():
        return False
    return local.hour >= int(job.at_hour)


def _record(cur, company_id: int, job_name: str, status: str, items: int,
            detail: str = "", error: str = "") -> None:
    cur.execute(
        """
        INSERT INTO worker_runs (company_id, job_name, started_at, finished_at,
                                 status, items, detail, error)
        VALUES (%s, %s, NOW(), NOW(), %s, %s, %s, %s)
        """,
        (company_id, job_name, status, items, detail[:1000] or None, error[:2000] or None),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Recipients
# ─────────────────────────────────────────────────────────────────────────────

def _users(cur, company_id: int) -> list[dict]:
    cur.execute(
        """
        SELECT id, username, full_name, role, email, phone
          FROM erp_users
         WHERE company_id = %s AND is_active
        """,
        (company_id,),
    )
    return [dict(r) for r in cur.fetchall()]


def _by_id(users: list[dict]) -> dict[int, dict]:
    return {int(u["id"]): u for u in users}


def _holders_of(users: list[dict], role: str) -> list[dict]:
    """
    Everyone who can act on work queued for a desk.

    Owners are included for every desk: they outrank all of it, and an unclaimed
    queue item that nobody holds the role for would otherwise be announced to
    no one at all.
    """
    normalized = permissions.normalize_role(role)
    out = [u for u in users if permissions.normalize_role(u.get("role")) == normalized]
    if normalized != permissions.ROLE_OWNER:
        out += [u for u in users
                if permissions.normalize_role(u.get("role")) == permissions.ROLE_OWNER]
    seen, unique = set(), []
    for user in out:
        if int(user["id"]) not in seen:
            seen.add(int(user["id"]))
            unique.append(user)
    return unique


# ─────────────────────────────────────────────────────────────────────────────
# Jobs
# ─────────────────────────────────────────────────────────────────────────────

def job_system_tasks(company_id: int, *, seed: bool) -> tuple[int, str]:
    """Refresh the ERP-derived tasks so they exist without anyone loading a page."""
    result = tasks.sync_system_tasks(None)
    detail = (f"created={result['created']} updated={result['updated']} "
              f"closed={result['closed']}")
    if result.get("skipped"):
        detail += f" skipped={len(result['skipped'])}"
    return result["created"] + result["closed"], detail


def _stage_for(days_until: int) -> Optional[int]:
    """The reminder stage a due date falls in, or None between stages."""
    if days_until < 0:
        return None
    for stage in REMINDER_STAGES:
        if days_until == stage:
            return stage
    return None


def job_task_alerts(company_id: int, *, seed: bool) -> tuple[int, str]:
    """
    Tell people what is theirs and what is late.

    Covers both hand-raised tasks and the ERP-derived ones, since both are rows
    in `tasks`. Every dedupe key carries the date or the stage, so a nudge fires
    once per stage rather than once per tick.
    """
    today = _dt.date.today()
    queued = 0
    counts = {"due": 0, "overdue": 0, "review": 0, "escalated": 0, "unclaimed": 0}

    con = tenancy.get_conn()
    try:
        cur = con.cursor()
        users = _users(cur, company_id)
        by_id = _by_id(users)

        cur.execute(
            f"""
            SELECT id, title, status, priority, due_date, assignee_user_id,
                   assigned_by_user_id, target_role, source, link_url,
                   completed_by_username
              FROM tasks
             WHERE {tenancy.TENANT_PRED}
               AND status = ANY(%s)
               AND (start_date IS NULL OR start_date <= %s)
             ORDER BY id
            """,
            (list(tasks.LIVE_STATUSES), today),
        )
        rows = [dict(r) for r in cur.fetchall()]

        for row in rows:
            link = row.get("link_url") or "tasks.html"
            title = row["title"]
            due = row.get("due_date")
            days = (due - today).days if due else None

            assignee = by_id.get(int(row["assignee_user_id"])) if row.get("assignee_user_id") else None
            assigner = by_id.get(int(row["assigned_by_user_id"])) if row.get("assigned_by_user_id") else None

            # ── Work waiting for a sign-off, to the person who must give it ──
            if row["status"] == tasks.STATUS_REVIEW and assigner:
                queued += notifications.queue(
                    cur, company_id, user=assigner, kind="task_review",
                    subject=f"Waiting for your sign-off: {title}",
                    body=f"{row.get('completed_by_username') or 'The assignee'} has marked "
                         f"this done and it needs your review before it closes.",
                    link_url=link, urgency=notifications.URGENCY_INSTANT,
                    dedupe_key=f"task_review:{row['id']}", seed_only=seed)
                counts["review"] += 1

            # ── Unclaimed desk work: everyone who could pick it up ──
            #
            # Deliberately NOT on the staged countdown the assigned tasks use.
            # The condition here is "nobody has touched this", which is true
            # every day it stays true — a PI sitting at the approval desk due in
            # two days would otherwise fall between the 3-day and 1-day stages
            # and never be mentioned at all. So: once a day, and it only
            # interrupts when it is close or already late.
            if not assignee and row.get("target_role"):
                overdue = days is not None and days < 0
                urgent = overdue or (days is not None and days <= 3)
                for holder in _holders_of(users, row["target_role"]):
                    queued += notifications.queue(
                        cur, company_id, user=holder,
                        kind=("approval_waiting" if str(row.get("source")) == "system"
                              else "task_assigned"),
                        subject=f"{'Overdue' if overdue else 'Waiting'}: {title}",
                        body=("Nobody has picked this up yet."
                              + (f" Due {due.isoformat()}." if due else "")),
                        link_url=link,
                        urgency=(notifications.URGENCY_INSTANT if urgent
                                 else notifications.URGENCY_DIGEST),
                        dedupe_key=f"task_unclaimed:{row['id']}:{today.isoformat()}",
                        seed_only=seed)
                counts["unclaimed"] += 1
                continue

            if not assignee or days is None:
                continue

            # ── Due and overdue, to the person holding it ──
            if days < 0:
                queued += notifications.queue(
                    cur, company_id, user=assignee, kind="task_overdue",
                    subject=f"Overdue by {abs(days)} day{'s' if abs(days) != 1 else ''}: {title}",
                    body=f"This was due on {due.isoformat()} and is still open.",
                    link_url=link, urgency=notifications.URGENCY_INSTANT,
                    # Once per day while it stays late, not once per tick.
                    dedupe_key=f"task_overdue:{row['id']}:{today.isoformat()}",
                    seed_only=seed)
                counts["overdue"] += 1

                if abs(days) >= ESCALATE_AFTER_DAYS and assigner \
                        and int(assigner["id"]) != int(assignee["id"]):
                    # Escalation changes the audience, which is the whole point:
                    # an overdue task nobody above knows about is not tracked.
                    queued += notifications.queue(
                        cur, company_id, user=assigner, kind="task_overdue",
                        subject=f"{assignee.get('full_name')} is {abs(days)} days late: {title}",
                        body="You assigned this. It is past due and has not moved.",
                        link_url=link, urgency=notifications.URGENCY_INSTANT,
                        dedupe_key=f"task_escalate:{row['id']}:{today.isoformat()}",
                        seed_only=seed)
                    counts["escalated"] += 1
            else:
                stage = _stage_for(days)
                if stage is not None:
                    when = "today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}"
                    queued += notifications.queue(
                        cur, company_id, user=assignee, kind="task_due",
                        subject=f"Due {when}: {title}",
                        body=f"Due date {due.isoformat()}.",
                        link_url=link,
                        # Close things interrupt; distant ones wait for the digest.
                        urgency=(notifications.URGENCY_INSTANT if days <= 1
                                 else notifications.URGENCY_DIGEST),
                        dedupe_key=f"task_due:{row['id']}:d{stage}", seed_only=seed)
                    counts["due"] += 1
        con.commit()
    finally:
        con.close()

    detail = " ".join(f"{k}={v}" for k, v in counts.items() if v)
    return queued, (detail or "nothing due") + (" (seeding)" if seed else "")


def job_digests(company_id: int, *, seed: bool) -> tuple[int, str]:
    """Collapse each person's held items into one message at their chosen hour."""
    con = tenancy.get_conn()
    try:
        users = _users(con.cursor(), company_id)
    finally:
        con.close()
    result = notifications.build_digests(users)
    return result["digests"], f"digests={result['digests']}"


def job_dispatch(company_id: int, *, seed: bool) -> tuple[int, str]:
    """Actually send. Separated so a failing sender never blocks queueing."""
    result = notifications.dispatch_due()
    return result["sent"], (f"sent={result['sent']} failed={result['failed']} "
                            f"considered={result['considered']}")


JOBS: tuple[Job, ...] = (
    # Cheap and the source of everything else, so it runs often.
    Job("system_tasks", job_system_tasks, every_minutes=15),
    Job("task_alerts", job_task_alerts, every_minutes=60),
    # Hourly rather than daily: each user has their own digest_hour and the job
    # only acts on the ones whose hour it currently is.
    Job("digests", job_digests, every_minutes=60, seedable=False),
    Job("dispatch", job_dispatch, every_minutes=2, seedable=False),
)


# ─────────────────────────────────────────────────────────────────────────────
# The tick
# ─────────────────────────────────────────────────────────────────────────────

def _active_companies(cur) -> list[dict]:
    cur.execute("SELECT id, slug, name FROM erp_companies WHERE is_active ORDER BY id")
    return [dict(r) for r in cur.fetchall()]


def run_once(*, force_job: Optional[str] = None, force: bool = False) -> dict:
    """
    One pass over every company and job.

    Returns a summary rather than logging only, so a test and the ops endpoint
    can both assert on what happened. `force` ignores the schedule.
    """
    notifications.ensure_schema()
    tasks.ensure_schema()

    summary: dict[str, Any] = {"companies": 0, "ran": [], "skipped": 0, "errors": []}

    # This is reachable from a request (POST /api/worker/run), not just from the
    # worker thread, so the tenant context that was here on the way in has to be
    # put back on the way out. Clearing it would leave the rest of that request
    # with no tenant, and the pool re-applies the GUC from this ContextVar on
    # every connection it hands out.
    outer_company_id = tenancy.get_request_company_id()

    lock_con = tenancy._raw_conn()
    try:
        lock_cur = lock_con.cursor()
        lock_cur.execute("SELECT pg_try_advisory_lock(%s) AS got", (_ADVISORY_LOCK_KEY,))
        if not (lock_cur.fetchone() or {}).get("got"):
            # Another instance is mid-tick. Not an error.
            summary["skipped_tick"] = "another instance holds the lock"
            return summary

        try:
            lock_cur.execute("SELECT set_config('app.tenant_bypass', '1', false)")
            companies = _active_companies(lock_cur)
            summary["companies"] = len(companies)

            for company in companies:
                company_id = int(company["id"])
                # The worker has no request, so it plays the part of one: set the
                # tenant, run, and the same TENANT_PRED that protects the API
                # protects the job. A ContextVar in this thread cannot leak into
                # a request thread.
                tenancy.set_request_company_id(company_id)
                try:
                    now_utc = _dt.datetime.now(_dt.timezone.utc)
                    local = notifications._local_now(notifications.DEFAULT_TIMEZONE)

                    for job in JOBS:
                        if force_job and job.name != force_job:
                            continue
                        con = tenancy.get_conn()
                        try:
                            cur = con.cursor()
                            last = _last_ok(cur, company_id, job.name)
                            if not force and not _is_due(job, last, now_utc, local):
                                summary["skipped"] += 1
                                continue
                            seed = job.seedable and last is None
                            try:
                                items, detail = job.fn(company_id, seed=seed)
                                _record(cur, company_id, job.name, "ok", items, detail)
                                summary["ran"].append({
                                    "company": company["slug"], "job": job.name,
                                    "items": items, "detail": detail, "seeded": seed,
                                })
                            except Exception as exc:  # noqa: BLE001
                                # Recorded as 'error', so scheduling retries it
                                # next tick instead of counting it as done.
                                traceback.print_exc()
                                _record(cur, company_id, job.name, "error", 0,
                                        "", f"{type(exc).__name__}: {exc}")
                                summary["errors"].append(
                                    f"{company['slug']}/{job.name}: {exc}")
                            con.commit()
                        finally:
                            con.close()
                finally:
                    tenancy.set_request_company_id(outer_company_id)
        finally:
            lock_cur.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))
    finally:
        lock_con.close()
        tenancy.set_request_company_id(outer_company_id)
    return summary


def run_forever() -> None:
    import time
    print(f"[worker] started, tick={TICK_SECONDS}s, "
          f"channels={notifications.channel_status()}", flush=True)
    while True:
        try:
            summary = run_once()
            if summary.get("ran") or summary.get("errors"):
                print(f"[worker] {summary}", flush=True)
        except Exception as exc:  # noqa: BLE001 — the loop must outlive any tick
            print(f"[worker] tick failed: {exc}", flush=True)
            traceback.print_exc()
        time.sleep(TICK_SECONDS)


def start_background_thread() -> bool:
    """
    Start the loop alongside the web server. Idempotent.

    A daemon thread so it never holds up a shutdown, and the first tick is
    delayed so it cannot contend with the startup migrations.
    """
    global _started
    if not enabled():
        print("[worker] disabled by WORKER_ENABLED", flush=True)
        return False
    with _start_lock:
        if _started:
            return False
        _started = True

    def _run():
        import time
        time.sleep(20)
        run_forever()

    threading.Thread(target=_run, name="erp-worker", daemon=True).start()
    return True


if __name__ == "__main__":
    # Entrypoint for running as its own Render worker instead of a thread.
    run_forever()

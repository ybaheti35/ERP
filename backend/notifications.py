"""
Notifications — the outbox.

A notification is a row, not a function call. Anything that needs to tell
somebody something calls queue() and returns; the worker sends it later. Three
things follow from that and they are the whole reason for the design:

  * No user request ever waits on a mail server, and a send that fails is
    retried instead of lost.
  * Every message the system has ever sent is on record, with its outcome. When
    someone says "nobody told me", there is an answer.
  * dedupe_key makes queueing idempotent. A licence that is expiring is
    expiring on every tick of the worker; without the key it would be mailed
    every fifteen minutes forever.

Channels are transports behind the same queue: email over SMTP, WhatsApp over
the Meta Cloud API, and in-app (which is just the row itself, read by the bell).

DRY RUN IS THE DEFAULT. A channel is live only when its credentials are present
in the environment. Until then the worker still queues and still resolves
recipients, and marks each row 'sent' with dry_run = TRUE, recording exactly
what would have left the building. Deploy it, read the queue for a day, then set
the credentials. A scheduler's classic failure is emailing three years of
overdue history thirty seconds after first boot; see also the seeding pass in
worker.py, which suppresses pre-existing conditions instead of announcing them.

WhatsApp note: outside a 24-hour reply window Meta only accepts pre-approved
template messages, so freeform business alerts are not possible. The channel
carries template_name + payload for that reason; approval is an account-level
step with days of lead time.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import smtplib
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Optional

import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

CHANNEL_EMAIL = "email"
CHANNEL_WHATSAPP = "whatsapp"
CHANNEL_INAPP = "inapp"
CHANNELS = (CHANNEL_EMAIL, CHANNEL_WHATSAPP, CHANNEL_INAPP)

# 'instant' leaves on the next dispatch pass. 'digest' is held and rolled into
# one message per person per day, because thirty separate emails about thirty
# tasks is how people learn to filter your alerts into a folder they never open.
URGENCY_INSTANT = "instant"
URGENCY_DIGEST = "digest"
URGENCIES = (URGENCY_INSTANT, URGENCY_DIGEST)

STATUS_QUEUED = "queued"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_SUPPRESSED = "suppressed"
STATUSES = (STATUS_QUEUED, STATUS_SENT, STATUS_FAILED, STATUS_SUPPRESSED)

MAX_ATTEMPTS = 5

# Event kinds. Every queue() call names one so a user can mute a category
# without muting everything, and so the digest can group sensibly.
KINDS = {
    "task_assigned": "A task was assigned to you",
    "task_due": "A task is due",
    "task_overdue": "A task is overdue",
    "task_review": "Work is waiting for your sign-off",
    "task_returned": "A task was sent back to you",
    "task_comment": "Someone commented on your task",
    "approval_waiting": "A document is waiting at your approval desk",
    "licence_expiry": "An advance licence is running out of validity",
    "insurance_expiry": "An insurance policy is due for renewal",
    "payment_due": "An accounts payment is due",
    "export_docs": "Final documents have not been sent",
    "digest": "Your daily summary",
    # Not offered in the mute list — a test you have muted would look broken.
    "test": "A test message",
}

_MAX_SUBJECT = 300
_MAX_BODY = 20000
DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_DIGEST_HOUR = 8
DEFAULT_QUIET_START = 21   # 21:00
DEFAULT_QUIET_END = 7      # 07:00

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+\.[^@\s]+$")
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")


# ─────────────────────────────────────────────────────────────────────────────
# Channel configuration — read from the environment, never from the database.
# ─────────────────────────────────────────────────────────────────────────────

def email_config() -> Optional[dict]:
    host = (os.environ.get("SMTP_HOST") or "").strip()
    if not host:
        return None
    return {
        "host": host,
        "port": int(os.environ.get("SMTP_PORT") or 587),
        "user": (os.environ.get("SMTP_USER") or "").strip() or None,
        "password": os.environ.get("SMTP_PASSWORD") or None,
        "from_email": (os.environ.get("SMTP_FROM")
                       or os.environ.get("SMTP_USER") or "").strip(),
        "from_name": (os.environ.get("SMTP_FROM_NAME") or "Satyam PlastFab ERP").strip(),
        # STARTTLS on 587, implicit TLS on 465.
        "use_ssl": str(os.environ.get("SMTP_SSL") or "").strip().lower() in ("1", "true", "yes")
                   or int(os.environ.get("SMTP_PORT") or 587) == 465,
        # Only for a trusted relay with no TLS at all; see _send_email.
        "allow_insecure": str(os.environ.get("SMTP_ALLOW_INSECURE") or "").strip().lower()
                          in ("1", "true", "yes"),
    }


def whatsapp_config() -> Optional[dict]:
    token = (os.environ.get("WHATSAPP_TOKEN") or "").strip()
    phone_id = (os.environ.get("WHATSAPP_PHONE_ID") or "").strip()
    if not token or not phone_id:
        return None
    return {
        "token": token,
        "phone_id": phone_id,
        "api_version": (os.environ.get("WHATSAPP_API_VERSION") or "v21.0").strip(),
    }


def dry_run_forced() -> bool:
    """A hard override, so a live-credentialled deployment can still rehearse."""
    return str(os.environ.get("NOTIFY_DRY_RUN") or "").strip().lower() in ("1", "true", "yes")


def channel_live(channel: str) -> bool:
    if dry_run_forced():
        return False
    if channel == CHANNEL_EMAIL:
        cfg = email_config()
        return bool(cfg and cfg["from_email"])
    if channel == CHANNEL_WHATSAPP:
        return whatsapp_config() is not None
    # In-app needs no transport: the row IS the delivery.
    return channel == CHANNEL_INAPP


def channel_status() -> dict:
    """Surfaced in the UI so nobody wonders why no email arrived."""
    email_cfg = email_config()
    return {
        "dry_run_forced": dry_run_forced(),
        "email": {
            "configured": bool(email_cfg),
            "live": channel_live(CHANNEL_EMAIL),
            "from": (email_cfg or {}).get("from_email"),
            "host": (email_cfg or {}).get("host"),
        },
        "whatsapp": {
            "configured": whatsapp_config() is not None,
            "live": channel_live(CHANNEL_WHATSAPP),
            # Meta will not accept freeform business-initiated messages.
            "requires_approved_templates": True,
        },
        "inapp": {"configured": True, "live": True},
    }


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

def _get_conn():
    return tenancy.get_conn()


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        # Identity lives on the user, not in preferences: an address is who they
        # are, whereas a preference is how they want to be reached. erp_users is
        # the one global (non-tenant) table, which is correct for both.
        cur.execute("ALTER TABLE erp_users ADD COLUMN IF NOT EXISTS email TEXT")
        cur.execute("ALTER TABLE erp_users ADD COLUMN IF NOT EXISTS phone TEXT")

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_prefs (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                user_id BIGINT NOT NULL,

                -- Opting out of a channel entirely.
                email_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                whatsapp_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                inapp_enabled BOOLEAN NOT NULL DEFAULT TRUE,

                -- Kinds this person does not want. Muting a kind never
                -- suppresses the in-app row, only the outbound channels: the
                -- record still exists, it just stops interrupting them.
                muted_kinds TEXT[] NOT NULL DEFAULT '{}',

                digest_hour INT NOT NULL DEFAULT 8,
                -- Nothing leaves between quiet_start and quiet_end local time.
                -- Held, not dropped.
                quiet_start INT NOT NULL DEFAULT 21,
                quiet_end INT NOT NULL DEFAULT 7,
                timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_prefs_user "
            "ON notification_prefs (company_id, user_id)"
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,

                user_id BIGINT,
                recipient_name TEXT,
                -- Resolved when queued, not when sent: if someone's address
                -- changes later, the record still shows where it actually went.
                to_address TEXT,

                channel TEXT NOT NULL,
                kind TEXT NOT NULL,
                urgency TEXT NOT NULL DEFAULT 'instant',

                subject TEXT NOT NULL,
                body TEXT,
                link_url TEXT,

                -- WhatsApp template name and its variables. Unused by email.
                template_name TEXT,
                payload JSONB,

                -- One row per (condition, person, channel). The whole reason
                -- re-queueing on every tick is safe.
                dedupe_key TEXT,

                status TEXT NOT NULL DEFAULT 'queued',
                -- Held until this moment: quiet hours, or a digest's send time.
                scheduled_for TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                attempts INT NOT NULL DEFAULT 0,
                last_error TEXT,
                sent_at TIMESTAMPTZ,
                -- TRUE means "this was a rehearsal, nothing actually left".
                dry_run BOOLEAN NOT NULL DEFAULT FALSE,
                provider_message_id TEXT,
                -- Why a row was never sent: muted, no address, seeding pass.
                suppressed_reason TEXT,

                read_at TIMESTAMPTZ,

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_dedupe
                ON notifications (company_id, dedupe_key)
             WHERE dedupe_key IS NOT NULL
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_due "
            "ON notifications (status, scheduled_for) WHERE status = 'queued'"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_bell "
            "ON notifications (company_id, user_id, channel, read_at)"
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS worker_runs (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                job_name TEXT NOT NULL,
                started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ,
                -- 'ok' | 'error' | 'skipped'. Scheduling reads the last 'ok',
                -- so a failed run is retried on the next tick rather than
                -- being treated as done.
                status TEXT NOT NULL DEFAULT 'ok',
                items INT NOT NULL DEFAULT 0,
                detail TEXT,
                error TEXT
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_worker_runs_lookup "
            "ON worker_runs (company_id, job_name, status, started_at DESC)"
        )

        for table in ("notification_prefs", "notifications", "worker_runs"):
            tenancy.ensure_table_isolation(cur, table)

        con.commit()
    finally:
        if own:
            con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Preferences
# ─────────────────────────────────────────────────────────────────────────────

def _default_prefs(user_id: int) -> dict:
    return {
        "user_id": user_id,
        "email_enabled": True,
        "whatsapp_enabled": False,
        "inapp_enabled": True,
        "muted_kinds": [],
        "digest_hour": DEFAULT_DIGEST_HOUR,
        "quiet_start": DEFAULT_QUIET_START,
        "quiet_end": DEFAULT_QUIET_END,
        "timezone": DEFAULT_TIMEZONE,
    }


def prefs_for(cur, company_id: int, user_id: int) -> dict:
    """Stored preferences, or the defaults. Never inserts on a read path."""
    cur.execute(
        f"SELECT * FROM notification_prefs WHERE user_id = %s AND {_TENANT_PRED}",
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        return _default_prefs(user_id)
    out = dict(row)
    out["muted_kinds"] = list(out.get("muted_kinds") or [])
    return out


def get_prefs(session_user: Optional[dict]) -> dict:
    ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        raise PermissionError("Not authenticated.")
    con = _get_conn()
    try:
        cur = con.cursor()
        prefs = prefs_for(cur, company_id, int(user_id))
        cur.execute("SELECT email, phone FROM erp_users WHERE id = %s", (int(user_id),))
        row = cur.fetchone() or {}
    finally:
        con.close()
    prefs["email"] = row.get("email")
    prefs["phone"] = row.get("phone")
    prefs["kinds"] = [{"value": k, "label": v} for k, v in KINDS.items()
                      if k not in ("digest", "test")]
    prefs["channels"] = channel_status()
    return prefs


def _hour(value, field: str, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        hour = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be an hour between 0 and 23.")
    if hour < 0 or hour > 23:
        raise ValueError(f"{field} must be an hour between 0 and 23.")
    return hour


def save_prefs(data: dict, session_user: Optional[dict]) -> dict:
    ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        raise PermissionError("Not authenticated.")
    data = data or {}

    email = (str(data.get("email") or "").strip() or None)
    if email and not _EMAIL_RE.match(email):
        raise ValueError("That does not look like an email address.")
    phone = (str(data.get("phone") or "").strip().replace(" ", "") or None)
    if phone:
        if not phone.startswith("+"):
            # Bare ten-digit Indian mobiles are what people actually type.
            digits = re.sub(r"\D", "", phone)
            if len(digits) == 10:
                phone = f"+91{digits}"
            elif len(digits) == 12 and digits.startswith("91"):
                phone = f"+{digits}"
        if not _E164_RE.match(phone):
            raise ValueError(
                "Enter the WhatsApp number in international format, e.g. +919812345678.")

    muted = data.get("muted_kinds") or []
    if isinstance(muted, str):
        muted = [m.strip() for m in muted.split(",") if m.strip()]
    unknown = [m for m in muted if m not in KINDS]
    if unknown:
        raise ValueError(f"Unknown notification type: {', '.join(unknown)}.")

    email_enabled = bool(data.get("email_enabled", True))
    whatsapp_enabled = bool(data.get("whatsapp_enabled", False))
    if whatsapp_enabled and not phone:
        raise ValueError("Add a WhatsApp number before turning WhatsApp on.")
    if email_enabled and not email:
        # Not fatal: a user with no address simply gets in-app only, and the
        # queue records that reason rather than failing silently.
        pass

    values = {
        "email_enabled": email_enabled,
        "whatsapp_enabled": whatsapp_enabled,
        "inapp_enabled": bool(data.get("inapp_enabled", True)),
        "muted_kinds": muted,
        "digest_hour": _hour(data.get("digest_hour"), "Digest hour", DEFAULT_DIGEST_HOUR),
        "quiet_start": _hour(data.get("quiet_start"), "Quiet hours start", DEFAULT_QUIET_START),
        "quiet_end": _hour(data.get("quiet_end"), "Quiet hours end", DEFAULT_QUIET_END),
        "timezone": (str(data.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE),
    }

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute("UPDATE erp_users SET email = %s, phone = %s, updated_at = NOW() "
                    "WHERE id = %s", (email, phone, int(user_id)))
        columns = ["company_id", "user_id"] + list(values)
        cur.execute(
            f"""
            INSERT INTO notification_prefs ({', '.join(columns)})
            VALUES ({', '.join(['%s'] * len(columns))})
            ON CONFLICT (company_id, user_id) DO UPDATE
               SET {', '.join(f'{c} = EXCLUDED.{c}' for c in values)},
                   updated_at = NOW()
            """,
            [company_id, int(user_id)] + [values[c] for c in values],
        )
        con.commit()
    finally:
        con.close()
    return get_prefs(session_user)


# ─────────────────────────────────────────────────────────────────────────────
# Queueing
# ─────────────────────────────────────────────────────────────────────────────

def _local_now(timezone_name: str) -> _dt.datetime:
    try:
        from zoneinfo import ZoneInfo
        return _dt.datetime.now(ZoneInfo(timezone_name or DEFAULT_TIMEZONE))
    except Exception:
        return _dt.datetime.now(_dt.timezone.utc)


def _in_quiet_hours(local: _dt.datetime, start: int, end: int) -> bool:
    if start == end:
        return False
    hour = local.hour
    # A window that crosses midnight (21 -> 7) is the normal case.
    return hour >= start or hour < end if start > end else start <= hour < end


def _next_allowed(local: _dt.datetime, start: int, end: int) -> _dt.datetime:
    """When quiet hours lift. Held messages leave then rather than being lost."""
    target = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if target <= local:
        target += _dt.timedelta(days=1)
    return target


def queue(
    cur,
    company_id: int,
    *,
    user: dict,
    kind: str,
    subject: str,
    body: str = "",
    link_url: Optional[str] = None,
    urgency: str = URGENCY_INSTANT,
    dedupe_key: Optional[str] = None,
    channels: Optional[tuple] = None,
    template_name: Optional[str] = None,
    payload: Optional[dict] = None,
    seed_only: bool = False,
    bypass_quiet: bool = False,
) -> int:
    """
    Queue one notification across a user's channels. Returns rows inserted.

    Takes an open cursor so a caller can queue inside its own transaction — a
    job that raises should not leave half its notifications behind.

    `user` needs id/username/full_name/email/phone. `seed_only` records the row
    as suppressed instead of sending, which is how the first run of a job
    acknowledges pre-existing conditions without announcing all of them.
    """
    if kind not in KINDS:
        raise ValueError(f"Unknown notification kind: {kind}")
    if urgency not in URGENCIES:
        raise ValueError(f"Unknown urgency: {urgency}")

    user_id = user.get("id") or user.get("user_id")
    if user_id is None:
        return 0
    prefs = prefs_for(cur, company_id, int(user_id))
    muted = kind in (prefs.get("muted_kinds") or [])

    local = _local_now(prefs.get("timezone"))
    quiet = _in_quiet_hours(local, prefs["quiet_start"], prefs["quiet_end"])

    wanted = channels or (CHANNEL_INAPP, CHANNEL_EMAIL, CHANNEL_WHATSAPP)
    inserted = 0
    for channel in wanted:
        if channel == CHANNEL_EMAIL and not prefs["email_enabled"]:
            continue
        if channel == CHANNEL_WHATSAPP and not prefs["whatsapp_enabled"]:
            continue
        if channel == CHANNEL_INAPP and not prefs["inapp_enabled"]:
            continue
        # Muting silences the interruption, not the record: the in-app row still
        # lands so the information exists somewhere the user can find it.
        if muted and channel != CHANNEL_INAPP:
            continue

        to_address = None
        reason = None
        status = STATUS_QUEUED
        scheduled_for = None

        if channel == CHANNEL_EMAIL:
            to_address = user.get("email")
            if not to_address:
                status, reason = STATUS_SUPPRESSED, "no email address on file"
        elif channel == CHANNEL_WHATSAPP:
            to_address = user.get("phone")
            if not to_address:
                status, reason = STATUS_SUPPRESSED, "no WhatsApp number on file"

        if seed_only and status == STATUS_QUEUED:
            status = STATUS_SUPPRESSED
            reason = "first run — pre-existing condition, not announced"

        # In-app is never held back by quiet hours; it does not make a sound.
        if status == STATUS_QUEUED and quiet and not bypass_quiet \
                and channel != CHANNEL_INAPP:
            scheduled_for = _next_allowed(local, prefs["quiet_start"], prefs["quiet_end"])

        if status == STATUS_QUEUED and urgency == URGENCY_DIGEST and channel != CHANNEL_INAPP:
            # Held for the digest builder rather than dispatched on its own.
            pass

        key = f"{dedupe_key}:{channel}" if dedupe_key else None
        cur.execute(
            """
            INSERT INTO notifications
                (company_id, user_id, recipient_name, to_address, channel, kind,
                 urgency, subject, body, link_url, template_name, payload,
                 dedupe_key, status, suppressed_reason, scheduled_for,
                 sent_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    COALESCE(%s, NOW()), CASE WHEN %s = 'suppressed' THEN NOW() ELSE NULL END)
            -- The predicate has to be restated: Postgres will not infer a
            -- partial unique index from the column list alone.
            ON CONFLICT (company_id, dedupe_key) WHERE dedupe_key IS NOT NULL
            DO NOTHING
            """,
            (company_id, int(user_id),
             user.get("full_name") or user.get("username"),
             to_address, channel, kind, urgency,
             str(subject)[:_MAX_SUBJECT], str(body or "")[:_MAX_BODY], link_url,
             template_name, json.dumps(payload) if payload else None,
             key, status, reason, scheduled_for, status),
        )
        inserted += cur.rowcount or 0
    return inserted


# ─────────────────────────────────────────────────────────────────────────────
# Sending
# ─────────────────────────────────────────────────────────────────────────────

def _send_email(cfg: dict, row: dict) -> str:
    message = EmailMessage()
    message["Subject"] = row["subject"]
    message["From"] = formataddr((cfg["from_name"], cfg["from_email"]))
    message["To"] = row["to_address"]
    body = row.get("body") or ""
    if row.get("link_url"):
        base = (os.environ.get("APP_BASE_URL") or "").rstrip("/")
        link = row["link_url"]
        if base and not link.startswith("http"):
            link = f"{base}/{link.lstrip('/')}"
        body = f"{body}\n\nOpen: {link}"
    message.set_content(body)

    if cfg["use_ssl"]:
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=30)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
    try:
        if not cfg["use_ssl"]:
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls()
                server.ehlo()
            elif not cfg["allow_insecure"]:
                # Refuse rather than quietly sending credentials and business
                # data in clear text. An internal relay that genuinely has no
                # TLS is opted into explicitly with SMTP_ALLOW_INSECURE=1.
                raise RuntimeError(
                    f"{cfg['host']}:{cfg['port']} does not offer STARTTLS. Set "
                    "SMTP_ALLOW_INSECURE=1 only if this is a trusted internal relay.")
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"] or "")
        server.send_message(message)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return "smtp-accepted"


def _send_whatsapp(cfg: dict, row: dict) -> str:
    """
    Meta Cloud API. Template messages only — see the module docstring.

    A row with no template_name is refused rather than attempted, because Meta
    would reject it and the error ("Recipient has not opened a conversation")
    reads like a delivery problem instead of a configuration one.
    """
    if not row.get("template_name"):
        raise ValueError(
            "WhatsApp needs an approved template name; freeform business-initiated "
            "messages are rejected by Meta.")
    payload = row.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    variables = payload.get("variables") or []
    body = {
        "messaging_product": "whatsapp",
        "to": row["to_address"],
        "type": "template",
        "template": {
            "name": row["template_name"],
            "language": {"code": payload.get("language") or "en"},
            "components": [{
                "type": "body",
                "parameters": [{"type": "text", "text": str(v)} for v in variables],
            }] if variables else [],
        },
    }
    url = f"https://graph.facebook.com/{cfg['api_version']}/{cfg['phone_id']}/messages"
    req = urllib.request.Request(url, method="POST",
                                data=json.dumps(body).encode())
    req.add_header("Authorization", f"Bearer {cfg['token']}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            data = json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:400].decode("utf8", "replace")
        raise RuntimeError(f"WhatsApp API {exc.code}: {detail}")
    return ((data.get("messages") or [{}])[0]).get("id") or "accepted"


def dispatch_due(limit: int = 100) -> dict:
    """
    Send what is due for the tenant in scope. Called by the worker.

    Digest rows are skipped here — build_digests() collapses them into one
    message and marks the parts as folded in.
    """
    ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    email_cfg = email_config()
    wa_cfg = whatsapp_config()
    sent = failed = skipped = 0

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT * FROM notifications
             WHERE {_TENANT_PRED}
               AND status = 'queued'
               AND scheduled_for <= NOW()
               AND urgency <> 'digest'
               AND attempts < %s
             ORDER BY id
             LIMIT %s
            """,
            (MAX_ATTEMPTS, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]

        for row in rows:
            channel = row["channel"]
            # In-app is delivered by existing: mark it and move on.
            if channel == CHANNEL_INAPP:
                cur.execute(
                    "UPDATE notifications SET status='sent', sent_at=NOW(), "
                    "updated_at=NOW() WHERE id=%s", (row["id"],))
                sent += 1
                continue

            live = channel_live(channel)
            if not live:
                # Rehearsal: recorded as sent, flagged as dry run. The subject and
                # recipient are already on the row, so the queue doubles as a
                # preview of what a live deployment would have sent.
                cur.execute(
                    "UPDATE notifications SET status='sent', sent_at=NOW(), "
                    "dry_run=TRUE, provider_message_id='dry-run', updated_at=NOW() "
                    "WHERE id=%s", (row["id"],))
                sent += 1
                continue

            try:
                if channel == CHANNEL_EMAIL:
                    ref = _send_email(email_cfg, row)
                elif channel == CHANNEL_WHATSAPP:
                    ref = _send_whatsapp(wa_cfg, row)
                else:
                    raise ValueError(f"Unknown channel {channel}")
                cur.execute(
                    "UPDATE notifications SET status='sent', sent_at=NOW(), "
                    "provider_message_id=%s, attempts=attempts+1, updated_at=NOW() "
                    "WHERE id=%s", (str(ref)[:200], row["id"]))
                sent += 1
            except Exception as exc:  # noqa: BLE001 — one bad address must not stop the queue
                attempts = int(row["attempts"]) + 1
                # Exhausted retries become 'failed'; before that they stay
                # 'queued' and are picked up on the next pass.
                status = STATUS_FAILED if attempts >= MAX_ATTEMPTS else STATUS_QUEUED
                cur.execute(
                    "UPDATE notifications SET status=%s, attempts=%s, last_error=%s, "
                    "scheduled_for = NOW() + (%s * INTERVAL '5 minutes'), updated_at=NOW() "
                    "WHERE id=%s",
                    (status, attempts, str(exc)[:500], attempts, row["id"]))
                failed += 1
            con.commit()
        con.commit()
    finally:
        con.close()
    return {"sent": sent, "failed": failed, "skipped": skipped, "considered": len(rows)}


def build_digests(users: list[dict], *, force: bool = False) -> dict:
    """
    Roll each user's held 'digest' rows into a single message.

    Runs once per user per local day, at their digest_hour. `force` is for tests
    and for a manual "send me one now".
    """
    ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    built = 0
    con = _get_conn()
    try:
        cur = con.cursor()
        for user in users:
            user_id = user.get("id")
            if user_id is None:
                continue
            prefs = prefs_for(cur, company_id, int(user_id))
            local = _local_now(prefs.get("timezone"))
            if not force and local.hour != int(prefs["digest_hour"]):
                continue

            cur.execute(
                f"""
                SELECT id, kind, subject, link_url FROM notifications
                 WHERE {_TENANT_PRED} AND user_id = %s AND urgency = 'digest'
                   AND status = 'queued' AND channel = 'inapp'
                 ORDER BY kind, id
                """,
                (int(user_id),),
            )
            parts = [dict(r) for r in cur.fetchall()]
            if not parts:
                continue

            grouped: dict[str, list[str]] = {}
            for part in parts:
                grouped.setdefault(part["kind"], []).append(part["subject"])
            lines = []
            for kind, subjects in grouped.items():
                lines.append(f"{KINDS.get(kind, kind)} ({len(subjects)}):")
                lines.extend(f"  - {s}" for s in subjects)
                lines.append("")
            key = f"digest:{user_id}:{local.date().isoformat()}"
            queue(
                cur, company_id, user=user, kind="digest",
                subject=f"Your ERP summary for {local.strftime('%d %b %Y')}"
                        f" — {len(parts)} item{'s' if len(parts) != 1 else ''}",
                body="\n".join(lines).strip(),
                link_url="tasks.html",
                urgency=URGENCY_INSTANT,
                dedupe_key=key,
                channels=(CHANNEL_EMAIL, CHANNEL_WHATSAPP),
                template_name=os.environ.get("WHATSAPP_TEMPLATE_DIGEST") or None,
                payload={"variables": [user.get("full_name") or "", str(len(parts))]},
            )
            # The parts have been represented in the digest; close them out so
            # tomorrow's digest does not repeat today's.
            cur.execute(
                "UPDATE notifications SET status='sent', sent_at=NOW(), "
                "suppressed_reason='folded into digest', updated_at=NOW() "
                "WHERE id = ANY(%s)", ([p["id"] for p in parts],))
            built += 1
            con.commit()
        con.commit()
    finally:
        con.close()
    return {"digests": built}


# ─────────────────────────────────────────────────────────────────────────────
# Reads for the UI
# ─────────────────────────────────────────────────────────────────────────────

def inbox(session_user: Optional[dict], *, limit: int = 50,
          unread_only: bool = False) -> dict:
    ensure_schema()
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        raise PermissionError("Not authenticated.")
    where = [_TENANT_PRED, "user_id = %s", "channel = 'inapp'"]
    params: list[Any] = [int(user_id)]
    if unread_only:
        where.append("read_at IS NULL")
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT id, kind, subject, body, link_url, created_at, read_at, status "
            "FROM notifications WHERE " + " AND ".join(where) +
            " ORDER BY created_at DESC, id DESC LIMIT %s",
            params + [limit],
        )
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute(
            f"SELECT COUNT(*) AS n FROM notifications WHERE {_TENANT_PRED} "
            "AND user_id = %s AND channel = 'inapp' AND read_at IS NULL",
            (int(user_id),),
        )
        unread = int((cur.fetchone() or {}).get("n") or 0)
    finally:
        con.close()
    return {"notifications": rows, "unread": unread}


def mark_read(session_user: Optional[dict], ids: Optional[list] = None) -> dict:
    ensure_schema()
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        raise PermissionError("Not authenticated.")
    con = _get_conn()
    try:
        cur = con.cursor()
        if ids:
            cur.execute(
                f"UPDATE notifications SET read_at = NOW(), updated_at = NOW() "
                f"WHERE {_TENANT_PRED} AND user_id = %s AND channel='inapp' "
                "AND read_at IS NULL AND id = ANY(%s)",
                (int(user_id), [int(i) for i in ids]),
            )
        else:
            cur.execute(
                f"UPDATE notifications SET read_at = NOW(), updated_at = NOW() "
                f"WHERE {_TENANT_PRED} AND user_id = %s AND channel='inapp' "
                "AND read_at IS NULL",
                (int(user_id),),
            )
        n = cur.rowcount
        con.commit()
    finally:
        con.close()
    return {"marked": n}


def outbox_log(limit: int = 200) -> list[dict]:
    """The delivery record, for an owner checking what the system has sent."""
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id, recipient_name, to_address, channel, kind, subject, status,
                   dry_run, attempts, last_error, suppressed_reason,
                   scheduled_for, sent_at, created_at
              FROM notifications
             WHERE {_TENANT_PRED} AND channel <> 'inapp'
             ORDER BY id DESC LIMIT %s
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        con.close()


def send_test(session_user: Optional[dict]) -> dict:
    """
    Send one message to the caller, now, and report exactly what happened.

    This exists because "did my SMTP settings work?" is otherwise very hard to
    answer: you would have to give yourself a task, wait for the worker, and go
    digging in the delivery log. It queues, dispatches immediately, then reads
    the row back — so a wrong password surfaces as "Authentication failed"
    in the UI instead of a message that silently never arrives.
    """
    ensure_schema()
    company_id = tenancy.require_tenant_company_id()
    user_id = (session_user or {}).get("user_id")
    if user_id is None:
        raise PermissionError("Not authenticated.")

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT id, username, full_name, email, phone FROM erp_users "
            "WHERE id = %s AND company_id = %s",
            (int(user_id), company_id),
        )
        user = cur.fetchone()
        if not user:
            raise LookupError("User not found")
        user = dict(user)
        if not user.get("email"):
            raise ValueError(
                "Add your email address above and save, then send the test.")

        queue(
            cur, company_id, user=user, kind="test",
            subject="Test message from Satyam PlastFab ERP",
            body=("If you are reading this, the ERP can reach you by email.\n\n"
                  "This is the channel your daily summary, due-date reminders and "
                  "approval alerts will arrive on."),
            link_url="notification-settings.html",
            urgency=URGENCY_INSTANT,
            # Deliberately NOT deduplicated. Every other notification is, but a
            # test exists to be pressed repeatedly while someone fixes their
            # settings — collapsing two presses into one would show them the
            # previous attempt's outcome and look like the fix had not worked.
            dedupe_key=None,
            channels=(CHANNEL_EMAIL,),
            bypass_quiet=True,
        )
        con.commit()
    finally:
        con.close()

    dispatch_due(limit=20)

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT status, to_address, dry_run, last_error, attempts, sent_at
              FROM notifications
             WHERE {_TENANT_PRED} AND kind = 'test' AND user_id = %s
             ORDER BY id DESC LIMIT 1
            """,
            (int(user_id),),
        )
        row = dict(cur.fetchone() or {})
    finally:
        con.close()

    live = channel_live(CHANNEL_EMAIL)
    if row.get("status") == STATUS_SENT and row.get("dry_run"):
        message = ("Rehearsed only — no mail server is configured yet, so nothing "
                   "actually left. The queue recorded it as if it had.")
    elif row.get("status") == STATUS_SENT:
        message = f"Sent to {row.get('to_address')}. Check your inbox."
    elif row.get("last_error"):
        message = f"The mail server refused it: {row['last_error']}"
    else:
        message = "Queued but not yet sent — try again in a moment."
    return {"ok_send": row.get("status") == STATUS_SENT and not row.get("dry_run"),
            "live": live, "message": message, "detail": row}

# Background worker and notifications

Everything else in this app happens because somebody opened a page. The worker is
the one thing that happens on its own.

It runs as a daemon thread inside the existing `api_server` process — no second
Render service, no Dockerfile change — and every tick is wrapped in a Postgres
advisory lock, so if the service is ever scaled to two instances only one of them
works and nobody receives two copies of the same email.

## It is in dry-run until you give it credentials

**This is the default and it is deliberate.** With no `SMTP_HOST` set the worker
still runs, still works out who should be told what, and still writes every
message to the outbox — it just marks them `sent` with `dry_run = TRUE` instead of
sending. Nothing leaves the building.

So the safe way to switch this on is:

1. Deploy. The worker starts, the in-app bell begins working immediately.
2. Leave it a day. Open **Worker status** (`/api/worker/status`) and the delivery
   log (`/api/worker/outbox`) as an owner, and read what it *would* have sent.
3. Once that looks right, set the SMTP variables below and redeploy.
4. On **Notification Settings**, fill in your own email, save, then press
   **Send me a test email**. It sends one message immediately and shows you what
   the mail server actually said — so a wrong password reads as
   "Authentication failed" rather than a message that never turns up.

There is a second guard for the same reason. The first time a job runs for a
company it runs as a **seeding pass**: pre-existing conditions are recorded as
`suppressed` rather than announced. Without it, switching this on would email
everybody about every overdue item in the history of the database.

## Environment variables

### Email — this is the one that matters

| Variable | Required | Notes |
|---|---|---|
| `SMTP_HOST` | yes | Setting this is what takes email out of dry-run |
| `SMTP_PORT` | no | Default `587`. `465` switches to implicit TLS automatically |
| `SMTP_USER` | no | Omit for a relay that does not authenticate |
| `SMTP_PASSWORD` | no | |
| `SMTP_FROM` | no | Falls back to `SMTP_USER` |
| `SMTP_FROM_NAME` | no | Default `Satyam PlastFab ERP` |
| `SMTP_SSL` | no | Force implicit TLS |
| `SMTP_ALLOW_INSECURE` | no | See below — do not set this for an internet mail provider |
| `APP_BASE_URL` | recommended | e.g. `https://erp-docker-gk5o.onrender.com`, so links in emails are clickable |

**On TLS:** the sender negotiates STARTTLS and **refuses to send** if the server
does not offer it, rather than quietly transmitting credentials and business data
in clear text. `SMTP_ALLOW_INSECURE=1` opts out of that check and exists only for
a trusted internal relay with no TLS at all.

A dedicated sender (Resend, Amazon SES, Postmark) will land in inboxes far more
reliably than a Google Workspace app password. Either works.

### WhatsApp — start the Meta paperwork before you need it

| Variable | Notes |
|---|---|
| `WHATSAPP_TOKEN` | Meta Cloud API access token |
| `WHATSAPP_PHONE_ID` | The sender's phone number ID |
| `WHATSAPP_API_VERSION` | Default `v21.0` |
| `WHATSAPP_TEMPLATE_DIGEST` | Approved template name for the daily digest |

**WhatsApp cannot send freeform business messages.** Outside a 24-hour window
opened by the customer, Meta only accepts **templates approved in advance**. So
the useful alerts each need a template submitted and approved, which takes days,
and requires a Business account with a verified number. The channel is built and
the plumbing carries the template name and variables, but until templates exist
the queue records a configuration error rather than pretending to send.

### The worker itself

| Variable | Notes |
|---|---|
| `WORKER_ENABLED` | `0` to stop the thread entirely |
| `WORKER_TICK_SECONDS` | Default `60` |
| `NOTIFY_DRY_RUN` | `1` to rehearse even with credentials set |

## The jobs

| Job | Cadence | What it does |
|---|---|---|
| `system_tasks` | 15 min | Refreshes the ERP-derived tasks, so a licence expiry is noticed without anyone opening the board |
| `task_alerts` | 60 min | Due and overdue notices, escalation, sign-off requests, unclaimed desk work |
| `digests` | 60 min | Collapses each person's held items into one message at their own chosen hour |
| `dispatch` | 2 min | Actually sends. Separate so a broken mail server never blocks queueing |

Scheduling is derived from the `worker_runs` table, not from memory, so a deploy
at 3pm does not re-send the 8am digest and a job that failed is retried on the
next tick instead of being skipped until tomorrow.

## Who gets told what

- **Staged reminders** at 30 / 14 / 7 / 3 / 1 / 0 days before a due date. Close
  things interrupt; distant ones wait for the digest.
- **Overdue** notices go to the assignee once a day.
- **After 3 days overdue** the person who assigned it is told too. Escalation
  works by changing the audience, which is the point — an overdue task nobody
  above knows about is not being tracked.
- **Unclaimed desk work** (an unapproved PI, an unassigned queue item) nags every
  day, not on a countdown, because "nobody has picked this up" is true every day
  it stays true.

## Per-user control

Each person sets their own at **Notification Settings** (the bell → footer link):
email address, WhatsApp number, which channels are on, their digest hour, quiet
hours, and any categories they want muted.

Muting silences the outbound channels but **not** the in-app record. The
information still exists somewhere they can find it; it just stops interrupting.
Quiet hours **hold** a message until they lift rather than dropping it.

## Tables

| Table | Holds |
|---|---|
| `notifications` | The outbox. Every message, its channel, status, retries, and whether it was a rehearsal |
| `notification_prefs` | Per-user channels, digest hour, quiet hours, mutes |
| `worker_runs` | Every job run, its outcome and detail. Also the schedule's memory |

`erp_users` gained `email` and `phone`.

All three tables are registered in `tenancy.TENANT_TABLES` and the demo purge
list, and carry RLS policies.

## Reading the outbox

`status` tells you what happened:

| Status | Meaning |
|---|---|
| `queued` | Waiting — either not due yet, or held by quiet hours |
| `sent` | Delivered. Check `dry_run`: `TRUE` means it was only a rehearsal |
| `failed` | Gave up after 5 attempts. `last_error` says why |
| `suppressed` | Never attempted. `suppressed_reason` says why — no address on file, muted, seeding pass, or folded into a digest |

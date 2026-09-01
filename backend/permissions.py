"""
Centralized role-based authorization for api_server.

Roles (normalized lowercase): owner, manager, staff (employee -> staff),
marketing, production.

Owners and managers may perform any action. Other roles use role-specific
permission matrices.

ensure_api_permission() uses Bearer SESSIONS (same as login flow).
"""

from __future__ import annotations

import re
from typing import Any, Optional

ROLE_OWNER = "owner"
ROLE_MARKETING = "marketing"
ROLE_PRODUCTION_MANAGER = "production_manager"
ROLE_INVENTORY = "inventory"
ROLE_INVENTORY_MANAGER = "inventory_manager"
ROLE_EXPORT = "export"

# Fail-closed fallback. An account whose stored role is not one of the above —
# including one left behind by a role that has since been removed — normalises
# to this and is granted nothing. Silently mapping an unknown role onto a real
# one is how a retired role quietly keeps its access.
ROLE_NONE = "none"

ROLES = (ROLE_OWNER, ROLE_MARKETING, ROLE_PRODUCTION_MANAGER,
         ROLE_INVENTORY, ROLE_INVENTORY_MANAGER, ROLE_EXPORT)

ACTIONS = frozenset({"view", "add", "edit", "delete", "export", "confirm"})

# Modules no matrix can grant: owner only, full stop. po_approvals was already
# handled this way and "accounts" joins it, because the Accounts pages sit
# behind auth.js OWNER_ONLY_PAGES and the API has to agree with the page guard
# rather than being a way around it. "electricity" is deliberately NOT here —
# Inventory Manager holds it through its matrix.
# "worker" is here rather than in a matrix: the delivery log lists every message
# sent to every user, and a manual run can fire real email.
# "audit" is here for the same reason as "worker": the deletion archive holds
# every removed row from every module, and the sign-in log names who tried what
# and from where. Granting it through a matrix would hand any role a read of
# data its own matrix denies, and hand anyone the ability to restore into a
# module they cannot otherwise write to.
OWNER_ONLY_MODULES = frozenset({"po_approvals", "accounts", "worker", "audit"})


# Which permission module each dashboard page reports on. Defined here rather
# than in dashboards.py because the route table below has to agree with it, and
# two copies of an access rule is one copy too many. The overview is the only
# page on the shared "dashboard" module; every drill-down inherits the permission
# of the data it aggregates, so a dashboard can never become a way to read
# figures the same user is blocked from seeing on the page they come from.
DASHBOARD_PAGE_MODULE = {
    "overview": "dashboard",
    "inbound": "receiving_processing",
    "stock": "ims_inventory",
    "production": "job_card",
    "outbound": "exports",
}


# Future Store/WIP location permission keys (not assigned to non-manager roles yet).
# See ims_locations.FUTURE_LOCATION_PERMISSIONS for the canonical list.
FUTURE_IMS_LOCATION_ACTIONS = frozenset(
    {
        "view_store",
        "view_wip",
        "create_wip_request",
        "dispatch_store_transfer",
        "receive_wip_transfer",
        "dispatch_wip_return",
        "receive_store_return",
        "manual_wip_in",
        "manual_wip_out",
        "resolve_transfer_discrepancy",
    }
)

MARKETING_MATRIX: dict[str, frozenset[str]] = {
    "production_pi": frozenset(ACTIONS),
    # The dashboard overview. Every role gets one; which panels appear on it is
    # decided per role inside dashboards.py, and each drill-down page is gated
    # separately on the data it reports.
    "dashboard": frozenset({"view"}),
    # Personal inbox and delivery preferences — every role has its own.
    "notifications": frozenset(ACTIONS),
    # Every role holds Tasks. See the route-table note: rank-based delegation
    # rules live in tasks.py, not here.
    "tasks": frozenset(ACTIONS),
}


# Production Manager: view-only Inventory totals, WIP-scoped In/Out (WIP scoping is
# enforced in the api_server IMS In/Out handlers, not here — this matrix only gates
# whether the module is reachable at all), full Job Card access, read-only visibility
# into confirmed production orders (production_sheet — the approved-order feed
# job-card.html reads; distinct from production_pi, the manual Order Sheet CRUD
# module, which stays ungranted), and WIP transfer requests (Store<->WIP material
# movement — every row here is inherently WIP-relevant, there is no unrelated-Store
# subset to leak; the "add" grant covers the workflow's POST sub-actions — dispatch,
# receive, cancel, reject, return-to-store — since the route table maps all of them
# to the same (ims_transfers, add) pair; manager-only discrepancy resolution stays
# blocked via ims_locations.can_use_location_action's own inner check).
# No Order Sheet (production_pi), no Master/Grade Wise/RM/Dropdown/Finished Goods,
# no Store invoice-matching suggestions (denied explicitly below).
PRODUCTION_MANAGER_MATRIX: dict[str, frozenset[str]] = {
    "ims_inventory": frozenset({"view"}),
    # The dashboard overview. Every role gets one; which panels appear on it is
    # decided per role inside dashboards.py, and each drill-down page is gated
    # separately on the data it reports.
    "dashboard": frozenset({"view"}),
    # Personal inbox and delivery preferences — every role has its own.
    "notifications": frozenset(ACTIONS),
    # Every role holds Tasks. See the route-table note: rank-based delegation
    # rules live in tasks.py, not here.
    "tasks": frozenset(ACTIONS),
    "ims_in": frozenset({"view", "add", "edit"}),
    "ims_out": frozenset({"view", "add", "edit"}),
    "ims_transfers": frozenset({"view", "add"}),
    "job_card": frozenset(ACTIONS),
    "production_sheet": frozenset({"view"}),
}

# Inventory: full Store+WIP IMS access (Master, Inventory, In, Out, Transfers,
# Stock History, RM, Dropdown, Finished Goods) except Grade Wise Stock and
# Month Wise Consumption (omitted below — matrix.get() misses deny by
# default), plus full Receiving & Processing access (Incoming Invoices,
# Remaining PO Quantities, Palletization, Zone Placement). Not added to
# WIP_ONLY_ROLES — this role keeps both Store and WIP scope, unlike
# production_manager. Purchase Order create/edit/delete/PDF-import is denied
# separately in ensure_api_permission's PO-write block below, since the route
# table has no module finer-grained than "receiving_processing" to split PO
# writes from invoice/palletization/zone writes.
INVENTORY_MATRIX: dict[str, frozenset[str]] = {
    "ims_master": frozenset(ACTIONS),
    # The dashboard overview. Every role gets one; which panels appear on it is
    # decided per role inside dashboards.py, and each drill-down page is gated
    # separately on the data it reports.
    "dashboard": frozenset({"view"}),
    # Personal inbox and delivery preferences — every role has its own.
    "notifications": frozenset(ACTIONS),
    # Every role holds Tasks. See the route-table note: rank-based delegation
    # rules live in tasks.py, not here.
    "tasks": frozenset(ACTIONS),
    "ims_inventory": frozenset(ACTIONS),
    "ims_in": frozenset(ACTIONS),
    "ims_out": frozenset(ACTIONS),
    "ims_transfers": frozenset(ACTIONS),
    "ims_stock_history": frozenset(ACTIONS),
    "ims_rm": frozenset(ACTIONS),
    "ims_dropdown": frozenset(ACTIONS),
    "ims_finished_goods": frozenset(ACTIONS),
    "receiving_processing": frozenset(ACTIONS),
    "zone_placement": frozenset(ACTIONS),
    "orders": frozenset(ACTIONS),
    "invoices": frozenset(ACTIONS),
    "palletization": frozenset(ACTIONS),
}

# Inventory Manager: the whole of IMS SEZ with nothing held back — including
# Grade Wise Stock and Month Wise Consumption, which the plain Inventory role
# does not get — plus Receiving & Processing, the Electricity & Maintenance
# meter readings, and Job Card.
#
# Two entries are here because the pages need them, not as extra reach:
#   * orders / invoices / palletization / zone_placement are the module keys
#     the Receiving & Processing pages route through, so R&P is unusable
#     without them.
#   * production_sheet view is the approved-order feed job-card.html reads; the
#     Job Card page cannot populate without it. Order Sheet CRUD
#     (production_pi) stays ungranted.
#
# Unlike the plain Inventory role this one is NOT in _is_blocked_po_write, so it
# may create and edit Purchase Orders — that is the difference the "manager" in
# the name buys. It is not in WIP_ONLY_ROLES either, so it holds both Store and
# WIP scope.
INVENTORY_MANAGER_MATRIX: dict[str, frozenset[str]] = {
    "ims_master": frozenset(ACTIONS),
    # The dashboard overview. Every role gets one; which panels appear on it is
    # decided per role inside dashboards.py, and each drill-down page is gated
    # separately on the data it reports.
    "dashboard": frozenset({"view"}),
    # Personal inbox and delivery preferences — every role has its own.
    "notifications": frozenset(ACTIONS),
    # Every role holds Tasks. See the route-table note: rank-based delegation
    # rules live in tasks.py, not here.
    "tasks": frozenset(ACTIONS),
    "ims_inventory": frozenset(ACTIONS),
    "ims_in": frozenset(ACTIONS),
    "ims_out": frozenset(ACTIONS),
    "ims_transfers": frozenset(ACTIONS),
    "ims_grade_wise": frozenset(ACTIONS),
    "ims_month_wise_consumption": frozenset(ACTIONS),
    "ims_stock_history": frozenset(ACTIONS),
    "ims_rm": frozenset(ACTIONS),
    "ims_dropdown": frozenset(ACTIONS),
    "ims_finished_goods": frozenset(ACTIONS),
    "receiving_processing": frozenset(ACTIONS),
    "orders": frozenset(ACTIONS),
    "invoices": frozenset(ACTIONS),
    "palletization": frozenset(ACTIONS),
    "zone_placement": frozenset(ACTIONS),
    "electricity": frozenset(ACTIONS),
    "job_card": frozenset(ACTIONS),
    "production_sheet": frozenset({"view"}),
}

# Export desk: the SPL export tracker and the two order pages its cards link to
# (Order Sheet and PI Upload, incl. the Buyer PO / Final Invoice bundle, which
# rides on the production_pi module). Deliberately no IMS, no inbound
# receiving, no user administration. PI approval stays owner-only via the
# po_approvals carve-out in ensure_api_permission, so this role can upload and
# prepare a PI but not approve it into the Order Sheet.
EXPORT_MATRIX: dict[str, frozenset[str]] = {
    "exports": frozenset(ACTIONS),
    # The dashboard overview. Every role gets one; which panels appear on it is
    # decided per role inside dashboards.py, and each drill-down page is gated
    # separately on the data it reports.
    "dashboard": frozenset({"view"}),
    # Personal inbox and delivery preferences — every role has its own.
    "notifications": frozenset(ACTIONS),
    # Every role holds Tasks. See the route-table note: rank-based delegation
    # rules live in tasks.py, not here.
    "tasks": frozenset(ACTIONS),
    "production_pi": frozenset(ACTIONS),
    "production_sheet": frozenset({"view"}),
}

# Roles restricted to WIP-only inventory movements — checked by api_server's IMS
# In/Out handlers to force/validate location scope on every read and write.
WIP_ONLY_ROLES = frozenset({ROLE_PRODUCTION_MANAGER})

# Purchase Order write endpoints the Inventory role must never reach — it can
# view/reference existing POs (and use them within invoices, remaining-quantity,
# palletization and zone-placement workflows via the receiving_processing grant
# above) but cannot create, edit, delete, or PDF-import one.
_PO_WRITE_EXACT_POST_PATHS = frozenset(
    {"/api/step2/upload-po", "/api/step2/po", "/api/step2/store-pos"}
)
_PO_WRITE_BY_ID_RE = re.compile(r"^/api/step2/po/\d+$")
_PO_DELETE_ALIAS_RE = re.compile(r"^/api/step2/po/\d+/delete$")


def _is_blocked_po_write(role: str, method: str, path: str) -> bool:
    if role != ROLE_INVENTORY:
        return False
    m = method.upper()
    if m == "POST" and path in _PO_WRITE_EXACT_POST_PATHS:
        return True
    if m in ("PUT", "DELETE") and _PO_WRITE_BY_ID_RE.match(path):
        return True
    if m == "POST" and _PO_DELETE_ALIAS_RE.match(path):
        return True
    return False


def is_wip_scoped_role(role: Optional[str]) -> bool:
    return normalize_role(role) in WIP_ONLY_ROLES


def normalize_role(role: Optional[str]) -> str:
    """
    A stored role string mapped onto a live role, or ROLE_NONE.

    The fallback is deliberately ROLE_NONE rather than any real role. Accounts
    still carrying manager / staff / employee / production_manager — roles this
    system no longer has — therefore land on an empty matrix and are refused
    everywhere until an owner reassigns them, instead of silently inheriting
    whatever role happened to be the default.
    """
    if not role:
        return ROLE_NONE
    r = str(role).strip().lower()
    return r if r in ROLES else ROLE_NONE


_MATRICES: dict[str, dict[str, frozenset[str]]] = {
    ROLE_MARKETING: MARKETING_MATRIX,
    ROLE_PRODUCTION_MANAGER: PRODUCTION_MANAGER_MATRIX,
    ROLE_INVENTORY: INVENTORY_MATRIX,
    ROLE_INVENTORY_MANAGER: INVENTORY_MANAGER_MATRIX,
    ROLE_EXPORT: EXPORT_MATRIX,
}


def _matrix_for_role(role_normalized: str) -> dict[str, frozenset[str]]:
    """Empty matrix for anything unrecognised — deny by default."""
    return _MATRICES.get(role_normalized, {})


def staff_has(role: str, module: str, action: str) -> bool:
    """Permission check for non-admin users (name kept for callers)."""
    r = normalize_role(role)
    if r == ROLE_OWNER:
        return True
    matrix = _matrix_for_role(r)
    allowed = matrix.get(module)
    if not allowed:
        return False
    return action in allowed


def get_session_user(headers: Any, sessions: dict) -> Optional[dict]:
    auth = headers.get("Authorization", "") if hasattr(headers, "get") else ""
    if auth.startswith("Bearer "):
        token = auth[7:]
        return sessions.get(token)
    return None


def route_requires_permission(method: str, path: str) -> tuple[str, str]:
    """Return (logical_module, action) for permission checks."""
    path = path.split("?")[0]
    if path and not path.startswith("/"):
        path = "/" + path
    m = method.upper()

    if path.startswith("/api/step2/"):
        if path in ("/api/step2/po-approvals", "/api/step2/po-approvals/count"):
            return ("po_approvals", "view")
        if re.match(r"^/api/step2/po/\d+/approval-history$", path):
            return ("po_approvals", "view")
        if re.match(r"^/api/step2/po/\d+/approve$", path):
            return ("po_approvals", "confirm")
        if re.match(r"^/api/step2/po/\d+/(reject|delete)$", path):
            return ("po_approvals", "delete")
        if m == "GET" and re.match(r"^/api/step2/po/\d+/pdf$", path):
            return ("receiving_processing", "export")
        if m == "DELETE" and re.match(r"^/api/step2/(po|invoice)/\d+$", path):
            return ("receiving_processing", "delete")
        if m == "POST" and (
            path.endswith("/delete")
            or "/pallets/delete" in path
            or "/zone/item/delete" in path
        ):
            return ("receiving_processing", "delete")
        # Manual supplier verify is an invoice edit (POST alias kept for clients).
        if re.match(r"^/api/step2/invoice/\d+/supplier-match$", path) and m in (
            "POST",
            "PUT",
        ):
            return ("receiving_processing", "edit")
        if m == "POST":
            return ("receiving_processing", "add")
        if m == "PUT":
            return ("receiving_processing", "edit")
        return ("receiving_processing", "view")

    if path.startswith("/api/production-pi"):
        if m == "DELETE":
            return ("production_pi", "delete")
        if m == "POST":
            return ("production_pi", "add")
        if m == "PUT":
            return ("production_pi", "edit")
        return ("production_pi", "view")

    if path == "/api/pi-uploads":
        if m == "POST":
            return ("production_pi", "add")
        return ("production_pi", "view")
    if re.match(r"^/api/pi-uploads/\d+/file$", path):
        return ("production_pi", "view")
    if re.match(r"^/api/pi-uploads/\d+/approve$", path):
        return ("po_approvals", "confirm")
    if re.match(r"^/api/pi-uploads/\d+/reject$", path):
        return ("po_approvals", "delete")
    if re.match(r"^/api/pi-uploads/\d+/delete$", path):
        return ("production_pi", "delete")
    if re.match(r"^/api/pi-uploads/\d+/history$", path):
        return ("po_approvals", "view")
    # Buyer Master links hang off the PI, so they are gated with the PI Upload
    # module. These must be matched before the bare /api/pi-uploads/<id> rule.
    if re.match(r"^/api/pi-uploads/\d+/buyer-(link|match)$", path):
        return ("production_pi", "edit")
    if re.match(r"^/api/pi-uploads/\d+$", path):
        if m == "PUT":
            return ("production_pi", "edit")
        return ("production_pi", "view")

    # ── Buyer Master ──
    # The export-side buyer/company master. It lives inside the PI Upload page
    # and is gated with that module, not with "exports" — an export viewer must
    # not be able to edit company records.
    if path.startswith("/api/export-buyers"):
        if m == "POST":
            return ("production_pi", "add")
        if m == "PUT":
            return ("production_pi", "edit")
        if m == "DELETE":
            return ("production_pi", "delete")
        return ("production_pi", "view")

    # ── Order bundle: Buyer PO + Final Invoice hung off a customer PI ──
    # These are the outbound/export bundle documents, gated with the PI Upload
    # module (production_pi) they belong to — not receiving_processing, which is
    # the unrelated inbound supplier workflow.
    if path.startswith("/api/order-bundle/"):
        # Reading a linked document (detail or PDF) only needs PI view rights, so
        # export-side users can see the paperwork without being able to replace it.
        if m == "GET":
            return ("production_pi", "view")
        if path.endswith("/confirm-link"):
            return ("production_pi", "edit")
        if m == "POST":
            return ("production_pi", "edit")
        return ("production_pi", "edit")

    # ── Accounts Reports (owner module: Checklist, Inward, Due Dates, Forward) ──
    # Owner-only in practice — "accounts" appears in no staff matrix and is
    # listed in OWNER_ONLY_MODULES below, matching owner-accounts.html's place
    # in auth.js OWNER_ONLY_PAGES. The action still varies by verb so the grant
    # stays meaningful if the module is ever delegated.
    if path.startswith("/api/accounts/"):
        if m == "DELETE":
            return ("accounts", "delete")
        if m == "POST":
            return ("accounts", "add")
        if m == "PUT":
            return ("accounts", "edit")
        return ("accounts", "view")

    # ── CRM: RAI product management (Group Owner Portal) ──
    # Its own module key rather than riding on "accounts", so it can be
    # delegated later by adding "crm" to a role matrix — no structural change.
    # Ungranted everywhere today, which leaves it owner-only via the bypass,
    # matching the Group Owner Portal it is reached from.
    if path.startswith("/api/crm/"):
        if m == "DELETE":
            return ("crm", "delete")
        if m == "POST":
            return ("crm", "add")
        if m == "PUT":
            return ("crm", "edit")
        return ("crm", "view")

    # ── Dashboards: read-only aggregation ──
    # Gated per page on the module whose data it shows. See
    # DASHBOARD_PAGE_MODULE above for why that mapping lives there.
    if path.startswith("/api/dashboards/"):
        page = path.rstrip("/").rsplit("/", 1)[-1]
        return (DASHBOARD_PAGE_MODULE.get(page, "dashboard"), "view")

    # ── Notifications: a user's own inbox and delivery preferences ──
    # Held by every role because it is personal data — you are only ever reading
    # or configuring your own. Scoping is by user_id inside notifications.py,
    # which no permission matrix could express.
    if path == "/api/notifications" or path.startswith("/api/notifications/"):
        if m in ("POST", "PUT", "PATCH"):
            return ("notifications", "edit")
        return ("notifications", "view")

    # ── Worker: the delivery log and manual runs ──
    # Owner-only via OWNER_ONLY_MODULES: this shows what the system has sent to
    # everybody, which is nobody else's business, and can force a send.
    if path.startswith("/api/worker/"):
        if m == "POST":
            return ("worker", "add")
        return ("worker", "view")

    # ── Tasks: the shared assignment board ──
    # Held by every role, which is the point — it is the one page a user of any
    # rank lands on. Reaching the module says nothing about what a caller may do
    # to a given task: who can assign to whom, close a task or accept a
    # completion is decided per row inside tasks.py from the ROLE_RANK
    # hierarchy, which this matrix has no way to express.
    if path == "/api/tasks" or path.startswith("/api/tasks/"):
        if m == "DELETE":
            return ("tasks", "delete")
        # Sub-action POSTs (status, claim, reopen, comments, checklist) mutate an
        # existing task, so they are edits — only creating one is "add".
        if m == "POST":
            return ("tasks", "add" if path == "/api/tasks" else "edit")
        if m in ("PUT", "PATCH"):
            return ("tasks", "edit")
        return ("tasks", "view")

    # ── Electricity & Maintenance: Solar / Main Power Supply readings ──
    # Owner-only, matching owner-electricity-maintenance.html's place in auth.js
    # OWNER_ONLY_PAGES. Same shape as the accounts block above.
    if path.startswith("/api/electricity/"):
        if m == "DELETE":
            return ("electricity", "delete")
        if m == "POST":
            return ("electricity", "add")
        if m == "PUT":
            return ("electricity", "edit")
        return ("electricity", "view")

    # ── Audit: the deletion archive and the sign-in log ──
    # Owner-only via OWNER_ONLY_MODULES. A restore writes a row back into
    # whichever module it came from, so it is gated at the strictest level in
    # the system rather than at that module's own level.
    if path.startswith("/api/audit/"):
        if m == "POST":
            return ("audit", "edit")
        return ("audit", "view")

    if path.startswith("/api/analytics/"):
        return ("audit", "view")

    # ── SPL export entries ──
    # "exports" existed in both permission matrices but no route ever returned
    # it, so the key was inert. These are its first real routes.
    if path.startswith("/api/export-entries"):
        if m == "DELETE":
            return ("exports", "delete")
        if m == "POST":
            return ("exports", "add")
        if m == "PUT":
            return ("exports", "edit")
        return ("exports", "view")

    # ── Create Proforma Invoice ──
    # The same desk as PI Upload and the Order Sheet: whoever raises a PI is
    # whoever uploads one, so it shares production_pi rather than inventing a
    # module that would have to be granted separately to the same people.
    if path.startswith("/api/pi-documents"):
        if m == "DELETE":
            return ("production_pi", "delete")
        if m == "POST":
            return ("production_pi", "add")
        if m == "PUT":
            return ("production_pi", "edit")
        return ("production_pi", "view")

    # ── Advance License Master ──
    # Part of the export desk, not a module of its own: the licences exist to be
    # drawn on by export dispatches, and whoever maintains those maintains these.
    if path.startswith("/api/advance-licenses"):
        if m == "DELETE":
            return ("exports", "delete")
        if m == "POST":
            return ("exports", "add")
        if m == "PUT":
            return ("exports", "edit")
        return ("exports", "view")

    # Dependent lookups behind the Add Entry flow (party list, open PIs for a
    # party, per-PI dispatch context). Read-only, scoped to export viewers.
    if path.startswith("/api/export-lookup/"):
        return ("lookup_export_entry", "view")

    if path.startswith("/api/production-sheet"):
        if m == "DELETE":
            return ("production_sheet", "delete")
        if m == "POST":
            return ("production_sheet", "add")
        if m == "PUT":
            return ("production_sheet", "edit")
        return ("production_sheet", "view")

    if path.startswith("/api/job-cards"):
        if re.match(r"^/api/job-cards/\d+/entries$", path):
            if m == "POST":
                return ("job_card", "add")
            return ("job_card", "view")
        if re.match(r"^/api/job-cards/\d+$", path):
            if m == "DELETE":
                return ("job_card", "delete")
            if m == "PUT":
                return ("job_card", "edit")
            return ("job_card", "view")
        if path == "/api/job-cards":
            if m == "POST":
                return ("job_card", "add")
            return ("job_card", "view")

    if path.startswith("/api/job-card-entries"):
        if re.match(r"^/api/job-card-entries/\d+$", path):
            if m == "DELETE":
                return ("job_card", "delete")
            if m == "PUT":
                return ("job_card", "edit")
            return ("job_card", "view")

    if path == "/api/formulations/for-product":
        return ("job_card", "view")

    if path.startswith("/api/ims/"):
        if path == "/api/ims/master/options":
            return ("lookup_master_options", "view")
        if path == "/api/ims/master/search":
            return ("lookup_master_options", "view")

        if "/api/ims/dropdown/" in path:
            # Handover-to names: GET only. Read by IMS Out, the IMS Dropdown
            # manager and the Order Sheet party picker alike.
            if path.rstrip("/") == "/api/ims/dropdown/handover-details" and m == "GET":
                return ("lookup_handover", "view")
            if m == "GET":
                return ("lookup_dropdown", "view")
            if m == "POST":
                return ("ims_dropdown", "add")
            if re.match(r"^/api/ims/dropdown/[^/]+/\d+$", path):
                if m == "PUT":
                    return ("ims_dropdown", "edit")
                if m == "DELETE":
                    return ("ims_dropdown", "delete")

        if path == "/api/ims/master":
            if m == "GET":
                return ("ims_master_read", "view")
            if m == "POST":
                return ("ims_master", "add")

        if re.match(r"^/api/ims/master/\d+$", path):
            if m == "DELETE":
                return ("ims_master", "delete")
            if m == "PUT":
                return ("ims_master", "edit")

        if path == "/api/ims/inventory":
            return ("ims_inventory", "view")
        if path == "/api/ims/product-history":
            return ("ims_inventory", "view")

        if path == "/api/ims/in":
            if m == "POST":
                return ("ims_in", "add")
            return ("ims_in", "view")
        if re.match(r"^/api/ims/in-suggestions/\d+/review$", path):
            return ("ims_in", "view")
        if path == "/api/ims/in-suggestions/review-flags":
            return ("ims_in", "view")
        if re.match(r"^/api/ims/in-suggestions/\d+/acknowledge-current$", path):
            return ("ims_in", "edit")
        if re.match(r"^/api/ims/in-suggestions/\d+/update-approved-entry$", path):
            return ("ims_in", "edit")
        if re.match(r"^/api/ims/in-suggestions/\d+/delete-approved-entry$", path):
            return ("ims_in", "delete")
        if re.match(r"^/api/ims/in-suggestions/\d+/recreate-approved-entry$", path):
            return ("ims_in", "add")
        if re.match(r"^/api/ims/in-suggestions/\d+/dismiss$", path):
            return ("ims_in", "edit")
        if path == "/api/ims/in-suggestions":
            if m == "POST":
                return ("ims_in", "add")
            return ("ims_in", "view")
        if path == "/api/ims/production-wip-suggestions":
            return ("lookup_production_wip_suggestions", "view")
        if re.match(r"^/api/ims/production-wip-suggestions/\d+/approve$", path):
            return ("lookup_production_wip_suggestions", "add")
        if re.match(r"^/api/ims/production-wip-suggestions/\d+/reject$", path):
            return ("lookup_production_wip_suggestions", "edit")
        if path == "/api/ims/in-suggestions/bulk-approve":
            return ("ims_in", "add")
        if re.match(r"^/api/ims/in-suggestions/\d+/approve$", path):
            return ("ims_in", "add")
        if re.match(r"^/api/ims/in-suggestions/\d+/reject$", path):
            return ("ims_in", "edit")
        if re.match(r"^/api/ims/in-suggestions/\d+$", path):
            if m == "PUT":
                return ("ims_in", "edit")
            return ("ims_in", "view")
        if re.match(r"^/api/ims/in/\d+$", path):
            if m == "DELETE":
                return ("ims_in", "delete")
            if m == "PUT":
                return ("ims_in", "edit")

        if path == "/api/ims/out":
            if m == "POST":
                return ("ims_out", "add")
            return ("ims_out", "view")
        if re.match(r"^/api/ims/out/\d+$", path):
            if m == "DELETE":
                return ("ims_out", "delete")
            if m == "PUT":
                return ("ims_out", "edit")

        if path.startswith("/api/ims/transfers"):
            if m == "GET":
                return ("ims_transfers", "view")
            if m == "POST":
                return ("ims_transfers", "add")
            if m == "PUT":
                return ("ims_transfers", "edit")
            if m == "DELETE":
                return ("ims_transfers", "delete")
            return ("ims_transfers", "view")

        if path == "/api/ims/stock":
            if m == "POST":
                return ("ims_grade_wise", "add")
            return ("ims_grade_wise", "view")
        if re.match(r"^/api/ims/stock/\d+$", path):
            if m == "DELETE":
                return ("ims_grade_wise", "delete")
            if m == "PUT":
                return ("ims_grade_wise", "edit")

        if path == "/api/ims/summary":
            return ("ims_grade_wise", "view")
        if path == "/api/ims/fact-check":
            return ("ims_grade_wise", "view")

        if path in ("/api/ims/consumption", "/api/ims/product-breakdown"):
            return ("ims_month_wise_consumption", "view")

        if path.startswith("/api/ims/stock-history-month"):
            return ("ims_stock_history", "view")
        if path.startswith("/api/ims/stock-history"):
            return ("ims_stock_history", "view")

        if path == "/api/ims/rm":
            if m == "POST":
                return ("ims_rm", "add")
            return ("ims_rm", "view")
        if re.match(r"^/api/ims/rm/\d+$", path):
            if m == "DELETE":
                return ("ims_rm", "delete")
            if m == "PUT":
                return ("ims_rm", "edit")

        if path == "/api/ims/product-stock":
            return ("ims_out", "view")

        if path.startswith("/api/ims/finished-goods"):
            if m == "GET":
                return ("ims_finished_goods", "view")
            return ("ims_finished_goods", "edit")

        # Unrecognized IMS route — deny staff (managers short-circuit earlier).
        return ("deny_all", "deny")

    return ("deny_all", "deny")


def _resolve_staff(route_module: str, route_action: str, role: str) -> bool:
    if route_module == "deny_all":
        return False

    if route_module == "lookup_production_wip_suggestions":
        if route_action == "view":
            return (
                staff_has(role, "ims_in", "view")
                or staff_has(role, "ims_out", "view")
                or staff_has(role, "job_card", "view")
            )
        if route_action == "add":
            return staff_has(role, "ims_in", "add") or staff_has(role, "ims_out", "add")
        if route_action == "edit":
            return staff_has(role, "ims_in", "edit") or staff_has(role, "ims_out", "edit")
        return False

    if route_module == "lookup_master_options":
        return (
            staff_has(role, "ims_in", "view")
            or staff_has(role, "ims_out", "view")
            or staff_has(role, "ims_inventory", "view")
            or staff_has(role, "production_pi", "view")
            or staff_has(role, "job_card", "view")
            or staff_has(role, "receiving_processing", "view")
        )

    if route_module == "lookup_handover":
        # This list is the "Handover To" picker on IMS Out and the list the IMS
        # Dropdown page maintains, as well as the Order Sheet party picker. It
        # used to require production_pi alone, which is the Order Sheet's
        # module — so Inventory, who owns IMS Out and the dropdown page, got a
        # 403 and an empty Handover To list with nothing to explain it.
        return (
            staff_has(role, "ims_out", "view")
            or staff_has(role, "ims_in", "view")
            or staff_has(role, "ims_dropdown", "view")
            or staff_has(role, "production_pi", "view")
        )

    if route_module == "lookup_export_entry":
        # Anyone who can see the export tracker, or the PI bundle that feeds it,
        # may read the dependent dropdown data.
        return staff_has(role, "exports", "view") or staff_has(role, "production_pi", "view")

    if route_module == "lookup_dropdown":
        return (
            staff_has(role, "ims_in", "view")
            or staff_has(role, "ims_out", "view")
            or staff_has(role, "zone_placement", "view")
            or staff_has(role, "receiving_processing", "view")
            or staff_has(role, "ims_dropdown", "view")
            # PI Upload populates its buyer datalist from the party-name list.
            or staff_has(role, "production_pi", "view")
        )

    if route_module == "ims_master_read":
        return staff_has(role, "ims_master", "view") or staff_has(
            role, "ims_month_wise_consumption", "view"
        )

    return staff_has(role, route_module, route_action)


def staff_request_allowed(method: str, path: str, role: str) -> bool:
    path_clean = path.split("?")[0]
    m = method.upper()
    # Anyone who can add or edit incoming invoices may verify a supplier.
    if re.match(r"^/api/step2/invoice/\d+/supplier-match$", path_clean) and m in (
        "POST",
        "PUT",
    ):
        return staff_has(role, "receiving_processing", "edit") or staff_has(
            role, "receiving_processing", "add"
        )
    mod, act = route_requires_permission(method, path)
    return _resolve_staff(mod, act, role)


def _bind_tenant(user: Optional[dict], handler=None,
                 method: Optional[str] = None, path: Optional[str] = None) -> None:
    """
    Set request tenant from session only (never from client-supplied IDs).

    Also publishes who is making the request, so audit.capture() can attribute a
    deletion without every delete function in the codebase having to grow an
    `actor` parameter. Threading one through 25 modules and ~40 signatures means
    any single one forgotten produces an unattributed deletion — which is the
    exact hole this is here to close. One binding point, set on every request.
    """
    try:
        import tenancy

        tenancy.bind_session_tenant(user)
    except Exception:
        pass
    try:
        import audit

        meta = {}
        if handler is not None:
            meta = {
                "ip": audit.client_ip(handler),
                "endpoint": f"{(method or '').upper()} {path or ''}".strip()[:200],
            }
        audit.set_request_actor(user, meta)
    except Exception:
        # Never let audit wiring take a request down.
        pass


def ensure_api_permission(handler, method: str, path: str, sessions: dict) -> bool:
    """
    Call before executing /api handlers (except POST /api/login).

    Returns True to proceed; False if a JSON error response was already sent.
    """
    path_clean = path.split("?")[0]

    if method.upper() == "POST" and path_clean == "/api/login":
        _bind_tenant(None, handler, method, path_clean)
        return True

    user = get_session_user(handler.headers, sessions)

    if path_clean == "/api/logout" or (
        method.upper() == "GET" and path_clean == "/api/me"
    ):
        if not user:
            _bind_tenant(None, handler, method, path_clean)
            handler.send_json({"ok": False, "error": "Not authenticated"}, status=401)
            return False
        _bind_tenant(user, handler, method, path_clean)
        return True

    if not user:
        _bind_tenant(None, handler, method, path_clean)
        handler.send_json({"ok": False, "error": "Not authenticated"}, status=401)
        return False

    _bind_tenant(user, handler, method, path_clean)

    if not user.get("company_id"):
        handler.send_json(
            {"ok": False, "error": "Account missing tenant assignment — please log in again"},
            status=403,
        )
        return False

    role = normalize_role(user.get("role"))
    route_module, _route_action = route_requires_permission(method, path_clean)
    if route_module in OWNER_ONLY_MODULES and role != ROLE_OWNER:
        handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
        return False
    # The Store invoice-matching review queue shares the "ims_in" module tag with
    # plain IMS In, but it's a Store-only workflow — deny it explicitly for the
    # WIP-only role rather than widening its ims_in grant to cover it.
    if role == ROLE_PRODUCTION_MANAGER and path_clean.startswith("/api/ims/in-suggestions"):
        handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
        return False
    # Inventory may reference existing POs everywhere (view, PDF, use within
    # invoices/palletization/zone placement) but never create/edit/delete/
    # import one — see _is_blocked_po_write for the exact endpoint list.
    if _is_blocked_po_write(role, method, path_clean):
        handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
        return False
    if role == ROLE_OWNER:
        return True

    if staff_request_allowed(method, path_clean, role):
        return True

    handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
    return False


def require_auth(handler, sessions: dict) -> Optional[dict]:
    user = get_session_user(handler.headers, sessions)
    if not user:
        handler.send_json({"ok": False, "error": "Not authenticated"}, status=401)
        return None
    return user


def require_user_admin(handler, sessions: dict) -> Optional[dict]:
    """
    Gate for user administration. Owner only, since manager no longer exists —
    it was the other role this used to admit.
    """
    user = require_auth(handler, sessions)
    if user is None:
        return None
    if normalize_role(user.get("role")) != ROLE_OWNER:
        handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
        return None
    return user


def require_permission(handler, sessions: dict, module: str, action: str) -> Optional[dict]:
    user = require_auth(handler, sessions)
    if user is None:
        return None
    role = normalize_role(user.get("role"))
    if not staff_has(role, module, action):
        handler.send_json({"ok": False, "error": "Forbidden"}, status=403)
        return None
    return user

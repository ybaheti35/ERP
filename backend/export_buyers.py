"""
export_buyers.py
================
Buyer Master for the export side — the stable company record behind every
customer PI, and the source of the Party Name dropdown on SPL Export entries.

Scope
-----
This holds *company* facts only: who the buyer is, how to reach them, what
their registration numbers are. Anything that can change from one order to the
next — ports, PI/PO/invoice numbers, products, quantities, rates, currency,
delivery and payment terms, shipment dates, containers — stays on the PI,
Buyer PO, Final Invoice or export entry it belongs to.

Relationship to other masters
-----------------------------
This is NOT the supplier master. `inventory_dropdown_values` with
dropdown_type='party_name' is the inbound/supplier-side party list and is left
completely untouched; `customer_pi_uploads.matched_party_name_id` continues to
point at it.

Raw extraction is never overwritten. `customer_pi_uploads.buyer_raw_name` and
`buyer_raw_address` keep whatever the document said; the buyer master is a
separate, curated record reached through `customer_pi_uploads.buyer_id`.

Auto-linking
------------
Every uploaded PI should contribute its buyer to the master, so
`match_or_create_from_pi()` will create a buyer when no possible duplicate
exists. It will never:
  * create a second record for a buyer that already exists;
  * overwrite a non-empty master field with a different value from a later PI;
  * invent a value that was not on the document.

When a later PI disagrees with a non-empty master field, the difference is
recorded on the PI as a review flag and the PI is marked
`buyer_link_status='review'` for a human to settle.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from typing import Any, Optional

import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

# PI-side link states, stored on customer_pi_uploads.buyer_link_status.
LINK_LINKED = "linked"
LINK_REVIEW = "review"


class BuyerLinkRequired(ValueError):
    """
    Raised by resolve_buyer_for_approval() when a PI has no confirmed, active
    Buyer Master link and the caller supplied neither an existing buyer_id nor
    create_from_pi.

    Carries what the approval UI needs to offer a buyer-selection step instead
    of a bare error: the buyer name/address as extracted from the PI, and — if
    the matcher already recognises it — the existing buyer it would link to.
    """

    def __init__(self, extracted_name: str | None, extracted_address: str | None,
                 suggested_buyer: dict | None):
        self.extracted_name = extracted_name
        self.extracted_address = extracted_address
        self.suggested_buyer = suggested_buyer
        super().__init__("Link a buyer before approving this PI.")

# Stable company fields. Order matters: it is the column order used everywhere.
BUYER_FIELDS = (
    "buyer_name",
    "billing_address",
    "courier_address",
    "country",
    "contact_number",
    "primary_email",
    "email_2",
    "email_3",
    "email_4",
    "buyer_code",
    "tax_reg_no",
    "iec_number",
    "website",
    "notes",
)

# Fields a later PI may fill in automatically when the master value is blank.
_ENRICHABLE = tuple(f for f in BUYER_FIELDS if f != "buyer_name")

# Identifier fields, checked before any name comparison. A match on one of
# these is treated as conclusive.
_IDENTIFIER_FIELDS = ("primary_email", "buyer_code", "tax_reg_no", "iec_number")


def _get_conn():
    return tenancy.get_conn()


def _safe(v: Any):
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _row(r) -> dict:
    return {k: _safe(v) for k, v in dict(r).items()}


def _clean(v: Any) -> Optional[str]:
    """Trimmed string with runs of whitespace collapsed, or None when blank."""
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


# ─────────────────────────────────────────────────────────────────────────────
# Name normalisation
# ─────────────────────────────────────────────────────────────────────────────
#
# Two buyer names are the same company when they agree after: trimming,
# collapsing spaces, lowercasing, dropping punctuation and accents, and
# canonicalising the legal-form suffix.
#
# Suffixes are canonicalised into *families* rather than simply deleted, so
# "ACME LTD" and "ACME LIMITED" collapse together while "ACME LTD" and
# "ACME LLC" stay distinguishable.

# Longest phrase first — matching walks the token list from the tail.
_SUFFIX_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("private", "limited"), "ltd"),
    (("private", "ltd"), "ltd"),
    (("pvt", "limited"), "ltd"),
    (("pvt", "ltd"), "ltd"),
    (("company", "limited"), "ltd"),
    (("co", "limited"), "ltd"),
    (("co", "ltd"), "ltd"),
    (("pte", "ltd"), "ltd"),
    (("limited",), "ltd"),
    (("ltd",), "ltd"),
    (("llc",), "llc"),
    (("llp",), "llp"),
    (("plc",), "plc"),
    (("incorporated",), "inc"),
    (("inc",), "inc"),
    (("corporation",), "corp"),
    (("corp",), "corp"),
    (("company",), "co"),
    (("compania",), "co"),
    (("cia",), "co"),
    (("co",), "co"),
    # Common non-Indian legal forms seen on export PIs.
    (("s", "a"), "sa"),
    (("s", "a", "s"), "sa"),
    (("sas",), "sa"),
    (("sa",), "sa"),
    (("srl",), "srl"),
    (("gmbh",), "gmbh"),
    (("bv",), "bv"),
    (("nv",), "nv"),
    (("pte",), "pte"),
    (("lp",), "lp"),
)


def _tokens(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return [t for t in s.split() if t]


def split_name(name: str | None) -> tuple[str, frozenset[str]]:
    """
    Split a buyer name into its comparable core and its legal-form suffixes.

        "CARLOS A. MAZZIERI Y CIA. S.A."  ->  ("carlos a mazzieri y", {"sa", "co"})
        "Acme Pvt. Ltd."                  ->  ("acme", {"ltd"})
        "ACME LIMITED"                    ->  ("acme", {"ltd"})
    """
    toks = _tokens(name or "")
    found: set[str] = set()
    changed = True
    while changed and toks:
        changed = False
        for phrase, canonical in _SUFFIX_PHRASES:
            n = len(phrase)
            if n <= len(toks) and tuple(toks[-n:]) == phrase:
                found.add(canonical)
                toks = toks[:-n]
                changed = True
                break
    return " ".join(toks), frozenset(found)


def normalize_name(name: str | None) -> str:
    """
    Deterministic per-tenant uniqueness key. Core plus a sorted suffix tag, so
    "ACME LTD" and "ACME LLC" do not collide on the unique index while
    "Acme, Ltd." and "ACME LIMITED" do.
    """
    core, suffixes = split_name(name)
    if not core and not suffixes:
        return ""
    return f"{core}|{'+'.join(sorted(suffixes))}"


def _same_company(a_name: str | None, b_name: str | None) -> bool:
    """
    True when two names denote the same company.

    Identical cores match unless both sides carry a legal-form suffix and the
    two sets are disjoint — "ACME LTD" vs "ACME LLC" is left as two companies,
    but "ACME" vs "ACME LTD" and "ACME CIA SA" vs "ACME CIA" are one.
    """
    a_core, a_sfx = split_name(a_name)
    b_core, b_sfx = split_name(b_name)
    if not a_core or a_core != b_core:
        return False
    if a_sfx and b_sfx and not (a_sfx & b_sfx):
        return False
    return True


def _norm_ident(v: Any) -> str:
    """Comparable form of an email / code / registration number."""
    return re.sub(r"[^a-z0-9@.]+", "", str(v or "").strip().lower())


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
            CREATE TABLE IF NOT EXISTS export_buyers (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                buyer_name TEXT NOT NULL,
                name_key TEXT NOT NULL,
                billing_address TEXT,
                courier_address TEXT,
                country TEXT,
                contact_number TEXT,
                primary_email TEXT,
                email_2 TEXT,
                email_3 TEXT,
                email_4 TEXT,
                buyer_code TEXT,
                tax_reg_no TEXT,
                iec_number TEXT,
                website TEXT,
                notes TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                source_pi_upload_id BIGINT,
                created_by_user_id BIGINT,
                created_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            "ALTER TABLE export_buyers ADD COLUMN IF NOT EXISTS company_id BIGINT",
            "ALTER TABLE export_buyers ADD COLUMN IF NOT EXISTS courier_address TEXT",
            "ALTER TABLE export_buyers ADD COLUMN IF NOT EXISTS source_pi_upload_id BIGINT",
            "ALTER TABLE export_buyers ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE",
            # Stable reference from the PI to its curated buyer. Nullable, and
            # deliberately separate from buyer_raw_name / buyer_raw_address so
            # the original extraction is never displaced.
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_id BIGINT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_link_status TEXT",
            "ALTER TABLE customer_pi_uploads ADD COLUMN IF NOT EXISTS buyer_review_notes JSONB",
        ):
            cur.execute(ddl)

        # Last-resort duplicate guard. The matcher in match_or_create_from_pi()
        # is what normally prevents duplicates; this stops one slipping through
        # a race or a direct write.
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS export_buyers_company_name_key_uq
                ON export_buyers (company_id, name_key)
             WHERE name_key <> ''
            """
        )
        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_export_buyers_active ON export_buyers (company_id, is_active)",
            "CREATE INDEX IF NOT EXISTS idx_customer_pi_uploads_buyer ON customer_pi_uploads (buyer_id)",
        ):
            cur.execute(ddl)

        _ensure_tenant_isolation(cur)
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


def _ensure_tenant_isolation(cur) -> None:
    """
    Give export_buyers the same isolation every other tenant table has.

    tenancy.py lists this table too, but ensure_tenant_schema() short-circuits
    once the core policies exist, so on an already-migrated database a newly
    added table would never receive its trigger or policy. Applying it here as
    well makes the outcome the same either way.

    Wrapped in a savepoint because the helper functions it depends on are
    created by ensure_tenant_schema(); on a database where that has not run
    yet, this is skipped rather than aborting the whole migration.
    """
    cur.execute("SAVEPOINT export_buyers_rls")
    try:
        cur.execute("ALTER TABLE export_buyers ENABLE ROW LEVEL SECURITY")
        cur.execute("ALTER TABLE export_buyers FORCE ROW LEVEL SECURITY")
        cur.execute("DROP TRIGGER IF EXISTS trg_export_buyers_company_id ON export_buyers")
        cur.execute(
            """
            CREATE TRIGGER trg_export_buyers_company_id
            BEFORE INSERT ON export_buyers
            FOR EACH ROW EXECUTE FUNCTION erp_bi_set_company_id()
            """
        )
        cur.execute("DROP POLICY IF EXISTS export_buyers_tenant_isolation ON export_buyers")
        cur.execute(
            """
            CREATE POLICY export_buyers_tenant_isolation ON export_buyers
            FOR ALL
            USING (erp_tenant_ok(company_id))
            WITH CHECK (erp_tenant_ok(company_id))
            """
        )
        cur.execute("RELEASE SAVEPOINT export_buyers_rls")
    except Exception as exc:
        cur.execute("ROLLBACK TO SAVEPOINT export_buyers_rls")
        print(f"[export_buyers] tenant isolation deferred to tenancy.py: {exc}", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Matching
# ─────────────────────────────────────────────────────────────────────────────

def _load_buyers(cur) -> list[dict]:
    cur.execute(
        f"SELECT * FROM export_buyers WHERE {_TENANT_PRED} ORDER BY id ASC"
    )
    return [_row(r) for r in (cur.fetchall() or [])]


def find_match(cur, candidate: dict) -> tuple[Optional[dict], Optional[str]]:
    """
    Locate the existing buyer a candidate refers to.

    Identifiers win over names: an email, buyer code, tax/registration number or
    IEC that already exists is conclusive even when the name is spelled
    differently. Falling back to the name, an exact normalised match is taken
    first, then a suffix-insensitive one, and a country mismatch vetoes the
    name-only route.

    Returns (buyer, reason) or (None, None).
    """
    buyers = _load_buyers(cur)
    if not buyers:
        return None, None

    for field in _IDENTIFIER_FIELDS:
        want = _norm_ident(candidate.get(field))
        if not want:
            continue
        for b in buyers:
            if _norm_ident(b.get(field)) == want:
                return b, field

    cand_key = normalize_name(candidate.get("buyer_name"))
    if not cand_key:
        return None, None

    # Exact normalised key first, then the suffix-insensitive form, so
    # "ACME LTD" prefers an existing "ACME LTD" over an existing "ACME".
    #
    # A differing country does NOT veto a name match. "Never create a duplicate"
    # is the stronger rule, and the unique index enforces it anyway — vetoing
    # here would just push the insert into a constraint violation. A country
    # that disagrees with the master flows through _enrich() instead, where it
    # becomes a review flag on the PI and leaves the master value alone.
    for reason, predicate in (
        ("name", lambda b: b.get("name_key") == cand_key),
        ("name_normalised", lambda b: _same_company(b.get("buyer_name"), candidate.get("buyer_name"))),
    ):
        for b in buyers:
            if predicate(b):
                return b, reason

    return None, None


# ─────────────────────────────────────────────────────────────────────────────
# CRUD
# ─────────────────────────────────────────────────────────────────────────────

def _validate(data: dict) -> dict:
    name = _clean(data.get("buyer_name"))
    if not name:
        raise ValueError("Buyer Name is required.")
    if len(name) < 2:
        raise ValueError("Buyer Name is too short.")

    out = {f: _clean(data.get(f)) for f in BUYER_FIELDS}
    out["buyer_name"] = name

    for field in ("primary_email", "email_2", "email_3", "email_4"):
        value = out.get(field)
        if value and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", value):
            raise ValueError(f"{field.replace('_', ' ').title()} is not a valid email address.")

    website = out.get("website")
    if website and not re.match(r"^(https?://)?[\w.-]+\.[a-z]{2,}(/.*)?$", website, re.IGNORECASE):
        raise ValueError("Website is not a valid URL.")

    if not normalize_name(name):
        raise ValueError("Buyer Name must contain at least one letter or digit.")
    return out


def _duplicate_error(existing: dict, reason: str | None) -> ValueError:
    why = {
        "primary_email": "the same primary email",
        "buyer_code": "the same buyer code",
        "tax_reg_no": "the same tax / registration number",
        "iec_number": "the same IEC number",
    }.get(reason or "", "a matching name")
    return ValueError(
        f"\"{existing.get('buyer_name')}\" already exists in the Buyer Master with {why}. "
        f"Edit buyer #{existing.get('id')} instead of creating a second record."
    )


def create_buyer(data: dict, actor: dict | None) -> dict:
    """Manual creation from the Buyer Master panel. Refuses a duplicate."""
    ensure_schema()
    clean = _validate(data)
    con = _get_conn()
    cur = con.cursor()
    try:
        existing, reason = find_match(cur, clean)
        if existing:
            raise _duplicate_error(existing, reason)

        cols = list(BUYER_FIELDS)
        cur.execute(
            f"""
            INSERT INTO export_buyers ({', '.join(cols)}, name_key, is_active, company_id,
                                       created_by_user_id, created_by_username)
            VALUES ({', '.join(['%s'] * len(cols))}, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            [clean[c] for c in cols]
            + [
                normalize_name(clean["buyer_name"]),
                bool(data.get("is_active", True)),
                tenancy.require_tenant_company_id(),
                (actor or {}).get("user_id"),
                (actor or {}).get("username"),
            ],
        )
        new_id = int(cur.fetchone()["id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_buyer(new_id)


def update_buyer(buyer_id: int, data: dict, actor: dict | None) -> dict:
    """
    Edit a buyer. Every stable field is editable; the uniqueness check re-runs
    against the other buyers so a rename cannot collide with an existing record.
    """
    ensure_schema()
    clean = _validate(data)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"SELECT id FROM export_buyers WHERE id = %s AND {_TENANT_PRED} FOR UPDATE",
            (buyer_id,),
        )
        if not cur.fetchone():
            raise ValueError("Buyer not found")

        existing, reason = find_match(cur, clean)
        if existing and int(existing["id"]) != int(buyer_id):
            raise _duplicate_error(existing, reason)

        sets = ", ".join(f"{f} = %s" for f in BUYER_FIELDS)
        params = [clean[f] for f in BUYER_FIELDS]
        params.append(normalize_name(clean["buyer_name"]))
        params.append(bool(data.get("is_active", True)))
        params.append(buyer_id)
        cur.execute(
            f"UPDATE export_buyers SET {sets}, name_key = %s, is_active = %s, "
            f"updated_at = NOW() WHERE id = %s",
            params,
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return get_buyer(buyer_id)


def list_buyers(search: str | None = None, include_inactive: bool = True) -> list[dict]:
    ensure_schema()
    ensure_backfill()
    con = _get_conn()
    try:
        cur = con.cursor()
        where = [_TENANT_PRED]
        params: list[Any] = []
        if not include_inactive:
            where.append("is_active IS TRUE")
        term = _clean(search)
        if term:
            where.append(
                "(buyer_name ILIKE %s OR country ILIKE %s OR primary_email ILIKE %s "
                "OR buyer_code ILIKE %s OR contact_number ILIKE %s OR tax_reg_no ILIKE %s "
                "OR iec_number ILIKE %s)"
            )
            params.extend([f"%{term}%"] * 7)
        cur.execute(
            f"SELECT * FROM export_buyers WHERE {' AND '.join(where)} "
            f"ORDER BY is_active DESC, buyer_name ASC",
            params,
        )
        buyers = [_row(r) for r in (cur.fetchall() or [])]
        if not buyers:
            return []

        # PI counts per buyer, so the list can show how much is hanging off each.
        cur.execute(
            f"""
            SELECT buyer_id,
                   COUNT(*) AS pi_count,
                   COUNT(*) FILTER (WHERE approval_status = 'approved') AS approved_count
            FROM customer_pi_uploads
            WHERE buyer_id IS NOT NULL AND {_TENANT_PRED}
            GROUP BY buyer_id
            """
        )
        counts = {int(r["buyer_id"]): _row(r) for r in (cur.fetchall() or [])}
    finally:
        con.close()

    for b in buyers:
        c = counts.get(int(b["id"])) or {}
        b["pi_count"] = int(c.get("pi_count") or 0)
        b["approved_pi_count"] = int(c.get("approved_count") or 0)
    return buyers


def get_buyer(buyer_id: int) -> dict | None:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT * FROM export_buyers WHERE id = %s AND {_TENANT_PRED}", (buyer_id,)
        )
        row = cur.fetchone()
        if not row:
            return None
        buyer = _row(row)
        cur.execute(
            f"""
            SELECT id, pi_no, pi_date, approval_status, buyer_link_status, buyer_raw_name
            FROM customer_pi_uploads
            WHERE buyer_id = %s AND {_TENANT_PRED}
            ORDER BY pi_date DESC NULLS LAST, id DESC
            """,
            (buyer_id,),
        )
        buyer["pis"] = [_row(r) for r in (cur.fetchall() or [])]
        return buyer
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# PI → buyer linking
# ─────────────────────────────────────────────────────────────────────────────

def candidate_from_pi(pi: dict) -> dict:
    """
    The stable company facts a PI can contribute.

    Only fields the extractor actually read are carried across. Order-specific
    values on the PI (ports, terms, currency, amounts, dates) are deliberately
    not part of a buyer record.
    """
    return {
        "buyer_name": _clean(pi.get("buyer_raw_name")),
        "billing_address": _clean(pi.get("buyer_raw_address")),
        "country": _clean(pi.get("buyer_country_raw")),
        "contact_number": _clean(pi.get("buyer_phone_raw")),
        "primary_email": _clean(pi.get("buyer_email_raw")),
        "tax_reg_no": _clean(pi.get("buyer_tax_no_raw")),
        "website": _clean(pi.get("buyer_website_raw")),
        "courier_address": None,
        "email_2": None,
        "email_3": None,
        "email_4": None,
        "buyer_code": None,
        "iec_number": None,
        "notes": None,
    }


def _enrich(cur, buyer: dict, candidate: dict) -> tuple[list[str], list[dict]]:
    """
    Fill blank master fields from a PI, and flag the ones that disagree.

    Returns (filled_field_names, conflicts). A conflict is never written — the
    master keeps its confirmed value and the difference is surfaced for review.
    """
    filled: list[str] = []
    conflicts: list[dict] = []
    updates: dict[str, Any] = {}

    for field in _ENRICHABLE:
        incoming = candidate.get(field)
        if not incoming:
            continue
        current = _clean(buyer.get(field))
        if not current:
            updates[field] = incoming
            filled.append(field)
        elif _norm_ident(current) != _norm_ident(incoming):
            conflicts.append({"field": field, "master": current, "pi": incoming})

    if updates:
        sets = ", ".join(f"{f} = %s" for f in updates)
        cur.execute(
            f"UPDATE export_buyers SET {sets}, updated_at = NOW() WHERE id = %s",
            list(updates.values()) + [int(buyer["id"])],
        )
    return filled, conflicts


def match_or_create_from_pi(cur, pi: dict, actor: dict | None) -> dict:
    """
    Resolve the buyer for one PI, inside the caller's transaction.

    Returns {buyer_id, status, action, reason, filled, conflicts}. `status` is
    the value written to customer_pi_uploads.buyer_link_status: 'linked' when
    the PI and the master agree, 'review' when a non-blank master field
    disagrees with the document.
    """
    candidate = candidate_from_pi(pi)
    if not candidate.get("buyer_name"):
        return {"buyer_id": None, "status": None, "action": "skipped",
                "reason": "no_buyer_name", "filled": [], "conflicts": []}

    existing, reason = find_match(cur, candidate)

    if existing:
        filled, conflicts = _enrich(cur, existing, candidate)
        return {
            "buyer_id": int(existing["id"]),
            "status": LINK_REVIEW if conflicts else LINK_LINKED,
            "action": "linked",
            "reason": reason,
            "filled": filled,
            "conflicts": conflicts,
        }

    cols = list(BUYER_FIELDS)
    cur.execute(
        f"""
        INSERT INTO export_buyers ({', '.join(cols)}, name_key, is_active, company_id,
                                   source_pi_upload_id, created_by_user_id, created_by_username)
        VALUES ({', '.join(['%s'] * len(cols))}, %s, TRUE, %s, %s, %s, %s)
        RETURNING id
        """,
        [candidate.get(c) for c in cols]
        + [
            normalize_name(candidate["buyer_name"]),
            tenancy.require_tenant_company_id(),
            pi.get("id"),
            (actor or {}).get("user_id"),
            (actor or {}).get("username"),
        ],
    )
    return {
        "buyer_id": int(cur.fetchone()["id"]),
        "status": LINK_LINKED,
        "action": "created",
        "reason": "new",
        "filled": [f for f in _ENRICHABLE if candidate.get(f)],
        "conflicts": [],
    }


def apply_link(cur, pi_upload_id: int, result: dict) -> None:
    """Write the resolved buyer link back onto the PI."""
    cur.execute(
        """
        UPDATE customer_pi_uploads
           SET buyer_id = %s, buyer_link_status = %s, buyer_review_notes = %s,
               updated_at = NOW()
         WHERE id = %s
        """,
        (
            result.get("buyer_id"),
            result.get("status"),
            json.dumps(result.get("conflicts") or []) if result.get("conflicts") else None,
            int(pi_upload_id),
        ),
    )


def resolve_pi_buyer(cur, pi_upload_id: int, actor: dict | None) -> dict:
    """
    Match-or-create the buyer for one PI and record the link.

    Safe to call repeatedly: a PI that is already linked and has no outstanding
    review flag is left alone, so re-saving a draft does not churn the master.
    """
    ensure_schema()
    cur.execute(
        f"""
        SELECT id, buyer_id, buyer_link_status, buyer_raw_name, buyer_raw_address,
               buyer_country_raw, buyer_phone_raw, buyer_email_raw,
               buyer_tax_no_raw, buyer_website_raw
        FROM customer_pi_uploads
        WHERE id = %s AND {_TENANT_PRED}
        """,
        (int(pi_upload_id),),
    )
    pi = cur.fetchone()
    if not pi:
        raise ValueError("Uploaded PI not found")
    pi = _row(pi)

    if pi.get("buyer_id") and pi.get("buyer_link_status") == LINK_LINKED:
        return {"buyer_id": int(pi["buyer_id"]), "status": LINK_LINKED,
                "action": "unchanged", "reason": "already_linked",
                "filled": [], "conflicts": []}

    result = match_or_create_from_pi(cur, pi, actor)
    if result.get("buyer_id"):
        apply_link(cur, pi_upload_id, result)
    return result


def resolve_buyer_for_approval(
    cur, pi_upload_id: int, buyer_id: int | None, create_from_pi: bool, actor: dict | None
) -> dict:
    """
    Resolve the confirmed Buyer Master link for a PI as part of approval.

    Runs on the caller's open cursor and never commits. The approval endpoint
    is expected to insert the Order Sheet rows and mark the PI approved in
    that same transaction, so a buyer link and the approval it unblocks are
    saved — or rolled back — together.

    Exactly one path is taken:
      * `buyer_id` given            -> validated (same tenant, exists, active)
        and linked. This is the owner explicitly picking an existing buyer.
      * `create_from_pi` is True    -> the same match-or-create matcher every
        other entry point uses runs here too, so this can never produce a
        second record for a buyer that already exists.
      * neither given, PI already
        linked to an active buyer   -> that link is reused unchanged.
      * neither given, no usable
        existing link               -> raises BuyerLinkRequired so the caller
        can show a buyer-selection step instead of a bare error.

    A caller-supplied buyer_id always wins over an existing link, so an owner
    correcting a wrong auto-match can do it in the same approval action.

    Returns the confirmed buyer row (dict).
    """
    ensure_schema()
    cur.execute(
        f"SELECT * FROM customer_pi_uploads WHERE id = %s AND {_TENANT_PRED}",
        (int(pi_upload_id),),
    )
    pi = cur.fetchone()
    if not pi:
        raise ValueError("Uploaded PI not found")
    pi = _row(pi)

    if buyer_id:
        cur.execute(
            f"SELECT * FROM export_buyers WHERE id = %s AND {_TENANT_PRED}",
            (int(buyer_id),),
        )
        buyer = cur.fetchone()
        if not buyer:
            raise ValueError("Selected buyer was not found.")
        buyer = _row(buyer)
        if not buyer.get("is_active"):
            raise ValueError(
                f"\"{buyer['buyer_name']}\" is inactive and cannot be linked to a PI."
            )
        result = {
            "buyer_id": int(buyer["id"]), "status": LINK_LINKED, "action": "linked_manual",
            "reason": "owner_selected", "filled": [], "conflicts": [],
        }
        apply_link(cur, pi_upload_id, result)
        return buyer

    if create_from_pi:
        result = match_or_create_from_pi(cur, pi, actor)
        if not result.get("buyer_id"):
            raise ValueError("This PI has no extracted buyer name to create a buyer from.")
        apply_link(cur, pi_upload_id, result)
        cur.execute(
            f"SELECT * FROM export_buyers WHERE id = %s AND {_TENANT_PRED}",
            (result["buyer_id"],),
        )
        return _row(cur.fetchone())

    # No explicit instruction from the owner this call. Reuse an existing
    # confirmed link if it still points at a real, active buyer.
    if pi.get("buyer_id"):
        cur.execute(
            f"SELECT * FROM export_buyers WHERE id = %s AND {_TENANT_PRED}",
            (int(pi["buyer_id"]),),
        )
        buyer = cur.fetchone()
        if buyer and buyer.get("is_active"):
            return _row(buyer)
        # The link points at a buyer that no longer exists or was deactivated
        # since — fall through and ask, rather than silently approving under
        # a buyer the owner can no longer see or edit.

    candidate = candidate_from_pi(pi)
    suggested = None
    if candidate.get("buyer_name"):
        suggested, _reason = find_match(cur, candidate)
    raise BuyerLinkRequired(
        extracted_name=candidate.get("buyer_name"),
        extracted_address=candidate.get("billing_address"),
        suggested_buyer=suggested,
    )


def link_pi(pi_upload_id: int, buyer_id: int | None, actor: dict | None) -> dict:
    """
    Manually point a PI at a buyer, or clear the link when buyer_id is None.

    A manual link is a human decision, so any outstanding review flags on that
    PI are cleared with it.
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"SELECT id FROM customer_pi_uploads WHERE id = %s AND {_TENANT_PRED}",
            (int(pi_upload_id),),
        )
        if not cur.fetchone():
            raise ValueError("Uploaded PI not found")

        if buyer_id is not None:
            cur.execute(
                f"SELECT id FROM export_buyers WHERE id = %s AND {_TENANT_PRED}",
                (int(buyer_id),),
            )
            if not cur.fetchone():
                raise ValueError("Buyer not found")

        cur.execute(
            """
            UPDATE customer_pi_uploads
               SET buyer_id = %s, buyer_link_status = %s, buyer_review_notes = NULL,
                   updated_at = NOW()
             WHERE id = %s
            """,
            (buyer_id, LINK_LINKED if buyer_id is not None else None, int(pi_upload_id)),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"pi_upload_id": int(pi_upload_id), "buyer_id": buyer_id,
            "buyer_link_status": LINK_LINKED if buyer_id is not None else None}


def match_pi(pi_upload_id: int, actor: dict | None) -> dict:
    """Run auto match/create for one PI on demand, in its own transaction."""
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        result = resolve_pi_buyer(cur, pi_upload_id, actor)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    if result.get("buyer_id"):
        result["buyer"] = get_buyer(int(result["buyer_id"]))
    return result


def buyer_summaries_for_pis(pi_ids: list[int]) -> dict[int, dict]:
    """Per-PI buyer chip data for the PI cards: {pi_id: {...}}."""
    ensure_schema()
    if not pi_ids:
        return {}
    ids = [int(p) for p in pi_ids]
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT h.id AS pi_id, h.buyer_id, h.buyer_link_status, h.buyer_review_notes,
                   b.buyer_name, b.country, b.is_active
            FROM customer_pi_uploads h
            LEFT JOIN export_buyers b ON b.id = h.buyer_id
            WHERE h.id = ANY(%s) AND {tenancy.tenant_pred('h')}
            """,
            (ids,),
        )
        rows = [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()

    out: dict[int, dict] = {}
    for r in rows:
        notes = r.get("buyer_review_notes")
        if isinstance(notes, str):
            try:
                notes = json.loads(notes)
            except ValueError:
                notes = []
        status = r.get("buyer_link_status")
        out[int(r["pi_id"])] = {
            "buyer_id": r.get("buyer_id"),
            "buyer_name": r.get("buyer_name"),
            "country": r.get("country"),
            "is_active": r.get("is_active"),
            "status": status if r.get("buyer_id") else None,
            "conflicts": notes or [],
        }
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Backfill
# ─────────────────────────────────────────────────────────────────────────────
#
# ensure_schema() is once-per-process and therefore runs under whichever tenant
# happened to touch it first, so the backfill cannot live there. It is tracked
# per tenant instead: the work itself is idempotent (it only ever considers PIs
# with no buyer_id), and the guard just avoids re-running the probe query on
# every request.

_BACKFILLED: set[int] = set()
_BACKFILL_LOCK = threading.Lock()


def ensure_backfill() -> int:
    """Link any not-yet-linked PIs for the current tenant. Returns rows touched."""
    company_id = tenancy.get_request_company_id()
    if not company_id:
        return 0
    with _BACKFILL_LOCK:
        if int(company_id) in _BACKFILLED:
            return 0
    try:
        touched = backfill_pi_buyers(None)
    except Exception as exc:  # never let a backfill failure break a page load
        print(f"[export_buyers] backfill skipped for company {company_id}: {exc}", flush=True)
        return 0
    with _BACKFILL_LOCK:
        _BACKFILLED.add(int(company_id))
    return touched


def backfill_pi_buyers(actor: dict | None = None) -> int:
    """
    Give every existing PI a Buyer Master record.

    Idempotent by construction: only PIs with buyer_id IS NULL are considered,
    and each one goes through the same matcher as a fresh upload, so re-running
    it never creates a second copy of a buyer.
    """
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    touched = 0
    try:
        cur.execute(
            f"""
            SELECT id FROM customer_pi_uploads
            WHERE buyer_id IS NULL
              AND COALESCE(NULLIF(TRIM(buyer_raw_name), ''), NULL) IS NOT NULL
              AND {_TENANT_PRED}
            ORDER BY id ASC
            """
        )
        pending = [int(r["id"]) for r in (cur.fetchall() or [])]
        for pi_id in pending:
            result = resolve_pi_buyer(cur, pi_id, actor)
            if result.get("buyer_id"):
                touched += 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    if touched:
        print(f"[export_buyers] backfilled {touched} PI(s) to the buyer master", flush=True)
    return touched


# ─────────────────────────────────────────────────────────────────────────────
# Export dropdown feeds
# ─────────────────────────────────────────────────────────────────────────────

def list_active_buyers_for_export() -> list[dict]:
    """
    Active buyers for the SPL Export Party Name dropdown.

    This is the only source that dropdown reads. It is not the supplier master,
    not the export rows already recorded, and not the raw text on a PI.
    """
    ensure_schema()
    ensure_backfill()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id, buyer_name, country
            FROM export_buyers
            WHERE is_active IS TRUE AND {_TENANT_PRED}
            ORDER BY buyer_name ASC
            """
        )
        return [
            {"id": int(r["id"]), "buyer_id": int(r["id"]),
             "value": r["buyer_name"], "country": r.get("country")}
            for r in (cur.fetchall() or [])
        ]
    finally:
        con.close()


def pi_ids_for_buyer(buyer_id: int) -> list[int]:
    """Approved-or-not PI ids linked to a buyer; the caller applies its own filters."""
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"""
            SELECT id FROM customer_pi_uploads
            WHERE buyer_id = %s AND {_TENANT_PRED}
            ORDER BY pi_date DESC NULLS LAST, id DESC
            """,
            (int(buyer_id),),
        )
        return [int(r["id"]) for r in (cur.fetchall() or [])]
    finally:
        con.close()

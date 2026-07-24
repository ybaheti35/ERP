"""
invoice_supplier_match.py
=========================
Match incoming invoice supplier text to canonical IMS Party Names and
validate against matched PO supplier.

Matching only references existing inventory_dropdown_values (party_name).
Never creates or inserts IMS party / supplier master records.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Optional

import po_db
import po_fulfillment
import psycopg
from psycopg.rows import dict_row

STATUS_MATCHED = "matched"
STATUS_UNMATCHED = "unmatched"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_PO_MISMATCH = "po_supplier_mismatch"

VALID_SUPPLIER_STATUSES = frozenset(
    {STATUS_MATCHED, STATUS_UNMATCHED, STATUS_AMBIGUOUS, STATUS_PO_MISMATCH}
)

# Near-match: winner must beat runner-up by this margin (score points).
_NEAR_MATCH_MARGIN = 8.0
_NEAR_MATCH_MIN_SCORE = 55.0

_YEAR_PAREN_RE = re.compile(
    r"\(\s*(?:fy\s*)?\d{2,4}(?:\s*[-–/]\s*\d{2,4})?\s*\)",
    re.IGNORECASE,
)
_OTHER_PAREN_RE = re.compile(r"\([^)]{0,24}\)")
_ROMAN_TO_INT = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
}
# Token expansions applied during legal/core normalisation only.
_TOKEN_EXPAND = {
    "pvt": "private",
    "ltd": "limited",
    "indus": "industries",
    "mfg": "manufacturing",
    "mfr": "manufacturer",
    "co": "company",
    "corp": "corporation",
    "intl": "international",
}
# Trailing legal phrases collapsed after expansion (longest first).
_LEGAL_SUFFIXES = (
    " private limited",
    " private ltd",
    " pvt ltd",
    " pvt limited",
    " limited",
    " ltd",
    " llc",
    " inc",
    " incorporated",
    " company",
    " corp",
    " corporation",
    " co",
)


def _get_conn():
    import tenancy

    return tenancy.get_conn()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_year_parens(text: str) -> str:
    return _YEAR_PAREN_RE.sub(" ", text or "")


def _strip_all_parens(text: str) -> tuple[str, list[str]]:
    """Remove parentheticals; return cleaned text and lowercased paren bodies."""
    found: list[str] = []

    def _keep(m: re.Match) -> str:
        body = (m.group(0)[1:-1] or "").strip().lower()
        if body:
            found.append(body)
        return " "

    cleaned = _OTHER_PAREN_RE.sub(_keep, text or "")
    return cleaned, found


def _normalize_unit_markers(text: str) -> str:
    """UNIT-I / UNIT I / UNIT-1 / UNIT1 → unit 1."""

    def _repl(m: re.Match) -> str:
        raw = (m.group(1) or "").lower()
        num = _ROMAN_TO_INT.get(raw, raw)
        if num.isdigit():
            return f"unit {num}"
        return f"unit {raw}"

    return re.sub(
        r"\bunit[\s\-]*([ivxlcdm]+|\d+)\b",
        _repl,
        text,
        flags=re.IGNORECASE,
    )


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def normalize_basic(name: Optional[str]) -> str:
    """
    Basic normalisation: case, spaces, punctuation/hyphens, year brackets,
    UNIT-I ↔ UNIT 1 style markers. Does not expand legal abbreviations.
    """
    if not name:
        return ""
    t = str(name).strip().lower()
    t = _strip_year_parens(t)
    t, _ = _strip_all_parens(t)
    t = _normalize_unit_markers(t)
    t = re.sub(r"[.,;:/\\|_+]+", " ", t)
    t = re.sub(r"[-–—]+", " ", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return _collapse_spaces(t)


def normalize_legal(name: Optional[str]) -> str:
    """
    Legal/formatting normalisation on top of basic:
    expand PVT/LTD/INDUS. style tokens, then strip trailing legal suffixes.
    """
    t = normalize_basic(name)
    if not t:
        return ""
    parts = []
    for tok in t.split(" "):
        if not tok:
            continue
        parts.append(_TOKEN_EXPAND.get(tok, tok))
    t = _collapse_spaces(" ".join(parts))
    changed = True
    while changed:
        changed = False
        for suf in _LEGAL_SUFFIXES:
            if t.endswith(suf):
                t = t[: -len(suf)].strip()
                changed = True
    return _collapse_spaces(t)


def normalize_supplier_name(name: Optional[str]) -> str:
    """
    Canonical comparison key used across invoice / PO supplier checks.
    Equivalent to legal/formatting normalisation.
    """
    return normalize_legal(name)


def _tokens(norm: str) -> list[str]:
    return [t for t in (norm or "").split(" ") if t]


def _paren_penalty(raw_name: Optional[str], party_value: Optional[str]) -> float:
    """Penalise location/branch tags present only on the IMS party."""
    raw_body = _strip_year_parens(str(raw_name or ""))
    party_body = _strip_year_parens(str(party_value or ""))
    _, raw_parens = _strip_all_parens(raw_body)
    _, party_parens = _strip_all_parens(party_body)
    raw_set = set(raw_parens)
    extra = [p for p in party_parens if p not in raw_set]
    # Short codes like dl/ho are location tags — heavier penalty.
    score = 0.0
    for p in extra:
        if re.fullmatch(r"[a-z]{1,4}", p) or "/" in p:
            score += 18.0
        else:
            score += 8.0
    return score


def _surface_ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def score_party_candidate(raw_name: Optional[str], party_value: Optional[str]) -> float:
    """
    Higher is better. Used to break ties among candidates that share a core
    normalised form. Prefers complete expanded names over branch tags.
    """
    raw = str(raw_name or "").strip()
    cand = str(party_value or "").strip()
    if not raw or not cand:
        return -1.0

    if raw == cand:
        return 1000.0
    if raw.lower() == cand.lower():
        return 900.0

    basic_raw = normalize_basic(raw)
    basic_cand = normalize_basic(cand)
    legal_raw = normalize_legal(raw)
    legal_cand = normalize_legal(cand)

    score = 0.0
    if basic_raw and basic_raw == basic_cand:
        score += 200.0
    if legal_raw and legal_raw == legal_cand:
        score += 120.0

    score += 100.0 * _surface_ratio(basic_raw, basic_cand)
    score += 80.0 * _surface_ratio(legal_raw, legal_cand)
    score += 40.0 * _surface_ratio(raw.lower(), cand.lower())

    # Prefer similar completeness; penalise extra branch/legal tokens on the party.
    score -= abs(len(basic_raw) - len(basic_cand)) * 0.6
    score -= _paren_penalty(raw, cand)

    raw_toks = set(_tokens(legal_raw))
    cand_toks = set(_tokens(legal_cand))
    if raw_toks and cand_toks:
        extra = cand_toks - raw_toks
        missing = raw_toks - cand_toks
        score -= 6.0 * len(extra)
        score -= 4.0 * len(missing)

    basic_raw_toks = set(_tokens(basic_raw))
    basic_cand_toks = set(_tokens(basic_cand))
    if basic_raw_toks and basic_cand_toks:
        score -= 12.0 * len(basic_cand_toks - basic_raw_toks)
        score -= 8.0 * len(basic_raw_toks - basic_cand_toks)

    return score


def _unique_by_id(rows: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for r in rows:
        rid = r.get("id")
        if rid in seen:
            continue
        seen.add(rid)
        out.append(r)
    return out


def _pick_scored_winner(
    raw_name: Optional[str], candidates: list[dict]
) -> tuple[Optional[dict], str]:
    """
    Among candidates, pick a clearly best score. Returns (party_row_or_None, status).
    status is matched / ambiguous / unmatched.
    """
    cands = _unique_by_id(candidates)
    if not cands:
        return None, STATUS_UNMATCHED
    if len(cands) == 1:
        return cands[0], STATUS_MATCHED

    basic_raw = normalize_basic(raw_name)
    basic_exact = [
        c for c in cands if basic_raw and normalize_basic(c.get("value")) == basic_raw
    ]
    if len(basic_exact) == 1:
        return basic_exact[0], STATUS_MATCHED
    if len(basic_exact) > 1:
        cands = basic_exact

    casefold_raw = str(raw_name or "").strip().lower()
    case_exact = [
        c for c in cands if str(c.get("value") or "").strip().lower() == casefold_raw
    ]
    if len(case_exact) == 1:
        return case_exact[0], STATUS_MATCHED
    if len(case_exact) > 1:
        cands = case_exact

    ranked = sorted(
        ((score_party_candidate(raw_name, c.get("value")), c) for c in cands),
        key=lambda x: x[0],
        reverse=True,
    )
    best_score, best = ranked[0]
    second_score = ranked[1][0]
    best_basic_eq = bool(
        basic_raw and normalize_basic(best.get("value")) == basic_raw
    )
    # Without a basic-form equality, require a clearer separation so we do not
    # invent a preference between equally plausible legal variants.
    margin_needed = _NEAR_MATCH_MARGIN if best_basic_eq else 25.0
    min_score = _NEAR_MATCH_MIN_SCORE if best_basic_eq else 350.0
    if best_score < min_score:
        return None, STATUS_AMBIGUOUS
    if best_score - second_score < margin_needed:
        return None, STATUS_AMBIGUOUS
    return best, STATUS_MATCHED


def match_supplier_to_party_names(raw_name: Optional[str], parties: list[dict]):
    """
    Match raw invoice supplier text to an existing IMS party_name row.

    Priority:
      1. Exact raw-name match
      2. Exact match after basic normalisation
      3. Exact match after legal/formatting normalisation
      4. Safe unique near-match (token/core equal + clear score winner)

    Returns (party_name_id, status, reason). Never creates parties.
    """
    raw = str(raw_name or "").strip()
    if not raw:
        return None, STATUS_UNMATCHED, "No Party Name match found"

    party_list = [p for p in (parties or []) if p.get("value") and p.get("id") is not None]
    if not party_list:
        return None, STATUS_UNMATCHED, "No Party Name match found"

    # 1) Exact raw (trimmed) match
    exact = [p for p in party_list if str(p.get("value") or "").strip() == raw]
    if exact:
        winner, st = _pick_scored_winner(raw, exact)
        if st == STATUS_MATCHED and winner:
            return int(winner["id"]), STATUS_MATCHED, None
        return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"

    # 2) Basic normalisation
    basic_raw = normalize_basic(raw)
    if basic_raw:
        basic_hits = [
            p for p in party_list if normalize_basic(p.get("value")) == basic_raw
        ]
        if basic_hits:
            winner, st = _pick_scored_winner(raw, basic_hits)
            if st == STATUS_MATCHED and winner:
                return int(winner["id"]), STATUS_MATCHED, None
            return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"

    # 3) Legal / formatting normalisation
    legal_raw = normalize_legal(raw)
    if legal_raw:
        legal_hits = [
            p for p in party_list if normalize_legal(p.get("value")) == legal_raw
        ]
        if legal_hits:
            winner, st = _pick_scored_winner(raw, legal_hits)
            if st == STATUS_MATCHED and winner:
                return int(winner["id"]), STATUS_MATCHED, None
            return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"

    # 4) Safe unique near-match: same legal token set, or strong near-containment
    raw_toks = set(_tokens(legal_raw))
    if not raw_toks:
        return None, STATUS_UNMATCHED, "No Party Name match found"

    near_pool: list[dict] = []
    for p in party_list:
        cand_legal = normalize_legal(p.get("value"))
        cand_toks = set(_tokens(cand_legal))
        if not cand_toks:
            continue
        if cand_toks == raw_toks:
            near_pool.append(p)
            continue
        # Conservative containment only when sets differ by at most one token.
        if cand_toks <= raw_toks and len(raw_toks) - len(cand_toks) <= 1 and len(cand_toks) >= 2:
            near_pool.append(p)
            continue
        if raw_toks <= cand_toks and len(cand_toks) - len(raw_toks) <= 1 and len(raw_toks) >= 2:
            near_pool.append(p)

    near_pool = _unique_by_id(near_pool)
    if not near_pool:
        return None, STATUS_UNMATCHED, "No Party Name match found"

    winner, st = _pick_scored_winner(raw, near_pool)
    if st == STATUS_MATCHED and winner:
        if score_party_candidate(raw, winner.get("value")) < _NEAR_MATCH_MIN_SCORE:
            return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"
        return int(winner["id"]), STATUS_MATCHED, None
    if st == STATUS_AMBIGUOUS:
        return None, STATUS_AMBIGUOUS, "Multiple possible Party Name matches"
    return None, STATUS_UNMATCHED, "No Party Name match found"


def _load_party_names(cur) -> list[dict]:
    run_id = po_db._current_dropdown_run_id(cur)
    cur.execute(
        """
        SELECT DISTINCT ON (value) id, value
        FROM inventory_dropdown_values WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND dropdown_type = 'party_name'
          AND (import_run_id IS NULL OR import_run_id = %s)
        ORDER BY value, id
        """,
        (run_id,),
    )
    return cur.fetchall()


def _party_name_by_id(cur, party_id: Optional[int]) -> Optional[str]:
    if not party_id:
        return None
    cur.execute(
        """
        SELECT value FROM inventory_dropdown_values
        WHERE id = %s AND dropdown_type = 'party_name'
        LIMIT 1
        """,
        (party_id,),
    )
    row = cur.fetchone()
    return row["value"] if row else None


def _validate_against_po(
    invoice_raw: Optional[str],
    invoice_party_id: Optional[int],
    po_info: Optional[dict],
) -> tuple[Optional[int], str, Optional[str]]:
    """
    Compare invoice supplier to matched PO supplier.
    Returns (final_party_id, status, reason).
    """
    if not po_info or not po_info.get("matched_po_id"):
        if invoice_party_id:
            return invoice_party_id, STATUS_MATCHED, None
        return None, STATUS_UNMATCHED, "No Party Name match found"

    po_party_id = po_info.get("supplier_party_name_id")
    po_party_name = po_info.get("supplier_name")

    if not invoice_party_id:
        return (
            None,
            STATUS_PO_MISMATCH,
            "Invoice has no verified Party Name match and PO supplier differs",
        )

    if po_party_id and int(invoice_party_id) != int(po_party_id):
        return (
            invoice_party_id,
            STATUS_PO_MISMATCH,
            "Invoice supplier differs from PO supplier",
        )

    raw_norm = normalize_supplier_name(invoice_raw)
    po_norm = normalize_supplier_name(po_party_name)
    inv_party_name = po_info.get("_invoice_party_name")
    inv_norm = normalize_supplier_name(inv_party_name)

    if po_norm and raw_norm and raw_norm != po_norm and inv_norm != po_norm:
        if int(invoice_party_id) == int(po_party_id):
            return invoice_party_id, STATUS_MATCHED, None

    if po_party_id and int(invoice_party_id) == int(po_party_id):
        return invoice_party_id, STATUS_MATCHED, None

    return (
        invoice_party_id,
        STATUS_PO_MISMATCH,
        "Invoice supplier differs from PO supplier",
    )


def rematch_unlinked_invoices(max_n: int = 300) -> int:
    """
    For invoices with no canonical party ID, run improved auto-match against
    existing IMS parties only. Returns how many invoices were processed.
    """
    import invoice_db

    invoice_db.migrate_invoice_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id
            FROM invoice_headers WHERE company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT AND supplier_party_name_id IS NULL
            ORDER BY id DESC
            LIMIT %s
            """,
            (max_n,),
        )
        ids = [int(r["id"]) for r in cur.fetchall()]
    finally:
        con.close()

    for inv_id in ids:
        try:
            sync_invoice_supplier_match(inv_id)
        except Exception as exc:
            print(f"[invoice_supplier_match] rematch failed id={inv_id}: {exc}", flush=True)
    return len(ids)


def sync_invoice_supplier_match(invoice_id: int, *, manual_party_id: Optional[int] = None) -> dict:
    """
    Recompute invoice supplier match fields and persist on invoice_headers.
    manual_party_id: user-selected existing Party Name id (overrides auto-match).
    Never inserts a new IMS party.
    """
    import invoice_db

    invoice_db.migrate_invoice_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT id, supplier_name, supplier_party_name_id, our_po_number
            FROM invoice_headers WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            """,
            (invoice_id,),
        )
        inv = cur.fetchone()
        if not inv:
            return {}

        parties = _load_party_names(cur)
        po_info = po_fulfillment.get_invoice_matched_po(invoice_id)
        if po_info:
            po_info = dict(po_info)

        if manual_party_id is not None:
            party_id = int(manual_party_id)
            pname = _party_name_by_id(cur, party_id)
            if not pname:
                raise ValueError(f"Party Name id {party_id} not found")
            po_info = po_info or {}
            po_info["_invoice_party_name"] = pname
            party_id, status, reason = _validate_against_po(
                inv["supplier_name"], party_id, po_info
            )
            if status == STATUS_MATCHED:
                reason = None
        else:
            auto_id, auto_status, auto_reason = match_supplier_to_party_names(
                inv["supplier_name"], parties
            )
            # Prefer confident auto-match; otherwise keep an existing canonical link
            # (manual verify must not be cleared on later pipeline syncs).
            existing_id = inv.get("supplier_party_name_id")
            try:
                existing_id = int(existing_id) if existing_id is not None else None
            except (TypeError, ValueError):
                existing_id = None
            if existing_id and not _party_name_by_id(cur, existing_id):
                existing_id = None

            party_id = auto_id if auto_id is not None else existing_id
            po_info = po_info or {}
            if party_id:
                po_info["_invoice_party_name"] = _party_name_by_id(cur, party_id)
            party_id, status, reason = _validate_against_po(
                inv["supplier_name"], party_id, po_info
            )
            if status == STATUS_UNMATCHED and auto_status == STATUS_AMBIGUOUS and not party_id:
                status = STATUS_AMBIGUOUS
                reason = auto_reason
            elif status == STATUS_UNMATCHED and not party_id:
                status = auto_status
                reason = auto_reason or reason
            elif status == STATUS_MATCHED:
                reason = None

        now = _now_iso()
        cur.execute(
            """
            UPDATE invoice_headers SET
                supplier_party_name_id = %s,
                supplier_match_status = %s,
                supplier_match_reason = %s,
                supplier_match_updated_at = %s
            WHERE id = %s AND company_id = NULLIF(current_setting($$app.company_id$$, true), $$$$)::BIGINT
            """,
            (party_id, status, reason, now, invoice_id),
        )
        con.commit()

        canonical = _party_name_by_id(cur, party_id) if party_id else None
        result = {
            "invoice_id": invoice_id,
            "supplier_name": inv["supplier_name"],
            "supplier_party_name_id": party_id,
            "supplier_party_name": canonical,
            "supplier_match_status": status,
            "supplier_match_reason": reason,
            "matched_po_id": (po_info or {}).get("matched_po_id"),
            "po_party_name_id": (po_info or {}).get("supplier_party_name_id"),
            "po_party_name": (po_info or {}).get("supplier_name"),
        }
        print(f"[invoice_supplier_match] invoice_id={invoice_id} status={status!r}")
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def compute_effective_party(invoice: dict, po_info: Optional[dict] = None) -> dict:
    """
    Effective canonical supplier for IMS In suggestions.
    Priority: verified match consistent with PO when PO exists; else verified invoice match.
    """
    status = invoice.get("supplier_match_status")
    party_id = invoice.get("supplier_party_name_id")
    party_name = invoice.get("supplier_party_name")

    if not party_name and party_id:
        con = _get_conn()
        cur = con.cursor()
        try:
            party_name = _party_name_by_id(cur, party_id)
        finally:
            con.close()

    if po_info is None:
        po_info = po_fulfillment.get_invoice_matched_po(invoice.get("id"))

    po_party_id = (po_info or {}).get("supplier_party_name_id")
    po_party_name = (po_info or {}).get("supplier_name")
    matched_po_id = (po_info or {}).get("matched_po_id")

    inv_raw = invoice.get("supplier_name")
    inv_party_id = party_id

    effective_id = None
    effective_name = None
    party_status = status or STATUS_UNMATCHED
    party_reason = invoice.get("supplier_match_reason")

    if status == STATUS_MATCHED and inv_party_id and party_name:
        if matched_po_id:
            if po_party_id and int(inv_party_id) == int(po_party_id):
                effective_id = inv_party_id
                effective_name = party_name
                party_status = STATUS_MATCHED
                party_reason = None
            else:
                party_status = STATUS_PO_MISMATCH
                party_reason = party_reason or "Invoice supplier differs from PO supplier"
        else:
            effective_id = inv_party_id
            effective_name = party_name
            party_status = STATUS_MATCHED
            party_reason = None
    elif matched_po_id and not inv_party_id:
        party_status = STATUS_PO_MISMATCH
        party_reason = party_reason or (
            "Invoice has no verified Party Name match and PO supplier differs"
        )
    elif status in (STATUS_UNMATCHED, STATUS_AMBIGUOUS):
        party_status = status
        party_reason = party_reason or "No Party Name match found"

    return {
        "invoice_supplier_raw": inv_raw,
        "invoice_party_name_id": inv_party_id,
        "invoice_party_name": party_name,
        "po_party_name_id": po_party_id,
        "po_party_name": po_party_name,
        "matched_po_id": matched_po_id,
        "effective_party_name_id": effective_id,
        "effective_party_name": effective_name,
        "party_match_status": party_status,
        "party_match_reason": party_reason,
        "supplier_verified": bool(
            effective_id and party_status == STATUS_MATCHED
        ),
    }

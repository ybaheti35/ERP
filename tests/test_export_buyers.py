#!/usr/bin/env python3
"""
Buyer Master logic tests.

    python3 tests/test_export_buyers.py

Covers the parts that carry real risk — name normalisation, duplicate
prevention, blank-only enrichment and conflict flagging — against a small
in-memory stand-in for the psycopg cursor, so no database is needed.

The SQL these paths issue is deliberately narrow: SELECT * FROM export_buyers,
UPDATE export_buyers SET ..., and INSERT ... RETURNING id. The fake understands
exactly those three and refuses anything else, so a future change that widens
the query set fails loudly here rather than silently passing.
"""

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

import export_buyers as eb  # noqa: E402
import tenancy  # noqa: E402

# Inserts stamp company_id from the request tenant rather than relying on the
# database trigger, so these tests need a tenant bound even though they never
# open a connection.
tenancy.set_request_company_id(1)


class FakeCursor:
    """Understands only the statements the buyer-matching paths actually run."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self._next_id = max([r["id"] for r in self.rows], default=0) + 1
        self._result = []
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        flat = " ".join(sql.split())
        params = list(params or [])

        if flat.startswith("SELECT * FROM export_buyers"):
            self._result = [dict(r) for r in self.rows]
            return

        if flat.startswith("UPDATE export_buyers SET"):
            fields = re.findall(r"(\w+) = %s", flat)
            fields = [f for f in fields if f != "updated_at"]
            buyer_id = params[-1]
            values = params[: len(fields)]
            for row in self.rows:
                if row["id"] == buyer_id:
                    row.update(dict(zip(fields, values)))
            self._result = []
            return

        if flat.startswith("INSERT INTO export_buyers"):
            cols = re.search(r"INSERT INTO export_buyers \((.*?)\)", flat).group(1)
            names = [c.strip() for c in cols.split(",")]
            # Values are positional; the statement mixes placeholders with a
            # literal TRUE, so zip() stops at the supplied params. Every field
            # these tests assert on sits in the leading placeholder block.
            row = {"id": self._next_id, "is_active": True}
            for name, value in zip(names, params):
                row[name] = value
            self.rows.append(row)
            self._result = [{"id": self._next_id}]
            self._next_id += 1
            return

        raise AssertionError(f"FakeCursor got an unexpected statement:\n{flat[:160]}")

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None


def buyer(**kw):
    row = {f: None for f in eb.BUYER_FIELDS}
    row.update({"id": kw.pop("id", 1), "is_active": True})
    row.update(kw)
    row["name_key"] = eb.normalize_name(row.get("buyer_name"))
    return row


def pi(**kw):
    base = {
        "id": 1, "buyer_raw_name": None, "buyer_raw_address": None,
        "buyer_country_raw": None, "buyer_phone_raw": None,
        "buyer_email_raw": None, "buyer_tax_no_raw": None, "buyer_website_raw": None,
    }
    base.update(kw)
    return base


PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'ok  ' if cond else 'FAIL'} {name}{('  — ' + detail) if detail and not cond else ''}")


# ── 1 · duplicate prevention ────────────────────────────────────────────────
print("\nDuplicate prevention")

cur = FakeCursor([buyer(id=1, buyer_name="CARLOS A. MAZZIERI Y CIA. S.A.", country="Argentina")])
for variant in (
    "CARLOS A. MAZZIERI Y CIA. S.A.",
    "carlos a mazzieri y cia s.a.",
    "  CARLOS   A.  MAZZIERI  Y  CIA.  SA  ",
    "Carlos A Mazzieri Y Cia",
):
    found, _ = eb.find_match(cur, {"buyer_name": variant})
    check(f"reuses buyer for {variant!r}", found is not None and found["id"] == 1)

cur = FakeCursor([buyer(id=1, buyer_name="Acme Polymers Pvt Ltd")])
for variant in ("ACME POLYMERS PRIVATE LIMITED", "acme polymers, ltd.", "Acme Polymers"):
    found, _ = eb.find_match(cur, {"buyer_name": variant})
    check(f"reuses buyer for {variant!r}", found is not None)

found, _ = eb.find_match(cur, {"buyer_name": "Acme Polymers LLC"})
check("LTD and LLC stay distinct companies", found is None)

found, _ = eb.find_match(cur, {"buyer_name": "Acme Plastics Pvt Ltd"})
check("a genuinely different name does not match", found is None)

# ── 2 · identifier matching beats a differently-spelled name ────────────────
print("\nIdentifier matching")

cur = FakeCursor([buyer(id=4, buyer_name="Gulf Plastic Industries",
                        primary_email="orders@gulfplastic.example",
                        buyer_code="GPI-01", tax_reg_no="TX-99", iec_number="IEC-77")])
for field, value in (
    ("primary_email", "Orders@GulfPlastic.Example"),
    ("buyer_code", "gpi-01"),
    ("tax_reg_no", "TX 99"),
    ("iec_number", "IEC77"),
):
    found, reason = eb.find_match(cur, {"buyer_name": "Totally Different Name", field: value})
    check(f"{field} match wins over the name", found is not None and reason == field)

# ── 3 · a differing country flags rather than duplicates ────────────────────
print("\nCountry handling")

cur = FakeCursor([buyer(id=5, buyer_name="Delta Trading", country="Kenya")])
found, _ = eb.find_match(cur, {"buyer_name": "Delta Trading", "country": None})
check("blank country still matches", found is not None)
found, _ = eb.find_match(cur, {"buyer_name": "DELTA TRADING", "country": "kenya"})
check("same country matches case-insensitively", found is not None)

# A country that disagrees must not produce a second record — the unique index
# forbids it. It links and raises a review flag instead.
res = eb.match_or_create_from_pi(
    cur, pi(id=30, buyer_raw_name="Delta Trading", buyer_country_raw="Nigeria"), None)
check("a differing country links rather than duplicating",
      res["action"] == "linked" and res["buyer_id"] == 5)
check("the differing country is flagged for review",
      res["status"] == "review"
      and any(c["field"] == "country" for c in res["conflicts"]))
check("the master country is not overwritten", cur.rows[0]["country"] == "Kenya")

# ── 4 · auto-create from a PI, then never a second time ─────────────────────
print("\nAuto create and re-link")

cur = FakeCursor([])
first = eb.match_or_create_from_pi(
    cur,
    pi(id=11, buyer_raw_name="CARLOS A. MAZZIERI Y CIA. S.A.",
       buyer_raw_address="Av. Siempre Viva 123, Buenos Aires",
       buyer_country_raw="Argentina"),
    {"user_id": 1, "username": "tester"},
)
check("first PI creates the buyer", first["action"] == "created" and first["status"] == "linked")
check("only stable fields are stored",
      cur.rows[0]["billing_address"] == "Av. Siempre Viva 123, Buenos Aires"
      and cur.rows[0]["country"] == "Argentina")

second = eb.match_or_create_from_pi(
    cur, pi(id=12, buyer_raw_name="Carlos A Mazzieri y Cia SA"), None
)
check("a second PI links instead of duplicating",
      second["action"] == "linked" and second["buyer_id"] == first["buyer_id"])
check("exactly one buyer exists", len(cur.rows) == 1, f"got {len(cur.rows)}")

# ── 5 · blank fields fill, confirmed fields never overwrite ─────────────────
print("\nEnrichment rules")

third = eb.match_or_create_from_pi(
    cur,
    pi(id=13, buyer_raw_name="CARLOS A. MAZZIERI Y CIA. S.A.",
       buyer_email_raw="compras@mazzieri.example",
       buyer_phone_raw="+54 11 5555 0000"),
    None,
)
check("blank master fields are filled from a later PI",
      cur.rows[0]["primary_email"] == "compras@mazzieri.example"
      and cur.rows[0]["contact_number"] == "+54 11 5555 0000")
check("filling blanks does not raise a review flag",
      third["status"] == "linked" and not third["conflicts"])

fourth = eb.match_or_create_from_pi(
    cur,
    pi(id=14, buyer_raw_name="CARLOS A. MAZZIERI Y CIA. S.A.",
       buyer_email_raw="newaddress@mazzieri.example",
       buyer_country_raw="Argentina"),
    None,
)
check("a differing confirmed value is not overwritten",
      cur.rows[0]["primary_email"] == "compras@mazzieri.example")
check("the difference is flagged for review",
      fourth["status"] == "review"
      and any(c["field"] == "primary_email" for c in fourth["conflicts"]))
check("an unchanged value is not flagged",
      not any(c["field"] == "country" for c in fourth["conflicts"]))

# ── 6 · nothing invented, nothing order-specific ────────────────────────────
print("\nNo invention, no order data")

cur2 = FakeCursor([])
res = eb.match_or_create_from_pi(cur2, pi(id=20, buyer_raw_name="Sparse Buyer Ltd"), None)
row = cur2.rows[0]
blank = [f for f in eb.BUYER_FIELDS if f != "buyer_name" and row.get(f)]
check("absent details stay null", not blank, f"unexpectedly populated: {blank}")

candidate = eb.candidate_from_pi(pi(buyer_raw_name="X"))
order_specific = {"port", "port_of_loading", "port_of_discharge", "pi_no", "po", "invoice",
                  "product", "quantity", "rate", "currency", "delivery_terms",
                  "payment_terms", "etd", "eta", "container"}
check("no order-specific field can reach a buyer record",
      not (set(candidate) & order_specific) and not (set(eb.BUYER_FIELDS) & order_specific))

skipped = eb.match_or_create_from_pi(FakeCursor([]), pi(id=21, buyer_raw_name=None), None)
check("a PI with no buyer name creates nothing",
      skipped["action"] == "skipped" and skipped["buyer_id"] is None)

# ── 7 · manual entry validation ─────────────────────────────────────────────
print("\nManual entry validation")

for bad, why in (
    ({"buyer_name": ""}, "empty name"),
    ({"buyer_name": "   "}, "whitespace-only name"),
    ({"buyer_name": "..."}, "punctuation-only name"),
    ({"buyer_name": "Acme", "primary_email": "not-an-email"}, "bad email"),
    ({"buyer_name": "Acme", "website": "http://"}, "bad website"),
):
    try:
        eb._validate(bad)
        check(f"rejects {why}", False)
    except ValueError:
        check(f"rejects {why}", True)

good = eb._validate({"buyer_name": "  Acme   Polymers  Pvt.  Ltd. ",
                     "primary_email": " orders@acme.example ", "country": " India "})
check("valid input is trimmed and space-collapsed",
      good["buyer_name"] == "Acme Polymers Pvt. Ltd."
      and good["primary_email"] == "orders@acme.example"
      and good["country"] == "India")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)

"""
seed_demo_extras.py
===================
Fill the modules seed_demo_tenant.py never reached.

That seeder covers IMS, purchase orders, invoices, production and pallets. Nine
other pages the demo owner can open — Exports, Advance Licences, Electricity,
the four Accounts sheets, Insurance, both CRM sheets, PI Upload, Create PI and
Tasks — had no demo rows at all, so a reviewer clicking through hit a run of
empty tables and could not tell a working module from a broken one.

DESIGN NOTES

* Every section is wrapped in its own savepoint. These tables belong to nine
  independent modules with nine independent migrations; one that has not been
  applied on a given database must cost that section only, not the eight after
  it. Same reasoning as tasks.sync_system_tasks().
* Idempotent by count, not by ON CONFLICT. Most of these tables have no natural
  unique key to conflict on, so each section simply does nothing if the tenant
  already has rows there. Re-running the seeder is therefore safe, and
  `--reset` remains the way to rebuild from scratch.
* Everything is stamped with the demo company_id explicitly rather than relying
  on the insert trigger, so a row can never land untenanted and become
  invisible — the failure mode tenancy.ensure_table_isolation() warns about.
* Figures are deterministic (no randomness) so two runs of the demo show the
  same numbers and a screenshot stays true.

Nothing here touches any tenant but the demo one. Every INSERT names
company_id = demo_id, and the caller sets the request tenant besides.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

# Buyers, parties and grades used across the sections below. Invented, but
# shaped like the real thing so the demo reads as a working business rather
# than as "Test 1, Test 2".
BUYERS = (
    ("Almara Polimeros SA", "Spain", "EUR"),
    ("Northbridge Plastics Ltd", "United Kingdom", "USD"),
    ("Kaisen Trading Co", "Japan", "USD"),
    ("Verde Embalagens Ltda", "Brazil", "USD"),
)
GRADES = (
    ("YCD-WH-4400", "White Masterbatch 44%"),
    ("YCD-BK-2200", "Black Masterbatch 22%"),
    ("YCD-BL-1150", "Blue Masterbatch 11.5%"),
    ("YCD-RD-0980", "Red Masterbatch 9.8%"),
)


def _has_rows(cur, table: str, company_id: int) -> bool:
    cur.execute(f"SELECT 1 FROM {table} WHERE company_id = %s LIMIT 1", (company_id,))
    return cur.fetchone() is not None


def _section(cur, name: str, fn: Callable[[], int], report: dict) -> None:
    """
    Run one module's seed inside a savepoint.

    A module whose migration has not run on this database is skipped with a
    note rather than taking the whole seed down with it.
    """
    cur.execute(f"SAVEPOINT seed_{name}")
    try:
        count = fn()
        cur.execute(f"RELEASE SAVEPOINT seed_{name}")
        report[name] = count
        print(f"[seed_extras] {name}: {count}", flush=True)
    except Exception as exc:
        cur.execute(f"ROLLBACK TO SAVEPOINT seed_{name}")
        report[name] = f"skipped ({str(exc)[:80]})"
        print(f"[seed_extras] {name} skipped: {str(exc)[:140]}", flush=True)


def _insert(cur, table: str, rows: list[dict], company_id: int) -> int:
    if not rows:
        return 0
    n = 0
    for row in rows:
        payload = dict(row)
        payload["company_id"] = company_id
        cols = ", ".join(payload)
        marks = ", ".join(["%s"] * len(payload))
        cur.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(payload.values()))
        n += cur.rowcount or 0
    return n


# ── Sections ──────────────────────────────────────────────────────────────

def _exports(cur, demo_id: int, today: date) -> int:
    if _has_rows(cur, "export_entries", demo_id):
        return 0
    rows = []
    for i, (buyer, country, ccy) in enumerate(BUYERS):
        code, desc = GRADES[i % len(GRADES)]
        order = 18000 + i * 4000
        # A mix of fully shipped, part shipped and untouched, so the pending
        # column on the Exports sheet actually has something to show.
        dispatched = (order, order // 2, 0, order // 4)[i % 4]
        shipped = date(today.year, today.month, 1) - timedelta(days=20 - i * 4)
        rows.append({
            "party": buyer,
            "pi": f"YCD/PI/26-27/{101 + i}",
            "pi_date": (shipped - timedelta(days=25)).strftime("%d/%m/%Y"),
            "po": f"PO-{buyer.split()[0].upper()}-{2600 + i}",
            "invoice": f"YCD/EXP/26-27/{41 + i}",
            "inv_date": shipped.strftime("%d/%m/%Y"),
            "sea_port": ("Barcelona", "Felixstowe", "Yokohama", "Santos")[i],
            "unit": "Unit II",
            "product": code,
            "description": desc,
            "order_qty": order,
            "dispatch_qty": dispatched,
            "pending_qty": order - dispatched,
            "rate": (2.15, 1.86, 2.42, 1.99)[i],
            "currency": ccy,
            "bl_number": f"MAEU{74100000 + i * 137}",
            "etd": shipped.strftime("%d/%m/%Y"),
            "eta": (shipped + timedelta(days=24 + i)).strftime("%d/%m/%Y"),
            "container": f"MSKU{6620000 + i * 91}",
            "sea_freight": 1850 + i * 120,
            "ihc": 320, "thc": 410,
        })
    return _insert(cur, "export_entries", rows, demo_id)


def _licences(cur, demo_id: int, today: date) -> int:
    if _has_rows(cur, "advance_licenses", demo_id):
        return 0
    rows = []
    for i in range(3):
        issued = today - timedelta(days=200 - i * 60)
        rows.append({
            "license_no": f"0310{92450 + i}",
            "date_of_issue": issued,
            "validity": issued + timedelta(days=548),
            "commodity_import": ["Titanium Dioxide", "LLDPE Granules"],
            "commodity_export": ["White Masterbatch", "Colour Masterbatch"],
            "hsn": "32041790",
            "qty_import": 120000 + i * 25000,
            "qty_export": 150000 + i * 30000,
            "qty_unit": "KG",
            "remarks": ("Live", "Live", "Nearing expiry")[i],
            "created_by_username": "YC",
        })
    return _insert(cur, "advance_licenses", rows, demo_id)


def _electricity(cur, demo_id: int, today: date) -> int:
    if _has_rows(cur, "electricity_daily_readings", demo_id):
        return 0
    rows = []
    # 60 days of meter readings. Cumulative, because the page derives per-day
    # consumption from the difference between consecutive rows — flat numbers
    # would render an empty chart.
    rseb, s1, s2 = 418_400.0, 96_200.0, 71_800.0
    for back in range(59, -1, -1):
        d = today - timedelta(days=back)
        weekend = d.weekday() >= 5
        rseb += 610 if weekend else 1_240 + (d.day % 7) * 45
        s1 += 180 if weekend else 305 + (d.day % 5) * 12
        s2 += 140 if weekend else 245 + (d.day % 4) * 9
        rows.append({
            "reading_date": d,
            "day_type": "HOLIDAY" if weekend else "NORMAL",
            "rseb_kwh": round(rseb, 2),
            "rseb_kvah": round(rseb * 1.03, 2),
            "rseb_pf": 0.97,
            "solar1_kwh": round(s1, 2),
            "solar1_kvah": round(s1 * 1.01, 2),
            "solar2_kwh": round(s2, 2),
            "solar2_kvah": round(s2 * 1.01, 2),
            "total_unit": round(rseb + s1 + s2, 2),
            "created_by_username": "YC",
        })
    return _insert(cur, "electricity_daily_readings", rows, demo_id)


def _accounts(cur, demo_id: int, today: date) -> int:
    n = 0
    if not _has_rows(cur, "accounts_inward_entries", demo_id):
        rows = []
        for i, (buyer, country, ccy) in enumerate(BUYERS):
            amt = 38_500 + i * 9_400
            fx = 86.40 if ccy == "USD" else 94.10
            rows.append({
                "received_in_bank": ("HDFC Bank — EEFC", "ICICI Bank — Current")[i % 2],
                "amount": amt,
                "currency": ccy,
                "fx_rate": fx,
                "amount_inr": round(amt * fx, 2),
                "country": country,
                "credit_account": "Export Realisation",
                "inward_ref_no": f"IRM/26-27/{3300 + i}",
                "created_by_username": "YC",
            })
        n += _insert(cur, "accounts_inward_entries", rows, demo_id)

    if not _has_rows(cur, "accounts_payment_due_dates", demo_id):
        rows = []
        # Deliberately a mix of done and outstanding, and one already overdue,
        # so the sheet shows all three states rather than a wall of green.
        plan = (
            ("GST GSTR-1 filing", 11, True),
            ("GST GSTR-3B payment", 20, True),
            ("TDS challan — 24Q", 7, True),
            ("PF / ESIC remittance", 15, False),
            ("Advance tax instalment", 45, False),
            ("Electricity duty return", -3, False),
        )
        for task, offset, done in plan:
            due = today + timedelta(days=offset)
            rows.append({
                "month_label": due.strftime("%B %Y"),
                "due_date": due,
                "task": task,
                "is_completed": done,
                "completed_date": (due - timedelta(days=2)) if done else None,
                "created_by_username": "YC",
            })
        n += _insert(cur, "accounts_payment_due_dates", rows, demo_id)

    if not _has_rows(cur, "accounts_forward_report", demo_id):
        rows = []
        for i in range(4):
            booked = today - timedelta(days=90 - i * 20)
            buy = 50_000 + i * 15_000
            used = (buy, buy * 0.5, 0, buy * 0.25)[i]
            rows.append({
                "status": ("Closed", "Open", "Open", "Open")[i],
                "contract_id": f"FWD/{26000 + i}",
                "contract": f"USD/INR {booked.strftime('%b')} Forward",
                "booking_date": booked,
                "name": "HDFC Bank Treasury",
                "currency": "USD",
                "buy_amount": buy,
                "rate": 86.1250 + i * 0.185,
                "option_date": booked + timedelta(days=60),
                "maturity_date": booked + timedelta(days=90),
                "underlying_exposure": buy,
                "used": used,
                "balance": buy - used,
                "deal_type": "Forward",
                "used_status": "Fully used" if used == buy else ("Unused" if not used else "Part used"),
                "created_by_username": "YC",
            })
        n += _insert(cur, "accounts_forward_report", rows, demo_id)
    return n


def _insurance(cur, demo_id: int, today: date) -> int:
    if _has_rows(cur, "insurance_policies", demo_id):
        return 0
    plan = (
        ("YC Demo Ltd — Unit I", "Standard Fire & Special Perils", "25,00,00,000", None, 340, 186_400),
        ("YC Demo Ltd — Unit II", "Burglary & Theft", "8,50,00,000", None, 512, 74_900),
        ("YC Demo Ltd", "Marine Open Cover", "12,00,00,000", None, 96, 129_500),
        ("YC Demo Ltd", "Group Mediclaim", "50,00,000", None, 214, 402_800),
        ("Plant Vehicle — Forklift", "Commercial Vehicle", "18,00,000", "GJ01 XX 4471", 61, 27_350),
    )
    rows = []
    for i, (name, kind, sum_assured, vehicle, days, premium) in enumerate(plan):
        rows.append({
            "name": name,
            "address": "Plot 44, Demo Industrial Estate, Vadodara 390010",
            "insurance_type": kind,
            "sum_assured": sum_assured,
            "vehicle_no": vehicle,
            "expiry_date": today + timedelta(days=days),
            "premium": premium,
            "current_ncb": 20 if vehicle else None,
            "company_name": ("New India Assurance", "ICICI Lombard", "TATA AIG",
                             "Star Health", "Bajaj Allianz")[i],
            "policy_no": f"DEMO/{4400 + i}/26-27",
            "created_by_username": "YC",
        })
    return _insert(cur, "insurance_policies", rows, demo_id)


def _crm(cur, demo_id: int, today: date) -> int:
    n = 0
    if not _has_rows(cur, "rai_approved_products", demo_id):
        rows = [{
            "product_code_rai": f"RAI-{7100 + i}",
            "product_detail": desc,
            "satyam_code": code,
            "remark": ("Approved", "Approved", "Approved — revised LDR", "Under review")[i],
            "formulation": f"Base LLDPE + pigment {(44, 22, 11.5, 9.8)[i]}%",
            "created_by_username": "YC",
        } for i, (code, desc) in enumerate(GRADES)]
        n += _insert(cur, "rai_approved_products", rows, demo_id)

    if not _has_rows(cur, "rai_product_development", demo_id):
        rows = []
        for i in range(4):
            rows.append({
                "entry_date": today - timedelta(days=45 - i * 12),
                "rai_cmr_no": f"CMR-{2600 + i}",
                "colour": ("Signal Red", "Ocean Blue", "Ivory", "Charcoal")[i],
                "application": ("Rigid containers", "Film", "Caps & closures", "Pipe")[i],
                "base_resin_required_mb": ("LLDPE", "LDPE", "HDPE", "PP")[i],
                "heat_stability_c": (260, 240, 280, 250)[i],
                "light_fastness": ("7", "6", "8", "7")[i],
                "fda": ("Yes", "Yes", "Yes", "No")[i],
                "sample_quantity_kg": (25, 10, 50, 15)[i],
                "polymer_to_be_used": ("LLDPE 118W", "LDPE 24FS040", "HDPE HD50MA180", "PP H110MA")[i],
                "matching_to_be_done": "Against buyer plaque",
                "ldr_percent": (2.5, 4.0, 1.5, 3.0)[i],
                "additional_remarks": ("Trial passed", "Awaiting buyer sign-off",
                                       "Trial passed", "Re-trial scheduled")[i],
                "created_by_username": "YC",
            })
        n += _insert(cur, "rai_product_development", rows, demo_id)
    return n


def _tasks(cur, demo_id: int, today: date, staff: list[dict]) -> int:
    if _has_rows(cur, "tasks", demo_id):
        return 0
    if not staff:
        return 0
    owner = next((u for u in staff if u["role"] == "owner"), staff[0])
    plan = (
        ("Confirm Almara PI before Friday", "Buyer has asked for a revised lead time.",
         "open", "high", 3),
        ("Reconcile August export realisations", "Four inward remittances to match to invoices.",
         "in_progress", "normal", 6),
        ("Renew forklift insurance", "Policy expires within 60 days.",
         "open", "high", 12),
        ("Chase Northbridge balance quantity", "Half the order is still pending dispatch.",
         "in_progress", "normal", 8),
        ("File GSTR-3B", "Monthly return.", "done", "normal", -4),
        ("Review Q2 masterbatch trial results", "CMR-2601 awaiting buyer sign-off.",
         "open", "low", 20),
    )
    rows = []
    for i, (title, desc, status, priority, due_in) in enumerate(plan):
        who = staff[i % len(staff)]
        rows.append({
            "title": title,
            "description": desc,
            "assignee_user_id": who["id"],
            "assignee_username": who["username"],
            "assignee_full_name": who["full_name"],
            "assigned_by_user_id": owner["id"],
            "assigned_by_username": owner["username"],
            "assigned_by_full_name": owner["full_name"],
            "status": status,
            "priority": priority,
            "start_date": today - timedelta(days=4),
            "due_date": today + timedelta(days=due_in),
        })
    return _insert(cur, "tasks", rows, demo_id)


# ── Entry point ───────────────────────────────────────────────────────────

def seed(cur, demo_id: int, today: date, staff: list[dict] | None = None) -> dict:
    """
    Seed every module seed_demo_tenant.py leaves untouched.

    Runs on the caller's cursor and inside the caller's transaction, so the whole
    demo seed still commits or rolls back as one.
    """
    report: dict[str, Any] = {}
    _section(cur, "exports", lambda: _exports(cur, demo_id, today), report)
    _section(cur, "licences", lambda: _licences(cur, demo_id, today), report)
    _section(cur, "electricity", lambda: _electricity(cur, demo_id, today), report)
    _section(cur, "accounts", lambda: _accounts(cur, demo_id, today), report)
    _section(cur, "insurance", lambda: _insurance(cur, demo_id, today), report)
    _section(cur, "crm", lambda: _crm(cur, demo_id, today), report)
    _section(cur, "tasks", lambda: _tasks(cur, demo_id, today, staff or []), report)
    return report

#!/usr/bin/env python3
"""
seed_demo_tenant.py
===================
Deterministic, connected synthetic dataset for Forge OS Demo.

Usage:
  cd backend
  python seed_demo_tenant.py
  python seed_demo_tenant.py --reset

Env:
  DEMO_USERNAME / DEMO_PASSWORD / DEMO_FULL_NAME  (defaults: YC / YC / YC Reviewer)
"""

from __future__ import annotations

import argparse
import os

import passwords
import seed_demo_extras
import random
import sys
from datetime import date, datetime, timedelta, timezone

import tenancy

RNG_SEED = 42


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _next_id(cur, table: str) -> int:
    cur.execute("SELECT set_config('app.tenant_bypass', '1', false)")
    cur.execute(f"SELECT COALESCE(MAX(id), 0) + 1 AS nid FROM {table}")
    nid = int(cur.fetchone()["nid"])
    cur.execute("SELECT set_config('app.tenant_bypass', '', false)")
    return nid


def ensure_demo_user(cur, demo_company_id: int) -> dict:
    username = (os.environ.get("DEMO_USERNAME") or "YC").strip()
    password = os.environ.get("DEMO_PASSWORD") or "YC"
    # Hashed at seed time; this function runs on every startup, so leaving it
    # clear text would quietly undo the migration for the demo account each boot.
    stored = passwords.hash_password(password)
    full_name = (os.environ.get("DEMO_FULL_NAME") or "YC Reviewer").strip()
    cur.execute("SELECT id FROM erp_users WHERE username = %s", (username,))
    row = cur.fetchone()
    if row:
        cur.execute(
            """
            UPDATE erp_users
               SET password_hash=%s, full_name=%s, role='owner',
                   is_active=TRUE, company_id=%s, updated_at=NOW()
             WHERE id=%s
            """,
            (stored, full_name, demo_company_id, row["id"]),
        )
        uid = int(row["id"])
    else:
        cur.execute(
            """
            INSERT INTO erp_users
                (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
            VALUES (%s,%s,%s,'owner',TRUE,%s,NOW(),NOW())
            RETURNING id
            """,
            (username, stored, full_name, demo_company_id),
        )
        uid = int(cur.fetchone()["id"])
    return {
        "id": uid,
        "username": username,
        "password": password,
        "full_name": full_name,
        "company_id": demo_company_id,
    }


# Colleagues for the demo owner to delegate to. Without them the Task board has
# nobody to assign work to, the Scorecard has nobody to score, and Users is a
# list of one — three modules that look broken rather than empty.
#
# Scoped to the demo tenant, and named so nobody mistakes them for the Satyam
# accounts: every login here is prefixed "demo.".
DEMO_STAFF = (
    ("demo.priya", "Priya Nair", "inventory_manager"),
    ("demo.arun", "Arun Mehta", "export"),
    ("demo.ravi", "Ravi Deshpande", "production_manager"),
)


def ensure_demo_staff(cur, demo_company_id: int) -> list[dict]:
    """
    The demo tenant's supporting cast. Idempotent, and never touches an account
    that is not one of these three — a username collision with a real user is
    impossible given the "demo." prefix, but the company_id filter on the
    UPDATE makes it structurally impossible rather than merely unlikely.
    """
    out = []
    for username, full_name, role in DEMO_STAFF:
        stored = passwords.hash_password(os.environ.get("DEMO_PASSWORD") or "YC")
        cur.execute("SELECT id FROM erp_users WHERE username = %s", (username,))
        row = cur.fetchone()
        if row:
            cur.execute(
                """
                UPDATE erp_users
                   SET password_hash=%s, full_name=%s, role=%s, is_active=TRUE,
                       company_id=%s, updated_at=NOW()
                 WHERE id=%s AND company_id=%s
                """,
                (stored, full_name, role, demo_company_id, row["id"], demo_company_id),
            )
            uid = int(row["id"])
        else:
            cur.execute(
                """
                INSERT INTO erp_users
                    (username, password_hash, full_name, role, is_active, company_id,
                     created_at, updated_at)
                VALUES (%s,%s,%s,%s,TRUE,%s,NOW(),NOW())
                RETURNING id
                """,
                (username, stored, full_name, role, demo_company_id),
            )
            uid = int(cur.fetchone()["id"])
        out.append({"id": uid, "username": username, "full_name": full_name, "role": role})
    return out


def _ensure_import_run(cur, company_id: int, module: str) -> str:
    cur.execute(
        """
        SELECT id FROM import_runs
         WHERE company_id=%s AND module=%s
         ORDER BY id DESC LIMIT 1
        """,
        (company_id, module),
    )
    row = cur.fetchone()
    if row:
        return str(row["id"])
    nid = _next_id(cur, "import_runs")
    cur.execute(
        "SELECT set_config('app.company_id', %s, false)",
        (str(company_id),),
    )
    cur.execute(
        """
        INSERT INTO import_runs (id, source_file, module, imported_at, row_count, status, company_id)
        VALUES (%s,%s,%s,%s,'0','ok',%s) RETURNING id
        """,
        (nid, f"demo-seed-{module}.csv", module, _now(), company_id),
    )
    return str(cur.fetchone()["id"])


def seed_demo_dataset(*, reset: bool = False) -> dict:
    rng = random.Random(RNG_SEED)
    ids = tenancy.ensure_tenant_schema()
    demo_id = int(ids["demo_id"])
    today = date.today()

    if reset:
        deleted = tenancy.delete_demo_tenant_data()
        print(f"[seed_demo] reset deleted {deleted} demo rows", flush=True)

    tenancy.set_request_company_id(demo_id)
    con = tenancy.get_tenant_conn(demo_id)
    cur = con.cursor()

    try:
        tenancy.enable_tenant_bypass(con)
        user = ensure_demo_user(cur, demo_id)
        staff = ensure_demo_staff(cur, demo_id)
        tenancy.disable_tenant_bypass(con)
        cur.execute(
            "SELECT set_config('app.company_id', %s, false)",
            (str(demo_id),),
        )

        run_master = _ensure_import_run(cur, demo_id, "ims_master")
        run_stock = _ensure_import_run(cur, demo_id, "ims")
        run_in = _ensure_import_run(cur, demo_id, "ims_in")
        run_out = _ensure_import_run(cur, demo_id, "ims_out")
        run_dd = _ensure_import_run(cur, demo_id, "ims_dropdown")
        run_rm = _ensure_import_run(cur, demo_id, "ims_rm")

        # ── Ship-to units ────────────────────────────────────────────
        units = {}
        for name, prefix in (
            ("Demo Plastics Industries — Unit I", "DM"),
            ("Demo Plastics Industries — Unit II", "DN"),
            ("Demo Plastics Industries — Unit III", "DO"),
        ):
            cur.execute(
                "SELECT id FROM po_ship_to_details WHERE company_id=%s AND name=%s",
                (demo_id, name),
            )
            row = cur.fetchone()
            if row:
                units[prefix] = int(row["id"])
                continue
            cur.execute(
                """
                INSERT INTO po_ship_to_details
                    (name, address, gstn, contact_no, email, is_active, company_id)
                VALUES (%s,%s,%s,%s,%s,TRUE,%s) RETURNING id
                """,
                (
                    name,
                    "100 Demo Industrial Park\nExample City, EX 00000",
                    "22AAAAA0000A1Z5",
                    "9000000001",
                    "units@demo.example.com",
                    demo_id,
                ),
            )
            units[prefix] = int(cur.fetchone()["id"])

        # ── Products (master) ────────────────────────────────────────
        products = [
            # name, sku, category, grade, unit, rate
            ("PP H110MA", "PP-H110MA", "Raw Material", "A", "Kgs", 92.0),
            ("White Masterbatch MB-101", "MB-101", "Raw Material", "A", "Kgs", 145.0),
            ("Blue Pigment Concentrate", "PG-BLUE", "Raw Material", "B", "Kgs", 210.0),
            ("Calcium Carbonate Filler", "FL-CACO3", "Raw Material", "B", "Kgs", 28.0),
            ("LDPE Film Grade", "PE-LDPE", "Raw Material", "A", "Kgs", 118.0),
            ("Demo Woven Sack 50kg", "FG-SACK-50", "Finished Goods", "A", "Pcs", 1.25),
            ("Demo Stretch Wrap Roll", "FG-WRAP", "Finished Goods", "A", "Pcs", 3.40),
            ("UV Stabilizer Concentrate", "UV-20", "Raw Material", "A", "Kgs", 320.0),
        ]
        product_by_name = {p[0]: p for p in products}
        for pname, sku, cat, grade, unit, rate in products:
            cur.execute(
                "SELECT id FROM inventory_master WHERE company_id=%s AND item_name=%s",
                (demo_id, pname),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO inventory_master
                        (sku_code, item_name, category, qty_unit, grade, import_run_id, company_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (sku, pname, cat, unit, grade, run_master, demo_id),
                )

        # ── Suppliers ────────────────────────────────────────────────
        suppliers = [
            ("Apex Polymer Solutions", "12 Demo Polymer Road, Example Town", "22BBBBB1111B1Z5", "9000001001", "orders@apex-polymer.example.com"),
            ("Northstar Pigments", "45 Pigment Lane, Sample City", "22CCCCC2222C1Z5", "9000001002", "sales@northstar-pigments.example.com"),
            ("Meridian Additives", "7 Additive Ave, Demo District", "22DDDDD3333D1Z5", "9000001003", "hello@meridian-additives.example.com"),
            ("BluePeak Packaging", "88 Pack Way, Fiction Park", "22EEEEE4444E1Z5", "9000001004", "support@bluepeak-packaging.example.com"),
        ]
        party_ids = {}
        for name, addr, gstn, phone, email in suppliers:
            cur.execute(
                """
                SELECT id FROM inventory_dropdown_values
                 WHERE company_id=%s AND dropdown_type='party_name' AND value=%s
                """,
                (demo_id, name),
            )
            row = cur.fetchone()
            if row:
                pid = int(row["id"])
            else:
                cur.execute(
                    """
                    INSERT INTO inventory_dropdown_values
                        (dropdown_type, value, import_run_id, company_id)
                    VALUES ('party_name',%s,%s,%s) RETURNING id
                    """,
                    (name, run_dd, demo_id),
                )
                pid = int(cur.fetchone()["id"])
            party_ids[name] = pid
            cur.execute(
                "SELECT id FROM po_supplier_details WHERE party_name_id=%s AND company_id=%s",
                (pid, demo_id),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO po_supplier_details
                        (party_name_id, address, gstn, contact_no, email, is_active, company_id)
                    VALUES (%s,%s,%s,%s,%s,TRUE,%s)
                    """,
                    (pid, addr, gstn, phone, email, demo_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE po_supplier_details
                       SET address=%s, gstn=%s, contact_no=%s, email=%s, is_active=TRUE
                     WHERE party_name_id=%s AND company_id=%s
                    """,
                    (addr, gstn, phone, email, pid, demo_id),
                )

        for g in ("A", "B", "C"):
            cur.execute(
                """
                INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id, company_id)
                SELECT 'grade', %s, %s, %s
                WHERE NOT EXISTS (
                    SELECT 1 FROM inventory_dropdown_values
                     WHERE company_id=%s AND dropdown_type='grade' AND value=%s
                )
                """,
                (g, run_dd, demo_id, demo_id, g),
            )
        for cat in ("Raw Material", "Finished Goods", "Spare Parts"):
            cur.execute(
                """
                INSERT INTO inventory_dropdown_values (dropdown_type, value, import_run_id, company_id)
                SELECT 'category', %s, %s, %s
                WHERE NOT EXISTS (
                    SELECT 1 FROM inventory_dropdown_values
                     WHERE company_id=%s AND dropdown_type='category' AND value=%s
                )
                """,
                (cat, run_dd, demo_id, demo_id, cat),
            )

        def _supplier_snap(name: str):
            pid = party_ids[name]
            cur.execute(
                "SELECT address, gstn, contact_no, email FROM po_supplier_details "
                "WHERE party_name_id=%s AND company_id=%s",
                (pid, demo_id),
            )
            return pid, cur.fetchone() or {}

        def _unit_snap(unit_id: int):
            cur.execute(
                "SELECT name, address, gstn, contact_no, email FROM po_ship_to_details WHERE id=%s",
                (unit_id,),
            )
            return cur.fetchone() or {}

        def _create_po(voucher, supplier, ship_id, po_date, lines, remarks=""):
            """lines: list of (product_name, qty, rate)"""
            cur.execute(
                "SELECT id FROM po_headers WHERE company_id=%s AND voucher_no=%s",
                (demo_id, voucher),
            )
            existing = cur.fetchone()
            if existing:
                return int(existing["id"])

            party_id, srow = _supplier_snap(supplier)
            urow = _unit_snap(ship_id)
            cur.execute(
                """
                INSERT INTO po_documents (file_name, imported_at, company_id)
                VALUES ('demo-po.pdf', %s, %s) RETURNING id
                """,
                (_now(), demo_id),
            )
            doc_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO po_headers
                    (voucher_no, supplier_name, po_date, terms_of_payment, terms_of_delivery,
                     ship_to_detail_id, unit_name, unit_address, unit_gstn, unit_contact_no, unit_email,
                     remarks, currency,
                     supplier_party_name_id, supplier_address, supplier_gstn, supplier_contact_no, supplier_email,
                     document_id, created_at, company_id)
                VALUES
                    (%s,%s,%s,'30 Days','Ex-works',
                     %s,%s,%s,%s,%s,%s,
                     %s,'INR',
                     %s,%s,%s,%s,%s,
                     %s,%s,%s)
                RETURNING id
                """,
                (
                    voucher,
                    supplier,
                    po_date,
                    ship_id,
                    urow.get("name"),
                    urow.get("address"),
                    urow.get("gstn"),
                    urow.get("contact_no"),
                    urow.get("email"),
                    remarks or "Synthetic demo PO — fictional data only.",
                    party_id,
                    srow.get("address"),
                    srow.get("gstn"),
                    srow.get("contact_no"),
                    srow.get("email"),
                    doc_id,
                    _now(),
                    demo_id,
                ),
            )
            po_id = int(cur.fetchone()["id"])
            for li, (pname, qty, rate) in enumerate(lines):
                amt = round(qty * rate, 2)
                half = round(amt * 0.09, 2)
                cur.execute(
                    """
                    INSERT INTO po_line_items
                        (po_id, description_of_goods, ci_name, quantity, unit, rate, amount,
                         gst_percent, gst_label, cgst_amount, sgst_amount, igst_amount, sort_order)
                    VALUES (%s,%s,%s,%s,'Kgs',%s,%s,18,'18%% GST',%s,%s,NULL,%s)
                    """,
                    (po_id, pname, pname, qty, rate, amt, half, half, li),
                )
            return po_id

        def _create_invoice(inv_no, supplier, voucher, inv_date, lines, *, matched=True):
            """lines: list of (product_name, qty, rate). Returns invoice_id."""
            cur.execute(
                """
                SELECT id FROM invoice_headers
                 WHERE company_id=%s AND supplier_invoice_number=%s
                """,
                (demo_id, inv_no),
            )
            existing = cur.fetchone()
            if existing:
                return int(existing["id"])

            party_id = party_ids[supplier]
            cur.execute(
                """
                INSERT INTO invoice_documents (file_name, file_path, imported_at, company_id)
                VALUES ('demo-invoice.pdf', NULL, %s, %s) RETURNING id
                """,
                (_now(), demo_id),
            )
            inv_doc = int(cur.fetchone()["id"])
            total = round(sum(q * r for _, q, r in lines), 2)
            cur.execute(
                """
                INSERT INTO invoice_headers
                    (supplier_name, supplier_invoice_number, invoice_date, our_po_number,
                     total_amount, document_id, created_at, company_id,
                     supplier_party_name_id, supplier_match_status, supplier_match_reason)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (
                    supplier,
                    inv_no,
                    inv_date,
                    voucher,
                    total,
                    inv_doc,
                    _now(),
                    demo_id,
                    party_id if matched else None,
                    "matched" if matched else "unmatched",
                    None if matched else "Demo unmatched example",
                ),
            )
            inv_id = int(cur.fetchone()["id"])
            for li, (pname, qty, rate) in enumerate(lines):
                packs = max(1, int(qty // 25))
                cur.execute(
                    """
                    INSERT INTO invoice_line_items
                        (invoice_id, product_no, description_of_goods, product_name, ci_name,
                         no_of_packs, pack_unit, total_qty, quantity, unit, uom,
                         price_per_uom, rate, amount, sort_order)
                    VALUES (%s,%s,%s,%s,%s,%s,'Bags',%s,%s,'Kgs','Kgs',%s,%s,%s,%s)
                    """,
                    (
                        inv_id,
                        product_by_name[pname][1] if pname in product_by_name else f"SKU-X-{li}",
                        pname,
                        pname,
                        pname,
                        packs,
                        qty,
                        qty,
                        rate,
                        rate,
                        round(qty * rate, 2),
                        li,
                    ),
                )
            return inv_id

        # ── Scenario POs ─────────────────────────────────────────────
        # PO1 fully fulfilled 1000 kg PP
        po1 = _create_po(
            "DM/PO/26-27/0001",
            "Apex Polymer Solutions",
            units["DM"],
            (today - timedelta(days=45)).isoformat(),
            [("PP H110MA", 1000.0, 92.0)],
            remarks="Fully fulfilled inbound scenario",
        )
        # PO2 partial 800 -> 500 received
        po2 = _create_po(
            "DM/PO/26-27/0002",
            "Northstar Pigments",
            units["DM"],
            (today - timedelta(days=40)).isoformat(),
            [("White Masterbatch MB-101", 800.0, 145.0)],
            remarks="Partial fulfillment scenario",
        )
        # PO3 two lines — one fulfilled, one open
        po3 = _create_po(
            "DM/PO/26-27/0003",
            "Meridian Additives",
            units["DN"],
            (today - timedelta(days=35)).isoformat(),
            [
                ("Blue Pigment Concentrate", 200.0, 210.0),
                ("Calcium Carbonate Filler", 500.0, 28.0),
            ],
            remarks="Mixed line fulfillment",
        )
        # PO4 open — no invoice yet
        po4 = _create_po(
            "DM/PO/26-27/0004",
            "BluePeak Packaging",
            units["DO"],
            (today - timedelta(days=10)).isoformat(),
            [("LDPE Film Grade", 600.0, 118.0)],
            remarks="Open PO — awaiting invoice",
        )
        # PO5 UV + partial later
        po5 = _create_po(
            "DM/PO/26-27/0005",
            "Apex Polymer Solutions",
            units["DM"],
            (today - timedelta(days=28)).isoformat(),
            [("UV Stabilizer Concentrate", 100.0, 320.0), ("PP H110MA", 300.0, 92.0)],
            remarks="Multi-line with later partial receipt",
        )

        # ── Invoices linked to POs ───────────────────────────────────
        inv1 = _create_invoice(
            "INV-DEMO-0001",
            "Apex Polymer Solutions",
            "DM/PO/26-27/0001",
            (today - timedelta(days=40)).isoformat(),
            [("PP H110MA", 1000.0, 92.0)],
        )
        inv2 = _create_invoice(
            "INV-DEMO-0002",
            "Northstar Pigments",
            "DM/PO/26-27/0002",
            (today - timedelta(days=30)).isoformat(),
            [("White Masterbatch MB-101", 500.0, 145.0)],  # 300 remaining on PO
        )
        inv3 = _create_invoice(
            "INV-DEMO-0003",
            "Meridian Additives",
            "DM/PO/26-27/0003",
            (today - timedelta(days=25)).isoformat(),
            [("Blue Pigment Concentrate", 200.0, 210.0)],  # filler line stays open
        )
        inv5 = _create_invoice(
            "INV-DEMO-0005",
            "Apex Polymer Solutions",
            "DM/PO/26-27/0005",
            (today - timedelta(days=18)).isoformat(),
            [("UV Stabilizer Concentrate", 100.0, 320.0), ("PP H110MA", 150.0, 92.0)],
        )
        # Controlled pending unmatched invoice (synthetic odd product)
        inv_pending = _create_invoice(
            "INV-DEMO-PENDING",
            "BluePeak Packaging",
            "DM/PO/26-27/0004",
            (today - timedelta(days=3)).isoformat(),
            [("Unknown Demo Additive X99", 50.0, 55.0)],
            matched=False,
        )
        # Force pending line to use unknown product name (not in master)
        cur.execute(
            """
            UPDATE invoice_line_items
               SET description_of_goods=%s, product_name=%s, ci_name=%s
             WHERE invoice_id=%s
            """,
            ("Unknown Demo Additive X99", "Unknown Demo Additive X99", "Unknown Demo Additive X99", inv_pending),
        )

        con.commit()  # persist before sync (separate connections)

        # ── Sync suggestions + approve matched ones (skip existing) ──
        import invoice_in_suggestions

        approve_invoice_ids = {inv1, inv2, inv3, inv5}
        pending_keep = {inv_pending}

        for iid in sorted(approve_invoice_ids | pending_keep):
            tenancy.set_request_company_id(demo_id)
            chk = tenancy.get_tenant_conn(demo_id)
            ccur = chk.cursor()
            ccur.execute(
                "SELECT count(*) AS c FROM invoice_in_suggestions WHERE company_id=%s AND invoice_id=%s",
                (demo_id, iid),
            )
            already = int((ccur.fetchone() or {}).get("c") or 0)
            chk.close()
            if already:
                continue
            try:
                print(f"[seed_demo] syncing invoice {iid}…", flush=True)
                invoice_in_suggestions.sync_invoice_pipeline(iid)
            except Exception as exc:
                print(f"[seed_demo] sync invoice {iid}: {exc}", flush=True)

        tenancy.set_request_company_id(demo_id)
        all_sugs = invoice_in_suggestions.list_suggestions(["all"])
        approved_count = 0
        pending_left = 0
        for sug in all_sugs:
            sid = int(sug["id"])
            inv_id = int(sug.get("invoice_id") or 0)
            if inv_id in pending_keep:
                pending_left += 1
                continue
            if sug.get("status") == "pending" and inv_id in approve_invoice_ids:
                try:
                    invoice_in_suggestions.approve_suggestion(sid, approved_by="demo-seed")
                    approved_count += 1
                except Exception as exc:
                    print(f"[seed_demo] approve {sid}: {exc}", flush=True)

        print(
            f"[seed_demo] suggestions approved={approved_count} pending_kept≈{pending_left}",
            flush=True,
        )

        # Continue stock / pallets / production on fresh connection
        con = tenancy.get_tenant_conn(demo_id)
        cur = con.cursor()

        # Rebuild stock from scenario quantities (reconciled)
        # Opening + inbound - consumption - dispatch
        inbound = {
            "PP H110MA": 1000.0 + 150.0,
            "White Masterbatch MB-101": 500.0,
            "Blue Pigment Concentrate": 200.0,
            "UV Stabilizer Concentrate": 100.0,
        }
        consumption = {
            "PP H110MA": 220.0,
            "White Masterbatch MB-101": 80.0,
            "Blue Pigment Concentrate": 40.0,
            "Calcium Carbonate Filler": 0.0,
            "LDPE Film Grade": 0.0,
            "UV Stabilizer Concentrate": 25.0,
        }
        fg_produced = {"Demo Woven Sack 50kg": 320.0, "Demo Stretch Wrap Roll": 90.0}
        fg_dispatched = {"Demo Woven Sack 50kg": 180.0, "Demo Stretch Wrap Roll": 30.0}

        stock_qty = {}
        for pname, *_rest, rate in products:
            base = 150.0 if "Finished" not in product_by_name[pname][2] else 0.0
            q = base + inbound.get(pname, 0) - consumption.get(pname, 0)
            q += fg_produced.get(pname, 0) - fg_dispatched.get(pname, 0)
            stock_qty[pname] = max(0.0, round(q, 2))

        for pname, sku, cat, grade, unit, rate in products:
            qty = stock_qty[pname]
            rm_cost = round(qty * rate, 2)
            cur.execute(
                "SELECT id FROM inventory_stock WHERE company_id=%s AND product=%s",
                (demo_id, pname),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """
                    UPDATE inventory_stock
                       SET grade=%s, qty_unit=%s, total_available=%s, price_per_kg=%s,
                           rm_cost=%s, last_stock_update=%s, status='active', import_run_id=%s
                     WHERE id=%s AND company_id=%s
                    """,
                    (
                        grade,
                        unit,
                        str(qty),
                        str(rate),
                        str(rm_cost),
                        today.isoformat(),
                        run_stock,
                        row["id"],
                        demo_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO inventory_stock
                        (grade, product, qty_unit, total_available, price_per_kg, rm_cost,
                         last_stock_update, status, import_run_id, company_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'active',%s,%s)
                    """,
                    (
                        grade,
                        pname,
                        unit,
                        str(qty),
                        str(rate),
                        str(rm_cost),
                        today.isoformat(),
                        run_stock,
                        demo_id,
                    ),
                )
            # RM mirror for raw materials
            if cat == "Raw Material":
                cur.execute(
                    "SELECT id FROM inventory_rm WHERE company_id=%s AND product=%s",
                    (demo_id, pname),
                )
                if not cur.fetchone():
                    cur.execute(
                        """
                        INSERT INTO inventory_rm
                            (grade, product, qty_unit, total_available, price_per_kg, rm_cost,
                             match_status, matched_sku, match_score, import_run_id, company_id)
                        VALUES (%s,%s,%s,%s,%s,%s,'matched',%s,100,%s,%s)
                        """,
                        (
                            grade,
                            pname,
                            unit,
                            str(qty),
                            str(rate),
                            str(rm_cost),
                            sku,
                            run_rm,
                            demo_id,
                        ),
                    )

        # Grade-wise summary
        active_qty = round(sum(stock_qty.values()), 2)
        active_val = round(sum(stock_qty[p] * product_by_name[p][5] for p in stock_qty), 2)
        cur.execute("SELECT id FROM ims_summary WHERE company_id=%s LIMIT 1", (demo_id,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO ims_summary
                    (id, total_stock_cost, active_qty, active_value, slow_qty, slow_value,
                     dead_qty, dead_value, stock_date, import_run_id, company_id)
                VALUES (%s,%s,%s,%s,'0','0','0','0',%s,%s,%s)
                """,
                (
                    _next_id(cur, "ims_summary"),
                    str(active_val),
                    str(active_qty),
                    str(active_val),
                    today.isoformat(),
                    run_stock,
                    demo_id,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE ims_summary
                   SET total_stock_cost=%s, active_qty=%s, active_value=%s, stock_date=%s
                 WHERE company_id=%s
                """,
                (str(active_val), str(active_qty), str(active_val), today.isoformat(), demo_id),
            )

        for pname, qty in list(stock_qty.items())[:6]:
            cur.execute(
                """
                SELECT id FROM ims_product_wise_breakdown
                 WHERE company_id=%s AND product_name=%s AND breakdown_date=%s
                """,
                (demo_id, pname, today.isoformat()),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO ims_product_wise_breakdown
                        (product_name, party_name, breakdown_date, qty, company_id)
                    VALUES (%s,%s,%s,%s,%s)
                    """,
                    (pname, "Demo Plastics Industries", today.isoformat(), float(qty), demo_id),
                )

        # Consumption OUT (month-wise / history)
        for i, (pname, qty) in enumerate(consumption.items(), start=1):
            if qty <= 0:
                continue
            note = f"Production Consumption DEMO-{i}"
            cur.execute(
                "SELECT id FROM inventory_out WHERE company_id=%s AND notes=%s",
                (demo_id, note),
            )
            if cur.fetchone():
                continue
            prod = product_by_name[pname]
            cur.execute(
                """
                INSERT INTO inventory_out
                    (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                     output_product, date, is_valid_master, import_run_id, company_id,
                     location, txn_type, notes)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'1',%s,%s,'store','production',%s)
                """,
                (
                    pname,
                    prod[1],
                    qty,
                    "Day Shift",
                    f"DM-IND-{i:03d}",
                    "Demo Woven Sack 50kg",
                    (today - timedelta(days=8 - i)).isoformat(),
                    run_out,
                    demo_id,
                    note,
                ),
            )

        # FG production in + dispatch out
        for pname, qty in fg_produced.items():
            inv_no = f"PROD-DM-{pname[:8].upper().replace(' ', '')}"
            cur.execute(
                """
                SELECT id FROM inventory_in
                 WHERE company_id=%s AND invoice_number=%s AND product_name=%s
                """,
                (demo_id, inv_no, pname),
            )
            if not cur.fetchone():
                prod = product_by_name[pname]
                cur.execute(
                    """
                    INSERT INTO inventory_in
                        (product_name, product, qty, party_name, invoice_number,
                         received_date, import_run_id, company_id, location, txn_type,
                         production_ref_type, production_ref_id, notes)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'store','production','job_card',%s,%s)
                    """,
                    (
                        pname,
                        prod[1],
                        qty,
                        "Demo Plastics Industries",
                        inv_no,
                        (today - timedelta(days=6)).isoformat(),
                        int(run_in) if str(run_in).isdigit() else None,
                        demo_id,
                        "DM-JC-0001",
                        "Finished goods from demo job card",
                    ),
                )
        for i, (pname, qty) in enumerate(fg_dispatched.items(), start=1):
            indent = f"DEMO-EXP-{i:04d}"
            cur.execute(
                "SELECT id FROM inventory_out WHERE company_id=%s AND indent_no=%s",
                (demo_id, indent),
            )
            if cur.fetchone():
                continue
            prod = product_by_name[pname]
            cur.execute(
                """
                INSERT INTO inventory_out
                    (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                     output_product, date, is_valid_master, import_run_id, company_id,
                     location, txn_type, notes)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'1',%s,%s,'store','export',%s)
                """,
                (
                    pname,
                    prod[1],
                    qty,
                    "Export Customer Demo",
                    indent,
                    pname,
                    (today - timedelta(days=2)).isoformat(),
                    run_out,
                    demo_id,
                    "Partial export dispatch — synthetic",
                ),
            )

        # ── Pallets / zones from approved invoices ───────────────────
        # Load invoice lines for inv1 (full palletized+placed), inv2 (palletized awaiting zone), inv3 (awaiting pallet)
        def _inv_lines(inv_id):
            cur.execute(
                """
                SELECT id, description_of_goods, total_qty, no_of_packs, uom
                  FROM invoice_line_items WHERE invoice_id=%s ORDER BY sort_order, id
                """,
                (inv_id,),
            )
            return cur.fetchall()

        def _ensure_pallets(inv_id, inv_no, voucher, zone=None, place=True):
            lines = _inv_lines(inv_id)
            if not lines:
                return
            line = lines[0]
            line_id = int(line["id"])
            qty = float(line["total_qty"] or 0)
            packs = int(line["no_of_packs"] or max(1, int(qty // 25)))
            bags_per_pallet = 20.0
            qty_per_bag = (qty / packs) if packs else 25.0
            full_pallets = max(1, packs // int(bags_per_pallet))
            # Cap so pallet qty <= inbound
            full_pallets = min(full_pallets, max(1, int(qty // (bags_per_pallet * qty_per_bag)) or 1))
            for seq in range(1, full_pallets + 1):
                pid = f"DM-PALLET-{inv_id:03d}-{seq:03d}"
                cur.execute(
                    "SELECT id FROM pallet_records WHERE company_id=%s AND pallet_id=%s",
                    (demo_id, pid),
                )
                if cur.fetchone():
                    continue
                bag_qty = bags_per_pallet
                total_qty = round(bag_qty * qty_per_bag, 2)
                cur.execute(
                    """
                    INSERT INTO pallet_records
                        (pallet_id, invoice_id, line_id, pallet_seq, is_leftover,
                         bags, total_qty, uom, product_name, invoice_number, po_number,
                         grade, confirmed_zone, placed_at, created_at,
                         total_pallets, qty_per_bag, bags_per_pallet, pallet_status, company_id)
                    VALUES (%s,%s,%s,%s,0,%s,%s,'Kgs',%s,%s,%s,'A',%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        pid,
                        inv_id,
                        line_id,
                        seq,
                        bag_qty,
                        total_qty,
                        line["description_of_goods"],
                        inv_no,
                        voucher,
                        zone if place else None,
                        _now() if place else None,
                        _now(),
                        full_pallets,
                        qty_per_bag,
                        bags_per_pallet,
                        "placed" if place else "created",
                        demo_id,
                    ),
                )
            if place and zone:
                cur.execute(
                    """
                    SELECT id FROM zone_placements
                     WHERE company_id=%s AND invoice_id=%s AND line_id=%s
                    """,
                    (demo_id, inv_id, line_id),
                )
                if not cur.fetchone():
                    cur.execute(
                        """
                        INSERT INTO zone_placements
                            (invoice_id, line_id, pallet_batch_id, product_name, invoice_number,
                             po_number, grade, recommended_zone, confirmed_zone, placement_status,
                             placed_at, bags_per_pallet, company_id)
                        VALUES (%s,%s,%s,%s,%s,%s,'A',%s,%s,'confirmed',%s,%s,%s)
                        """,
                        (
                            inv_id,
                            line_id,
                            f"DM-PALLET-{inv_id:03d}",
                            line["description_of_goods"],
                            inv_no,
                            voucher,
                            zone,
                            zone,
                            _now(),
                            bags_per_pallet,
                            demo_id,
                        ),
                    )

        _ensure_pallets(inv1, "INV-DEMO-0001", "DM/PO/26-27/0001", zone="Zone-A", place=True)
        _ensure_pallets(inv2, "INV-DEMO-0002", "DM/PO/26-27/0002", zone=None, place=False)
        # inv3 intentionally has no pallets (awaiting palletization)

        # ── Production PI / sheet / job cards ────────────────────────
        orders = [
            ("DM-PI-0001", "Demo Woven Sack 50kg", 500.0, 320.0, "partial"),
            ("DM-PI-0002", "Demo Stretch Wrap Roll", 120.0, 90.0, "partial"),
            ("DM-PI-0003", "Demo Woven Sack 50kg", 200.0, 200.0, "completed"),
        ]
        for pi_no, fg_name, order_qty, produced, status in orders:
            remaining = max(0.0, order_qty - produced)
            cur.execute(
                "SELECT id FROM production_pi_details WHERE company_id=%s AND pi_no=%s",
                (demo_id, pi_no),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO production_pi_details
                        (pi_date, pi_no, party_name, product_name, qty, unit,
                         unit_price, total_price, currency, port, order_confirm,
                         sign_pi_order_by, remark, company_id)
                    VALUES (%s,%s,%s,%s,%s,'Pcs',%s,%s,'USD','Demo Port','Confirm',
                            'Demo Approver',%s,%s)
                    """,
                    (
                        today - timedelta(days=14),
                        pi_no,
                        "Demo Plastics Industries",
                        fg_name,
                        order_qty,
                        product_by_name[fg_name][5],
                        order_qty * product_by_name[fg_name][5],
                        f"Synthetic demo PI ({status})",
                        demo_id,
                    ),
                )
            pi_key = f"{pi_no}||{fg_name}"
            cur.execute(
                "SELECT id FROM production_sheet WHERE company_id=%s AND pi_no=%s",
                (demo_id, pi_no),
            )
            sheet = cur.fetchone()
            if not sheet:
                cur.execute(
                    """
                    INSERT INTO production_sheet
                        (pi_date, pi_no, product_name, order_qty, unit, production_qty,
                         remaining_qty, pi_product_key, plant, confirm_date, dispatch_notes,
                         export_remark, company_id)
                    VALUES (%s,%s,%s,%s,'Pcs',%s,%s,%s,'Unit I',%s,%s,%s,%s)
                    RETURNING id
                    """,
                    (
                        (today - timedelta(days=14)).isoformat(),
                        pi_no,
                        fg_name,
                        order_qty,
                        produced,
                        remaining,
                        pi_key,
                        today - timedelta(days=10),
                        f"{'Completed' if status=='completed' else 'Partial'} dispatch",
                        "Synthetic demo export",
                        demo_id,
                    ),
                )
                sheet_id = int(cur.fetchone()["id"])
            else:
                sheet_id = int(sheet["id"])
                cur.execute(
                    """
                    UPDATE production_sheet
                       SET production_qty=%s, remaining_qty=%s
                     WHERE id=%s AND company_id=%s
                    """,
                    (produced, remaining, sheet_id, demo_id),
                )

            jc_no = f"DM-JC-{pi_no[-4:]}"
            cur.execute(
                "SELECT id FROM production_job_cards WHERE company_id=%s AND job_card_no=%s",
                (demo_id, jc_no),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO production_job_cards
                        (job_card_no, production_sheet_id, pi_no, product_name, order_qty,
                         remaining_qty, unit, confirm_date, machine, operator_name,
                         shift_supervisor, lot_number, job_date, shift, status,
                         production_qty, actual_qty, production_status, company_id)
                    VALUES (%s,%s,%s,%s,%s,%s,'Pcs',%s,%s,%s,%s,%s,%s,'Day',%s,
                            %s,%s,%s,%s)
                    """,
                    (
                        jc_no,
                        sheet_id,
                        pi_no,
                        fg_name,
                        order_qty,
                        remaining,
                        today - timedelta(days=10),
                        "M-01" if status != "completed" else "M-02",
                        "Demo Operator",
                        "Demo Supervisor",
                        f"LOT-DEMO-{pi_no[-4:]}",
                        today - timedelta(days=7),
                        "completed" if status == "completed" else "in_progress",
                        produced,
                        produced,
                        status,
                        demo_id,
                    ),
                )

        # Exports, licences, electricity, the Accounts sheets, insurance, CRM
        # and Tasks — the nine pages this seeder never reached, which left a
        # reviewer unable to tell an empty module from a broken one.
        extras = seed_demo_extras.seed(
            cur, demo_id, today,
            staff=[{**user, "role": "owner"}] + staff,
        )

        con.commit()
        return {
            "ok": True,
            "demo_company_id": demo_id,
            "user": {k: user[k] for k in ("username", "password", "full_name", "company_id")},
            "staff": [s["username"] for s in staff],
            "pos": 5,
            "invoices": 5,
            "stock_qty": active_qty,
            "stock_value": active_val,
            "extras": extras,
        }
    except Exception:
        con.rollback()
        raise
    finally:
        tenancy.clear_request_company_id()
        try:
            con.close()
        except Exception:
            pass


def ensure_demo_ready() -> dict:
    """
    Keep the demo tenant usable, on every boot.

    THE BUG THIS EXISTS TO FIX
    The demo account was seeded before commit 67b0f4a removed the old role
    names, so its erp_users.role was a value auth.js no longer recognises.
    normalizeRole() maps anything outside ROLES to "none", can() then returns
    false for every module, and the homepage hides all ten cards — an
    Operations Centre with nothing in it and no way to tell that the cause was
    one stale string in one column.

    The four Satyam logins are re-seeded on every startup and so can never
    drift like that. The demo account was not, because seed_demo_dataset() only
    ever ran by hand. This closes that gap: the demo owner's role is corrected
    at boot, exactly as _seed_export_user() and friends do for Satyam.

    Also tops up the nine modules seed_demo_extras covers, which is cheap when
    they are already populated — one `SELECT 1 ... LIMIT 1` per table — and
    means a fresh deployment is never a tour of empty pages.

    Touches the demo tenant only. Every statement is scoped by the demo
    company_id, and nothing here can reach the Satyam tenant.
    """
    if str(os.environ.get("SEED_DEMO_ON_BOOT") or "1").strip().lower() in (
            "0", "false", "no", "off"):
        return {"skipped": "SEED_DEMO_ON_BOOT is off"}

    ids = tenancy.ensure_tenant_schema()
    demo_id = int(ids["demo_id"])
    today = date.today()

    tenancy.set_request_company_id(demo_id)
    con = tenancy.get_tenant_conn(demo_id)
    cur = con.cursor()
    try:
        tenancy.enable_tenant_bypass(con)
        user = ensure_demo_user(cur, demo_id)
        staff = ensure_demo_staff(cur, demo_id)
        tenancy.disable_tenant_bypass(con)
        cur.execute("SELECT set_config('app.company_id', %s, false)", (str(demo_id),))

        extras = seed_demo_extras.seed(
            cur, demo_id, today,
            staff=[{**user, "role": "owner"}] + staff,
        )
        con.commit()
        print(f"[seed_demo] demo tenant ready: owner={user['username']} "
              f"staff={len(staff)} extras={extras}", flush=True)
        return {"ok": True, "user": user["username"], "extras": extras}
    except Exception:
        con.rollback()
        raise
    finally:
        tenancy.clear_request_company_id()
        try:
            con.close()
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Seed Forge OS Demo tenant")
    parser.add_argument("--reset", action="store_true", help="Wipe demo data then reseed")
    args = parser.parse_args(argv)
    result = seed_demo_dataset(reset=args.reset)
    u = result["user"]
    print("Demo tenant ready.")
    print(f"  Company: {tenancy.DEMO_COMPANY_NAME}")
    print(f"  Username: {u['username']}")
    print(f"  Password: {u['password']}")
    print(f"  POs: {result['pos']}  Invoices: {result['invoices']}")
    print(f"  Stock qty: {result['stock_qty']}  Stock value: {result['stock_value']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

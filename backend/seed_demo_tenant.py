#!/usr/bin/env python3
"""
seed_demo_tenant.py
===================
Deterministic, idempotent synthetic dataset for ForgeOS Demo Manufacturing.

Usage:
  cd backend
  python seed_demo_tenant.py              # ensure + seed
  python seed_demo_tenant.py --reset      # wipe demo data then reseed

Env (optional):
  DEMO_USERNAME   default: YC
  DEMO_PASSWORD   default: YC
  DEMO_FULL_NAME  default: YC Reviewer
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import date, datetime, timedelta, timezone

import tenancy

RNG_SEED = 42


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_demo_user(cur, demo_company_id: int) -> dict:
    username = (os.environ.get("DEMO_USERNAME") or "YC").strip()
    password = os.environ.get("DEMO_PASSWORD") or "YC"
    full_name = (os.environ.get("DEMO_FULL_NAME") or "YC Reviewer").strip()

    cur.execute(
        "SELECT id, username, company_id FROM erp_users WHERE username = %s",
        (username,),
    )
    row = cur.fetchone()
    if row:
        cur.execute(
            """
            UPDATE erp_users
               SET password_hash = %s,
                   full_name = %s,
                   role = 'manager',
                   is_active = TRUE,
                   company_id = %s,
                   updated_at = NOW()
             WHERE id = %s
            """,
            (password, full_name, demo_company_id, row["id"]),
        )
        uid = int(row["id"])
    else:
        cur.execute(
            """
            INSERT INTO erp_users
                (username, password_hash, full_name, role, is_active, company_id, created_at, updated_at)
            VALUES (%s, %s, %s, 'manager', TRUE, %s, NOW(), NOW())
            RETURNING id
            """,
            (username, password, full_name, demo_company_id),
        )
        uid = int(cur.fetchone()["id"])
    return {
        "id": uid,
        "username": username,
        "password": password,
        "full_name": full_name,
        "company_id": demo_company_id,
    }


def _next_id(cur, table: str) -> int:
    """Allocate next bigint id for tables without a serial default."""
    cur.execute("SELECT set_config('app.tenant_bypass', '1', false)")
    cur.execute(f"SELECT COALESCE(MAX(id), 0) + 1 AS nid FROM {table}")
    nid = int(cur.fetchone()["nid"])
    cur.execute("SELECT set_config('app.tenant_bypass', '', false)")
    return nid


def _ensure_import_run(cur, company_id: int, module: str) -> str:
    cur.execute(
        """
        SELECT id FROM import_runs
         WHERE company_id = %s AND module = %s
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
        (str(int(company_id)),),
    )
    cur.execute(
        """
        INSERT INTO import_runs (id, source_file, module, imported_at, row_count, status, company_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (nid, f"demo-seed-{module}.csv", module, _now(), "0", "ok", company_id),
    )
    return str(cur.fetchone()["id"])


def seed_demo_dataset(*, reset: bool = False) -> dict:
    rng = random.Random(RNG_SEED)
    ids = tenancy.ensure_tenant_schema()
    demo_id = int(ids["demo_id"])

    if reset:
        deleted = tenancy.delete_demo_tenant_data()
        print(f"[seed_demo] reset deleted {deleted} demo rows", flush=True)

    # Seed under demo GUC so RLS + triggers stay consistent.
    tenancy.set_request_company_id(demo_id)
    con = tenancy.get_tenant_conn(demo_id)
    cur = con.cursor()
    try:
        # User create needs bypass (erp_users has no RLS, but keep admin path clear)
        tenancy.enable_tenant_bypass(con)
        user = ensure_demo_user(cur, demo_id)
        tenancy.disable_tenant_bypass(con)
        cur.execute(
            "SELECT set_config('app.company_id', %s, false)",
            (str(demo_id),),
        )

        # --- Ship-to units ---
        units = []
        for name in (
            "Demo Plastics Industries — Unit I",
            "Demo Plastics Industries — Unit II",
            "Demo Plastics Industries — Unit III",
        ):
            cur.execute(
                "SELECT id FROM po_ship_to_details WHERE company_id = %s AND name = %s",
                (demo_id, name),
            )
            row = cur.fetchone()
            if row:
                units.append(int(row["id"]))
                continue
            cur.execute(
                """
                INSERT INTO po_ship_to_details
                    (name, address, gstn, contact_no, email, is_active, company_id)
                VALUES (%s, %s, %s, %s, %s, TRUE, %s)
                RETURNING id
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
            units.append(int(cur.fetchone()["id"]))

        products = [
            # item_name, sku_code, category, grade, qty_unit
            ("PP H110MA", "PP-H110MA", "Raw Material", "A", "Kgs"),
            ("White Masterbatch MB-101", "MB-101", "Raw Material", "A", "Kgs"),
            ("Blue Pigment Concentrate", "PG-BLUE", "Raw Material", "B", "Kgs"),
            ("Calcium Carbonate Filler", "FL-CACO3", "Raw Material", "B", "Kgs"),
            ("LDPE Film Grade", "PE-LDPE", "Raw Material", "A", "Kgs"),
            ("Demo Woven Sack 50kg", "FG-SACK-50", "Finished Goods", "A", "Pcs"),
            ("Demo Stretch Wrap Roll", "FG-WRAP", "Finished Goods", "A", "Pcs"),
        ]
        run_master = _ensure_import_run(cur, demo_id, "ims_master")
        run_stock = _ensure_import_run(cur, demo_id, "ims_stock")
        run_in = _ensure_import_run(cur, demo_id, "ims_in")
        run_out = _ensure_import_run(cur, demo_id, "ims_out")
        run_dd = _ensure_import_run(cur, demo_id, "ims_dropdown")
        run_summary = _ensure_import_run(cur, demo_id, "ims")

        stock_by_product = {}
        for pname, sku, cat, grade, unit in products:
            cur.execute(
                "SELECT id FROM inventory_master WHERE company_id = %s AND item_name = %s",
                (demo_id, pname),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO inventory_master
                        (sku_code, item_name, category, qty_unit, grade, import_run_id, company_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (sku, pname, cat, unit, grade, run_master, demo_id),
                )

            opening = round(rng.uniform(200, 800), 2)
            stock_by_product[pname] = opening
            cur.execute(
                "SELECT id FROM inventory_stock WHERE company_id = %s AND product = %s",
                (demo_id, pname),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO inventory_stock
                        (grade, product, qty_unit, total_available, price_per_kg, rm_cost,
                         last_stock_update, status, import_run_id, company_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        grade,
                        pname,
                        unit,
                        str(opening),
                        str(round(rng.uniform(40, 120), 2)),
                        str(round(opening * rng.uniform(40, 120), 2)),
                        date.today().isoformat(),
                        "Active",
                        run_stock,
                        demo_id,
                    ),
                )

        suppliers = [
            ("Apex Polymer Solutions", "12 Demo Polymer Road, Example Town", "22BBBBB1111B1Z5", "9000001001", "orders@apex-polymer.example.com"),
            ("Northstar Pigments", "45 Pigment Lane, Sample City", "22CCCCC2222C1Z5", "9000001002", "sales@northstar-pigments.example.com"),
            ("Meridian Additives", "7 Additive Ave, Demo District", "22DDDDD3333D1Z5", "9000001003", "hello@meridian-additives.example.com"),
            ("BluePeak Packaging", "88 Pack Way, Fiction Park", "22EEEEE4444E1Z5", "9000001004", "support@bluepeak-packaging.example.com"),
        ]
        party_ids = []
        for name, addr, gstn, phone, email in suppliers:
            cur.execute(
                """
                SELECT id FROM inventory_dropdown_values
                 WHERE company_id = %s AND dropdown_type = 'party_name' AND value = %s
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
                    VALUES ('party_name', %s, %s, %s)
                    RETURNING id
                    """,
                    (name, run_dd, demo_id),
                )
                pid = int(cur.fetchone()["id"])
            party_ids.append(pid)
            cur.execute(
                "SELECT id FROM po_supplier_details WHERE party_name_id = %s AND company_id = %s",
                (pid, demo_id),
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO po_supplier_details
                        (party_name_id, address, gstn, contact_no, email, is_active, company_id)
                    VALUES (%s, %s, %s, %s, %s, TRUE, %s)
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

        today = date.today()
        po_ids = []
        inv_ids = []
        for i, (sup_name, *_) in enumerate(suppliers, start=1):
            voucher = f"DM/PO/26-27/{i:04d}"
            cur.execute(
                "SELECT id FROM po_headers WHERE company_id=%s AND voucher_no=%s",
                (demo_id, voucher),
            )
            existing = cur.fetchone()
            if existing:
                po_ids.append(int(existing["id"]))
                continue

            party_id = party_ids[i - 1]
            cur.execute(
                "SELECT address, gstn, contact_no, email FROM po_supplier_details "
                "WHERE party_name_id=%s AND company_id=%s",
                (party_id, demo_id),
            )
            srow = cur.fetchone() or {}
            ship_id = units[(i - 1) % len(units)]
            cur.execute(
                "SELECT name, address, gstn, contact_no, email FROM po_ship_to_details WHERE id=%s",
                (ship_id,),
            )
            urow = cur.fetchone() or {}

            cur.execute(
                """
                INSERT INTO po_documents (file_name, imported_at, company_id)
                VALUES ('demo-po.pdf', %s, %s) RETURNING id
                """,
                (_now(), demo_id),
            )
            doc_id = int(cur.fetchone()["id"])

            po_date = (today - timedelta(days=40 - i * 3)).isoformat()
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
                    sup_name,
                    po_date,
                    ship_id,
                    urow.get("name"),
                    urow.get("address"),
                    urow.get("gstn"),
                    urow.get("contact_no"),
                    urow.get("email"),
                    "Synthetic demo PO — fictional data only.",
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
            po_ids.append(po_id)

            line_qtys = []
            for li, prod in enumerate(products[:2]):
                qty = round(50 + i * 10 + li * 5, 2)
                rate = round(80 + i * 5 + li * 2, 2)
                amt = round(qty * rate, 2)
                half = round(amt * 0.09, 2)
                line_qtys.append(qty)
                cur.execute(
                    """
                    INSERT INTO po_line_items
                        (po_id, description_of_goods, ci_name, quantity, unit, rate, amount,
                         gst_percent, gst_label, cgst_amount, sgst_amount, igst_amount, sort_order)
                    VALUES (%s,%s,%s,%s,'Kgs',%s,%s, 18,'18%% GST',%s,%s,NULL,%s)
                    """,
                    (po_id, prod[0], prod[0], qty, rate, amt, half, half, li),
                )

            inv_no = f"INV-DEMO-{i:04d}"
            cur.execute(
                """
                SELECT id FROM invoice_headers
                 WHERE company_id=%s AND supplier_invoice_number=%s
                """,
                (demo_id, inv_no),
            )
            if cur.fetchone():
                continue

            cur.execute(
                """
                INSERT INTO invoice_documents (file_name, file_path, imported_at, company_id)
                VALUES ('demo-invoice.pdf', NULL, %s, %s) RETURNING id
                """,
                (_now(), demo_id),
            )
            inv_doc = int(cur.fetchone()["id"])
            inv_date = (today - timedelta(days=30 - i * 2)).isoformat()
            inv_total = round(sum(line_qtys) * (80 + i * 5), 2)
            cur.execute(
                """
                INSERT INTO invoice_headers
                    (supplier_name, supplier_invoice_number, invoice_date, our_po_number,
                     total_amount, document_id, created_at, company_id,
                     supplier_party_name_id, supplier_match_status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'matched')
                RETURNING id
                """,
                (
                    sup_name,
                    inv_no,
                    inv_date,
                    voucher,
                    inv_total,
                    inv_doc,
                    _now(),
                    demo_id,
                    party_id,
                ),
            )
            inv_id = int(cur.fetchone()["id"])
            inv_ids.append(inv_id)

            inv_line_ids = []
            for li, prod in enumerate(products[:2]):
                qty = line_qtys[li]
                rate = round(80 + i * 5 + li * 2, 2)
                packs = max(1, int(qty // 25))
                cur.execute(
                    """
                    INSERT INTO invoice_line_items
                        (invoice_id, product_no, description_of_goods, product_name, ci_name,
                         no_of_packs, pack_unit, total_qty, quantity, unit, uom,
                         price_per_uom, rate, amount, sort_order)
                    VALUES (%s,%s,%s,%s,%s,%s,'Bags',%s,%s,'Kgs','Kgs',%s,%s,%s,%s)
                    RETURNING id
                    """,
                    (
                        inv_id,
                        f"SKU-DEMO-{i}{li}",
                        prod[0],
                        prod[0],
                        prod[0],
                        packs,
                        qty,
                        qty,
                        rate,
                        rate,
                        round(qty * rate, 2),
                        li,
                    ),
                )
                inv_line_ids.append(int(cur.fetchone()["id"]))

            # Inventory IN linked to invoice quantities
            for li, prod in enumerate(products[:2]):
                qty = line_qtys[li]
                cur.execute(
                    """
                    INSERT INTO inventory_in
                        (product_name, product, qty, party_name, invoice_number,
                         received_date, import_run_id, company_id, location, txn_type)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'store','purchase')
                    """,
                    (
                        prod[0],
                        prod[1],
                        qty,
                        sup_name,
                        inv_no,
                        inv_date,
                        int(run_in) if str(run_in).isdigit() else None,
                        demo_id,
                    ),
                )
                stock_by_product[prod[0]] = stock_by_product.get(prod[0], 0) + qty

            # Pallets + zone placements from first invoice line
            line_id = inv_line_ids[0]
            prod0 = products[0]
            qty0 = line_qtys[0]
            bags_per_pallet = 20.0
            qty_per_bag = 25.0
            bags = max(1, int(round(qty0 / qty_per_bag)))
            full_pallets = max(1, bags // int(bags_per_pallet))
            zone = f"Zone-{chr(64 + ((i - 1) % 4) + 1)}"
            for seq in range(1, full_pallets + 1):
                pid = f"PLT-DEMO-{i:03d}-{seq:03d}"
                cur.execute(
                    "SELECT id FROM pallet_records WHERE company_id=%s AND pallet_id=%s",
                    (demo_id, pid),
                )
                if cur.fetchone():
                    continue
                cur.execute(
                    """
                    INSERT INTO pallet_records
                        (pallet_id, invoice_id, line_id, pallet_seq, is_leftover,
                         bags, total_qty, uom, product_name, invoice_number, po_number,
                         grade, confirmed_zone, placed_at, created_at,
                         total_pallets, qty_per_bag, bags_per_pallet, pallet_status, company_id)
                    VALUES (
                        %s,%s,%s,%s,0,
                        %s,%s,'Kgs',%s,%s,%s,
                        'A',%s,%s,%s,
                        %s,%s,%s,'placed',%s
                    )
                    """,
                    (
                        pid,
                        inv_id,
                        line_id,
                        seq,
                        bags_per_pallet,
                        round(bags_per_pallet * qty_per_bag, 2),
                        prod0[0],
                        inv_no,
                        voucher,
                        zone,
                        _now(),
                        _now(),
                        full_pallets,
                        qty_per_bag,
                        bags_per_pallet,
                        demo_id,
                    ),
                )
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
                        f"PLT-DEMO-{i:03d}",
                        prod0[0],
                        inv_no,
                        voucher,
                        zone,
                        zone,
                        _now(),
                        bags_per_pallet,
                        demo_id,
                    ),
                )

        # Consumption OUT for production
        for i, prod in enumerate(products[:3], start=1):
            out_qty = round(10 + i * 5, 2)
            purpose_note = f"Production Consumption DEMO-{i}"
            cur.execute(
                """
                SELECT id FROM inventory_out
                 WHERE company_id=%s AND product_name=%s AND notes=%s
                """,
                (demo_id, prod[0], purpose_note),
            )
            if cur.fetchone():
                continue
            cur.execute(
                """
                INSERT INTO inventory_out
                    (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                     output_product, date, is_valid_master, import_run_id, company_id,
                     location, txn_type, notes)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'1',%s,%s,'store','production',%s)
                """,
                (
                    prod[0],
                    prod[1],
                    out_qty,
                    "Demo Plastics Industries",
                    f"DM-IND-{i:03d}",
                    products[5][0],
                    (today - timedelta(days=5)).isoformat(),
                    run_out,
                    demo_id,
                    purpose_note,
                ),
            )
            stock_by_product[prod[0]] = max(0, stock_by_product.get(prod[0], 0) - out_qty)

        # Reconcile stock totals after in/out
        for pname, total in stock_by_product.items():
            cur.execute(
                """
                UPDATE inventory_stock
                   SET total_available = %s, last_stock_update = %s
                 WHERE company_id = %s AND product = %s
                """,
                (str(round(total, 2)), today.isoformat(), demo_id, pname),
            )

        # Grade-wise summary / product breakdown (dashboard)
        cur.execute(
            "SELECT id FROM ims_summary WHERE company_id=%s LIMIT 1",
            (demo_id,),
        )
        if not cur.fetchone():
            active_qty = round(sum(stock_by_product.values()), 2)
            cur.execute(
                """
                INSERT INTO ims_summary
                    (id, total_stock_cost, active_qty, active_value, slow_qty, slow_value,
                     dead_qty, dead_value, stock_date, import_run_id, company_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    _next_id(cur, "ims_summary"),
                    str(round(active_qty * 95, 2)),
                    str(active_qty),
                    str(round(active_qty * 95, 2)),
                    "0",
                    "0",
                    "0",
                    "0",
                    today.isoformat(),
                    run_summary,
                    demo_id,
                ),
            )
        for pname, qty in list(stock_by_product.items())[:5]:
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
                    (
                        pname,
                        "Demo Plastics Industries",
                        today.isoformat(),
                        float(qty),
                        demo_id,
                    ),
                )

        # Production PI → sheet → job card → partial dispatch
        fg = products[5]
        pi_no = "DM-PI-0001"
        order_qty = 500.0
        produced = 320.0
        remaining = order_qty - produced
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
                        'Demo Approver','Synthetic demo PI',%s)
                """,
                (
                    today - timedelta(days=14),
                    pi_no,
                    "Demo Plastics Industries",
                    fg[0],
                    order_qty,
                    1.25,
                    order_qty * 1.25,
                    demo_id,
                ),
            )

        pi_key = f"{pi_no}||{fg[0]}"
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
                    fg[0],
                    order_qty,
                    produced,
                    remaining,
                    pi_key,
                    today - timedelta(days=10),
                    "Partial dispatch DEMO-EXP-0001",
                    "Synthetic demo export",
                    demo_id,
                ),
            )
            sheet_id = int(cur.fetchone()["id"])
        else:
            sheet_id = int(sheet["id"])

        cur.execute(
            "SELECT id FROM production_job_cards WHERE company_id=%s AND job_card_no=%s",
            (demo_id, "DM-JC-0001"),
        )
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO production_job_cards
                    (job_card_no, production_sheet_id, pi_no, product_name, order_qty,
                     remaining_qty, unit, confirm_date, machine, operator_name,
                     shift_supervisor, lot_number, job_date, shift, status,
                     production_qty, actual_qty, production_status, company_id)
                VALUES (%s,%s,%s,%s,%s,%s,'Pcs',%s,'M-01','Demo Operator',
                        'Demo Supervisor','LOT-DEMO-001',%s,'Day','in_progress',
                        %s,%s,'partial',%s)
                """,
                (
                    "DM-JC-0001",
                    sheet_id,
                    pi_no,
                    fg[0],
                    order_qty,
                    remaining,
                    today - timedelta(days=10),
                    today - timedelta(days=7),
                    produced,
                    produced,
                    demo_id,
                ),
            )

        # FG inventory in from production; partial dispatch out
        cur.execute(
            """
            SELECT id FROM inventory_in
             WHERE company_id=%s AND invoice_number=%s AND product_name=%s
            """,
            (demo_id, "PROD-DM-JC-0001", fg[0]),
        )
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO inventory_in
                    (product_name, product, qty, party_name, invoice_number,
                     received_date, import_run_id, company_id, location, txn_type,
                     production_ref_type, production_ref_id, notes)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'store','production','job_card','DM-JC-0001',%s)
                """,
                (
                    fg[0],
                    fg[1],
                    produced,
                    "Demo Plastics Industries",
                    "PROD-DM-JC-0001",
                    (today - timedelta(days=6)).isoformat(),
                    int(run_in) if str(run_in).isdigit() else None,
                    demo_id,
                    "Finished goods from demo job card",
                ),
            )
        dispatch_qty = 180.0
        cur.execute(
            """
            SELECT id FROM inventory_out
             WHERE company_id=%s AND indent_no=%s
            """,
            (demo_id, "DEMO-EXP-0001"),
        )
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO inventory_out
                    (product_name, sku_code, dispatch_qty, handover_to, indent_no,
                     output_product, date, is_valid_master, import_run_id, company_id,
                     location, txn_type, notes)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'1',%s,%s,'store','export',%s)
                """,
                (
                    fg[0],
                    fg[1],
                    dispatch_qty,
                    "Export Customer Demo",
                    "DEMO-EXP-0001",
                    fg[0],
                    (today - timedelta(days=2)).isoformat(),
                    run_out,
                    demo_id,
                    "Partial export dispatch — synthetic",
                ),
            )
            cur.execute(
                """
                UPDATE inventory_stock
                   SET total_available = %s, last_stock_update = %s
                 WHERE company_id = %s AND product = %s
                """,
                (
                    str(round(produced - dispatch_qty, 2)),
                    today.isoformat(),
                    demo_id,
                    fg[0],
                ),
            )

        con.commit()
        return {
            "ok": True,
            "demo_company_id": demo_id,
            "user": {k: user[k] for k in ("username", "password", "full_name", "company_id")},
            "suppliers": len(suppliers),
            "products": len(products),
            "pos": len(po_ids),
            "invoices": len(inv_ids) if inv_ids else len(po_ids),
        }
    except Exception:
        con.rollback()
        raise
    finally:
        tenancy.clear_request_company_id()
        con.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Seed ForgeOS demo tenant")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete demo-tenant data then reseed (never touches Satyam)",
    )
    args = parser.parse_args(argv)
    result = seed_demo_dataset(reset=args.reset)
    u = result["user"]
    print("Demo tenant ready.")
    print(f"  Company: {tenancy.DEMO_COMPANY_NAME}")
    print(f"  Username: {u['username']}")
    print(f"  Password: {u['password']}")
    print(f"  POs seeded: {result['pos']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

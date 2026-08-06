#!/usr/bin/env python3
"""
One-off: convert old shift-handover Store→WIP transfers back into plain Store Outs.

Background
----------
Selecting "D&N Shift" / "Day Shift" on Store Out used to reroute the whole
submission into an auto-dispatched store_to_wip transfer, so the material left
Store and turned up in WIP. That linkage was wrong and has been removed
(commit "Treat D&N / Day shift as an ordinary Store Out"), but transfers created
while it was live are still in the data.

What a dispatched store_to_wip transfer left behind:
  * inventory_out  @ store  — txn_type='transfer_out', transfer_id set,
                              handover_to already holds the shift name
  * inventory_in   @ wip    — only if the WIP receipt was confirmed
  * ims_transfers  + ims_transfer_lines

So the Store Out is already almost a normal out; what has to go is the WIP
arrival, the transfer bookkeeping, and the transfer_* tagging on the Out row.

This script therefore, per transfer:
  1. deletes the WIP inventory_in rows      (material never should have arrived)
  2. rewrites the Store inventory_out rows  (txn_type -> 'dispatch',
                                             transfer_* columns cleared)
  3. deletes ims_transfer_lines + ims_transfers

The Out rows themselves are KEPT — the stock genuinely left Store, that part was
always right. Quantities, dates, products and handover names are untouched.

Usage
-----
    export SUPABASE_DB_URL=...
    python3 fix_shift_transfers.py                 # dry run, changes nothing
    python3 fix_shift_transfers.py --apply         # commit
    python3 fix_shift_transfers.py --ids 8,9,16    # override the id list

Dry run is the default on purpose: read the report and confirm the transfers
listed are the ones you mean before running with --apply.
"""

from __future__ import annotations

import argparse
import sys

import ims_locations as loc
import ims_transfers as tr
import tenancy

DEFAULT_IDS = [8, 9, 16, 20, 21, 22, 23, 24, 25]


def _fetch(cur, sql, params):
    cur.execute(sql, params)
    return cur.fetchall() or []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="commit (default is a dry run)")
    ap.add_argument("--ids", default=",".join(str(i) for i in DEFAULT_IDS),
                    help="comma-separated ims_transfers ids")
    args = ap.parse_args()

    try:
        ids = sorted({int(x) for x in args.ids.split(",") if x.strip()})
    except ValueError:
        print("--ids must be a comma-separated list of integers", file=sys.stderr)
        return 2
    if not ids:
        print("no ids given", file=sys.stderr)
        return 2

    con = tenancy._raw_conn()
    try:
        tenancy.enable_tenant_bypass(con)
        cur = con.cursor()

        transfers = _fetch(
            cur,
            "SELECT * FROM ims_transfers WHERE id = ANY(%s) ORDER BY id",
            (ids,),
        )
        found = {int(t["id"]) for t in transfers}
        missing = [i for i in ids if i not in found]
        if missing:
            print(f"!! not found, skipping: {missing}\n")

        wrong_dir = [int(t["id"]) for t in transfers if t["direction"] != tr.DIR_STORE_TO_WIP]
        if wrong_dir:
            print(f"!! REFUSING: these are not store_to_wip transfers: {wrong_dir}")
            print("   Re-run with --ids limited to the Store -> WIP ones.")
            return 1

        if not transfers:
            print("nothing to do")
            return 0

        print("=" * 78)
        print(f"{'ID':>4}  {'STATUS':<12} {'SHIFT':<14} {'REQUESTED':<12} {'OUT':>4} {'WIP IN':>7}")
        print("-" * 78)

        total_out = total_in = 0
        for t in transfers:
            tid = int(t["id"])
            outs = _fetch(cur, "SELECT id, product_name, dispatch_qty, handover_to, date, location "
                               "FROM inventory_out WHERE transfer_id = %s ORDER BY id", (tid,))
            ins = _fetch(cur, "SELECT id, product_name, qty, location "
                              "FROM inventory_in WHERE transfer_id = %s ORDER BY id", (tid,))
            total_out += len(outs)
            total_in += len(ins)
            print(f"{tid:>4}  {str(t['status']):<12} {str(t.get('shift') or '—'):<14} "
                  f"{str(t.get('requested_date') or '—'):<12} {len(outs):>4} {len(ins):>7}")
            for o in outs:
                print(f"        out#{o['id']:<6} {o['product_name'][:28]:<28} "
                      f"{o['dispatch_qty']:>10}  @{o['location']}  handover={o['handover_to']!r}")
            for i in ins:
                print(f"        IN #{i['id']:<6} {i['product_name'][:28]:<28} "
                      f"{i['qty']:>10}  @{i['location']}   <-- will be DELETED")

        print("-" * 78)
        print(f"{len(transfers)} transfer(s): {total_out} Store Out row(s) to normalise, "
              f"{total_in} WIP In row(s) to delete")
        print("=" * 78)

        # ── Mutations ──
        del_in = _fetch(
            cur,
            "DELETE FROM inventory_in WHERE transfer_id = ANY(%s) RETURNING id",
            (list(found),),
        )
        cur.execute(
            """
            UPDATE inventory_out
               SET txn_type = %s,
                   transfer_id = NULL,
                   transfer_line_id = NULL,
                   transfer_direction = NULL
             WHERE transfer_id = ANY(%s)
            """,
            (loc.TXN_DISPATCH, list(found)),
        )
        n_out = cur.rowcount
        cur.execute("DELETE FROM ims_transfer_lines WHERE transfer_id = ANY(%s)", (list(found),))
        n_lines = cur.rowcount
        cur.execute("DELETE FROM ims_transfers WHERE id = ANY(%s)", (list(found),))
        n_tr = cur.rowcount

        print(f"deleted {len(del_in)} WIP inventory_in row(s)")
        print(f"normalised {n_out} Store inventory_out row(s) -> txn_type='{loc.TXN_DISPATCH}', transfer_* cleared")
        print(f"deleted {n_lines} transfer line(s) and {n_tr} transfer(s)")

        if args.apply:
            con.commit()
            print("\nAPPLIED and committed.")
        else:
            con.rollback()
            print("\nDRY RUN — rolled back, nothing changed. Re-run with --apply to commit.")
        return 0
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())

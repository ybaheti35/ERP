#!/usr/bin/env python3
"""
Export the ForgeOS model to an editable workbook.

    python3 pitch-deck/model/export_workbook.py

Produces model/ForgeOS-Model.xlsx with:
    Read me            what this is and how to change it
    Assumptions        every driver, editable, grouped
    Management         full five-year build
    Conservative       full five-year build
    Upside             full five-year build
    Unit economics     blended target economics
    Market             bottom-up TAM / SAM / SOM derivation

The workbook is a *snapshot for reading and editing by hand*. The Python model in
forgeos_model.py remains the source of truth: change deck_assumptions.json, re-run
the model, re-run the charts, rebuild the deck, then re-export this workbook.
"""

from __future__ import annotations

import csv
import json
import os

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, "outputs")
XLSX = os.path.join(HERE, "ForgeOS-Model.xlsx")

INK = "FF0A0E13"
EMBER = "FFD9480F"
STEEL = "FF33628C"
MUTED = "FF7C776F"
HEAD_FILL = PatternFill("solid", fgColor="FFF2EFEA")
ACCENT_FILL = PatternFill("solid", fgColor="FFFBE3D0")
THIN = Side(style="thin", color="FFDDD8D0")


def style_header(ws, row=1, cols=None):
    cols = cols or ws.max_column
    for c in range(1, cols + 1):
        cell = ws.cell(row=row, column=c)
        cell.font = Font(name="IBM Plex Sans", size=10, bold=True, color=INK)
        cell.fill = HEAD_FILL
        cell.border = Border(bottom=Side(style="medium", color=INK))
        cell.alignment = Alignment(vertical="bottom", wrap_text=True)


def autosize(ws, first=14, rest=15, maxw=64):
    widths = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            widths[cell.column] = max(widths.get(cell.column, 0), len(str(cell.value)))
    for col, w in widths.items():
        base = first if col == 1 else rest
        ws.column_dimensions[get_column_letter(col)].width = min(max(base, w + 2), maxw)


def sheet_readme(wb, assumptions):
    ws = wb.create_sheet("Read me")
    lines = [
        ("ForgeOS — five-year operating model", 16, True, INK),
        ("", 11, False, INK),
        ("Illustrative. Not a forecast, not audited, not historical performance.", 11, True, EMBER),
        ("", 11, False, INK),
        ("What this workbook is", 12, True, INK),
        ("A readable snapshot of the model that generates every financial figure in the ForgeOS deck.", 11, False, INK),
        ("", 11, False, INK),
        ("The source of truth", 12, True, INK),
        ("pitch-deck/data/deck_assumptions.json   — every editable driver", 11, False, STEEL),
        ("pitch-deck/model/forgeos_model.py       — the model itself", 11, False, STEEL),
        ("", 11, False, INK),
        ("To change a number", 12, True, INK),
        ("1.  Edit pitch-deck/data/deck_assumptions.json", 11, False, INK),
        ("2.  python3 pitch-deck/model/forgeos_model.py", 11, False, INK),
        ("3.  python3 pitch-deck/charts/make_charts.py", 11, False, INK),
        ("4.  node pitch-deck/src/build.js", 11, False, INK),
        ("5.  python3 pitch-deck/model/export_workbook.py   (refreshes this file)", 11, False, INK),
        ("", 11, False, INK),
        ("What the model does NOT cover", 12, True, INK),
        ("Working capital, taxes, depreciation, financing cost and foreign exchange.", 11, False, INK),
        ("This is an operating model, not a three-statement forecast.", 11, False, INK),
        ("", 11, False, INK),
        ("Consistency guarantees enforced by the model", 12, True, INK),
        ("· New-logo counts are checked against modelled sales and delivery capacity (see capacity_check.txt).", 11, False, INK),
        ("· Customer acquisition cost is derived from modelled sales and marketing spend, not asserted.", 11, False, INK),
        ("· Lifetime value is capped at a five-year horizon.", 11, False, INK),
        ("· Revenue is recognised with a half-year convention on everything added or lost in-year.", 11, False, INK),
        ("· Churn reduces ending customers and ending ARR; expansion feeds net revenue retention.", 11, False, INK),
        ("· Gross margin reflects real implementation cost, falling with the templating learning curve.", 11, False, INK),
        ("", 11, False, INK),
        (f"Generated from deck_assumptions.json dated {assumptions['_meta']['created']}", 10, False, MUTED),
    ]
    for i, (txt, size, bold, colour) in enumerate(lines, start=1):
        c = ws.cell(row=i, column=1, value=txt)
        c.font = Font(name="IBM Plex Sans", size=size, bold=bold, color=colour)
    ws.column_dimensions["A"].width = 100
    return ws


def flatten(prefix, obj, rows, note=None):
    """Depth-first flatten of the assumption tree into (path, value, note) rows."""
    if isinstance(obj, dict):
        if "value" in obj and "_class" in obj:
            rows.append((prefix, obj["value"], obj.get("_class", ""), obj.get("_note", "")))
            return
        for k, v in obj.items():
            if k.startswith("_"):
                continue
            flatten(f"{prefix}.{k}" if prefix else k, v, rows)
    elif isinstance(obj, list):
        if obj and isinstance(obj[0], dict):
            for i, item in enumerate(obj):
                flatten(f"{prefix}[{i}]", item, rows)
        else:
            rows.append((prefix, ", ".join(str(x) for x in obj), "", ""))
    else:
        rows.append((prefix, obj, "", ""))


def sheet_assumptions(wb, a):
    ws = wb.create_sheet("Assumptions")
    ws.append(["Driver", "Value", "Class", "Note"])
    style_header(ws)
    skip = {"design", "_meta"}
    for section, body in a.items():
        if section in skip:
            continue
        rows: list = []
        flatten("", body, rows)
        ws.append([])
        head = ws.cell(row=ws.max_row + 1, column=1, value=section.upper().replace("_", " "))
        head.font = Font(name="IBM Plex Mono", size=10, bold=True, color=EMBER)
        head.fill = ACCENT_FILL
        for path, value, cls, note in rows:
            ws.append([path, value, cls, note])
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if cell.font.bold:
                continue
            cell.font = Font(name="IBM Plex Sans", size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=(cell.column == 4))
    autosize(ws, first=48, rest=18)
    ws.column_dimensions["D"].width = 64
    ws.freeze_panes = "A2"
    return ws


LABELS = {
    "beginning_customers": "Beginning customers",
    "new_customers": "New customers",
    "churned_customers": "Churned customers",
    "ending_customers": "Ending customers",
    "avg_customers": "Average customers",
    "logo_churn_pct": "Annual logo churn",
    "gross_expansion_pct": "Gross expansion on base",
    "net_revenue_retention": "Net revenue retention",
    "new_logo_acv_lakh": "New-logo recurring ACV (₹ L)",
    "blended_ending_acv_lakh": "Blended ACV, installed base (₹ L)",
    "onboarding_fee_lakh": "Blended onboarding fee (₹ L)",
    "beginning_arr_lakh": "Beginning ARR (₹ L)",
    "new_arr_lakh": "New ARR (₹ L)",
    "expansion_arr_lakh": "Expansion ARR (₹ L)",
    "churned_arr_lakh": "Churned ARR (₹ L)",
    "intelligence_arr_lakh": "Intelligence ARR (₹ L)",
    "agent_arr_lakh": "Agent ARR (₹ L)",
    "ending_arr_lakh": "Ending ARR (₹ L)",
    "subscription_revenue_lakh": "Subscription revenue (₹ L)",
    "intelligence_revenue_lakh": "of which intelligence + agents (₹ L)",
    "implementation_revenue_lakh": "Implementation revenue (₹ L)",
    "total_revenue_lakh": "Total revenue (₹ L)",
    "total_revenue_cr": "Total revenue (₹ cr)",
    "recurring_revenue_pct": "Recurring share of revenue",
    "software_cogs_lakh": "Software cost of revenue (₹ L)",
    "implementation_cogs_lakh": "Implementation cost of revenue (₹ L)",
    "gross_profit_lakh": "Gross profit (₹ L)",
    "software_gross_margin": "Software gross margin",
    "implementation_gross_margin": "Implementation gross margin",
    "blended_gross_margin": "Blended gross margin",
    "sales_marketing_lakh": "Sales & marketing (₹ L)",
    "research_dev_lakh": "Research & development (₹ L)",
    "customer_success_lakh": "Customer success & delivery bench (₹ L)",
    "g_and_a_lakh": "General & administrative (₹ L)",
    "total_opex_lakh": "Total operating expense (₹ L)",
    "ebitda_lakh": "Operating result / EBITDA (₹ L)",
    "ebitda_margin": "Operating margin",
    "headcount_total": "Headcount, end of year",
    "hc_engineering": "  Engineering",
    "hc_ai_research": "  AI / applied research",
    "hc_sales_ae": "  Account executives",
    "hc_sales_sdr": "  Sales development",
    "hc_delivery": "  Implementation",
    "hc_customer_success": "  Customer success",
    "hc_g_and_a": "  G&A",
    "partner_delivered_share": "Partner-delivered share of implementations",
    "cac_derived_lakh": "CAC, derived from S&M spend (₹ L)",
    "cac_assumed_lakh": "CAC, assumption band cross-check (₹ L)",
    "ltv_5yr_lakh": "LTV, five-year capped (₹ L)",
    "ltv_5yr_expansion_lakh": "LTV with expansion (₹ L)",
    "ltv_cac": "LTV / CAC",
    "ltv_cac_with_expansion": "LTV / CAC with expansion",
    "cac_payback_months": "CAC payback (months)",
    "magic_number": "Magic number",
}

SECTION_BREAKS = {
    "beginning_customers": "CUSTOMERS",
    "new_logo_acv_lakh": "CONTRACT VALUE",
    "beginning_arr_lakh": "RECURRING REVENUE BRIDGE",
    "subscription_revenue_lakh": "REVENUE",
    "software_cogs_lakh": "COST OF REVENUE AND MARGIN",
    "sales_marketing_lakh": "OPERATING EXPENSE",
    "headcount_total": "HEADCOUNT",
    "cac_derived_lakh": "EFFICIENCY",
}

PCT_KEYS = {
    "logo_churn_pct", "gross_expansion_pct", "net_revenue_retention",
    "recurring_revenue_pct", "software_gross_margin", "implementation_gross_margin",
    "blended_gross_margin", "ebitda_margin", "partner_delivered_share",
}


def sheet_scenario(wb, name, csv_path):
    with open(csv_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    ws = wb.create_sheet(name)
    ws.append(["Driver", "Year 1", "Year 2", "Year 3", "Year 4", "Year 5"])
    style_header(ws)

    for key, label in LABELS.items():
        if key not in rows[0]:
            continue
        if key in SECTION_BREAKS:
            ws.append([])
            c = ws.cell(row=ws.max_row + 1, column=1, value=SECTION_BREAKS[key])
            c.font = Font(name="IBM Plex Mono", size=9, bold=True, color=EMBER)
            c.fill = ACCENT_FILL
        vals = []
        for r in rows:
            raw = r[key]
            try:
                vals.append(float(raw))
            except (TypeError, ValueError):
                vals.append(raw or "")
        ws.append([label] + vals)
        last = ws.max_row
        bold = label.startswith(("Ending", "Total", "Blended gross", "Operating result", "Headcount"))
        ws.cell(row=last, column=1).font = Font(name="IBM Plex Sans", size=10, bold=bold)
        for c in range(2, 7):
            cell = ws.cell(row=last, column=c)
            cell.font = Font(name="IBM Plex Mono", size=10, bold=bold)
            cell.alignment = Alignment(horizontal="right")
            if key in PCT_KEYS:
                cell.number_format = "0%"
            elif isinstance(cell.value, float):
                cell.number_format = "#,##0.00" if abs(cell.value) < 100 else "#,##0"
            cell.border = Border(bottom=THIN)

    autosize(ws, first=44, rest=14)
    ws.freeze_panes = "B2"
    return ws


def sheet_json(wb, name, path, title):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    ws = wb.create_sheet(name)
    ws.append([title, ""])
    style_header(ws, cols=2)
    rows: list = []
    flatten("", data, rows)
    for path_, value, _cls, _note in rows:
        ws.append([path_, value])
    for row in ws.iter_rows(min_row=2):
        row[0].font = Font(name="IBM Plex Sans", size=10)
        row[1].font = Font(name="IBM Plex Mono", size=10)
        row[1].alignment = Alignment(horizontal="left", wrap_text=True)
    autosize(ws, first=46, rest=70)
    return ws


def main():
    with open(os.path.join(ROOT, "data", "deck_assumptions.json"), encoding="utf-8") as fh:
        a = json.load(fh)

    wb = Workbook()
    wb.remove(wb.active)

    sheet_readme(wb, a)
    sheet_assumptions(wb, a)
    for label, scen in (("Management", "management"),
                        ("Conservative", "conservative"),
                        ("Upside", "upside")):
        sheet_scenario(wb, label, os.path.join(OUT, f"model_{scen}.csv"))
    sheet_json(wb, "Unit economics", os.path.join(OUT, "unit_economics.json"),
               "Blended target unit economics — illustrative")
    sheet_json(wb, "Market", os.path.join(OUT, "market_model.json"),
               "Bottom-up market derivation")

    wb.save(XLSX)
    print(f"Wrote {XLSX}")


if __name__ == "__main__":
    main()

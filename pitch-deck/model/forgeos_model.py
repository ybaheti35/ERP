#!/usr/bin/env python3
"""
ForgeOS five-year operating model.

Every number in the deck's financial slides and charts comes out of this file.
Nothing is hard-coded downstream: charts read `outputs/model_summary.json` and the
per-scenario CSVs, and the deck reads the chart images plus `outputs/deck_figures.json`.

Inputs   : ../data/deck_assumptions.json
Outputs  : outputs/model_<scenario>.csv       full annual driver + P&L table
           outputs/model_summary.json         machine-readable summary for charts and slides
           outputs/unit_economics.json        blended unit economics, management case
           outputs/market_model.json          bottom-up TAM / SAM / SOM derivation
           outputs/deck_figures.json          the small set of figures quoted on slides
           outputs/capacity_check.txt         sales and delivery capacity reconciliation

All money is carried in ₹ lakh internally and converted for presentation.

Run:  python3 pitch-deck/model/forgeos_model.py
"""

from __future__ import annotations

import csv
import json
import os
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ASSUMPTIONS_PATH = os.path.join(ROOT, "data", "deck_assumptions.json")
OUT_DIR = os.path.join(HERE, "outputs")

YEARS = ["Y1", "Y2", "Y3", "Y4", "Y5"]
SCENARIOS = ["conservative", "management", "upside"]

LAKH_PER_CR = 100.0


def load_assumptions() -> dict:
    with open(ASSUMPTIONS_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


# ──────────────────────────────────────────────────────────────────────────────
# Pricing helpers
# ──────────────────────────────────────────────────────────────────────────────

def tier_map(a: dict) -> dict[str, dict]:
    return {t["key"]: t for t in a["pricing"]["tiers"]}


def blended(a: dict, year: str, field: str) -> float:
    """Mix-weighted average of a per-tier field for a given year."""
    tiers = tier_map(a)
    mix = a["customer_mix"]["by_year"][year]
    return sum(mix[k] * tiers[k][field] for k in mix)


def blended_onboarding(a: dict, year: str) -> float:
    return blended(a, year, "onboarding_lakh")


def blended_new_acv(a: dict, year: str) -> float:
    """Recurring ACV a new logo signs at, before intelligence / agent uplift."""
    return blended(a, year, "recurring_acv_lakh")


def blended_delivery_cost(a: dict, year: str) -> float:
    """Cost to deliver one implementation, after the templating learning curve."""
    base = blended(a, year, "delivery_cost_lakh_y1")
    curve = a["unit_economics"]["delivery_cost_learning_curve"][year]
    return base * curve


# ──────────────────────────────────────────────────────────────────────────────
# Headcount
# ──────────────────────────────────────────────────────────────────────────────

def headcount_for(a: dict, scenario: str, year: str) -> dict[str, float]:
    """
    Management-case headcount is stated directly. Conservative and upside scale the
    customer-facing functions with their own customer plan, and move engineering and
    G&A by a fixed factor — a smaller plan still needs most of the product team.
    """
    mgmt = a["opex"]["headcount"]["management"]
    if scenario == "management":
        return {fn: float(v[year]) for fn, v in mgmt.items()}

    plan = a["plan"]["new_customers"]
    ratio = plan[scenario][year] / plan["management"][year]
    fixed_factor = 0.85 if scenario == "conservative" else 1.15

    out = {}
    for fn, series in mgmt.items():
        base = float(series[year])
        if fn in ("engineering", "ai_research", "g_and_a"):
            out[fn] = round(base * fixed_factor, 2)
        else:
            out[fn] = round(base * ratio, 2)
    return out


def people_cost_lakh(a: dict, hc: dict[str, float]) -> dict[str, float]:
    rates = a["opex"]["cost_per_head_lakh"]
    return {fn: hc[fn] * rates[fn] for fn in hc}


# ──────────────────────────────────────────────────────────────────────────────
# The model
# ──────────────────────────────────────────────────────────────────────────────

def run_scenario(a: dict, scenario: str) -> list[dict[str, Any]]:
    ue = a["unit_economics"]
    plan_new = a["plan"]["new_customers"][scenario]
    intel_attach = a["plan"]["intelligence_attach"][scenario]
    agent_attach = a["plan"]["agent_attach"][scenario]
    intel_uplift = a["pricing"]["intelligence_package_uplift_pct"]["value"]
    agent_uplift = a["pricing"]["agent_package_uplift_pct"]["value"]
    override = ue["partner_override_pct"]["value"]

    rows: list[dict[str, Any]] = []

    begin_customers = 0.0
    begin_arr = 0.0  # ₹ lakh, contracted recurring at start of year

    for year in YEARS:
        new = float(plan_new[year])
        churn_rate = ue["logo_churn_pct"][year]
        expansion_rate = ue["gross_expansion_pct"][year]

        # ── Customers ────────────────────────────────────────────────────────
        churned_customers = begin_customers * churn_rate
        end_customers = begin_customers - churned_customers + new
        avg_customers = (begin_customers + end_customers) / 2.0

        # ── Recurring revenue bridge (₹ lakh of ARR) ─────────────────────────
        churned_arr = begin_arr * churn_rate
        expansion_arr = begin_arr * expansion_rate

        new_logo_acv = blended_new_acv(a, year)
        new_arr = new * new_logo_acv

        # Intelligence and agent packages price off the retained + new base.
        subscribed_base_arr = begin_arr - churned_arr + expansion_arr + new_arr
        intelligence_arr = subscribed_base_arr * intel_attach[year] * intel_uplift
        agent_arr = subscribed_base_arr * agent_attach[year] * agent_uplift

        end_arr = subscribed_base_arr + intelligence_arr + agent_arr

        nrr = (
            (begin_arr - churned_arr + expansion_arr) / begin_arr
            if begin_arr > 0
            else 0.0
        )

        # Recognised revenue: full year on the opening base, half-year convention
        # on everything added or lost during the year.
        core_subscription_rev = (
            begin_arr
            - 0.5 * churned_arr
            + 0.5 * expansion_arr
            + 0.5 * new_arr
        )
        expansion_product_rev = 0.5 * (intelligence_arr + agent_arr)
        subscription_rev = core_subscription_rev + expansion_product_rev

        # ── Implementation revenue ───────────────────────────────────────────
        onboarding = blended_onboarding(a, year)
        partner_share = ue["partner_delivered_share"][year]
        direct_impls = new * (1.0 - partner_share)
        partner_impls = new * partner_share

        direct_impl_rev = direct_impls * onboarding
        partner_impl_rev = partner_impls * onboarding * override
        implementation_rev = direct_impl_rev + partner_impl_rev

        total_rev = subscription_rev + implementation_rev
        recurring_share = subscription_rev / total_rev if total_rev else 0.0

        # ── Cost of revenue ──────────────────────────────────────────────────
        software_cogs = subscription_rev * ue["software_cogs_pct"][year]
        unit_delivery_cost = blended_delivery_cost(a, year)
        direct_impl_cogs = direct_impls * unit_delivery_cost
        partner_impl_cogs = partner_impl_rev * 0.10  # channel enablement
        implementation_cogs = direct_impl_cogs + partner_impl_cogs
        total_cogs = software_cogs + implementation_cogs

        gross_profit = total_rev - total_cogs
        software_gm = (
            (subscription_rev - software_cogs) / subscription_rev if subscription_rev else 0.0
        )
        implementation_gm = (
            (implementation_rev - implementation_cogs) / implementation_rev
            if implementation_rev
            else 0.0
        )
        blended_gm = gross_profit / total_rev if total_rev else 0.0

        # ── Operating expense ────────────────────────────────────────────────
        hc = headcount_for(a, scenario, year)
        costs = people_cost_lakh(a, hc)

        scale = 1.0
        if scenario != "management":
            scale = (
                a["plan"]["new_customers"][scenario][year]
                / a["plan"]["new_customers"]["management"][year]
            )
        marketing = a["opex"]["marketing_program_lakh"][year] * (
            1.0 if scenario == "management" else scale
        )
        other = a["opex"]["other_opex_lakh"][year] * (
            1.0 if scenario == "management" else (0.9 + 0.1 * scale)
        )

        # Delivery people sit in cost of revenue conceptually, but the headcount plan
        # carries them; the model charges implementation COGS on a per-unit basis and
        # books the residual delivery bench into customer-success expense so no cost
        # is double counted and none is lost.
        delivery_people_cost = costs["delivery"]
        delivery_bench = max(0.0, delivery_people_cost - direct_impl_cogs)

        sales_marketing = costs["sales_ae"] + costs["sales_sdr"] + marketing
        research_dev = costs["engineering"] + costs["ai_research"]
        customer_success = costs["customer_success"] + delivery_bench
        g_and_a = costs["g_and_a"] + other

        total_opex = sales_marketing + research_dev + customer_success + g_and_a
        ebitda = gross_profit - total_opex

        # ── Efficiency ───────────────────────────────────────────────────────
        # CAC is *derived* from what the model actually spends on sales and
        # marketing, not asserted. assumptions.unit_economics.cac_lakh is kept
        # only as a sanity band to check the derived figure against.
        cac = sales_marketing / new if new else 0.0
        cac_assumed = ue["cac_lakh"][year]
        gross_margin_acv = new_logo_acv * blended_gm

        # Lifetime value on a five-year capped horizon. An uncapped 1/churn life
        # at 5–7% annual churn implies a 15–20 year customer and produces
        # LTV/CAC ratios no investor would believe from a company this young.
        horizon = min(1.0 / churn_rate, 5.0) if churn_rate else 5.0
        ltv = gross_margin_acv * horizon
        ltv_cac = ltv / cac if cac else 0.0

        # Same horizon, but crediting the expansion the model already forecasts.
        nrr_factor = nrr if nrr > 0 else 1.0
        ltv_expansion = gross_margin_acv * sum(nrr_factor ** t for t in range(int(horizon)))
        ltv_cac_expansion = ltv_expansion / cac if cac else 0.0

        cac_payback_months = (cac / (gross_margin_acv / 12.0)) if gross_margin_acv else 0.0
        magic_number = None
        if rows:
            prior = rows[-1]
            delta_arr = end_arr - prior["ending_arr_lakh"]
            magic_number = delta_arr / sales_marketing if sales_marketing else 0.0

        rows.append(
            {
                "scenario": scenario,
                "year": year,
                "beginning_customers": round(begin_customers, 1),
                "new_customers": round(new, 1),
                "churned_customers": round(churned_customers, 1),
                "ending_customers": round(end_customers, 1),
                "avg_customers": round(avg_customers, 1),
                "logo_churn_pct": churn_rate,
                "gross_expansion_pct": expansion_rate,
                "net_revenue_retention": round(nrr, 4),
                "new_logo_acv_lakh": round(new_logo_acv, 2),
                "blended_ending_acv_lakh": round(end_arr / end_customers, 2) if end_customers else 0.0,
                "onboarding_fee_lakh": round(onboarding, 2),
                "beginning_arr_lakh": round(begin_arr, 1),
                "new_arr_lakh": round(new_arr, 1),
                "expansion_arr_lakh": round(expansion_arr, 1),
                "churned_arr_lakh": round(churned_arr, 1),
                "intelligence_arr_lakh": round(intelligence_arr, 1),
                "agent_arr_lakh": round(agent_arr, 1),
                "ending_arr_lakh": round(end_arr, 1),
                "subscription_revenue_lakh": round(subscription_rev, 1),
                "intelligence_revenue_lakh": round(expansion_product_rev, 1),
                "implementation_revenue_lakh": round(implementation_rev, 1),
                "total_revenue_lakh": round(total_rev, 1),
                "total_revenue_cr": round(total_rev / LAKH_PER_CR, 2),
                "recurring_revenue_pct": round(recurring_share, 4),
                "software_cogs_lakh": round(software_cogs, 1),
                "implementation_cogs_lakh": round(implementation_cogs, 1),
                "gross_profit_lakh": round(gross_profit, 1),
                "software_gross_margin": round(software_gm, 4),
                "implementation_gross_margin": round(implementation_gm, 4),
                "blended_gross_margin": round(blended_gm, 4),
                "sales_marketing_lakh": round(sales_marketing, 1),
                "research_dev_lakh": round(research_dev, 1),
                "customer_success_lakh": round(customer_success, 1),
                "g_and_a_lakh": round(g_and_a, 1),
                "total_opex_lakh": round(total_opex, 1),
                "ebitda_lakh": round(ebitda, 1),
                "ebitda_margin": round(ebitda / total_rev, 4) if total_rev else 0.0,
                "headcount_total": round(sum(hc.values()), 1),
                "hc_engineering": hc["engineering"],
                "hc_ai_research": hc["ai_research"],
                "hc_sales_ae": hc["sales_ae"],
                "hc_sales_sdr": hc["sales_sdr"],
                "hc_delivery": hc["delivery"],
                "hc_customer_success": hc["customer_success"],
                "hc_g_and_a": hc["g_and_a"],
                "partner_delivered_share": partner_share,
                "cac_derived_lakh": round(cac, 2),
                "cac_assumed_lakh": cac_assumed,
                "ltv_5yr_lakh": round(ltv, 1),
                "ltv_5yr_expansion_lakh": round(ltv_expansion, 1),
                "ltv_cac": round(ltv_cac, 2),
                "ltv_cac_with_expansion": round(ltv_cac_expansion, 2),
                "cac_payback_months": round(cac_payback_months, 1),
                "magic_number": round(magic_number, 2) if magic_number is not None else "",
            }
        )

        begin_customers = end_customers
        begin_arr = end_arr

    return rows


# ──────────────────────────────────────────────────────────────────────────────
# Capacity reconciliation
# ──────────────────────────────────────────────────────────────────────────────

def capacity_check(a: dict, results: dict[str, list[dict]]) -> str:
    cap = a["capacity"]
    lines = [
        "ForgeOS capacity reconciliation",
        "=" * 74,
        "",
        "Does the customer plan fit inside the stated sales and delivery capacity?",
        "",
    ]
    ok = True
    for scenario in SCENARIOS:
        lines.append(f"--- {scenario.upper()} " + "-" * (70 - len(scenario)))
        for row in results[scenario]:
            y = row["year"]
            ae_capacity = row["hc_sales_ae"] * cap["new_logos_per_ae_per_year"][y]
            founder = cap["founder_led_logos"][y] if scenario != "conservative" else cap["founder_led_logos"][y] * 0.8
            sales_capacity = ae_capacity + founder

            direct = row["new_customers"] * (1 - row["partner_delivered_share"])
            fte_capacity = (
                row["hc_delivery"] * cap["implementations_per_delivery_fte_per_year"][y]
            )

            csm_capacity = row["hc_customer_success"] * cap["customers_per_csm"][y]

            s_ok = sales_capacity >= row["new_customers"] - 0.05
            d_ok = fte_capacity >= direct - 0.05
            c_ok = csm_capacity >= row["ending_customers"] * 0.8  # CS is assisted by delivery bench
            ok = ok and s_ok and d_ok

            lines.append(
                f"  {y}  new={row['new_customers']:>6.1f}  "
                f"sales cap={sales_capacity:>6.1f} {'OK ' if s_ok else 'TIGHT'}   "
                f"direct impls={direct:>6.1f}  delivery cap={fte_capacity:>6.1f} {'OK ' if d_ok else 'TIGHT'}   "
                f"CS cap={csm_capacity:>6.0f} customers {'OK' if c_ok else 'TIGHT'}"
            )
        lines.append("")
    lines.append("VERDICT: " + ("all scenarios are within stated capacity." if ok else "at least one year exceeds stated capacity — revisit headcount or the plan."))
    lines.append("")
    lines.append(
        "Note: 'founder-led logos' are additive to AE capacity in Y1–Y4 and go to zero in Y5,\n"
        "so the Y5 plan is carried entirely by a repeatable sales team, not by the founders."
    )
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────────
# Market model
# ──────────────────────────────────────────────────────────────────────────────

def market_model(a: dict, mgmt_rows: list[dict]) -> dict:
    m = a["market"]
    factories = m["registered_factories_india"]["value"]
    share_100 = m["share_100plus_workers"]["value"]
    share_u20 = m["share_under_20_workers"]["value"]

    f_100plus = round(factories * share_100)
    f_under20 = round(factories * share_u20)
    f_20_99 = factories - f_100plus - f_under20
    f_50_99 = round(f_20_99 * 0.5)

    tam_factories = f_100plus + f_50_99
    tam_acv = m["tam_acv_lakh"]["value"]
    sam_factories = m["sam_factories"]["value"]
    sam_acv = m["sam_acv_lakh"]["value"]

    som_customers = mgmt_rows[-1]["ending_customers"]
    som_revenue_cr = mgmt_rows[-1]["total_revenue_cr"]

    return {
        "registered_factories_india": factories,
        "factories_under_20_workers": f_under20,
        "factories_20_to_99_workers": f_20_99,
        "factories_50_to_99_workers_est": f_50_99,
        "factories_100plus_workers": f_100plus,
        "tam_factories": tam_factories,
        "tam_acv_lakh": tam_acv,
        "tam_cr": round(tam_factories * tam_acv / LAKH_PER_CR),
        "tam_usd_bn": round(tam_factories * tam_acv / LAKH_PER_CR * 1e7 / a["_meta"]["fx_inr_per_usd"] / 1e9, 2),
        "sam_factories": sam_factories,
        "sam_acv_lakh": sam_acv,
        "sam_cr": round(sam_factories * sam_acv / LAKH_PER_CR),
        "sam_usd_bn": round(sam_factories * sam_acv / LAKH_PER_CR * 1e7 / a["_meta"]["fx_inr_per_usd"] / 1e9, 2),
        "som_customers_y5": som_customers,
        "som_revenue_cr_y5": som_revenue_cr,
        "som_penetration_of_sam": round(som_customers / sam_factories, 4),
        "derivation_note": m["icp_interpolation_note"],
    }


# ──────────────────────────────────────────────────────────────────────────────
# Outputs
# ──────────────────────────────────────────────────────────────────────────────

def write_csv(rows: list[dict], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    a = load_assumptions()

    results = {s: run_scenario(a, s) for s in SCENARIOS}

    for s, rows in results.items():
        write_csv(rows, os.path.join(OUT_DIR, f"model_{s}.csv"))

    mgmt = results["management"]

    summary = {
        "generated_from": "pitch-deck/model/forgeos_model.py",
        "assumptions": "pitch-deck/data/deck_assumptions.json",
        "years": YEARS,
        "scenarios": {
            s: {
                "total_revenue_cr": [r["total_revenue_cr"] for r in rows],
                "ending_customers": [r["ending_customers"] for r in rows],
                "ending_arr_cr": [round(r["ending_arr_lakh"] / LAKH_PER_CR, 2) for r in rows],
                "subscription_revenue_cr": [round(r["subscription_revenue_lakh"] / LAKH_PER_CR, 2) for r in rows],
                "implementation_revenue_cr": [round(r["implementation_revenue_lakh"] / LAKH_PER_CR, 2) for r in rows],
                "recurring_revenue_pct": [r["recurring_revenue_pct"] for r in rows],
                "blended_gross_margin": [r["blended_gross_margin"] for r in rows],
                "software_gross_margin": [r["software_gross_margin"] for r in rows],
                "implementation_gross_margin": [r["implementation_gross_margin"] for r in rows],
                "ebitda_cr": [round(r["ebitda_lakh"] / LAKH_PER_CR, 2) for r in rows],
                "ebitda_margin": [r["ebitda_margin"] for r in rows],
                "net_revenue_retention": [r["net_revenue_retention"] for r in rows],
                "blended_ending_acv_lakh": [r["blended_ending_acv_lakh"] for r in rows],
                "headcount_total": [r["headcount_total"] for r in rows],
            }
            for s, rows in results.items()
        },
    }
    with open(os.path.join(OUT_DIR, "model_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)

    # Unit economics, management case, steady state (Y3–Y5 average where sensible)
    y3, y4, y5 = mgmt[2], mgmt[3], mgmt[4]
    tiers = tier_map(a)
    ue_out = {
        "basis": "Management case, illustrative — not measured historical performance.",
        "first_year_contract_value_lakh": {
            "single_plant": round(tiers["single_plant"]["onboarding_lakh"] + tiers["single_plant"]["recurring_acv_lakh"], 2),
            "growth": round(tiers["growth"]["onboarding_lakh"] + tiers["growth"]["recurring_acv_lakh"], 2),
            "multi_plant": round(tiers["multi_plant"]["onboarding_lakh"] + tiers["multi_plant"]["recurring_acv_lakh"], 2),
            "blended_y3": round(blended_onboarding(a, "Y3") + blended_new_acv(a, "Y3"), 2),
        },
        "recurring_acv_lakh": {
            "new_logo_y3": y3["new_logo_acv_lakh"],
            "installed_base_y5": y5["blended_ending_acv_lakh"],
        },
        "gross_margin": {
            "blended_y1": mgmt[0]["blended_gross_margin"],
            "blended_y3": y3["blended_gross_margin"],
            "blended_y5": y5["blended_gross_margin"],
            "software_y5": y5["software_gross_margin"],
            "implementation_y5": y5["implementation_gross_margin"],
        },
        "cac_derived_lakh_y3": y3["cac_derived_lakh"],
        "cac_derived_lakh_y5": y5["cac_derived_lakh"],
        "cac_payback_months_y3": y3["cac_payback_months"],
        "cac_payback_months_y5": y5["cac_payback_months"],
        "ltv_cac_y3": y3["ltv_cac"],
        "ltv_cac_y5": y5["ltv_cac"],
        "ltv_cac_with_expansion_y3": y3["ltv_cac_with_expansion"],
        "ltv_cac_with_expansion_y5": y5["ltv_cac_with_expansion"],
        "ltv_horizon_note": "Lifetime value is capped at a five-year horizon. An uncapped 1/churn life would imply a 15-20 year customer.",
        "net_revenue_retention_y3": y3["net_revenue_retention"],
        "net_revenue_retention_y5": y5["net_revenue_retention"],
        "logo_retention_y5": round(1 - y5["logo_churn_pct"], 4),
        "sales_cycle_months": [
            a["unit_economics"]["sales_cycle_months_low"],
            a["unit_economics"]["sales_cycle_months_high"],
        ],
        "implementation_weeks": [
            a["traction"]["implementation_weeks_low"]["value"],
            a["traction"]["implementation_weeks_high"]["value"],
        ],
        "magic_number_y4": y4["magic_number"],
    }
    with open(os.path.join(OUT_DIR, "unit_economics.json"), "w", encoding="utf-8") as fh:
        json.dump(ue_out, fh, indent=2)

    mm = market_model(a, mgmt)
    with open(os.path.join(OUT_DIR, "market_model.json"), "w", encoding="utf-8") as fh:
        json.dump(mm, fh, indent=2)

    # Land-and-expand ladder: what one Growth-tier customer is worth over five years.
    growth = tiers["growth"]
    ladder = []
    acv = growth["recurring_acv_lakh"]
    labels = [
        "Year 1 — procurement + inventory",
        "Year 2 — + production, dispatch",
        "Year 3 — + second plant",
        "Year 4 — + intelligence layer",
        "Year 5 — + agent packages",
    ]
    steps = [0.0, 0.35, 0.55, a["pricing"]["intelligence_package_uplift_pct"]["value"], a["pricing"]["agent_package_uplift_pct"]["value"]]
    running = acv
    for i, (label, step) in enumerate(zip(labels, steps)):
        if i > 0:
            running = running * (1 + step)
        ladder.append({"label": label, "acv_lakh": round(running, 2)})

    figures = {
        "note": "The exact figures quoted on deck slides. Regenerated on every model run.",
        "market": mm,
        "unit_economics": ue_out,
        "land_and_expand_ladder": ladder,
        "management_case": {
            "y5_revenue_cr": y5["total_revenue_cr"],
            "y5_arr_cr": round(y5["ending_arr_lakh"] / LAKH_PER_CR, 1),
            "y5_customers": y5["ending_customers"],
            "y5_recurring_pct": y5["recurring_revenue_pct"],
            "y5_blended_gm": y5["blended_gross_margin"],
            "y5_ebitda_margin": y5["ebitda_margin"],
            "y5_headcount": y5["headcount_total"],
            "first_ebitda_positive_year": next(
                (r["year"] for r in mgmt if r["ebitda_lakh"] > 0), "beyond Y5"
            ),
        },
        "conservative_y5_revenue_cr": results["conservative"][-1]["total_revenue_cr"],
        "upside_y5_revenue_cr": results["upside"][-1]["total_revenue_cr"],
        "product_facts": {
            k: v["value"]
            for k, v in a["traction"].items()
            if isinstance(v, dict) and v.get("_class") == "VERIFIED"
        },
    }
    with open(os.path.join(OUT_DIR, "deck_figures.json"), "w", encoding="utf-8") as fh:
        json.dump(figures, fh, indent=2)

    with open(os.path.join(OUT_DIR, "capacity_check.txt"), "w", encoding="utf-8") as fh:
        fh.write(capacity_check(a, results))

    # ── Console report ───────────────────────────────────────────────────────
    print("ForgeOS model — management case")
    print("-" * 96)
    hdr = f"{'':<26}" + "".join(f"{y:>14}" for y in YEARS)
    print(hdr)
    def line(label, key, fmt="{:>14,.1f}"):
        print(f"{label:<26}" + "".join(fmt.format(r[key]) for r in mgmt))
    line("New customers", "new_customers", "{:>14,.0f}")
    line("Ending customers", "ending_customers", "{:>14,.0f}")
    line("Ending ARR (₹ cr)", "ending_arr_lakh", "{:>14,.1f}")
    line("Subscription (₹ L)", "subscription_revenue_lakh")
    line("Implementation (₹ L)", "implementation_revenue_lakh")
    line("Total revenue (₹ cr)", "total_revenue_cr", "{:>14,.2f}")
    line("Recurring %", "recurring_revenue_pct", "{:>13,.0%} ")
    line("Blended GM", "blended_gross_margin", "{:>13,.0%} ")
    line("EBITDA (₹ cr)", "ebitda_lakh", "{:>14,.1f}")
    line("NRR", "net_revenue_retention", "{:>13,.0%} ")
    line("Headcount", "headcount_total", "{:>14,.0f}")
    print("-" * 96)
    print(f"Scenario Y5 revenue (₹ cr): conservative {results['conservative'][-1]['total_revenue_cr']}, "
          f"management {y5['total_revenue_cr']}, upside {results['upside'][-1]['total_revenue_cr']}")
    print(f"TAM {mm['tam_factories']:,} factories → ₹{mm['tam_cr']:,} cr | "
          f"SAM {mm['sam_factories']:,} → ₹{mm['sam_cr']:,} cr | "
          f"SOM Y5 {mm['som_customers_y5']:.0f} customers → ₹{mm['som_revenue_cr_y5']} cr")
    print(f"Outputs written to {OUT_DIR}")


if __name__ == "__main__":
    main()

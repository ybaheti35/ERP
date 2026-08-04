# Draft Assumptions

Every commercial and financial value in this deck that is **not** verifiable from the
repository or from a cited external source. All of them live in one machine-readable
file — **`pitch-deck/data/deck_assumptions.json`** — so the founders can replace them
without hunting through slides.

Nothing here is measured history. Nothing here has been validated against live deals.

**How to change any of it**

```sh
# 1. edit the driver
$EDITOR pitch-deck/data/deck_assumptions.json

# 2. rebuild everything downstream
python3 pitch-deck/model/forgeos_model.py       # model + capacity check
python3 pitch-deck/charts/make_charts.py        # all seven charts
node     pitch-deck/src/build.js                # PDF + slide previews + layout audit
python3 pitch-deck/model/export_workbook.py     # refresh the XLSX
python3 pitch-deck/src/export_pptx.py           # refresh the PPTX
```

The build prints a layout audit; if a replaced number makes a slide overflow, it says so.

---

## 1 · Traction placeholders — the ones that matter most

These render in the deck as literal bracketed tokens (`[X]`) in an accent colour, so
they cannot be missed on a read-through. **These are the highest-priority items to
replace** — see `open-questions.md` for exactly what is being asked.

| Key in `deck_assumptions.json` | Renders as | Where it appears |
|---|---|---|
| `traction.paying_manufacturers` | `[X]` | Slide 9 |
| `traction.active_factory_deployments` | `[X]` | Slide 9 |
| `traction.plants_covered` | `[X]` | Slide 9 |
| `traction.named_user_accounts` | `[X]` | Slide 9 |
| `traction.design_partners` | `[X]` | Slide 9 |
| `traction.signed_lois` | `[X]` | Slide 9 |
| `traction.qualified_pipeline` | `[X]` | Slide 9 |
| `traction.customer_quote` | `[CUSTOMER QUOTE …]` | Slide 9 |
| `team.members[*]` | `[FOUNDER NAME]` etc. | Slide 18 |
| `ask.raise_amount`, `ask.runway_months`, `ask.milestones_18_month.*` | `[RAISE AMOUNT]` etc. | Slide 19 |

**Deliberately not shown:** the ~US$3,000 current MRR. It is recorded in
`traction.current_mrr_usd` and used only to justify the claim that a manufacturer is
paying. Leading with it would anchor the conversation on a number that is small today
and irrelevant to the thesis.

---

## 2 · Ideal customer profile

| Assumption | Value | Basis |
|---|---|---|
| Primary vertical | Plastics and polymer processing | Inferred from the anchor deployment's item master, warehouse zone names and export workflows |
| Employee band | 50–500 | Working assumption — no customer research behind it |
| Turnover band | ₹25–500 crore | Working assumption |
| Plants per customer | 1–4 | Anchor customer has three units plus an SEZ operation |
| Beachhead geographies | Jaipur–Bhiwadi, Ahmedabad–Vapi, Pune–Aurangabad, Coimbatore–Hosur | Anchor location plus the known plastics clusters; no pipeline evidence yet |
| Entry workflow | Procurement and material receipt | Matches the order in which the anchor deployment actually expanded |

## 3 · Market sizing

| Assumption | Value | Basis |
|---|---|---|
| Registered factories in India | 260,061 | **Sourced** — MoSPI ASI 2023-24 (S1) |
| Share with 100+ workers | 20% | **Sourced** — Data For India analysis of ASI (S3) |
| Share under 20 workers | 48% | **Sourced** — same |
| Addressable = 100+ workers, plus the *upper half* of the 20–99 band | 93,622 | **Estimate.** The 50/50 split of the 20–99 band is a judgement call, not a published figure. Replace with the ASI Summary Results employment-size-class table. |
| Blended recurring ACV at maturity, TAM | ₹6.0 lakh | Draft |
| Serviceable factories | 27,000 | Draft — eight verticals across six cluster states at the ICP band. Not derived from a vertical-by-vertical count. |
| Serviceable blended ACV | ₹6.5 lakh | Draft |

**Resulting figures:** TAM ₹5,617 cr · SAM ₹1,755 cr · Y5 SOM 547 customers / ₹51 cr
(2.0% of SAM). All three are recomputed by the model; none is hard-coded in a slide.

## 4 · Pricing

Anchored on the founders' existing published tiers (₹1.5–2L / ₹2.5–4L / ₹4–8L per year
plus ₹1.5L onboarding), adjusted upward at the top end to reflect multi-plant scope.

| Tier | Onboarding | Recurring ACV | Delivery cost, Y1 | Delivery duration |
|---|---|---|---|---|
| Single plant | ₹1.75 L | ₹3.5 L | ₹1.10 L | 3 weeks |
| Growth manufacturer | ₹2.75 L | ₹6.5 L | ₹1.60 L | 5 weeks |
| Multi-plant group | ₹4.5 L | ₹14.0 L | ₹3.20 L | 8 weeks |

| Assumption | Value |
|---|---|
| Intelligence package uplift | +28% on base subscription |
| Agent package uplift | +35% incremental, from Year 4 |
| Partner override on partner-delivered onboarding | 25%, at ~90% margin |

## 5 · Customer mix by year

Draft. Shifts up-market as references and templates accumulate; this is what drives
blended ACV from ₹4.55 L to ₹12.02 L.

| Year | Single plant | Growth | Multi-plant |
|---|---|---|---|
| Y1 | 65% | 35% | 0% |
| Y2 | 55% | 40% | 5% |
| Y3 | 45% | 45% | 10% |
| Y4 | 35% | 50% | 15% |
| Y5 | 28% | 52% | 20% |

## 6 · Retention, expansion and margin

| Driver | Y1 | Y2 | Y3 | Y4 | Y5 |
|---|---|---|---|---|---|
| Annual logo churn | 10% | 8% | 7% | 6% | 5% |
| Gross expansion on the base | 12% | 18% | 24% | 28% | 30% |
| Intelligence attach (management) | 0% | 15% | 32% | 48% | 60% |
| Agent attach (management) | 0% | 0% | 4% | 14% | 28% |
| Software cost of revenue, % of subscription | 26% | 22% | 18% | 14% | 12% |
| Delivery-cost learning curve, × Y1 | 1.00 | 0.86 | 0.74 | 0.64 | 0.56 |
| Partner-delivered share of implementations | 0% | 0% | 10% | 28% | 45% |

The delivery-cost learning curve is the single most consequential margin assumption in
the model. It asserts that per-plant implementation cost falls 44% over five years
through templating and tooling. **This is the assumption most worth stress-testing
against the founders' actual delivery experience.**

## 7 · Unit economics — outputs, not inputs

These are **computed** by the model. They are listed here so the reader can see what
the inputs above produce.

| Metric | Value | Note |
|---|---|---|
| First-year contract value, Y3 blended | ₹8.4 L | Onboarding + first-year subscription |
| Recurring ACV, installed base, Y5 | ₹12.0 L | After expansion and mix shift |
| Blended gross margin | 57% (Y1) → 86% (Y5) | |
| Software gross margin, Y5 | 88% | |
| CAC, Y3 | ₹4.06 L | **Derived** from modelled S&M spend ÷ new logos, not asserted |
| CAC payback, Y3 | 11.0 months | On gross-margin ACV |
| LTV / CAC, Y3 | 5.5× base, 7.7× with expansion | Five-year capped horizon |
| Net revenue retention, Y5 | 125% | |

`unit_economics.cac_lakh` in the JSON is retained only as a sanity band to check the
derived figure against — it does not drive anything.

## 8 · Capacity

Used to prove the customer plan is deliverable, not to set it. Every scenario passes;
the reconciliation is written to `model/outputs/capacity_check.txt`.

| Driver | Y1 | Y2 | Y3 | Y4 | Y5 |
|---|---|---|---|---|---|
| New logos per account executive | 8 | 10 | 12 | 13 | 14 |
| Founder-led logos (additive) | 8 | 8 | 6 | 4 | 0 |
| Implementations per delivery FTE | 6 | 8 | 10 | 12 | 14 |
| Customers per CSM | 20 | 25 | 30 | 35 | 40 |

Founder-led selling goes to zero in Year 5 on purpose, so the Year 5 plan is carried by
a repeatable team rather than by the founders.

## 9 · Headcount and cost

Fully-loaded annual cost per head, ₹ lakh: engineering 26 · AI research 34 ·
account executive 22 · SDR 11 · delivery 14 · customer success 15 · G&A 18.
Marketing programme spend and other operating expense are separate line items.

Conservative and upside scenarios scale customer-facing headcount with their own
customer plan; engineering and G&A move at 0.85× / 1.15× of the management case,
because a smaller plan still needs most of the product team.

## 10 · Scenario definition

All three scenarios share identical pricing, churn, margin structure and cost per head.
**Only two things move:** new-logo pace and intelligence attach rate.

| New customers | Y1 | Y2 | Y3 | Y4 | Y5 | Y5 revenue |
|---|---|---|---|---|---|---|
| Conservative | 9 | 22 | 44 | 76 | 118 | ₹22 cr |
| Management | 14 | 36 | 84 | 168 | 272 | ₹51 cr |
| Upside | 18 | 50 | 112 | 214 | 358 | ₹74 cr |

## 11 · Roadmap dates

| Phase | Date | Status |
|---|---|---|
| 1 — Connect | Shipped | Verified in the codebase |
| 2 — Understand | H2 2026 → H1 2027 | Planning assumption |
| 3 — Recommend | 2027 | Planning assumption |
| 4 — Act | 2028+ | Directional |

---

## What is *not* an assumption

For completeness, the figures in this deck that are **measured directly** from the
running system, and therefore need no replacement:

57,113 operational rows · 48,015 stock movements · 3,770 master items · 8 workflows in
production · 7 roles · 6 permission actions · 4 AI document pipelines · ~90 API
endpoints · 49 product screens · 40 tenant-isolated tables · 217 commits · 19 weeks ·
56,061 lines of first-party code.

Full evidence for each is in `internal-fact-sheet.md`.

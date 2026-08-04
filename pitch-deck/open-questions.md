# Open Questions

Everything the deck needs from the founders before it can go outside the company,
ordered by how much it changes the story. Each item names the exact key in
`pitch-deck/data/deck_assumptions.json` to fill.

---

## Blocking — the deck should not be sent externally until these are answered

### 1 · The traction numbers

The repository proves the product is deployed and in daily use. It cannot tell us how
that translates into a commercial count. Slide 9 has seven placeholders.

Please answer each **using the definitions below**, and do not merge categories.

| Question | Key | Definition to use |
|---|---|---|
| How many entities have paid or are contractually obliged to pay? | `traction.paying_manufacturers` | A signed contract with an invoice raised. Group companies under one contract count as one. |
| How many factories use ForgeOS in normal daily operations? | `traction.active_factory_deployments` | Staff log in and transact on a working day. Not "has an account". |
| How many physical plants are covered? | `traction.plants_covered` | Distinct manufacturing sites, including SEZ units. |
| How many named users? | `traction.named_user_accounts` | Individual accounts that logged in in the last 30 days. |
| How many design partners? | `traction.design_partners` | Manufacturers actively shaping the product who are **not** paying. |
| How many signed LOIs? | `traction.signed_lois` | Written letters of intent. Verbal interest does not count. |
| How large is the qualified pipeline? | `traction.qualified_pipeline` | Named buyer + identified budget + a live buying trigger. |

If a category is genuinely zero, say zero. A deck that says "0 signed LOIs, 4 qualified
prospects" reads as disciplined. A deck that quietly merges categories reads as evasive,
and sophisticated investors check.

### 2 · The customer quote

`traction.customer_quote` and `traction.customer_quote_attribution`.

One sentence from a plant head or promoter about what changed on the floor — ideally
something operational and specific ("we stopped doing the Saturday stock count"),
not a testimonial about the software being good. Confirm you have permission to
name the company, or use a role-only attribution.

### 3 · The team slide

Slide 18 is deliberately blank. Nothing about the founders has been inferred or
invented. Fill `team.members[*]`:

- Name, role, photo
- One relevant credential each
- What each person owns
- Why each is uniquely positioned for **this** market

Also replace the headline itself — it is currently
`[ONE LINE ON WHY THIS TEAM WINS THIS MARKET]`.

The strongest available angle, if it is true: the product was built inside an operating
plant against its real documents. If any founder has direct manufacturing operating
experience, that belongs in the headline.

### 4 · The ask

`ask.raise_amount`, `ask.runway_months`, and the five entries under
`ask.milestones_18_month`. The use-of-funds split (40/30/20/10) is a placeholder and
should be replaced with the real plan.

For reference, the model's cumulative operating loss across Years 1–4 is approximately
**₹15.6 crore** (~US$1.8m). Whatever is raised needs to be consistent with that or the
plan needs to change.

---

## Important — these change the numbers, not the narrative

### 5 · Is the pricing right?

The tiers are anchored on the founders' existing published pricing but adjusted at the
top end. Please confirm against actual signed contracts:

- What did the anchor customer actually pay, onboarding and annual?
- Is ₹14 lakh realistic for a three-plant group, or is the market resistant above ₹8 lakh?
- Has anyone been asked to pay for AI or analytics separately, and what happened?

### 6 · Is the delivery-cost curve real?

The model assumes per-plant implementation cost falls **44%** over five years through
templating. It is the single most consequential margin assumption.

- How many person-days did the anchor deployment actually take?
- How much of that was genuinely one-off versus repeatable?
- What is the honest estimate for plant number two?

### 7 · Is the sales productivity plausible?

Modelled at 12–14 new logos per account executive per year on a 2–5 month cycle.

- How long did the first deal actually take from first conversation to signature?
- Who did the founders sell to, and how were they found?

### 8 · Churn and expansion have no evidence at all

10% falling to 5% annual logo churn, and 12% rising to 30% gross expansion, are pure
assumptions. There is no retention history. Flag whether these feel high or low.

---

## Data quality

### 9 · Replace the market size-band estimate

The deck derives 93,622 addressable factories partly from an estimate: it assumes the
20–99 worker band splits evenly, and counts the upper half.

Replace with the real table: **ASI 2023-24 Summary Results, "Number of factories by
employment size class"** — https://mospi.gov.in/asi-summary-results/asi-summary-results-2023-24

This is a half-hour of work and removes the only soft number in the market slide.

### 10 · Confirm the live operational volume

The deck cites 57,113 operational rows and 48,015 stock movements, measured from the
**pre-Supabase SQLite snapshot** in `data/db/`. The live Postgres database is
presumably larger. Run a row count against production and update
`traction.operational_rows_migrated` and `traction.stock_movements_migrated` — a bigger,
current number is strictly better and is easy to obtain.

### 11 · Implementation time

`traction.implementation_weeks_low` / `_high` are set to 2–6 weeks, and the deck claims
a target of a repeatable three-week go-live. What did the anchor deployment actually
take, end to end?

---

## Optional, but each would materially strengthen the deck

- **A named reference customer.** The deck currently says "a manufacturer". Naming a
  real company, with permission, is worth more than any other single change.
- **One before-and-after operational number.** Stock accuracy, reconciliation time,
  days to close, dispatch lead time — anything measured before and after.
- **A second vertical signal.** Any conversation with a chemicals, packaging or
  components manufacturer would let the wedge slide claim expansion evidence rather
  than expansion intent.
- **Competitive displacement evidence.** Has anyone evaluated ForgeOS against ERPNext,
  Odoo or SAP B1 and chosen ForgeOS? That would turn slide 3 from an argument into a
  data point.

---

## Known limitation of this draft, for the record

The deck's product claims were verified by reading the code, not by operating the
product. Where the repository shows a capability, the deck asserts it. If any workflow
is implemented but not actually in production use at the customer, flag it — an
investor who asks for a live demo will find out.

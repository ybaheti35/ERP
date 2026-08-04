# ForgeOS — Investor Deck

**Internal first draft, 5 August 2026.** Not ready to send externally until the items in
[`open-questions.md`](open-questions.md) are answered.

The deliverable is [`build/ForgeOS-Deck.pdf`](build/ForgeOS-Deck.pdf) — 25 slides at
1920 × 1080 (19 core, 6 appendix).

---

## What is here

```
pitch-deck/
├── build/
│   ├── ForgeOS-Deck.pdf        ← the deck
│   ├── ForgeOS-Deck.pptx       ← same slides, for presenting in PowerPoint/Keynote
│   ├── preview/slide-NN.png    ← every slide at 3840 × 2160, for review
│   └── layout-audit.json       ← machine check that nothing overflows
│
├── src/
│   ├── deck.html               ← THE EDITABLE SOURCE. All copy lives here.
│   ├── deck.css                ← the design system
│   ├── build.js                ← renders PDF + previews + runs the layout audit
│   └── export_pptx.py          ← packages the renders as PPTX
│
├── data/
│   └── deck_assumptions.json   ← EVERY draft number, in one file
│
├── model/
│   ├── forgeos_model.py        ← the five-year model
│   ├── export_workbook.py      ← writes the XLSX
│   ├── ForgeOS-Model.xlsx      ← readable/editable workbook
│   └── outputs/                ← CSV + JSON the charts and deck read from
│
├── charts/
│   ├── make_charts.py          ← generates all seven charts as SVG
│   ├── *.svg                   ← the charts
│   └── data/*.csv              ← the exact series behind each chart
│
├── assets/screenshots/         ← product screens (demo tenant, synthetic data only)
│
├── internal-fact-sheet.md      ← every claim, classified by evidence strength
├── sources.md                  ← every external figure, with URL and access date
├── assumptions.md              ← every draft number and what it drives
└── open-questions.md           ← what the founders need to supply
```

## Rebuilding

Requires Python 3.13 (the repo's `.venv` has everything) and Node with a local Chrome.

```sh
python3 pitch-deck/model/forgeos_model.py       # model + capacity reconciliation
python3 pitch-deck/charts/make_charts.py        # seven SVG charts
node     pitch-deck/src/build.js                # PDF + 25 previews + layout audit
python3 pitch-deck/model/export_workbook.py     # XLSX
python3 pitch-deck/src/export_pptx.py           # PPTX
```

`build.js` prints a layout audit. It currently reports **all slides fit** — if an edit
pushes content into the footer zone it will name the slide and the offending element.

Set `CHROME_PATH` if Chrome is not at the macOS default location.

## How the pieces connect

```
deck_assumptions.json
        │
        ├──► forgeos_model.py ──► model/outputs/*.{csv,json}
        │                                │
        │                                ├──► make_charts.py ──► charts/*.svg
        │                                └──► export_workbook.py ──► ForgeOS-Model.xlsx
        │
        └──► (read by hand when writing slide copy)
                                         │
   deck.html + deck.css + charts/*.svg + assets/screenshots/*.png
                                         │
                                    build.js ──► PDF + previews ──► export_pptx.py
```

No business number is hard-coded twice. Change `deck_assumptions.json`, re-run the four
commands, and the model, the charts, the workbook and the deck all move together.

The one place figures are transcribed by hand is the appendix P&L table (slide A3),
which mirrors `model/outputs/model_management.csv`. If you change the model, check that
table.

## The narrative

| # | Slide | The one thing it has to land |
|---|---|---|
| 1 | Cover | ForgeOS is real, paid, and aimed at a specific gap |
| 2 | The operating gap | Factories don't lack software; they lack shared truth |
| 3 | The trade-off | Every alternative forces depth *or* deployability |
| 4 | The solution | Eight workflows, one connected record, all live |
| 5 | Product in action | This exists and it looks like a real product |
| 6 | The governed AI loop | The hard part of AI in operations is the approval loop, and it is already running |
| 7 | The factory ontology | This is why ForgeOS's future agents will beat generic AI |
| 8 | Compounding advantage | Cost of the next deployment falls while accumulated context rises |
| 9 | Commercial validation | Beyond concept stage, with the categories kept honest |
| 10 | The wedge | Exactly who the first hundred customers are |
| 11 | Why now | Deployment cost collapsed; compliance already forced the data digital |
| 12 | Market | 93,622 factories, built bottom-up from a government census |
| 13 | Business model | Land with one workflow, expand into the whole factory |
| 14 | Unit economics | Implementation buys the wedge; software compounds the margin |
| 15 | Go-to-market | Industrial clusters make this walkable and repeatable |
| 16 | Roadmap | Connect → understand → recommend → act |
| 17 | Financial opportunity | Implementation-led to high-margin recurring |
| 18 | Team | *(intentionally blank)* |
| 19 | The ask | What the money buys in 18 months |
| A1–A5 | Appendix | Stack, tenancy, full P&L, capacity, sources |

## Positioning

> **ForgeOS is the operating system for factories that have outgrown spreadsheets and
> cannot absorb SAP.**
>
> Today: a factory-first operational system of record.
> Next: a system of intelligence.
> Long term: a governed agentic operating system for manufacturing operations.

The deck marks these three stages explicitly on every slide where the distinction
matters. Nothing on the roadmap is presented as shipped.

## Discipline applied to this draft

- **Nothing about the team was invented.** Slide 18 is blank by design.
- **Traction categories are not merged.** Paying, active, design partner, pilot, LOI and
  pipeline are separate lines with separate placeholders.
- **The ~US$3,000 MRR is not the headline** and does not appear in the deck. It informs
  the claim that a manufacturer is paying; nothing more.
- **Every external number has a primary source**, an access date, and a note on what it
  actually counts. Sources judged unreliable were rejected and the rejections are
  documented.
- **The 63-million-MSME market number was not used.** The market is built from the
  MoSPI factory census instead.
- **Roadmap is labelled as roadmap** — with `● Live` / `○ Next` / `○ Future` chips.
- **Screenshots are from the isolated demo tenant only.** No customer name, supplier
  name, GSTIN, price, batch number or document appears anywhere in the deck. See the
  security note below.
- **CAC is derived, not asserted.** LTV is capped at five years. An uncapped
  1/churn lifetime produced an LTV/CAC of 26×, which is not credible and was removed.
- **The plan is capacity-checked.** Every year in all three scenarios fits inside the
  modelled sales and delivery headcount; the reconciliation is in
  `model/outputs/capacity_check.txt` and on slide A4.

## Security note

All product screenshots were captured against the isolated `forgeos-demo` tenant, whose
data is generated by `backend/seed_demo_tenant.py`.

**While capturing them, the live demo login was found to return another tenant's data.**
Logged in as the demo user on the deployed instance:

- `GET /api/me` returns no `company_id` or `company_slug` for the session
- `GET /api/step2/po-fulfillment` returns **179 purchase orders** with real supplier
  names and real PO numbers
- `GET /api/job-cards` returns real job cards interleaved with the seeded `DM-*` demo rows
- Zone Placement's pallet queue shows real batch and lot identifiers

The tenancy code in this repository looks correct — `backend/tenancy.py` enforces
`FORCE ROW LEVEL SECURITY`, and the PO and job-card queries in `po_fulfillment.py`,
`po_db.py` and `api_server.py` all carry an explicit `company_id` predicate. The fact
that `/api/me` omits the company fields that `tenancy.enrich_session_user()` would add
suggests **the deployed build predates the multi-tenancy work rather than that the code
is wrong** — but that has not been confirmed, and either explanation has the same
consequence.

**Consequences for this work:** four pages were excluded from the deck as a result —
Purchase Orders, Remaining PO Quantities, Job Card, and Zone Placement's left-hand
pallet queue. The four screenshots that are used (Incoming Invoices, Inventory, the
warehouse floor plan, and the Export tracker) were each checked line by line and contain
only synthetic demo data.

**Recommended before anyone outside the company sees the demo:** confirm what revision
is deployed, redeploy from a commit that includes the tenancy work, and re-test the four
endpoints above with the demo login.

No credentials, connection strings, API keys, customer identifiers or internal URLs
appear in any file in this directory.

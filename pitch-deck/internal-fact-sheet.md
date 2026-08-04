# ForgeOS — Internal Fact Sheet

Built from a full inspection of this repository on **2026-08-05** (branch `docker-po-pdf`,
HEAD `0e7b378`), the existing `ForgeOS Pitch Deck.pdf`, the live deployed demo tenant, and
external research.

This document is the evidence base for the deck. Every claim in the deck should trace to a
row here. Nothing classified `SENSITIVE` may appear in any externally shared artefact.

**Classification key**

| Tag | Meaning |
|---|---|
| `VERIFIED` | Directly observable in the repository, the database snapshot, or the running app |
| `FOUNDER` | Provided by the founder in the deck brief; not independently verifiable here |
| `INFERRED` | Strong inference from repository evidence; stated as inference, not fact |
| `PLANNED` | Near-term roadmap — code hooks or explicit "future" comments exist |
| `VISION` | Long-term direction; no code exists yet |
| `EXTERNAL` | Third-party published figure (see `sources.md`) |
| `DRAFT` | Illustrative commercial/financial assumption invented for this draft (see `assumptions.md`) |
| `MISSING` | Needed for the deck, not available — see `open-questions.md` |
| `SENSITIVE` | Must never appear in the deck or any shared file |

---

## 1. What the product actually is

| # | Fact | Class | Evidence |
|---|---|---|---|
| 1.1 | ForgeOS is a working, deployed, multi-tenant factory operations platform — not a prototype. It runs live at a hosted URL and serves a real manufacturer plus an isolated demo tenant. | `VERIFIED` | `Dockerfile`, `backend/api_server.py`, live `POST /api/login` returns a session; `backend/tenancy.py` |
| 1.2 | Internal/legacy name is "SATYAM ERP"; the commercial brand is ForgeOS. The demo tenant is literally named `Forge OS Demo` (slug `forgeos-demo`). | `VERIFIED` | `README.md:1`, `backend/tenancy.py:31-32` |
| 1.3 | ~56,000 lines of first-party application code across 33 Python backend modules and 49 frontend pages. | `VERIFIED` | `wc -l backend/*.py frontend/*.html frontend/js/* frontend/css/*` = 56,061 |
| 1.4 | 217 commits between 2026-03-26 and 2026-08-04 — roughly 19 weeks of continuous build. | `VERIFIED` | `git log` |
| 1.5 | The single largest module is the API server (6,939 lines), then the invoice→inventory reconciliation engine (2,661 lines). Depth is in reconciliation, not CRUD. | `VERIFIED` | `backend/api_server.py`, `backend/invoice_in_suggestions.py` |

## 2. Workflow coverage (the connected spine)

All `VERIFIED` — each has backend routes, a database table set, and a frontend page.

| Stage | What ForgeOS does today | Key modules |
|---|---|---|
| Customer order (export) | Customer Pro Forma Invoice uploaded as PDF, AI-extracted, owner-approved, becomes an Order Sheet record | `pi_uploads.py`, `pi_upload_parser.py`, `production-pi.html`, `pi-upload.html` |
| Order bundle | PI → Buyer PO → Final Invoice + Packing List, each extracted, compared to the PI, and explicitly human-linked; superseded documents retained | `order_docs.py`, `buyer_po_parser.py`, `final_invoice_parser.py` |
| Procurement | Purchase Order creation with supplier + ship-to masters, per-company voucher numbering, owner approval workflow with full approval history, and a print-faithful PO PDF generated from an Excel template via headless LibreOffice | `po_db.py`, `po_service.py`, `po_pdf.py`, `approvals.html`, `step2.html` |
| Material receipt | Supplier invoice (PDF **or** phone photo) uploaded → Claude vision extraction → supplier matched to the party master → matched against open POs → a suggested IMS In line per invoice row | `invoice_parser.py`, `invoice_supplier_match.py`, `po_fulfillment.py`, `invoice_in_suggestions.py` |
| Inventory | Master registry, In/Out ledgers, computed stock (opening + IN − OUT), grade-wise stock, month-wise consumption, stock history, raw-material pricing, finished-goods views, dropdown masters | `api_server.py` `/api/ims/*`, 13 `ims-*.html` pages |
| Store ↔ WIP | Two-location model with a three-step transfer protocol (requested → dispatched → received), complete-bag validation, and an explicit discrepancy state requiring manager resolution | `ims_locations.py`, `ims_transfers.py` |
| Production | Order Sheet → Production Sheet → Job Card, with per-entry machines, raw materials consumed and finished goods produced | `api_server.py` job-card handlers, `job-card.html` |
| Production ↔ inventory | Saving a job-card entry generates suggested WIP Out lines (RM consumed) and WIP In lines (FG produced); approval writes real inventory rows at `location=wip` | `production_wip_suggestions.py` |
| Warehouse | Pallet records, grade→zone recommendation across an A–H zone floor plan, zone confirmation and movement | `zone_placement.py`, `palletization.html`, `zone_placement.html` |
| Dispatch & export | Export entries tied back to the exact PI line they dispatch against, with payment status, BRC and RODTEP tracking; remaining quantity computed per PI **line**, never per product name | `export_entries.py`, `exports.html` |
| Management | Owner group-of-companies landing page, an owner hub with eight functional areas, PO approval queue, and a set of export/procurement trackers | `owner-*.html`, `index.html` |
| Access control | 7 roles, per-module × per-action permission matrices, enforced identically in the backend and mirrored in the frontend for UI visibility | `permissions.py`, `frontend/js/auth.js` |

## 3. Architecture facts worth telling investors

| # | Fact | Class | Evidence |
|---|---|---|---|
| 3.1 | **Tenant isolation is enforced in the database, not the application.** Every tenant-owned table has `company_id`, `ENABLE ROW LEVEL SECURITY` *and* `FORCE ROW LEVEL SECURITY`, plus a policy calling `erp_tenant_ok()`. FORCE means even the table owner cannot read across tenants. | `VERIFIED` | `backend/tenancy.py:501-534` |
| 3.2 | 30 tenant-owned tables carry `company_id`; 10 further child tables are scoped through their parent's FK with their own RLS policies. | `VERIFIED` | `tenancy.py` `TENANT_TABLES`, `CHILD_RLS` |
| 3.3 | The tenant is derived **only** from the Bearer session — never from a request body or query parameter. Comment in code: *"Never trust a company_id from the frontend."* | `VERIFIED` | `tenancy.py:11`, `bind_session_tenant()` |
| 3.4 | A `BEFORE INSERT` trigger stamps `company_id` from the session GUC, so a forgotten column in a new query cannot create an orphan row. | `VERIFIED` | `tenancy.py:477-521` |
| 3.5 | Connection pooling re-applies the tenant GUC on every acquisition specifically so a pooled session cannot leak a previous tenant or a bypass flag. | `VERIFIED` | `tenancy.py:170-281` |
| 3.6 | Application queries *also* carry an explicit tenant predicate (`TENANT_PRED`) as defence in depth, because Supabase's `postgres` role has `BYPASSRLS`. The team reasoned about their own platform's failure mode. | `VERIFIED` | `tenancy.py:34-36, 257-262` |
| 3.7 | Demo tenants are blocked from external actions at the framework level (`block_demo_external_action`), so a demo cannot email a real supplier. | `VERIFIED` | `tenancy.py:672-677` |
| 3.8 | Schema migrations are idempotent and run once per process (`schema_once.once_per_process`), letting old and new code versions coexist during deploys. | `VERIFIED` | `backend/schema_once.py`, `README.md:135-138` |
| 3.9 | 7 roles: `owner`, `manager`, `staff`/`employee`, `marketing`, `production`, `production_manager`, `inventory`. 6 actions: view, add, edit, delete, export, confirm. | `VERIFIED` | `permissions.py:18-26` |
| 3.10 | Permissions are not coarse. Examples: `production_manager` is WIP-scoped and explicitly denied the Store invoice-matching queue; `inventory` gets full IMS + receiving but is blocked from PO writes at four specific endpoints; only `owner` can approve a PO. | `VERIFIED` | `permissions.py:94-155, 615-629` |
| 3.11 | Every API route is mapped to a `(module, action)` pair through a single table; unrecognised routes fail closed to `deny_all`. | `VERIFIED` | `permissions.py:215-495` |
| 3.12 | ~90 API endpoints across 12 functional areas. | `VERIFIED` | route extraction from `backend/*.py` |

## 4. AI and intelligence — what exists TODAY

| # | Fact | Class | Evidence |
|---|---|---|---|
| 4.1 | Four distinct production document-understanding pipelines, all Claude vision (`claude-sonnet-4-6`): supplier invoice, customer Pro Forma Invoice, buyer PO, and export commercial invoice + packing list. | `VERIFIED` | `invoice_parser.py`, `pi_upload_parser.py`, `buyer_po_parser.py`, `final_invoice_parser.py`, `vision_extract.py` |
| 4.2 | Image-first pipeline: PDF pages rendered to ~180 DPI JPEGs via pypdfium2, all pages sent in a single call so header fields on page 1 correlate with line items on page 3. Phone photos of invoices go straight to vision. | `VERIFIED` | `invoice_parser.py:207-331` |
| 4.3 | Prompts are explicitly anti-hallucination: *"Return null for any field you cannot read. Do not guess or invent data."* Multi-page correlation and per-line splitting are specified. | `VERIFIED` | `invoice_parser.py:66-116`, `final_invoice_parser.py` |
| 4.4 | Graceful degradation chain: vision → pdfplumber text + regex → empty structure. The caller never crashes and never stores an empty invoice. | `VERIFIED` | `invoice_parser.py:170-202, 440-460` |
| 4.5 | **Supplier entity resolution.** Free-text supplier names on invoices are ranked against the canonical party master with normalisation (legal-suffix stripping, roman numerals, parenthetical years) and a near-match margin rule; outcomes are `matched` / `unmatched` / `ambiguous` / `po_supplier_mismatch`. It never creates a master record on its own. | `VERIFIED` | `invoice_supplier_match.py` |
| 4.6 | **PO ↔ invoice reconciliation.** Exact PO-number match first, then supplier + product-description similarity (SequenceMatcher, 0.50 floor), producing ordered vs delivered vs remaining per PO line and a list of unmatched invoice lines. | `VERIFIED` | `po_fulfillment.py` |
| 4.7 | **Suggestion + approval, not autopilot.** Extracted invoice lines become *pending suggestions*, not inventory. A human approves; approval writes a real `inventory_in` row using the same insert path as manual entry. | `VERIFIED` | `invoice_in_suggestions.py:1-8` |
| 4.8 | The suggestion state machine has 7 states including `needs_review`, `source_deleted` and `approved_entry_missing` — i.e. it detects **drift between a posted inventory row and the document it came from**, after the fact. Six explicit resolution outcomes are recorded. | `VERIFIED` | `invoice_in_suggestions.py:25-73` |
| 4.9 | The same suggest-then-approve pattern runs on the production side: a job-card entry proposes WIP Out lines for materials consumed and WIP In lines for goods produced. | `VERIFIED` | `production_wip_suggestions.py` |
| 4.10 | Document→order matching returns `linked` / `review` / `mismatch` and **refuses to auto-link on weak name similarity** — a human must confirm. Replaced documents are never deleted; they keep a `superseded_by_id` chain so the original extraction stays auditable. | `VERIFIED` | `order_docs.py:20-30` |
| 4.11 | Extracted values are stored twice — a `_raw` copy of what the document said and a curated copy a reviewer may correct — so machine output and human correction are permanently distinguishable. | `VERIFIED` | `order_docs.py:22-26` |

> **This is the most investor-relevant technical fact in the repository.** ForgeOS has already
> built the boring, hard part of agentic software: a governed suggest → review → approve → audit
> loop wired into real operational tables, with drift detection and reversible outcomes. Most
> "AI ERP" pitches have the model and not the loop.

## 5. Intelligence roadmap — code hooks that already exist

| # | Fact | Class | Evidence |
|---|---|---|---|
| 5.1 | Fine-grained Store/WIP location permissions are defined but deliberately unassigned, awaiting role rollout. | `PLANNED` | `ims_locations.py` `FUTURE_LOCATION_PERMISSIONS`, `permissions.py:57-70` |
| 5.2 | `ims_transfer_lines.production_ref_type` / `production_ref_id` are reserved for linking transfers to formulation sheets, production sheets, job cards or batches. | `PLANNED` | `ims_transfers.py:20-25` |
| 5.3 | A formulations endpoint (`/api/formulations/for-product`) exists, giving a bill-of-materials hook for planning. | `VERIFIED` | `api_server.py`, `permissions.py:346` |
| 5.4 | An "Analytics Dashboard" card is present on the home grid but not yet wired to a page. | `VERIFIED` | `index.html:780-790` |
| 5.5 | Natural-language reporting, forecasting, anomaly detection, procurement/production/collections agents, cross-factory benchmarking. | `VISION` | No code. Must be labelled as future in the deck. |

## 6. Operational volume and deployment evidence

| # | Fact | Class | Evidence |
|---|---|---|---|
| 6.1 | The local pre-migration SQLite snapshot alone holds **57,113 operational rows**: 35,899 stock-out movements, 12,116 stock-in movements, 4,525 stock records, 3,770 master items, 384 raw-material price rows, 157 opening-stock rows, 42 import runs. | `VERIFIED` | `data/db/satyam_erp.db` row counts |
| 6.2 | This snapshot predates the move to Supabase Postgres (`satyam_erp_backup_before_supabase.db`), so live volume is at least this and growing. | `INFERRED` | filename + `README.md:129-133` |
| 6.3 | 3,770 master items and 48k+ movement rows indicate migration of years of historical operating data, not a greenfield start. | `INFERRED` | row counts vs. 19-week build |
| 6.4 | Anchor customer is a plastics processor: PP/LDPE polymer, masterbatch, pigments, calcium carbonate filler, PP woven fabric/sacks — with multiple units (Unit I / II / III), an SEZ unit, and an export business. | `VERIFIED` | `po_company_config.py`, `seed_demo_tenant.py` product list, `frontend/export-sppl-sez-v1.html`, zone names ("Polymer Bay", "Colorants", "Compounding") |
| 6.5 | Customer-specific configuration is already productised: buyer/consignee company details are environment-overridable rather than hard-coded. | `VERIFIED` | `po_company_config.py` |
| 6.6 | A deterministic synthetic demo tenant ("Demo Plastics Industries") was purpose-built with a connected dataset — masters, suppliers, POs, invoices, production, pallets — seeded from a fixed RNG seed. | `VERIFIED` | `backend/seed_demo_tenant.py` (1,084 lines) |
| 6.7 | The demo environment was built for investor/accelerator review. | `INFERRED` | commit `Add multi-tenant isolation and ForgeOS demo environment for YC`; demo user `YC Reviewer` |
| 6.8 | Approximately **US$3,000 monthly revenue** today. | `FOUNDER` | Deck brief. Not to be used as the headline metric. |
| 6.9 | Exact counts of paying customers, active deployments, plants, users, and records processed. | `MISSING` | See `open-questions.md`. Deck uses bracketed placeholders. |

## 7. Conventional technology stack

All `VERIFIED`.

| Layer | Implementation |
|---|---|
| Experience | Static HTML/CSS/JS, no framework, no build step — 49 pages, shared `auth.js` permission layer and a pre-paint `auth-gate.js` that removes role/branding flash |
| Application | Python 3.13, standard-library threading HTTP server, ~90 REST endpoints, in-process session store |
| Intelligence | Anthropic Claude vision (`claude-sonnet-4-6`) via `vision_extract.py`; deterministic matchers using `difflib.SequenceMatcher` and domain normalisers |
| Data | Supabase Postgres via `psycopg` 3, dict rows, custom pooling, row-level security, idempotent in-app migrations |
| Documents | `pypdfium2` + Pillow for rendering, `pdfplumber` for text fallback, `openpyxl` + headless LibreOffice for print-faithful PO PDF generation |
| Delivery | Docker (`python:3.13-slim-bookworm` + LibreOffice), deployed on Render; static frontend served by the same process |

**Known weaknesses (for internal awareness — not for the deck):** passwords compared against a
stored `password_hash` field directly rather than hashed (`README.md:140-146`); sessions held in
process memory, so a restart logs everyone out; frontend API origin hard-coded in places.

## 8. Existing pitch deck — verdict

13 pages. Reusable ideas: *"For those stuck between spreadsheets and SAP"*, factory-first not
accounting-first, coexist with Tally, rapid productised deployment, tiered pricing
(₹1.5–2L / ₹2.5–4L / ₹4–8L per year), ₹1.5L onboarding, and the competitor stance table.

Do not carry over: `27,000,0000` (a malformed number), "63,000,000 MSMEs in India" as the market
(the vast majority are not addressable), the un-sourced `$5.7bn` figure, screenshots inside laptop
and iMac mockups, one-word titles set 120pt, and a blank final page.

## 9. Sensitive — never in the deck

`SENSITIVE` — all of the following exist in the repository and must be excluded from every
shared artefact:

- `SUPABASE_DB_URL`, `ANTHROPIC_API_KEY` (names only appear; values are not committed)
- The deployed Render hostname and the demo credentials
- The anchor customer's legal name, GSTIN, PAN, registered address, contact phone and email
  (`po_company_config.py`)
- Real supplier names, real invoice and PO documents in `uploads/` and `data/pdfs/`
- Real party masters, batch numbers and prices in `data/csv/`
- Any screenshot taken against the production tenant

**Mitigation applied:** every screenshot in this deck was captured against the isolated
`forgeos-demo` tenant, whose data is synthetic and generated by `seed_demo_tenant.py`.

---

## 10. Finding discovered while capturing screenshots

`SENSITIVE` / **action required**

Logged in as the demo user on the deployed instance, several endpoints returned the
anchor customer's real data:

| Endpoint | What came back |
|---|---|
| `GET /api/me` | No `company_id` or `company_slug` on the session |
| `GET /api/step2/po-fulfillment` | 179 real purchase orders with real supplier names |
| `GET /api/job-cards` | Real job cards interleaved with the seeded `DM-*` demo rows |
| Zone Placement pallet queue | Real batch and lot identifiers |

The code at HEAD looks correct: `tenancy.py` forces row-level security, and the PO,
fulfilment and job-card queries all carry an explicit `company_id` predicate. The
missing company fields on `/api/me` — which `tenancy.enrich_session_user()` would
populate — point to **the deployed build predating the tenancy work**, not to a defect
in the code reviewed here. That has not been confirmed either way.

Consequence for this deck: four pages were excluded from the screenshot set. The four
used were checked line by line and contain synthetic data only.

Consequence for the business: the demo environment should not be shown to anyone
outside the company until the deployed revision is confirmed and these four endpoints
are re-tested with the demo login.

# External Sources

Every externally sourced figure used anywhere in the ForgeOS deck appears here with its
organisation, title, year, URL, access date, and an explanation of exactly what the number
counts. Figures **not** listed here are either repository-verified (see
`internal-fact-sheet.md`) or illustrative draft assumptions (see `assumptions.md`).

All sources accessed **2026-08-05**.

---

## S1 — Registered factories in India

- **Organisation:** Ministry of Statistics and Programme Implementation (MoSPI), Government of India
- **Publication:** Annual Survey of Industries (ASI) 2023-24 — results release
- **Year:** Released August 2025 (reference year 2023-24)
- **URL:** https://www.mospi.gov.in/annual-survey-industries · press release https://www.pib.gov.in/PressReleasePage.aspx?PRID=2161192
- **Figure used:** **260,061 registered factories** in India
- **What it counts:** Establishments registered under the Factories Act, 1948 — units employing
  10 or more workers with power, or 20 or more workers without power. The ASI "live frame" for
  2023-24 was 261,818 units. This is the correct denominator for a factory-operations product:
  it excludes the ~63 million unregistered micro-enterprises that dominate MSME headline counts
  and that no ERP can serve.
- **Used on:** Market slide (TAM base), Why-now slide

## S2 — Manufacturing GVA and employment growth

- **Organisation:** MoSPI, Government of India
- **Publication:** Annual Survey of Industries (ASI) 2023-24
- **Year:** 2025 release, reference year 2023-24
- **URL:** https://www.pib.gov.in/PressReleasePage.aspx?PRID=2161192
- **Figures used:** Gross Value Added grew **11.89%** at current prices year-on-year;
  employment grew **5.92%**; industrial output grew **~5.80%**; the sector added
  **~5.7 million jobs** over the decade 2014-15 to 2023-24. Top GVA industries: basic metal,
  motor vehicles, chemicals and chemical products, food products, pharmaceuticals.
- **Used on:** Why-now slide
- **Corroboration:** Business Standard, "Mfg GVA grew 11.9% in 2023-24, shows Annual Survey of
  Industries data", 28 Aug 2025 — https://www.business-standard.com/industry/news/mfg-gva-grew-11-9-in-2023-24-shows-annual-survey-of-industries-data-125082800008_1.html

## S3 — Factory size distribution

- **Organisation:** Data For India (analysis of MoSPI ASI microdata)
- **Publication:** "India's factories"
- **Year:** 2025 (analysis of ASI to 2023)
- **URL:** https://www.dataforindia.com/factories/
- **Figures used:** Approximately **one in five registered factories employs 100 or more
  workers** (up from one in ten in 2001); **nearly half employ fewer than 20 people**.
- **What it counts:** Distribution of ASI-frame factories by number of persons employed.
- **How the deck uses it:** To derive the addressable band. 20% of 260,061 ≈ **52,000 factories
  with 100+ workers**. The residual ~30% sitting between 20 and 99 workers ≈ 78,000 factories,
  of which the deck counts the upper half (roughly 50–99 workers) as addressable. This
  interpolation is explicitly flagged as an estimate on the market slide and in
  `assumptions.md` (`market.icp_interpolation_note`).
- **Caveat:** This is a secondary analysis, not a primary MoSPI table. Before external use,
  replace with the ASI 2023-24 Summary Results table "Number of factories by employment size
  class" from https://mospi.gov.in/asi-summary-results/asi-summary-results-2023-24

## S4 — Tally installed base

- **Organisation:** Tally Solutions Pvt. Ltd. (primary source — company's own About page)
- **Publication:** About Us
- **Year:** Accessed 2026
- **URL:** https://tallysolutions.com/about-us/
- **Figures used:** **"Trusted by 2.5+ million businesses worldwide"**, **"100+ countries"**,
  **"28,000+ partners"**
- **What it counts:** Tally's self-reported global business customer count across all Tally
  products, not India-only and not manufacturing-only.
- **Used on:** Why-existing-options-fail slide, competition slide, go-to-market slide (the
  28,000-partner channel is the distribution insight)
- **Note:** Third-party sources report 2.3m–3m depending on methodology (licensed customers vs.
  paid users vs. worldwide). The deck cites only Tally's own published figure.

## S5 — Odoo list pricing (India)

- **Organisation:** Odoo S.A. (primary source — vendor pricing page, India storefront)
- **Publication:** Odoo Pricing
- **Year:** Accessed 2026
- **URL:** https://www.odoo.com/pricing
- **Figures used:** Standard **₹725–950 per user per month**; Custom **₹1,150–1,420 per user per
  month** (annual billing). Manufacturing (MRP) requires the paid Enterprise tier.
- **Used on:** Competition slide (per-seat pricing model comparison)

## S6 — SAP Business One cost in India

- **Organisation:** SAP implementation partners (Praxis Info Solutions, Silver Touch, Emerging
  Alliance) — **secondary sources**; SAP does not publish India list pricing
- **Year:** 2025–2026
- **URLs:** https://praxisinfosolutions.com/blog/sap-business-one-price-in-india-a-detailed-breakdown-of-sap-b1-cost/ · https://sap.silvertouch.com/blog/sap-business-one-pricing · https://www.emerging-alliance.com/sap-business-one-implementation-pricing-complete-2025-guide/
- **Figures used:** Professional user licence roughly **₹1.6–3.5 lakh per user**; total
  implementation for a mid-sized business (5–50 users) roughly **₹14–75 lakh**; annual
  maintenance **16–22% of licence value**.
- **Used on:** Competition slide, cost-of-alternative framing
- **Caveat:** Partner-published, not vendor-published. The deck presents these as a range with
  the source named, never as a precise figure.

## S7 — ERPNext implementation cost in India

- **Organisation:** Frappe (product) and implementation partners — **secondary sources**
- **Year:** 2025–2026
- **URLs:** https://frappe.io/erpnext/india · https://www.sigzen.com/blog/sap-vs-odoo-vs-erpnext-cost-india-2026/
- **Figures used:** Software is free and open-source; partner-led manufacturing implementations
  typically **₹2–25 lakh**, with a manufacturing-specific mid-point around **₹11–13 lakh**.
- **Used on:** Competition slide — the point being that "free software" still carries a
  six-to-seven-figure implementation cost and a long go-live.

## S8 — GST e-invoicing threshold

- **Organisation:** Central Board of Indirect Taxes and Customs (CBIC), Government of India
- **Publication:** Notification No. 10/2023 – Central Tax, dated 10 May 2023
- **Year:** In force from 1 August 2023
- **URL:** https://www.cbic.gov.in/ (notification) · summary: https://tallysolutions.com/gst/e-invoicing-limit-india/
- **Figures used:** Mandatory B2B e-invoicing for businesses with aggregate turnover
  **above ₹5 crore**. From 1 April 2025, taxpayers with turnover **≥ ₹10 crore** must report
  e-invoices within **30 days** of invoice date.
- **What it means for ForgeOS:** Every plausible ForgeOS customer is already inside the digital
  compliance perimeter and already under a reporting clock. Structured, timely operational data
  is no longer optional for them.
- **Used on:** Why-now slide
- **Note:** A proposed reduction of the threshold to ₹2 crore has been widely reported but is
  **not yet notified**. The deck does not rely on it.

---

## Sources deliberately NOT used

| Claim | Why rejected |
|---|---|
| "63 million MSMEs in India" as market size | Over 95% are unregistered micro-units with no factory operations. Using it would inflate the market with businesses that cannot buy or run this product. |
| "$5.7bn India ERP market" (from the prior deck) | No source, no definition of scope, no year. Not reproducible. |
| "27,000,0000 MSMEs use ERP" (from the prior deck) | Malformed number; no source. |
| Aggregated third-party market-research topline figures | Opaque methodology and undefined scope. The deck builds the market bottom-up from a government factory census instead. |
| Udyam registration counts | Search results resolved only to SEO aggregator sites, not the Ministry of MSME dashboard. Excluded pending a primary citation. |

# SATYAM ERP

SATYAM ERP is a lightweight operations system for Satyam PlastFab / Satyam
Polyplast workflows. It combines inventory management, purchase-order and
invoice processing, pallet/zone placement, production planning, job cards, and
role-based access control.

## Features

* Inventory Management System (IMS)
  * Master item registry
  * Inward and outward stock transactions
  * Computed inventory from opening stock + IN - OUT
  * Grade-wise stock and raw-material pricing
  * Month-wise consumption, stock history, and finished-goods views
* Purchase order processing
  * PDF parsing for Satyam PO documents
  * PO storage, editing, deletion, and line-item tracking
* Incoming invoice processing
  * PDF upload and scanned-invoice extraction
  * Claude vision extraction via the Anthropic API
  * Manual invoice creation and editing
* PO fulfillment
  * PO vs invoice matching by PO number, supplier, and product similarity
* Palletization and warehouse zone placement
  * Pallet record creation
  * Grade-to-zone recommendation
  * Zone confirmation, movement, and deletion flows
* Production workflows
  * Order Sheet / Production PI records
  * Confirmed order sync into Production Sheet
  * Production Sheet allocation tracking
  * Job card creation and production confirmation
* User management and permissions
  * Roles: `manager`, `staff` / `employee`, `marketing`, `production`
  * Backend API authorization plus frontend visibility guards

## Tech Stack

* Backend: Python standard-library HTTP server plus `psycopg`
* Frontend: static HTML, CSS, and JavaScript
* Database: Supabase Postgres
* PDF parsing: `pdfplumber`, `pypdfium2`, `Pillow`
* AI invoice extraction: Anthropic Claude vision API
* Data import tooling: CSV import scripts with a legacy local SQLite setup path

## Project Structure

* `backend/api_server.py` - main API and static-file server
* `backend/permissions.py` - backend role and route permission checks
* `backend/po_*` - purchase-order parsing, storage, and fulfillment logic
* `backend/invoice_*` - invoice parsing and database logic
* `backend/zone_placement.py` - pallet and warehouse zone logic
* `backend/satyam_erp_setup.py` - CSV import / legacy local SQLite setup helper
* `frontend/*.html` - static app pages
* `frontend/js/auth.js` - frontend auth, token handling, and permission UI
* `frontend/js/ims-export.js` - shared IMS CSV export helper
* `tests/test_invoice.py` - invoice extraction environment check and debug runner

## Environment Variables

Required for the main backend:

```sh
export SUPABASE_DB_URL="postgresql://..."
```

Required only for scanned invoice extraction:

```sh
export ANTHROPIC_API_KEY="sk-ant-..."
```

Optional:

```sh
export PORT=8083
export INVOICE_DEBUG=1
```

`INVOICE_DEBUG=1` saves rendered invoice page images to `/tmp` while debugging
invoice extraction.

## How to Run

Install dependencies:

```sh
pip install -r requirements.txt
```

Run the backend server:

```sh
cd backend
python api_server.py
```

Open:

```text
http://localhost:8083
```

The frontend files currently call the deployed Render API URL in many places
(`https://erp-satyam-1.onrender.com`). If you want the frontend to use a local
backend, update those API constants to point at `http://localhost:8083`.

## Useful Commands

Check invoice extraction dependencies:

```sh
python tests/test_invoice.py --check
```

Run the invoice extraction debugger:

```sh
python tests/test_invoice.py path/to/invoice.pdf
```

Compare Production Sheet product names against IMS Master names:

```sh
python backend/debug_match_production_products.py
```

## Data and Persistence Notes

The live application uses Supabase Postgres. Some older import/setup code still
supports creating a local SQLite database from CSV files, but that is not the
main runtime database used by `api_server.py`.

Several backend handlers perform small idempotent Postgres migrations at startup
or before a feature runs. For example, they may add a missing column with
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`. This lets the app tolerate older
database schemas while newer code is deployed.

## Security Notes

Do not commit database URLs, API keys, uploaded PDFs, or real business data.
User sessions are stored in memory by the Python process, so users are logged
out when the server restarts. Password values are currently compared against the
stored `password_hash` field directly; this should be upgraded to real password
hashing before broader production use.

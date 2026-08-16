"""
Create Proforma Invoice — the documents Satyam issues to its buyers.

This is the outbound counterpart to pi_uploads.py. That module ingests a PI as a
PDF someone else produced; this one composes a PI here and renders it through
pi_pdf.py onto the template measured off the real document.

Four tables:

    pi_documents          the invoice header
    pi_document_lines     its goods
    pi_bank_accounts      the beneficiary blocks the Bank dropdown offers
    pi_option_values      the vocabulary behind every other dropdown

The option table exists so the form's lists are data, not code. Every dropdown
on the form except Bank, Consignee and Exporter reads from it, which is why the
form can offer "+ Add" beside them: a value the business needs tomorrow is a
row, not a deploy.

Money is NUMERIC and quantities are NUMERIC(18,3); both are serialised to JSON
as strings so a rate entered as 2.875 comes back as 2.875 and not 2.8749999.

Scoping follows the project's single mechanism: company_id on every row,
TENANT_PRED on every read, and ensure_table_isolation() per table because
ensure_tenant_schema() short-circuits on an already-migrated database.
"""

from __future__ import annotations

import datetime as _dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import audit
import schema_once
import tenancy

_TENANT_PRED = tenancy.TENANT_PRED

_MAX_TEXT = 300
_MAX_LONG = 4000
MAX_LINES = 12          # pi_pdf's template carries twelve item slots

STATUSES = ('draft', 'issued')

# ── The two kinds of PI ──────────────────────────────────────────────────────
# An export PI moves goods through a port; a domestic one goes straight to the
# customer. There is no pre-carriage, no vessel, no loading or discharge port,
# no place of receipt and no country of origin — those describe a leg that does
# not exist — and no global discount.
#
# One document type with a flag, not two: everything else about the two is the
# same, and a second table would have meant two of every query, two renderers
# and two places to fix the next bug. The fields a domestic PI does not have
# are listed once, here, and both the API and the form read this list, so they
# cannot disagree about what the form shows and what the server will accept.
PI_TYPES = ('international', 'domestic')
DEFAULT_PI_TYPE = 'international'

DOMESTIC_HIDDEN_FIELDS = (
    'pre_carriage_by',
    'vessel_flight',
    'port_of_loading',
    'port_of_discharge',
    'place_of_receipt',
    'country_of_origin',
    'global_discount_percent',
    'global_discount_amount',
)

# Required on an export PI, not on a domestic one: a dispatch by road has no
# discharge port to name.
INTERNATIONAL_REQUIRED = ('port_of_discharge',)


def hidden_fields(pi_type: str) -> tuple:
    return DOMESTIC_HIDDEN_FIELDS if pi_type == 'domestic' else ()

# ── Exporters ────────────────────────────────────────────────────────────────
# The units a PI can be issued from. Unit-II's block is transcribed from the
# document the business already sends; Unit-I's comes from po_company_config so
# the PO and the PI cannot disagree about the same unit. Held here rather than
# in a table because a new manufacturing unit is a rare, deliberate event that
# warrants a code change and a review.
EXPORTERS = {
    'unit-2': {
        'code': 'unit-2',
        'name': 'SATYAM PLASTFAB LIMITED UNIT-II',
        'address': ('MULTI PRODUCT SEZ OF MAHINDRA WORLD CITY PLOT NO:- PA-010-009 '
                    'VILLAGE-KALWARA,TEHSIL, SANGANER JAIPUR RAJASTHAN- INDIA 302037'),
        'iec': '1309011401',
        'gstn': '08AAMCS1452R2ZM',
        'contact': '+91-9829340260, +91-9828160260',
        'email': ('info@satyampolyplast.com, ashish@satyampolyplast.com, '
                  'ritu@satyampolyplast.com'),
    },
    'unit-1': {
        'code': 'unit-1',
        'name': 'SATYAM PLASTFAB LTD. UNIT I',
        'address': ('E-137, E-137-A BAGRU EXTN. PHASE -2, RIICO INDUSTRIAL AREA '
                    'BAGRU, JAIPUR, RAJASTHAN - INDIA'),
        'iec': '1309011401',
        'gstn': '08AAMCS1452R1ZN',
        'contact': '+91-9660111060',
        'email': 'info@satyampolyplast.com',
    },
}
DEFAULT_EXPORTER = 'unit-2'

# ── Dropdown vocabularies ────────────────────────────────────────────────────
# Seeded once with the values the business's existing form already offers, taken
# from the sample PI and the current Create Proforma Invoice screen. This is
# vocabulary, not business data: no invoice, buyer or bank account is invented.
OPTION_TYPES = (
    'pre_carriage_by', 'vessel_flight', 'port_of_loading', 'port_of_discharge',
    'final_destination', 'country_of_origin', 'place_of_receipt',
    'shipment', 'unit_of_measure', 'packing_type', 'delivery_term',
    'lead_time', 'document_required', 'container_size', 'documents_by',
    'bag_size', 'bag_type', 'courier_preference',
)

_SEED_OPTIONS = {
    'pre_carriage_by': ['By Road', 'By Rail', 'By Air'],
    'vessel_flight': ['By Sea', 'By Air'],
    'port_of_loading': ['MUNDRA SEA PORT', 'NHAVA SHEVA', 'PIPAVAV PORT'],
    'shipment': ['FCL', 'LCL'],
    'unit_of_measure': ['MT', 'KG'],
    'packing_type': ['Palletize', 'Non-Palletize', 'Shrink Wrapped'],
    'delivery_term': ['FOB', 'CFR', 'CIF', 'EXW', 'DAP'],
    'lead_time': ['Immediate', 'Within 1 week', 'Within 2 weeks',
                  'Within 3 weeks', 'Within 4 weeks'],
    'document_required': ['1 Set', '2 Set', '3 Set'],
    'container_size': ['N/A', '20 Feet', '40 Feet', '40 Feet HC'],
    'documents_by': ['N/A', 'Direct Courier', 'Through Bank'],
    'bag_size': ['25 Kg Bags', '20 Kg Bags', '500 Kg Jumbo Bags'],
    'bag_type': ['Satyam Bags', 'Customized Bags', 'Standard PP Bags'],
    'courier_preference': ['DHL', 'ARAMEX', 'FEDEX', 'DTDC', 'TNT', 'UPS'],
    'country_of_origin': ['INDIA'],
}

# Boilerplate that is the same on nearly every PI. Offered as the starting
# content of the two free-text blocks so the operator edits rather than retypes;
# whatever they leave is what prints.
DEFAULT_DOCUMENTS = [
    'Full set 3/3 clean on board Ocean Bill of Lading.',
    'Signed commercial Invoice certified by Chamber of Commerce in three copies.',
    'Packing List 3 original + 1 copy',
    'Certificate of Origin issued by the Chamber of Commerce in one original + 1 copy',
    'Partial shipments allowed',
    'Transshipment: allowed',
]


def _get_conn():
    return tenancy.get_conn()


def _company_id() -> int:
    return tenancy.require_tenant_company_id()


# ─────────────────────────────────────────────────────────────────────────────
# Validation. ValueError -> api_server renders a 400 carrying the message.
# ─────────────────────────────────────────────────────────────────────────────

def _text(value, field: str, *, max_len: int = _MAX_TEXT, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            raise ValueError(f'{field} is required.')
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise ValueError(f'{field} is required.')
        return None
    if len(text) > max_len:
        raise ValueError(f'{field} must be {max_len} characters or fewer.')
    return text


def _date(value, field: str, *, required: bool = False) -> Optional[_dt.date]:
    if value in (None, ''):
        if required:
            raise ValueError(f'{field} is required.')
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value).strip()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            return _dt.datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError(f'{field} must be a date in YYYY-MM-DD or DD/MM/YYYY format.')


def _decimal(value, field: str, *, places: int = 2, default=None) -> Optional[Decimal]:
    if value in (None, ''):
        return default
    if isinstance(value, float):
        value = repr(value)
    try:
        parsed = Decimal(str(value).strip().replace(',', ''))
    except (InvalidOperation, ValueError):
        raise ValueError(f'{field} must be a number.')
    if not parsed.is_finite():
        raise ValueError(f'{field} must be a finite number.')
    if parsed < 0:
        raise ValueError(f'{field} cannot be negative.')
    parsed = parsed.quantize(Decimal(1).scaleb(-places))
    if len(parsed.as_tuple().digits) > 18:
        raise ValueError(f'{field} is too large.')
    return parsed


def _currency(value) -> str:
    code = re.sub(r'[^A-Z]', '', str(value or '').upper())
    if len(code) != 3:
        raise ValueError('Select a currency.')
    return code


def _exporter(value) -> str:
    code = str(value or DEFAULT_EXPORTER).strip().lower()
    if code not in EXPORTERS:
        raise ValueError('Select an exporter.')
    return code


def _pi_type(value) -> str:
    text = str(value or DEFAULT_PI_TYPE).strip().lower()
    if text not in PI_TYPES:
        raise ValueError(f'PI type must be one of: {", ".join(PI_TYPES)}.')
    return text


def _status(value) -> str:
    text = str(value or 'draft').strip().lower()
    if text not in STATUSES:
        raise ValueError(f'Status must be one of: {", ".join(STATUSES)}.')
    return text


def _serialise(value: Any):
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _row(record) -> dict:
    return {k: _serialise(v) for k, v in dict(record).items()}


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

_TABLES = ('pi_documents', 'pi_bank_accounts', 'pi_option_values')


@schema_once.once_per_process
def ensure_schema(con=None) -> None:
    own = con is None
    if own:
        con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_documents (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                reference TEXT NOT NULL,
                pi_date DATE,
                -- 'international' or 'domestic'. See DOMESTIC_HIDDEN_FIELDS for
                -- what the second one does not carry.
                pi_type TEXT NOT NULL DEFAULT 'international',
                exporter_code TEXT NOT NULL DEFAULT 'unit-2',
                currency TEXT NOT NULL DEFAULT 'USD',
                -- Consignee is a Buyer Master link, not typed text: the same
                -- relationship the export tracker and the CRM already use.
                consignee_buyer_id BIGINT,
                consignee_name TEXT,
                consignee_address TEXT,
                consignee_phone TEXT,
                consignee_email TEXT,
                -- Notify/buyer is usually the consignee, occasionally not.
                notify_same_as_consignee BOOLEAN NOT NULL DEFAULT TRUE,
                notify_name TEXT,
                notify_address TEXT,
                notify_phone TEXT,
                notify_email TEXT,
                -- Shipment
                pre_carriage_by TEXT,
                vessel_flight TEXT,
                port_of_loading TEXT,
                port_of_discharge TEXT,
                final_destination TEXT,
                place_of_receipt TEXT,
                country_of_origin TEXT,
                shipment TEXT,
                unit_of_measure TEXT NOT NULL DEFAULT 'MT',
                packing_type TEXT,
                -- Which amount line the document shows above Net Amount.
                delivery_term TEXT,
                show_fob BOOLEAN NOT NULL DEFAULT FALSE,
                -- Instructions
                lead_time TEXT,
                bank_account_id BIGINT,
                document_required TEXT,
                container_size TEXT,
                documents_by TEXT,
                courier_preference TEXT,
                bag_size TEXT,
                bag_type TEXT,
                dispatch_details TEXT,
                -- Money. Discount is stored BOTH ways: the percentage the user
                -- typed and the amount it worked out to, because re-deriving a
                -- percentage from a rounded amount does not round-trip.
                global_discount_percent NUMERIC(9,4) NOT NULL DEFAULT 0,
                global_discount_amount NUMERIC(18,2) NOT NULL DEFAULT 0,
                freight_charge NUMERIC(18,2) NOT NULL DEFAULT 0,
                insurance NUMERIC(18,2) NOT NULL DEFAULT 0,
                note TEXT,
                terms TEXT,
                documents TEXT,
                status TEXT NOT NULL DEFAULT 'draft',
                created_by_username TEXT,
                updated_by_username TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_document_lines (
                id BIGSERIAL PRIMARY KEY,
                pi_document_id BIGINT NOT NULL
                    REFERENCES pi_documents(id) ON DELETE CASCADE,
                line_no INTEGER NOT NULL DEFAULT 1,
                -- What prints on the PI. Kept separate from the linked master
                -- item on purpose: a buyer's name for a grade is frequently not
                -- our internal item name, and the customer's document has to
                -- read the way the customer expects.
                description TEXT,
                -- The IMS master row this line refers to, when it could be
                -- resolved. Nullable and never enforced — matching is
                -- deliberately non-blocking, the same decision already taken for
                -- PI upload approval.
                master_item_id BIGINT,
                master_item_name TEXT,
                master_sku_code TEXT,
                quantity NUMERIC(18,3) NOT NULL DEFAULT 0,
                rate NUMERIC(18,4) NOT NULL DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_bank_accounts (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                label TEXT NOT NULL,
                beneficiary_name TEXT,
                bank_name TEXT,
                account_no TEXT,
                swift_code TEXT,
                correspondent_bank TEXT,
                correspondent_swift TEXT,
                correspondent_account TEXT,
                bank_address TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_option_values (
                id BIGSERIAL PRIMARY KEY,
                company_id BIGINT,
                option_type TEXT NOT NULL,
                value TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 100,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for ddl in (
            # Added after the fact for databases created before domestic PIs.
            "ALTER TABLE pi_documents ADD COLUMN IF NOT EXISTS pi_type TEXT "
            "NOT NULL DEFAULT 'international'",
            # Domestic beneficiaries are identified by IFSC, not SWIFT.
            "ALTER TABLE pi_bank_accounts ADD COLUMN IF NOT EXISTS ifsc TEXT",
            "ALTER TABLE pi_document_lines ADD COLUMN IF NOT EXISTS master_item_id BIGINT",
            "ALTER TABLE pi_document_lines ADD COLUMN IF NOT EXISTS master_item_name TEXT",
            "ALTER TABLE pi_document_lines ADD COLUMN IF NOT EXISTS master_sku_code TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_documents_reference "
            "ON pi_documents(company_id, UPPER(reference))",
            "CREATE INDEX IF NOT EXISTS idx_pi_documents_date "
            "ON pi_documents(company_id, pi_date DESC, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_pi_document_lines_doc "
            "ON pi_document_lines(pi_document_id, line_no)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_option_values "
            "ON pi_option_values(company_id, option_type, UPPER(value))",
        ):
            cur.execute(ddl)

        for table in _TABLES:
            tenancy.ensure_table_isolation(cur, table)
        # Seeding deliberately does NOT happen here. ensure_schema runs once per
        # process, and at startup there is no request and therefore no tenant —
        # the seed would no-op and never get another chance. It runs from
        # list_options() instead, where a company is in scope.
        if own:
            con.commit()
    except Exception:
        if own:
            con.rollback()
        raise
    finally:
        if own:
            con.close()


def _seed_options(cur) -> None:
    """
    Put the vocabulary the existing form already offers into an empty list.

    Only ever ADDS, and only into an option type that has no rows at all — so a
    value the business deletes stays deleted, and a list they have curated is
    never touched.
    """
    company_id = tenancy.get_request_company_id()
    if not company_id:
        return
    cur.execute(
        f'SELECT DISTINCT option_type FROM pi_option_values WHERE {_TENANT_PRED}'
    )
    populated = {r['option_type'] for r in (cur.fetchall() or [])}
    for option_type, values in _SEED_OPTIONS.items():
        if option_type in populated:
            continue
        for order, value in enumerate(values):
            cur.execute(
                """
                INSERT INTO pi_option_values (company_id, option_type, value, sort_order)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (company_id, option_type, value, order),
            )


# ─────────────────────────────────────────────────────────────────────────────
# Options and masters
# ─────────────────────────────────────────────────────────────────────────────

def list_options() -> dict:
    """
    Every dropdown the form renders, in one round trip.

    Also the point at which an empty vocabulary gets seeded, because this is the
    first place a tenant is in scope (see the note in ensure_schema).
    """
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        _seed_options(cur)
        con.commit()
        cur.execute(
            f'SELECT option_type, value FROM pi_option_values WHERE {_TENANT_PRED} '
            f'ORDER BY option_type, sort_order, UPPER(value)'
        )
        grouped: dict[str, list[str]] = {t: [] for t in OPTION_TYPES}
        for record in cur.fetchall() or []:
            grouped.setdefault(record['option_type'], []).append(record['value'])

        cur.execute(
            f'SELECT id, label, beneficiary_name, bank_name, account_no, swift_code, ifsc, '
            f'correspondent_bank, correspondent_swift, correspondent_account, bank_address '
            f'FROM pi_bank_accounts WHERE is_active IS TRUE AND {_TENANT_PRED} '
            f'ORDER BY label'
        )
        banks = [_row(r) for r in (cur.fetchall() or [])]
    finally:
        con.close()

    import export_buyers
    return {
        'options': grouped,
        'banks': banks,
        # Consignee and Notify come from the Buyer Master — the same list the
        # export tracker and the CRM read, never a second copy.
        'buyers': export_buyers.list_active_buyers_for_export(),
        'exporters': [EXPORTERS[c] for c in ('unit-2', 'unit-1')],
        'currencies': ['USD', 'EUR', 'GBP', 'AED', 'INR', 'SAR', 'SGD', 'AUD'],
        'default_documents': list(DEFAULT_DOCUMENTS),
        'max_lines': MAX_LINES,
        # The form hides exactly what the server will clear. One list, read by
        # both, so they cannot drift into disagreeing.
        'pi_types': [
            {'value': 'international', 'label': 'International',
             'hidden': [], 'required': list(INTERNATIONAL_REQUIRED)},
            {'value': 'domestic', 'label': 'Domestic',
             'hidden': list(DOMESTIC_HIDDEN_FIELDS), 'required': []},
        ],
    }


def add_option(option_type: str, value: str) -> dict:
    """The "+" beside a dropdown. Rejects a type the form does not have."""
    ensure_schema()
    if option_type not in OPTION_TYPES:
        raise ValueError('Unknown option list.')
    text = _text(value, 'Value', required=True)
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            """
            INSERT INTO pi_option_values (company_id, option_type, value, sort_order)
            VALUES (%s, %s, %s, 500)
            ON CONFLICT DO NOTHING
            """,
            (_company_id(), option_type, text),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {'option_type': option_type, 'value': text}


def create_bank(payload: dict) -> dict:
    ensure_schema()
    if not isinstance(payload, dict):
        raise ValueError('Request body must be a JSON object.')
    values = {
        'label': _text(payload.get('label'), 'Bank label', required=True),
        'beneficiary_name': _text(payload.get('beneficiary_name'), "Beneficiary's Name"),
        'bank_name': _text(payload.get('bank_name'), 'Bank Name'),
        'account_no': _text(payload.get('account_no'), 'A/C No.'),
        'swift_code': _text(payload.get('swift_code'), 'Swift Code'),
        'ifsc': _text(payload.get('ifsc'), 'IFSC'),
        'correspondent_bank': _text(payload.get('correspondent_bank'), 'Correspondent Bank'),
        'correspondent_swift': _text(payload.get('correspondent_swift'), 'Correspondent Swift Code'),
        'correspondent_account': _text(payload.get('correspondent_account'), 'Correspondent Account'),
        'bank_address': _text(payload.get('bank_address'), 'Bank Address'),
    }
    con = _get_conn()
    cur = con.cursor()
    try:
        cur.execute(
            f"""
            INSERT INTO pi_bank_accounts
                (company_id, {', '.join(values)})
            VALUES ({', '.join(['%s'] * (len(values) + 1))})
            RETURNING id
            """,
            [_company_id()] + list(values.values()),
        )
        new_id = int(cur.fetchone()['id'])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return dict(values, id=new_id)


# ─────────────────────────────────────────────────────────────────────────────
# References
# ─────────────────────────────────────────────────────────────────────────────

REFERENCE_PREFIX = 'SPL/'


def next_reference() -> str:
    """
    The next unused PI number, continuing the business's own series.

    Derived from the highest number already on record rather than a counter, so
    it survives a restore and cannot hand out a number twice after one is
    deleted. The uniqueness index is the real guard; this is a suggestion the
    user can overwrite.
    """
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f"SELECT reference FROM pi_documents WHERE {_TENANT_PRED} "
            f"AND reference ~ '^SPL/[0-9]+$'"
        )
        numbers = [int(r['reference'].split('/', 1)[1]) for r in (cur.fetchall() or [])]
        # Also look at the PIs already uploaded, so a created PI does not reuse a
        # number that an uploaded document is already using.
        cur.execute(
            f"SELECT pi_no FROM customer_pi_uploads WHERE {_TENANT_PRED} "
            f"AND pi_no ~ '^SPL/[0-9]+$'"
        )
        numbers += [int(r['pi_no'].split('/', 1)[1]) for r in (cur.fetchall() or [])]
    finally:
        con.close()
    nxt = (max(numbers) + 1) if numbers else 1
    return f'{REFERENCE_PREFIX}{nxt:06d}'


# ─────────────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────────────

_HEADER_COLS = (
    'id, reference, pi_date, pi_type, exporter_code, currency, consignee_buyer_id, '
    'consignee_name, consignee_address, consignee_phone, consignee_email, '
    'notify_same_as_consignee, notify_name, notify_address, notify_phone, notify_email, '
    'pre_carriage_by, vessel_flight, port_of_loading, port_of_discharge, '
    'final_destination, place_of_receipt, country_of_origin, shipment, '
    'unit_of_measure, packing_type, delivery_term, show_fob, '
    'lead_time, bank_account_id, document_required, container_size, documents_by, '
    'courier_preference, bag_size, bag_type, dispatch_details, '
    'global_discount_percent, global_discount_amount, freight_charge, insurance, '
    'note, terms, documents, status, created_by_username, updated_by_username, updated_at'
)

_SEARCH = ('reference', 'consignee_name', 'notify_name', 'port_of_discharge')


def _totals(lines: list[dict], header: dict) -> dict:
    """
    Money, recomputed from the stored lines every time it is read.

    Never stored: a subtotal saved beside the lines it came from is one edit
    away from disagreeing with them, and this figure is what the buyer pays.
    """
    subtotal = sum(
        (Decimal(str(line.get('quantity') or 0)) * Decimal(str(line.get('rate') or 0)))
        for line in lines
    ) if lines else Decimal(0)
    subtotal = subtotal.quantize(Decimal('0.01'))
    discount = Decimal(str(header.get('global_discount_amount') or 0))
    freight = Decimal(str(header.get('freight_charge') or 0))
    insurance = Decimal(str(header.get('insurance') or 0))
    total = (subtotal - discount + freight + insurance).quantize(Decimal('0.01'))
    return {
        'subtotal': format(subtotal, 'f'),
        'discount_amount': format(discount, 'f'),
        'freight_charge': format(freight, 'f'),
        'insurance': format(insurance, 'f'),
        'total': format(total, 'f'),
        'total_quantity': format(
            sum((Decimal(str(l.get('quantity') or 0)) for l in lines), Decimal(0)), 'f'),
    }


def _attach(cur, headers: list[dict]) -> list[dict]:
    """Hang each header's lines and derived totals off it in one extra query."""
    if not headers:
        return []
    ids = [int(h['id']) for h in headers]
    cur.execute(
        'SELECT id, pi_document_id, line_no, description, master_item_id, '
        'master_item_name, master_sku_code, quantity, rate '
        'FROM pi_document_lines WHERE pi_document_id = ANY(%s) '
        'ORDER BY pi_document_id, line_no, id',
        (ids,),
    )
    by_doc: dict[int, list[dict]] = {}
    for record in cur.fetchall() or []:
        row = _row(record)
        by_doc.setdefault(int(row['pi_document_id']), []).append(row)
    for header in headers:
        header['lines'] = by_doc.get(int(header['id']), [])
        header['totals'] = _totals(header['lines'], header)
        header['exporter'] = EXPORTERS.get(header.get('exporter_code')) or {}
    return headers


def list_documents(search: Optional[str] = None) -> list[dict]:
    """Every created PI, newest first — the order the register is read in."""
    ensure_schema()
    where = [_TENANT_PRED]
    params: list[Any] = []
    term = (search or '').strip()
    if term:
        where.append('(' + ' OR '.join(
            f"COALESCE({c}, '') ILIKE %s" for c in _SEARCH) + ')')
        params.extend([f'%{term}%'] * len(_SEARCH))

    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f'SELECT {_HEADER_COLS} FROM pi_documents WHERE {" AND ".join(where)} '
            # Undated drafts first rather than buried: they are the ones that
            # still need attention.
            f'ORDER BY pi_date DESC NULLS FIRST, id DESC',
            params,
        )
        return _attach(cur, [_row(r) for r in (cur.fetchall() or [])])
    finally:
        con.close()


def get_document(document_id: int) -> Optional[dict]:
    ensure_schema()
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f'SELECT {_HEADER_COLS} FROM pi_documents WHERE id = %s AND {_TENANT_PRED}',
            (document_id,),
        )
        found = cur.fetchone()
        if not found:
            return None
        return _attach(cur, [_row(found)])[0]
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────────────

_FIELDS = (
    'reference', 'pi_date', 'pi_type', 'exporter_code', 'currency',
    'consignee_buyer_id', 'consignee_name', 'consignee_address',
    'consignee_phone', 'consignee_email',
    'notify_same_as_consignee', 'notify_name', 'notify_address',
    'notify_phone', 'notify_email',
    'pre_carriage_by', 'vessel_flight', 'port_of_loading', 'port_of_discharge',
    'final_destination', 'place_of_receipt', 'country_of_origin', 'shipment',
    'unit_of_measure', 'packing_type', 'delivery_term', 'show_fob',
    'lead_time', 'bank_account_id', 'document_required', 'container_size',
    'documents_by', 'courier_preference', 'bag_size', 'bag_type', 'dispatch_details',
    'global_discount_percent', 'global_discount_amount', 'freight_charge', 'insurance',
    'note', 'terms', 'documents', 'status',
)


def _norm_product_key(value) -> str:
    """Same normalisation pi_uploads uses, so both paths match alike."""
    import re
    text = str(value or '').casefold()
    text = re.sub(r'[\s\-_/.,;:()]+', ' ', text)
    text = re.sub(r'[^\w\s]', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def master_products(cur=None) -> list[dict]:
    """
    Sellable items from the IMS master, newest import run only.

    Scoped to the current snapshot deliberately. pi_uploads._match_product reads
    inventory_master without that filter and can therefore match a row from an
    import that has since been superseded; this path does not repeat that.

    Finished Goods first because that is what a PI sells, but everything is
    returned — several masters have items that were never categorised, and
    hiding them would just push people back to typing free text.
    """
    own = cur is None
    con = None
    if own:
        con = _get_conn()
        cur = con.cursor()
    try:
        cur.execute(
            f"""
            SELECT id, sku_code, item_name, category, grade, qty_unit
              FROM inventory_master
             WHERE {_TENANT_PRED}
               AND COALESCE(item_name, '') <> ''
               AND import_run_id = (SELECT MAX(id)::text FROM import_runs
                                     WHERE module = 'ims_master' AND {_TENANT_PRED})
             ORDER BY (COALESCE(category, '') ILIKE 'Finished Goods') DESC,
                      item_name
            """
        )
        return [{
            'id': int(r['id']),
            'sku_code': r.get('sku_code'),
            'item_name': r.get('item_name'),
            'category': r.get('category'),
            'grade': r.get('grade'),
            'qty_unit': r.get('qty_unit'),
            'is_finished_good': str(r.get('category') or '').strip().lower() == 'finished goods',
        } for r in cur.fetchall()]
    finally:
        if own and con is not None:
            con.close()


def _resolve_master(cur, item_id, description: Optional[str]) -> dict:
    """
    Work out which master item a line refers to.

    An explicit id wins. Failing that the description is matched by name, so a
    PI typed rather than picked still gets linked when the name is right. An
    unresolvable line is stored unlinked rather than rejected.
    """
    blank = {'master_item_id': None, 'master_item_name': None, 'master_sku_code': None}
    products = master_products(cur)
    if item_id not in (None, '', 'none'):
        try:
            wanted = int(item_id)
        except (TypeError, ValueError):
            raise ValueError('Product must be chosen from the IMS master list.')
        for product in products:
            if product['id'] == wanted:
                return {'master_item_id': product['id'],
                        'master_item_name': product['item_name'],
                        'master_sku_code': product['sku_code']}
        # An id that is not in the current snapshot: the master was re-imported
        # and this item is gone. Fall through to the name, rather than failing a
        # PI over an inventory import.
    key = _norm_product_key(description)
    if key:
        for product in products:
            if _norm_product_key(product['item_name']) == key:
                return {'master_item_id': product['id'],
                        'master_item_name': product['item_name'],
                        'master_sku_code': product['sku_code']}
    return blank


def _clean_lines(payload: dict, cur=None) -> list[dict]:
    raw = payload.get('lines') or []
    if not isinstance(raw, list):
        raise ValueError('Lines must be a list.')
    lines = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f'Line {index + 1} is malformed.')
        description = _text(item.get('description'), f'Line {index + 1} name',
                            max_len=_MAX_LONG)
        quantity = _decimal(item.get('quantity'), f'Line {index + 1} quantity',
                            places=3, default=Decimal(0))
        rate = _decimal(item.get('rate'), f'Line {index + 1} unit price',
                        places=4, default=Decimal(0))
        # A row with nothing on it is the empty row the grid always shows, not
        # an error and not a line to save.
        if not description and not quantity and not rate:
            continue
        if not description:
            raise ValueError(f'Line {index + 1} needs a name.')
        entry = {'description': description, 'quantity': quantity, 'rate': rate}
        entry.update(_resolve_master(cur, item.get('master_item_id'), description)
                     if cur is not None else
                     {'master_item_id': None, 'master_item_name': None,
                      'master_sku_code': None})
        lines.append(entry)
    if len(lines) > MAX_LINES:
        raise ValueError(
            f'A Proforma Invoice holds at most {MAX_LINES} lines; this one has {len(lines)}.')
    return lines


def _clean_header(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError('Request body must be a JSON object.')

    pi_type = _pi_type(payload.get('pi_type'))
    consignee_id = payload.get('consignee_buyer_id')
    consignee_id = int(consignee_id) if str(consignee_id or '').strip().isdigit() else None
    same = bool(payload.get('notify_same_as_consignee', True))

    values = {
        'reference': _text(payload.get('reference'), 'Reference', required=True),
        'pi_date': _date(payload.get('pi_date'), 'Date', required=True),
        'pi_type': pi_type,
        'exporter_code': _exporter(payload.get('exporter_code')),
        'currency': _currency(payload.get('currency')),
        'consignee_buyer_id': consignee_id,
        'consignee_name': _text(payload.get('consignee_name'), 'Consignee', required=True),
        'consignee_address': _text(payload.get('consignee_address'), 'Consignee address', max_len=_MAX_LONG),
        'consignee_phone': _text(payload.get('consignee_phone'), 'Consignee phone'),
        'consignee_email': _text(payload.get('consignee_email'), 'Consignee email'),
        'notify_same_as_consignee': same,
        'notify_name': _text(payload.get('notify_name'), 'Notify name'),
        'notify_address': _text(payload.get('notify_address'), 'Notify address', max_len=_MAX_LONG),
        'notify_phone': _text(payload.get('notify_phone'), 'Notify phone'),
        'notify_email': _text(payload.get('notify_email'), 'Notify email'),
        'pre_carriage_by': _text(payload.get('pre_carriage_by'), 'Pre-carriage By'),
        'vessel_flight': _text(payload.get('vessel_flight'), 'Vessel / Flight'),
        'port_of_loading': _text(payload.get('port_of_loading'), 'Port of Loading'),
        'port_of_discharge': _text(payload.get('port_of_discharge'), 'Port of Discharge',
                                   required=pi_type == 'international'),
        'final_destination': _text(payload.get('final_destination'), 'Final Destination'),
        'place_of_receipt': _text(payload.get('place_of_receipt'), 'Place of Receipt By Pre-carrier'),
        'country_of_origin': _text(payload.get('country_of_origin'), 'Country of Origin'),
        'shipment': _text(payload.get('shipment'), 'Shipment'),
        'unit_of_measure': (_text(payload.get('unit_of_measure'), 'Unit of Measure') or 'MT').upper(),
        'packing_type': _text(payload.get('packing_type'), 'Packing Type'),
        'delivery_term': _text(payload.get('delivery_term'), 'Delivery term'),
        'show_fob': bool(payload.get('show_fob')),
        'lead_time': _text(payload.get('lead_time'), 'Lead time of production'),
        'bank_account_id': (int(payload['bank_account_id'])
                            if str(payload.get('bank_account_id') or '').strip().isdigit()
                            else None),
        'document_required': _text(payload.get('document_required'), 'Document Required'),
        'container_size': _text(payload.get('container_size'), 'Container Size'),
        'documents_by': _text(payload.get('documents_by'), 'Documents By'),
        'courier_preference': _text(payload.get('courier_preference'), 'Any Courier Preference'),
        'bag_size': _text(payload.get('bag_size'), 'Bag Size'),
        'bag_type': _text(payload.get('bag_type'), 'Bag Type'),
        'dispatch_details': _text(payload.get('dispatch_details'), 'Dispatch Details', max_len=_MAX_LONG),
        'global_discount_percent': _decimal(payload.get('global_discount_percent'),
                                            'Global discount %', places=4, default=Decimal(0)),
        'global_discount_amount': _decimal(payload.get('global_discount_amount'),
                                           'Global discount', default=Decimal(0)),
        'freight_charge': _decimal(payload.get('freight_charge'), 'Freight Charge', default=Decimal(0)),
        'insurance': _decimal(payload.get('insurance'), 'Insurance', default=Decimal(0)),
        'note': _text(payload.get('note'), 'Note', max_len=_MAX_LONG),
        'terms': _text(payload.get('terms'), 'Terms & Conditions', max_len=_MAX_LONG, required=True),
        'documents': _text(payload.get('documents'), 'Documents Required', max_len=_MAX_LONG),
        'status': _status(payload.get('status')),
    }

    # A domestic PI does not carry these, so they are CLEARED rather than
    # trusted. Hiding a field in the browser is a courtesy; this is the part
    # that means switching a PI from export to domestic actually drops the
    # port it used to name, instead of leaving it to print later.
    for field in hidden_fields(pi_type):
        values[field] = Decimal(0) if field.startswith('global_discount') else None

    # Notify defaults to the consignee, resolved on write rather than at print
    # time so what is stored is what the document will say.
    if same:
        values['notify_name'] = values['consignee_name']
        values['notify_address'] = values['consignee_address']
        values['notify_phone'] = values['consignee_phone']
        values['notify_email'] = values['consignee_email']
    elif not values['notify_name']:
        raise ValueError('Enter the Notify party, or tick "Same as Consignee".')
    return values


def _duplicate(exc: Exception) -> bool:
    return 'uq_pi_documents_reference' in str(exc)


def _write_lines(cur, document_id: int, lines: list[dict]) -> None:
    cur.execute('DELETE FROM pi_document_lines WHERE pi_document_id = %s', (document_id,))
    for index, line in enumerate(lines):
        cur.execute(
            'INSERT INTO pi_document_lines (pi_document_id, line_no, description, '
            'master_item_id, master_item_name, master_sku_code, quantity, rate) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
            (document_id, index + 1, line['description'], line.get('master_item_id'),
             line.get('master_item_name'), line.get('master_sku_code'),
             line['quantity'], line['rate']),
        )


def create_document(payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_header(payload)
    con = _get_conn()
    cur = con.cursor()
    try:
        # Cleaned inside the connection: resolving each line against the IMS
        # master needs a cursor.
        lines = _clean_lines(payload, cur)
        cur.execute(
            f"""
            INSERT INTO pi_documents
                (company_id, {', '.join(_FIELDS)}, created_by_username, updated_by_username)
            VALUES ({', '.join(['%s'] * (len(_FIELDS) + 3))})
            RETURNING id
            """,
            # company_id explicitly rather than via the BEFORE INSERT trigger: a
            # row that lands NULL saves fine and is then invisible to every
            # tenant-scoped read.
            [_company_id()] + [values[f] for f in _FIELDS]
            + [(actor or {}).get('username'), (actor or {}).get('username')],
        )
        new_id = int(cur.fetchone()['id'])
        _write_lines(cur, new_id, lines)
        con.commit()
    except Exception as exc:
        con.rollback()
        if _duplicate(exc):
            raise ValueError(f'Proforma Invoice {values["reference"]} already exists.')
        raise
    finally:
        con.close()
    return get_document(new_id)


def update_document(document_id: int, payload: dict, actor: Optional[dict]) -> dict:
    ensure_schema()
    values = _clean_header(payload)
    assignments = ', '.join(f'{f} = %s' for f in _FIELDS)
    con = _get_conn()
    cur = con.cursor()
    try:
        lines = _clean_lines(payload, cur)
        cur.execute(
            f"""
            UPDATE pi_documents SET {assignments},
                   updated_by_username = %s, updated_at = NOW()
             WHERE id = %s AND {_TENANT_PRED}
            """,
            [values[f] for f in _FIELDS] + [(actor or {}).get('username'), document_id],
        )
        if cur.rowcount == 0:
            raise ValueError('Proforma Invoice not found.')
        _write_lines(cur, document_id, lines)
        con.commit()
    except Exception as exc:
        con.rollback()
        if _duplicate(exc):
            raise ValueError(f'Proforma Invoice {values["reference"]} already exists.')
        raise
    finally:
        con.close()
    return get_document(document_id)


def delete_document(document_id: int) -> bool:
    ensure_schema()
    con = _get_conn()
    cur = con.cursor()
    try:
        # Lines go with the parent through ON DELETE CASCADE.
        audit.capture(cur, 'pi_documents', document_id)
        cur.execute(
            f'DELETE FROM pi_documents WHERE id = %s AND {_TENANT_PRED}', (document_id,))
        deleted = cur.rowcount > 0
        con.commit()
        return deleted
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ─────────────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────────────

def _bank_block(bank_account_id) -> dict:
    if not bank_account_id:
        return {}
    con = _get_conn()
    try:
        cur = con.cursor()
        cur.execute(
            f'SELECT beneficiary_name, bank_name, account_no, swift_code, ifsc, '
            f'correspondent_bank, correspondent_swift, correspondent_account, bank_address '
            f'FROM pi_bank_accounts WHERE id = %s AND {_TENANT_PRED}',
            (int(bank_account_id),),
        )
        found = cur.fetchone()
        return _row(found) if found else {}
    finally:
        con.close()


# The shipment block, as ordered label/value pairs. The template reads two pairs
# per row and hides what is left over, so a domestic PI simply supplies fewer.
_SHIPMENT_ROWS_INTERNATIONAL = (
    ('Shipment :', 'shipment'),
    ('Pre-carriage By :', 'pre_carriage_by'),
    ('Vessel/Flight :', 'vessel_flight'),
    ('Place of Receipt By Pre-carrier :', 'place_of_receipt'),
    ('Port of Loading :', 'port_of_loading'),
    ('Port of Discharge :', 'port_of_discharge'),
    ('Country of Origin :', 'country_of_origin'),
    ('Final Destination :', 'final_destination'),
)

# No port leg at all, so the two facts that survive are what is being sent and
# where it is going.
_SHIPMENT_ROWS_DOMESTIC = (
    ('Shipment :', 'shipment'),
    ('Delivery Location :', 'final_destination'),
)


def _shipment_rows(doc: dict) -> list:
    """Label/value pairs for the shipment table, empty ones dropped."""
    plan = (_SHIPMENT_ROWS_DOMESTIC if doc.get('pi_type') == 'domestic'
            else _SHIPMENT_ROWS_INTERNATIONAL)
    return [(label, doc.get(key)) for label, key in plan
            if str(doc.get(key) or '').strip()]


def _payload_from(doc: dict) -> dict:
    """
    Turn a PI — stored or not — into the shape pi_pdf.generate_pi_pdf expects.

    One translation point. The form's field names, the table's column names and
    the template's landmarks are all allowed to differ; this is where they meet,
    so none of the three has to bend to the others.
    """
    def lines_of(text):
        return [ln.strip() for ln in str(text or '').splitlines() if ln.strip()]

    return {
        'pi_no': doc.get('reference'),
        'pi_date': doc.get('pi_date'),
        'currency': doc.get('currency'),
        'qty_unit': doc.get('unit_of_measure'),
        'delivery_term': doc.get('delivery_term'),
        'company': doc.get('exporter') or {},
        'consignee': {
            'name': doc.get('consignee_name'), 'address': doc.get('consignee_address'),
            'phone': doc.get('consignee_phone'), 'email': doc.get('consignee_email'),
        },
        'buyer': {
            'name': doc.get('notify_name'), 'address': doc.get('notify_address'),
            'phone': doc.get('notify_phone'), 'email': doc.get('notify_email'),
        },
        'shipment_rows': _shipment_rows(doc),
        # The place the net amount is quoted to: the discharge port on an
        # export PI, the delivery location on a domestic one.
        'net_amount_label': (doc.get('port_of_discharge')
                             if doc.get('pi_type') != 'domestic'
                             else doc.get('final_destination')),
        'lines': [
            {'description': l.get('description'),
             'master_item_id': l.get('master_item_id'),
             'master_item_name': l.get('master_item_name'),
             'master_sku_code': l.get('master_sku_code'),
             'quantity': l.get('quantity'),
             'rate': l.get('rate')}
            for l in (doc.get('lines') or [])
        ],
        'bank': doc.get('bank') or _bank_block(doc.get('bank_account_id')),
        'instructions': {
            'container_size': doc.get('container_size'),
            'documents_by': doc.get('documents_by'),
            'courier_preference': doc.get('courier_preference'),
            'lead_time': doc.get('lead_time'),
            'packing_type': doc.get('packing_type'),
            'bag_type': doc.get('bag_type'),
            'bag_size': doc.get('bag_size'),
        },
        'terms': lines_of(doc.get('terms')),
        'documents': lines_of(doc.get('documents')),
    }


def preview_payload(payload: dict) -> dict:
    """
    Render what is on screen, without saving it.

    Runs the same validation the save path does — a preview that renders what a
    save would reject is a trap — but touches nothing. Rejecting here is also
    how the operator finds a missing required field before committing.
    """
    ensure_schema()
    values = _clean_header(payload)
    con = _get_conn()
    try:
        values['lines'] = _clean_lines(payload, con.cursor())
    finally:
        con.close()
    values['exporter'] = EXPORTERS.get(values['exporter_code']) or {}
    values['bank'] = _bank_block(values.get('bank_account_id'))
    return _payload_from(values)


def pdf_payload(document_id: int) -> dict:
    """The stored PI, in the shape the renderer expects."""
    doc = get_document(document_id)
    if not doc:
        raise ValueError('Proforma Invoice not found.')
    return _payload_from(doc)

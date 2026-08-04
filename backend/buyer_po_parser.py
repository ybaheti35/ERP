"""
Buyer PO extraction.

A "Buyer PO" is the purchase order our BUYER sends back to us against a Pro
Forma Invoice we issued. It is not a supplier/procurement PO — that is
po_parser.py + po_db.py, an entirely separate inbound workflow which this
module must not touch.

Mirrors pi_upload_parser: render pages via invoice_parser, extract with Claude
vision via vision_extract, normalise to the column names order_docs stores.
"""

from __future__ import annotations

import os

import invoice_parser
import vision_extract
from vision_extract import coerce_float as _f
from vision_extract import coerce_str as _s

_SYSTEM = (
    'You are a data-extraction assistant specialised in reading purchase orders'
    ' that overseas buyers issue to an exporter. Extract only what is visible on'
    ' the document and never invent a value.'
)

_PROMPT = """These are scanned page image(s) of ONE purchase order sent by a buyer to us (the exporter).

Extract every visible field into a single JSON object and return only that JSON.

Rules:
- Return null for anything you cannot read confidently. Do not guess.
- Split every distinct product line into its own line item; never merge two quantities.
- "referenced_pi_number" is the exporter's Pro Forma Invoice number that this PO is placed
  against. It often appears as "PI No", "Proforma Invoice", "Ref", "Against PI" or similar.
  Return null if the document does not reference one — do NOT put the buyer's own PO number here.
- Keep dates as YYYY-MM-DD when confidently visible, otherwise null.
- Use plain number strings for numeric fields (no currency symbols, no thousands separators).

Return exactly:
{
  "po_number": "...",
  "po_date": "...",
  "buyer_name": "...",
  "buyer_address": "...",
  "referenced_pi_number": "...",
  "currency": "...",
  "destination_port": "...",
  "delivery_terms": "...",
  "payment_terms": "...",
  "total_order_value": "...",
  "lines": [
    {
      "product_description": "...",
      "hs_code": "...",
      "quantity": "...",
      "unit": "...",
      "rate": "...",
      "amount": "..."
    }
  ]
}"""


def _normalise(result: dict) -> dict:
    """Claude JSON -> the field names order_docs.create_buyer_po stores."""
    out = {
        'po_no_raw': _s(result.get('po_number')),
        'po_date_raw': _s(result.get('po_date')),
        'buyer_raw_name': _s(result.get('buyer_name')),
        'buyer_raw_address': _s(result.get('buyer_address')),
        'referenced_pi_no_raw': _s(result.get('referenced_pi_number')),
        'currency_raw': _s(result.get('currency')),
        'port_raw': _s(result.get('destination_port')),
        'delivery_terms_raw': _s(result.get('delivery_terms')),
        'payment_terms_raw': _s(result.get('payment_terms')),
        'total_value_raw': _f(result.get('total_order_value')),
        # Curated copies start identical to the extracted values; a reviewer can
        # correct them without losing what the document actually said.
        'po_no': _s(result.get('po_number')),
        'po_date': _s(result.get('po_date')),
        'party_name': _s(result.get('buyer_name')),
        'referenced_pi_no': _s(result.get('referenced_pi_number')),
        'currency': _s(result.get('currency')),
        'port': _s(result.get('destination_port')),
        'delivery_terms': _s(result.get('delivery_terms')),
        'payment_terms': _s(result.get('payment_terms')),
        'total_value': _f(result.get('total_order_value')),
        'lines': [],
    }
    for line in result.get('lines') or []:
        desc = _s(line.get('product_description'))
        if not desc:
            continue
        out['lines'].append({
            'raw_product_description': desc,
            'raw_hs_code': _s(line.get('hs_code')),
            'raw_quantity': _f(line.get('quantity')),
            'raw_unit': _s(line.get('unit')),
            'raw_rate': _f(line.get('rate')),
            'raw_amount': _f(line.get('amount')),
            'product_description': desc,
            'hs_code': _s(line.get('hs_code')),
            'quantity': _f(line.get('quantity')),
            'unit': _s(line.get('unit')),
            'rate': _f(line.get('rate')),
            'amount': _f(line.get('amount')),
        })

    warnings = []
    if not out['po_no']:
        warnings.append('Buyer PO number could not be extracted confidently.')
    if not out['lines']:
        warnings.append('No ordered product lines could be extracted confidently.')
    if not out['referenced_pi_no']:
        warnings.append('This PO does not reference a PI number — confirm the link manually.')
    out['warnings'] = warnings
    # A PO with neither an identifier nor any line is not reviewable.
    out['extraction_status'] = 'pending' if (out['po_no'] or out['lines']) else 'failed'
    return out


def parse_buyer_po_pdf(pdf_path: str) -> dict:
    page_data = invoice_parser._render_pages(pdf_path)
    return _normalise(vision_extract.extract_json(page_data, _SYSTEM, _PROMPT, 'Buyer PO'))


def parse_buyer_po_image(image_path: str) -> dict:
    page_data = invoice_parser._prepare_image_pages(image_path)
    return _normalise(vision_extract.extract_json(page_data, _SYSTEM, _PROMPT, 'Buyer PO'))


def parse_buyer_po_file(file_path: str) -> dict:
    ext = os.path.splitext(file_path)[1].lower()
    try:
        if ext in invoice_parser.IMAGE_EXTENSIONS:
            return parse_buyer_po_image(file_path)
        if ext == '.pdf':
            return parse_buyer_po_pdf(file_path)
    except (ImportError, EnvironmentError) as exc:
        # Missing SDK / API key is an operator problem, not a bad document —
        # surface it rather than silently storing an empty record.
        raise ValueError(f'Buyer PO extraction unavailable: {exc}') from exc
    except Exception as exc:
        raise ValueError(f'Buyer PO extraction failed: {exc}') from exc
    raise ValueError(f'Unsupported Buyer PO upload type: {ext or "(none)"}')

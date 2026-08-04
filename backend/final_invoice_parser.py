"""
Final Invoice extraction.

A "Final Invoice" is the commercial invoice WE issue to the buyer when goods are
ready or dispatched, against a Pro Forma Invoice we sent earlier. It is not an
incoming supplier invoice — that is invoice_parser.py + invoice_db.py, a separate
inbound workflow this module must not touch.

These documents are typically two pages: a commercial invoice on page 1 and a
packing list on page 2. Both pages go to the model in one request (see
vision_extract.extract_json) so container/seal/weight detail on the packing list
can be correlated with the invoice header and line items on page 1.

Note the Buyer Order Number box on these invoices is frequently blank, so the PO
number must never be treated as required — linking is driven by the confirmed PI
relationship, with the PO number used only as extra corroboration when present.
"""

from __future__ import annotations

import os

import invoice_parser
import vision_extract
from vision_extract import coerce_float as _f
from vision_extract import coerce_str as _s
from vision_extract import coerce_str_list as _sl

_SYSTEM = (
    'You are a data-extraction assistant specialised in reading export commercial'
    ' invoices and their accompanying packing lists. Extract only what is visible'
    ' on the document and never invent a value.'
)

_PROMPT = """These page image(s) are ONE export shipment document set issued by us (the exporter) to a buyer.

Typically page 1 is the Commercial Invoice and page 2 is the Packing List for the same shipment.
Treat them as one document: header and pricing come from the invoice page, while container, seal,
truck, bag/pallet counts and weights usually come from the packing list page.

Rules:
- Return null for anything you cannot read confidently. Do not guess or invent.
- Split every distinct product line into its own line item; never merge two quantities.
- "pi_number"/"pi_date" refer to the Pro Forma Invoice this commercial invoice is raised against
  (often labelled "Pro Forma Invoice No", "P.I. No" or "Ref"). These are NOT the invoice number.
- "buyer_order_number" is the buyer's PO number. It is very often blank on these documents —
  return null when it is, do not substitute the PI number or the invoice number.
- Container / seal / truck numbers may appear multiple times; return each as an array of strings.
- Keep dates as YYYY-MM-DD when confidently visible, otherwise null.
- Use plain number strings for numeric fields (no currency symbols, no thousands separators).

Return exactly:
{
  "invoice_number": "...",
  "invoice_date": "...",
  "pi_number": "...",
  "pi_date": "...",
  "buyer_order_number": "...",
  "exporting_unit": "...",
  "party_name": "...",
  "consignee_name": "...",
  "consignee_address": "...",
  "notify_party": "...",
  "buyer_address": "...",
  "country": "...",
  "country_of_origin": "...",
  "shipment_type": "...",
  "pre_carriage_by": "...",
  "vessel_or_flight": "...",
  "place_of_receipt": "...",
  "port_of_loading": "...",
  "port_of_discharge": "...",
  "final_destination": "...",
  "delivery_terms": "...",
  "payment_terms": "...",
  "currency": "...",
  "subtotal": "...",
  "total_invoice_amount": "...",
  "amount_in_words": "...",
  "container_numbers": ["..."],
  "line_seal_numbers": ["..."],
  "unit_seal_numbers": ["..."],
  "truck_numbers": ["..."],
  "pallet_marks": "...",
  "number_of_bags": "...",
  "number_of_pallets": "...",
  "net_weight": "...",
  "gross_weight": "...",
  "lines": [
    {
      "product_name": "...",
      "product_description": "...",
      "hs_code": "...",
      "quantity": "...",
      "unit": "...",
      "rate": "...",
      "amount": "...",
      "packing_details": "...",
      "number_of_bags": "...",
      "net_weight": "...",
      "gross_weight": "..."
    }
  ]
}"""


def _join(values):
    """Store multi-valued shipment identifiers as a comma-separated string."""
    return ', '.join(values) if values else None


def _normalise(result: dict) -> dict:
    """Claude JSON -> the field names order_docs.create_final_invoice stores."""
    containers = _sl(result.get('container_numbers'))
    line_seals = _sl(result.get('line_seal_numbers'))
    unit_seals = _sl(result.get('unit_seal_numbers'))
    trucks = _sl(result.get('truck_numbers'))

    out = {
        # ── Document identity ──
        'invoice_no': _s(result.get('invoice_number')),
        'invoice_date': _s(result.get('invoice_date')),
        'referenced_pi_no': _s(result.get('pi_number')),
        'referenced_pi_date': _s(result.get('pi_date')),
        'referenced_po_no': _s(result.get('buyer_order_number')),
        'exporting_unit': _s(result.get('exporting_unit')),
        # ── Buyer and shipment ──
        'party_name': _s(result.get('party_name')) or _s(result.get('consignee_name')),
        'consignee_name': _s(result.get('consignee_name')),
        'consignee_address': _s(result.get('consignee_address')),
        'notify_party': _s(result.get('notify_party')),
        'buyer_address': _s(result.get('buyer_address')),
        'country': _s(result.get('country')),
        'country_of_origin': _s(result.get('country_of_origin')),
        'shipment_type': _s(result.get('shipment_type')),
        'pre_carriage_by': _s(result.get('pre_carriage_by')),
        'vessel_or_flight': _s(result.get('vessel_or_flight')),
        'place_of_receipt': _s(result.get('place_of_receipt')),
        'port_of_loading': _s(result.get('port_of_loading')),
        'port_of_discharge': _s(result.get('port_of_discharge')),
        'final_destination': _s(result.get('final_destination')),
        'delivery_terms': _s(result.get('delivery_terms')),
        'payment_terms': _s(result.get('payment_terms')),
        # ── Shipment / packing ──
        'container_numbers': _join(containers),
        'line_seal_numbers': _join(line_seals),
        'unit_seal_numbers': _join(unit_seals),
        'truck_numbers': _join(trucks),
        'pallet_marks': _s(result.get('pallet_marks')),
        'number_of_bags': _f(result.get('number_of_bags')),
        'number_of_pallets': _f(result.get('number_of_pallets')),
        'net_weight': _f(result.get('net_weight')),
        'gross_weight': _f(result.get('gross_weight')),
        # ── Totals ──
        'currency': _s(result.get('currency')),
        'subtotal': _f(result.get('subtotal')),
        'total_amount': _f(result.get('total_invoice_amount')),
        'amount_in_words': _s(result.get('amount_in_words')),
        'lines': [],
    }

    for line in result.get('lines') or []:
        name = _s(line.get('product_name'))
        desc = _s(line.get('product_description'))
        if not (name or desc):
            continue
        out['lines'].append({
            'product_name': name or desc,
            'product_description': desc,
            'hs_code': _s(line.get('hs_code')),
            'quantity': _f(line.get('quantity')),
            'unit': _s(line.get('unit')),
            'rate': _f(line.get('rate')),
            'amount': _f(line.get('amount')),
            'packing_details': _s(line.get('packing_details')),
            'number_of_bags': _f(line.get('number_of_bags')),
            'net_weight': _f(line.get('net_weight')),
            'gross_weight': _f(line.get('gross_weight')),
        })

    warnings = []
    if not out['invoice_no']:
        warnings.append('Invoice number could not be extracted confidently.')
    if not out['lines']:
        warnings.append('No invoice product lines could be extracted confidently.')
    if not out['referenced_pi_no']:
        warnings.append('This invoice does not reference a PI number — confirm the link manually.')
    if not containers:
        warnings.append('No container number found — packing list page may be missing.')
    out['warnings'] = warnings
    out['extraction_status'] = 'pending' if (out['invoice_no'] or out['lines']) else 'failed'
    return out


def parse_final_invoice_pdf(pdf_path: str) -> dict:
    page_data = invoice_parser._render_pages(pdf_path)
    return _normalise(vision_extract.extract_json(page_data, _SYSTEM, _PROMPT, 'Final Invoice'))


def parse_final_invoice_image(image_path: str) -> dict:
    page_data = invoice_parser._prepare_image_pages(image_path)
    return _normalise(vision_extract.extract_json(page_data, _SYSTEM, _PROMPT, 'Final Invoice'))


def parse_final_invoice_file(file_path: str) -> dict:
    ext = os.path.splitext(file_path)[1].lower()
    try:
        if ext in invoice_parser.IMAGE_EXTENSIONS:
            return parse_final_invoice_image(file_path)
        if ext == '.pdf':
            return parse_final_invoice_pdf(file_path)
    except (ImportError, EnvironmentError) as exc:
        raise ValueError(f'Final Invoice extraction unavailable: {exc}') from exc
    except Exception as exc:
        raise ValueError(f'Final Invoice extraction failed: {exc}') from exc
    raise ValueError(f'Unsupported Final Invoice upload type: {ext or "(none)"}')

from __future__ import annotations

import base64
import json
import os
import re
import traceback

import invoice_parser
import pi_uploads

_SYSTEM = (
    "You are a data-extraction assistant specialised in reading customer pro forma"
    " invoices for finished goods. Extract only what is visible and do not invent."
)

_PROMPT = """These are scanned page image(s) of one customer Pro Forma Invoice.
Extract every visible field into a single JSON object and return only that JSON.

Rules:
- Keep uncertain fields null.
- Split every distinct product line into its own line item.
- Do not combine multiple quantities into one line.
- Keep packing/bag/label wording as seen on the document.
- Keep dates in YYYY-MM-DD when confidently visible; otherwise null.
- The buyer_* fields describe the BUYER company itself, not this order. Read them from the
  consignee / buyer block only. "buyer_country" is the country in the buyer's address.
  "buyer_tax_no" is the buyer's tax, VAT, RUC, CUIT or company registration number.
  Return null for any of them that is not printed on the document — never infer a country
  from a city, and never reuse our own company's details.
- Use plain number strings for numeric fields.

Return exactly:
{
  "pi_no": "...",
  "pi_date": "...",
  "buyer_name": "...",
  "buyer_address": "...",
  "buyer_country": "...",
  "buyer_phone": "...",
  "buyer_email": "...",
  "buyer_tax_no": "...",
  "buyer_website": "...",
  "currency": "...",
  "port_of_loading": "...",
  "port_of_discharge": "...",
  "final_destination": "...",
  "delivery_terms": "...",
  "payment_terms": "...",
  "freight": "...",
  "net_amount": "...",
  "lead_time": "...",
  "remarks": "...",
  "lines": [
    {
      "product_description": "...",
      "quantity": "...",
      "unit": "...",
      "rate": "...",
      "amount": "...",
      "packing_text": "...",
      "label_text": "..."
    }
  ]
}"""


def _claude_extract_images(page_data: list) -> dict:
    try:
        import anthropic
    except ImportError:
        raise ImportError('anthropic SDK not installed. Run: pip install anthropic')
    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if not api_key:
        raise EnvironmentError('ANTHROPIC_API_KEY is not set in the environment.')

    content = [{'type': 'text', 'text': _PROMPT}]
    for i, (jpeg_bytes, _w, _h) in enumerate(page_data):
        b64 = base64.standard_b64encode(jpeg_bytes).decode('ascii')
        content.append({
            'type': 'image',
            'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': b64},
        })
        if len(page_data) > 1:
            content.append({'type': 'text', 'text': f'[End of page {i + 1} of {len(page_data)}]'})

    client = anthropic.Anthropic(api_key=api_key, max_retries=4)
    response = client.messages.create(
        model='claude-sonnet-4-6',
        max_tokens=8192,
        system=_SYSTEM,
        messages=[{'role': 'user', 'content': content}],
    )
    raw_text = ''.join(block.text for block in response.content if hasattr(block, 'text')).strip()
    if not raw_text:
        raise RuntimeError('Claude returned an empty PI extraction response.')
    text = raw_text
    if text.startswith('```'):
        text = re.sub(r'^```[a-z]*\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```\s*$', '', text)
    brace_start = text.find('{')
    brace_end = text.rfind('}')
    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        text = text[brace_start: brace_end + 1]
    return json.loads(text)


def _normalise(result: dict) -> dict:
    def s(v):
        raw = str(v).strip() if v is not None else ''
        return raw or None
    def f(v):
        raw = s(v)
        if raw is None:
            return None
        raw = raw.replace(',', '')
        try:
            return float(raw)
        except Exception:
            return None

    pi_date = s(result.get('pi_date'))
    lead_time = s(result.get('lead_time'))
    out = {
        'pi_no_raw': s(result.get('pi_no')),
        'pi_date_raw': pi_date,
        'buyer_raw_name': s(result.get('buyer_name')),
        'buyer_raw_address': s(result.get('buyer_address')),
        'buyer_country_raw': s(result.get('buyer_country')),
        'buyer_phone_raw': s(result.get('buyer_phone')),
        'buyer_email_raw': s(result.get('buyer_email')),
        'buyer_tax_no_raw': s(result.get('buyer_tax_no')),
        'buyer_website_raw': s(result.get('buyer_website')),
        'currency_raw': s(result.get('currency')),
        'port_of_loading_raw': s(result.get('port_of_loading')),
        'port_of_discharge_raw': s(result.get('port_of_discharge')),
        'final_destination_raw': s(result.get('final_destination')),
        'delivery_terms_raw': s(result.get('delivery_terms')),
        'payment_terms_raw': s(result.get('payment_terms')),
        'freight_raw': s(result.get('freight')),
        'net_amount_raw': s(result.get('net_amount')),
        'lead_time_raw': lead_time,
        'remarks_raw': s(result.get('remarks')),
        'pi_no': s(result.get('pi_no')),
        'pi_date': pi_date,
        'currency': s(result.get('currency')),
        'delivery_terms': s(result.get('delivery_terms')),
        'payment_terms': s(result.get('payment_terms')),
        'lead_time': lead_time,
        'remark': s(result.get('remarks')),
        'port': s(result.get('port_of_discharge')) or s(result.get('port_of_loading')),
        'finished_date_suggestion': pi_uploads._lead_time_to_finished_date(pi_date, lead_time),
        'lines': [],
    }
    for line in result.get('lines') or []:
        out['lines'].append({
            'raw_product_description': s(line.get('product_description')),
            'raw_quantity': f(line.get('quantity')),
            'raw_unit': s(line.get('unit')),
            'raw_rate': f(line.get('rate')),
            'raw_amount': f(line.get('amount')),
            'raw_packing_info': s(line.get('packing_text')),
            'raw_label_text': s(line.get('label_text')),
        })
    out['extraction_status'] = pi_uploads.STATUS_PENDING if out.get('pi_no') and out['lines'] else pi_uploads.STATUS_FAILED
    out['warnings'] = []
    if not out.get('pi_no'):
        out['warnings'].append('PI number could not be extracted confidently.')
    if not out['lines']:
        out['warnings'].append('No product lines could be extracted confidently.')
    return out


def parse_pi_pdf(pdf_path: str) -> dict:
    try:
        page_data = invoice_parser._render_pages(pdf_path)
        return _normalise(_claude_extract_images(page_data))
    except Exception:
        try:
            with open(pdf_path, 'rb'):
                pass
        except Exception:
            raise
        try:
            import pdfplumber
            pages = []
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages:
                    pages.append(page.extract_text() or '')
            return pi_uploads.extract_structured_data('\n'.join(pages))
        except Exception as exc:
            raise ValueError(f'PI extraction failed: {exc}') from exc


def parse_pi_image(image_path: str) -> dict:
    try:
        page_data = invoice_parser._prepare_image_pages(image_path)
        return _normalise(_claude_extract_images(page_data))
    except Exception as exc:
        raise ValueError(f'PI image extraction failed: {exc}') from exc


def parse_pi_file(file_path: str) -> dict:
    ext = os.path.splitext(file_path)[1].lower()
    if ext in invoice_parser.IMAGE_EXTENSIONS:
        return parse_pi_image(file_path)
    if ext == '.pdf':
        return parse_pi_pdf(file_path)
    raise ValueError(f'Unsupported PI upload type: {ext or "(none)"}')

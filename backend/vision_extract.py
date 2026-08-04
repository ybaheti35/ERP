"""
Shared Claude-vision JSON extraction.

invoice_parser and pi_upload_parser each carry their own near-identical copy of
this call. Rather than add a third and fourth copy for the Buyer PO and Final
Invoice extractors, the common part lives here: render-agnostic, prompt-agnostic,
returns parsed JSON. The per-document knowledge (system prompt, field schema,
normalisation) stays in the individual parser modules.

Page rendering is still delegated to invoice_parser._render_pages /
_prepare_image_pages — those are the tested pypdfium2 + Pillow paths and there is
no reason to reimplement them.
"""

from __future__ import annotations

import base64
import json
import os
import re

# Single place to bump the vision model. invoice_parser.py and
# pi_upload_parser.py still hard-code their own copies of this string.
MODEL = 'claude-sonnet-4-6'
MAX_TOKENS = 8192


def coerce_str(value):
    """Trimmed string, or None when blank/absent."""
    raw = str(value).strip() if value is not None else ''
    return raw or None


def coerce_float(value):
    """Float from a possibly comma-grouped string, or None when unparseable."""
    raw = coerce_str(value)
    if raw is None:
        return None
    raw = raw.replace(',', '')
    # Tolerate values arriving with a currency symbol or trailing unit.
    match = re.search(r'-?\d+(?:\.\d+)?', raw)
    if not match:
        return None
    try:
        return float(match.group(0))
    except (TypeError, ValueError):
        return None


def coerce_str_list(value):
    """
    Normalise a 'one or many' field into a list of strings.

    Container / seal / truck numbers arrive from the model sometimes as a list,
    sometimes as one comma- or slash-separated string, so accept both.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = [coerce_str(v) for v in value]
        return [v for v in items if v]
    raw = coerce_str(value)
    if raw is None:
        return []
    parts = re.split(r'[,;/\n]+', raw)
    return [p.strip() for p in parts if p.strip()]


def extract_json(page_data: list, system: str, prompt: str, label: str) -> dict:
    """
    Send rendered page images to Claude and return the parsed JSON object.

    page_data: list of (jpeg_bytes, width, height) from invoice_parser.
    label:     document type, used only in error messages.

    All pages go in one request so the model can correlate a header on page 1
    with content that continues onto later pages (e.g. an invoice whose packing
    list is page 2).
    """
    try:
        import anthropic
    except ImportError:
        raise ImportError('anthropic SDK not installed. Run: pip install anthropic')

    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if not api_key:
        raise EnvironmentError('ANTHROPIC_API_KEY is not set in the environment.')

    if not page_data:
        raise ValueError(f'No renderable pages found in the uploaded {label}.')

    content = [{'type': 'text', 'text': prompt}]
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
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{'role': 'user', 'content': content}],
    )

    raw_text = ''.join(block.text for block in response.content if hasattr(block, 'text')).strip()
    if not raw_text:
        raise RuntimeError(
            f'Claude returned an empty {label} extraction response '
            f'(stop_reason={getattr(response, "stop_reason", None)!r}).'
        )

    text = raw_text
    if text.startswith('```'):
        text = re.sub(r'^```[a-z]*\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```\s*$', '', text)
    brace_start = text.find('{')
    brace_end = text.rfind('}')
    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        text = text[brace_start: brace_end + 1]

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'{label} extraction did not return valid JSON: {exc}') from exc


def pdf_text(path: str) -> str:
    """Best-effort pdfplumber text layer; empty string when unavailable."""
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return '\n'.join((page.extract_text() or '') for page in pdf.pages)
    except Exception:
        return ''

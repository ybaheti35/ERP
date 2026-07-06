"""
invoice_parser.py
=================
Extract structured data from scanned supplier invoice PDFs and photos.

Architecture — image-first pipeline (scanned invoices)
-------------------------------------------------------
  PDF uploads:
  1. Render PDF pages → JPEG images   (pypdfium2)
  2. Send page images → Claude vision  (claude-sonnet-4-6)
  3. Normalise and return dict

  Image uploads (JPEG/PNG/WebP):
  1. Load and resize photo → JPEG     (Pillow)
  2. Send directly → Claude vision     (same model, single page)
  3. Normalise and return dict

Debug mode
----------
Set INVOICE_DEBUG=1 in your environment to:
  • Save rendered page images to /tmp/invoice_debug_<timestamp>/
  • Print the full raw API response before returning

Fallback chain (only if PRIMARY fails):
  • pypdfium2/Pillow unavailable → pdfplumber text + regex
  • anthropic SDK unavailable   → pdfplumber text + regex
  • ANTHROPIC_API_KEY missing   → RAISES — no silent fallback (caller logs)
  • Any API error               → logged in full; falls back to text+regex
  • pdfplumber also fails       → returns empty structure (never crash caller)

Public API
----------
    parse_invoice_file(file_path: str) -> dict   ← PRIMARY (PDF or image)
    parse_invoice_pdf(pdf_path: str)  -> dict    ← PDF only
    parse_invoice_image(image_path: str)-> dict   ← JPEG/PNG direct vision
    parse_invoice_text(text: str)       -> dict    ← legacy shim (regex only)
    test_invoice(pdf_path: str)       -> None    ← local debug runner
"""

import os
import io
import re
import sys
import json
import base64
import traceback
from datetime import datetime

# ── Debug flag ────────────────────────────────────────────────────────────────
DEBUG = os.environ.get('INVOICE_DEBUG', '0').strip() not in ('0', '', 'false', 'False')


def _log(msg: str) -> None:
    ts = datetime.now().strftime('%H:%M:%S.%f')[:-3]
    print(f'[invoice_parser {ts}] {msg}', flush=True)


# ── Extraction prompt ─────────────────────────────────────────────────────────

_SYSTEM = (
    "You are a data-extraction assistant specialised in reading scanned supplier"
    " invoices. The images you receive are scanned pages of a single invoice."
    " Extract all data carefully, even if the scan quality is imperfect."
)

_PROMPT = """\
These are scanned page image(s) of one supplier invoice.
Extract every field you can see and return a single JSON object — nothing else.

Field rules:
- supplier_name               : company that issued this invoice (seller / vendor)
- supplier_invoice_number     : invoice ID / bill number printed on the document
- invoice_date                : issue date in YYYY-MM-DD format; null if not found
- our_po_number_if_present    : our purchase-order reference visible on the invoice
  (look for SS/PO/..., "PO No", "Purchase Order No", "Your Ref", "Our Ref")
  — null if not present; do NOT invent one
- total_amount_if_present     : final payable / grand total as a plain number string
  (no ₹ symbol, no commas); null if not found
- line_items                  : list of every product/goods line in the invoice body
  Each item has these keys — use null for any field not visible in the invoice:
  - product_no           : product/item code column; null if absent
  - description_of_goods : full product description (use best reading if scan is imperfect)
  - hsn_sac_code         : HSN or SAC code; null if absent
  - batch_no             : batch / lot number; null if absent
  - no_of_packs          : number of packs/bags/boxes as a plain number string; null if absent
  - pack_unit            : unit for pack count (BAG/BOX/PKT/DRUM/etc.); null if absent
  - total_qty            : total quantity as a plain number string; null if absent
  - uom                  : unit of measurement for total_qty (KG/LTR/PCS/MT/etc.); null if absent
  - price_per_uom        : unit price as a plain number string; null if absent
  - amount               : line total as a plain number string; null if absent

Skip header rows, subtotal rows, tax rows, freight rows, and blank rows.
Return null for any field you cannot read. Do not guess or invent data.

Return ONLY the JSON object below (no markdown, no code fences, no commentary):
{
  "supplier_name": "...",
  "supplier_invoice_number": "...",
  "invoice_date": "...",
  "our_po_number_if_present": "...",
  "total_amount_if_present": "...",
  "line_items": [
    {
      "product_no": "...",
      "description_of_goods": "...",
      "hsn_sac_code": "...",
      "batch_no": "...",
      "no_of_packs": "...",
      "pack_unit": "...",
      "total_qty": "...",
      "uom": "...",
      "price_per_uom": "...",
      "amount": "..."
    }
  ]
}"""


# Supported upload types for direct vision (no PDF render step for images).
IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.webp'})


def is_image_path(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def is_pdf_path(path: str) -> bool:
    return os.path.splitext(path)[1].lower() == '.pdf'


# ── Image loading (direct vision) ─────────────────────────────────────────────

def _prepare_image_pages(image_path: str,
                         jpeg_quality: int = 88,
                         max_long_edge: int = 2400) -> list:
    """
    Load a single invoice photo and return one (jpeg_bytes, width, height) tuple
    for _claude_extract_images(). Resizes very large photos to control API cost.
    """
    from PIL import Image

    with Image.open(image_path) as pil_img:
        img = pil_img.convert('RGB') if pil_img.mode != 'RGB' else pil_img.copy()
        w, h = img.size
        long_edge = max(w, h)
        if long_edge > max_long_edge:
            scale = max_long_edge / long_edge
            w, h = int(w * scale), int(h * scale)
            img = img.resize((w, h), Image.Resampling.LANCZOS)
            _log(f'image resize: {os.path.basename(image_path)} → {w}×{h}px')

        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()

    _log(f'image load: {os.path.basename(image_path)} — {w}×{h}px, '
         f'{len(jpeg_bytes) // 1024} KB JPEG')

    if DEBUG:
        debug_dir = f'/tmp/invoice_debug_{datetime.now().strftime("%Y%m%d_%H%M%S")}'
        os.makedirs(debug_dir, exist_ok=True)
        img_path = os.path.join(debug_dir, 'image_01.jpg')
        with open(img_path, 'wb') as fh:
            fh.write(jpeg_bytes)
        _log(f'DEBUG: saved → {img_path}')

    return [(jpeg_bytes, w, h)]


def _vision_extract_or_raise(page_data: list, vision_error_prefix: str,
                             text_fallback_path: str | None = None) -> dict:
    """Run Claude vision; optional pdfplumber text fallback when path is a PDF."""
    vision_error = None
    try:
        result = _claude_extract_images(page_data)
        _log('=== vision extraction succeeded ===')
        return _normalise(result)
    except EnvironmentError as exc:
        vision_error = str(exc)
        _log(f'VISION FAILED — ENV ERROR: {exc}')
        _log('  ANTHROPIC_API_KEY must be set. '
             'Run: export ANTHROPIC_API_KEY=sk-ant-...')
    except ImportError as exc:
        vision_error = str(exc)
        _log(f'VISION FAILED — IMPORT ERROR: {exc}')
        _log('  fix: pip install anthropic')
    except Exception as exc:
        vision_error = f'{type(exc).__name__}: {exc}'
        _log(f'VISION FAILED — {type(exc).__name__}: {exc}')
        _log('--- full traceback ---')
        _log(traceback.format_exc())
        _log('---------------------')

    if text_fallback_path:
        _log('attempting text-layer fallback (will be empty for true scanned PDFs)')
        result = _fallback_text(text_fallback_path)
        if not is_empty_result(result):
            return result

    raise ValueError(
        f'{vision_error_prefix} Vision error was: {vision_error}'
    )


# ── Image rendering ───────────────────────────────────────────────────────────

def _render_pages(pdf_path: str,
                  scale: float = 2.5,
                  max_pages: int = 8,
                  jpeg_quality: int = 88) -> list:
    """
    Render each PDF page to JPEG bytes using pypdfium2 + Pillow.

    scale=2.5 → ~180 DPI  (72 DPI PDF baseline × 2.5).
    Returns list of (jpeg_bytes, width, height) tuples, up to max_pages.
    Raises ImportError if pypdfium2 or Pillow is not installed.
    """
    import pypdfium2 as pdfium          # already installed: pip install pypdfium2
    from PIL import Image               # already installed: pip install pillow

    doc      = pdfium.PdfDocument(pdf_path)
    n_pages  = min(len(doc), max_pages)
    results  = []

    _log(f'render: {os.path.basename(pdf_path)} — {len(doc)} page(s) total, '
         f'processing {n_pages}')

    debug_dir = None
    if DEBUG:
        debug_dir = f'/tmp/invoice_debug_{datetime.now().strftime("%Y%m%d_%H%M%S")}'
        os.makedirs(debug_dir, exist_ok=True)
        _log(f'DEBUG: saving rendered images to {debug_dir}/')

    for page_idx in range(n_pages):
        page    = doc[page_idx]
        bitmap  = page.render(scale=scale, rotation=0)
        pil_img = bitmap.to_pil()

        if pil_img.mode != 'RGB':
            pil_img = pil_img.convert('RGB')

        buf = io.BytesIO()
        pil_img.save(buf, format='JPEG', quality=jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()
        w, h       = pil_img.size

        _log(f'  page {page_idx + 1}/{n_pages}: {w}×{h}px, '
             f'{len(jpeg_bytes) // 1024} KB JPEG')

        if DEBUG and debug_dir:
            img_path = os.path.join(debug_dir, f'page_{page_idx + 1:02d}.jpg')
            with open(img_path, 'wb') as fh:
                fh.write(jpeg_bytes)
            _log(f'  DEBUG: saved → {img_path}')

        results.append((jpeg_bytes, w, h))

    doc.close()
    return results


# ── Vision AI extraction ──────────────────────────────────────────────────────

def _claude_extract_images(page_data: list) -> dict:
    """
    Send rendered page images to claude-opus-4-6 and extract structured data.

    page_data: list of (jpeg_bytes, width, height) from _render_pages().

    All pages go in a single API call so Claude correlates header info
    (typically page 1) with line items that continue on later pages.

    Does NOT use thinking= — structured outputs + thinking can conflict in
    the Python SDK. Pure structured output is used for reliability.

    Raises:
        ImportError             — anthropic SDK not installed
        EnvironmentError        — ANTHROPIC_API_KEY not set
        anthropic.APIStatusError / any other exception — API failure
    """
    # ── 1. Check SDK ──────────────────────────────────────────────────────────
    try:
        import anthropic
    except ImportError:
        raise ImportError(
            'anthropic SDK not installed. Run: pip install anthropic'
        )

    # ── 2. Check API key explicitly ───────────────────────────────────────────
    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if not api_key:
        raise EnvironmentError(
            'ANTHROPIC_API_KEY is not set in the environment. '
            'Run: export ANTHROPIC_API_KEY=sk-ant-...'
        )
    _log(f'API key present: ...{api_key[-6:]}')

    # ── 3. Build content (prompt + images) ────────────────────────────────────
    content = [{'type': 'text', 'text': _PROMPT}]

    for i, (jpeg_bytes, w, h) in enumerate(page_data):
        b64 = base64.standard_b64encode(jpeg_bytes).decode('ascii')
        content.append({
            'type': 'image',
            'source': {
                'type':       'base64',
                'media_type': 'image/jpeg',
                'data':       b64,
            }
        })
        if len(page_data) > 1:
            content.append({
                'type': 'text',
                'text': f'[End of page {i + 1} of {len(page_data)}]',
            })

    total_kb = sum(len(base64.b64encode(j)) for j, _, _ in page_data) // 1024
    _log(f'vision call started — claude-sonnet-4-6, '
         f'{len(page_data)} page image(s), total b64 ≈ {total_kb} KB')

    # ── 4. API call — plain messages.create(), no structured-output schema ────
    #   Using messages.parse() / output_format caused "Schema is too complex"
    #   because Optional[float] generates anyOf constructs that multiply across
    #   10 line-item fields.  Plain JSON-in-prompt is simpler and more reliable.
    client   = anthropic.Anthropic(api_key=api_key, max_retries=4)
    response = client.messages.create(
        model='claude-sonnet-4-6',
        max_tokens=8192,
        system=_SYSTEM,
        messages=[{'role': 'user', 'content': content}],
    )

    _log(f'vision call returned — stop_reason={response.stop_reason!r}')

    # ── 5. Extract text from response ─────────────────────────────────────────
    raw_text = ''.join(
        block.text for block in response.content if hasattr(block, 'text')
    ).strip()

    if DEBUG:
        _log(f'DEBUG raw response text:\n{raw_text[:2000]}')

    if not raw_text:
        raise RuntimeError(
            f'Claude returned an empty response (stop_reason={response.stop_reason!r}).'
        )

    # ── 6. Parse JSON — strip markdown fences if present ─────────────────────
    text = raw_text
    if text.startswith('```'):
        text = re.sub(r'^```[a-z]*\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```\s*$',    '', text)
    text = text.strip()

    # Find the outermost JSON object in case there is any prose around it
    brace_start = text.find('{')
    brace_end   = text.rfind('}')
    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        text = text[brace_start : brace_end + 1]

    _log(f'raw JSON parsed — {len(text)} chars')

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        _log(f'JSON parse error: {exc}')
        _log(f'First 500 chars of response: {raw_text[:500]}')
        raise RuntimeError(f'Claude response was not valid JSON: {exc}')

    # ── 7. Map to internal format (types normalised by _normalise later) ──────
    lines_raw = raw.get('line_items') or raw.get('lines') or []
    result = {
        'supplier_name':           raw.get('supplier_name'),
        'supplier_invoice_number': raw.get('supplier_invoice_number'),
        'invoice_date':            raw.get('invoice_date'),
        'our_po_number':           raw.get('our_po_number_if_present') or raw.get('our_po_number'),
        'total_amount':            raw.get('total_amount_if_present')  or raw.get('total_amount'),
        'lines': [
            {
                'product_no':           ln.get('product_no'),
                'description_of_goods': ln.get('description_of_goods'),
                'hsn_sac_code':         ln.get('hsn_sac_code'),
                'batch_no':             ln.get('batch_no'),
                'no_of_packs':          ln.get('no_of_packs'),
                'pack_unit':            ln.get('pack_unit'),
                'total_qty':            ln.get('total_qty'),
                'uom':                  ln.get('uom'),
                'price_per_uom':        ln.get('price_per_uom'),
                'amount':               ln.get('amount'),
            }
            for ln in (lines_raw if isinstance(lines_raw, list) else [])
        ],
    }

    _log(f'vision result: '
         f'supplier={result["supplier_name"]!r}, '
         f'inv_no={result["supplier_invoice_number"]!r}, '
         f'date={result["invoice_date"]!r}, '
         f'total={result["total_amount"]!r}, '
         f'{len(result["lines"])} line item(s)')

    return result


# ── Text-layer regex fallback ─────────────────────────────────────────────────

def _regex_extract(text: str) -> dict:
    """Last-resort regex extraction from any embedded text layer."""

    def _find(pattern, flags=re.IGNORECASE):
        m = re.search(pattern, text, flags)
        return m.group(1).strip() if m else None

    def _to_float(s):
        if not s:
            return None
        try:
            return float(str(s).replace(',', '').strip())
        except ValueError:
            return None

    return {
        'supplier_name': None,
        'supplier_invoice_number': _find(
            r'(?:Invoice\s*(?:No|Num(?:ber)?|#|:)\s*[:\s]*)([A-Z0-9][A-Z0-9/_-]+)'
        ),
        'invoice_date': _find(
            r'(?:Date\s*:?\s*)(\d{1,2}[-/][A-Za-z]{3,}[-/]\d{2,4}'
            r'|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})'
        ),
        'our_po_number': _find(r'(SS/PO/[\d-]+/\d+)'),
        'total_amount': _to_float(_find(
            r'(?:Grand\s+Total|Total\s+Amount|Total|Amount\s+Due)'
            r'\s*:?\s*(?:[₹Rs.INR\s]*)([0-9,]+\.?\d*)'
        )),
        'lines': [],
    }


def _fallback_text(pdf_path: str) -> dict:
    """
    Last-resort: pdfplumber text layer + regex.
    For true scanned PDFs this will return mostly empty — that is expected
    and will be caught by the empty-result guard in the API handler.
    """
    _log('falling back to pdfplumber text extraction (scanned PDF will yield nothing)')
    try:
        import pdfplumber
        pages = []
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                pages.append(page.extract_text() or '')
        text   = '\n'.join(pages).strip()
        _log(f'pdfplumber extracted {len(text)} chars of text')
        result = _regex_extract(text)
        _log(f'regex result: inv={result.get("supplier_invoice_number")!r}')
        return _normalise(result)
    except Exception as exc:
        _log(f'pdfplumber fallback also failed: {exc}')
        return _normalise({})


# ── Normalise output ──────────────────────────────────────────────────────────

def _normalise(d: dict) -> dict:
    """Ensure all keys are present with correct types."""

    def _str(v):
        s = str(v or '').strip()
        return s or None

    def _num(v):
        if v is None:
            return None
        try:
            return float(str(v).replace(',', '').strip())
        except (ValueError, TypeError):
            return None

    lines = []
    for ln in (d.get('lines') or []):
        desc = _str(ln.get('description_of_goods') or ln.get('product_name'))
        if not desc:
            continue
        lines.append({
            'product_no':           _str(ln.get('product_no')),
            'description_of_goods': desc,
            'hsn_sac_code':         _str(ln.get('hsn_sac_code')),
            'batch_no':             _str(ln.get('batch_no')),
            'no_of_packs':          _num(ln.get('no_of_packs')),
            'pack_unit':            _str(ln.get('pack_unit')),
            'total_qty':            _num(ln.get('total_qty') or ln.get('quantity')),
            'uom':                  _str(ln.get('uom') or ln.get('unit')),
            'price_per_uom':        _num(ln.get('price_per_uom') or ln.get('rate')),
            'amount':               _num(ln.get('amount')),
        })

    return {
        'supplier_name':           _str(d.get('supplier_name')),
        'supplier_invoice_number': _str(d.get('supplier_invoice_number')),
        'invoice_date':            _str(d.get('invoice_date')),
        'our_po_number':           _str(d.get('our_po_number')),
        'total_amount':            _num(d.get('total_amount')),
        'lines':                   lines,
    }


def is_empty_result(d: dict) -> bool:
    """Return True if the extraction yielded no usable data at all."""
    return (
        not d.get('supplier_name')
        and not d.get('supplier_invoice_number')
        and not d.get('invoice_date')
        and not d.get('total_amount')
        and not d.get('lines')
    )


# ── Public API ────────────────────────────────────────────────────────────────

def parse_invoice_file(file_path: str) -> dict:
    """Route to PDF or image pipeline based on file extension."""
    if is_image_path(file_path):
        return parse_invoice_image(file_path)
    if is_pdf_path(file_path):
        return parse_invoice_pdf(file_path)
    ext = os.path.splitext(file_path)[1].lower() or '(none)'
    raise ValueError(f'Unsupported invoice file type: {ext}. Use PDF, JPEG, or PNG.')


def parse_invoice_image(image_path: str) -> dict:
    """
    Direct vision extraction for a single invoice photo (JPEG/PNG/WebP).

    Raises ValueError if vision fails or returns no usable data.
    """
    _log(f'=== parse_invoice_image: {os.path.basename(image_path)} ===')
    _log(f'INVOICE_DEBUG={DEBUG}')

    try:
        page_data = _prepare_image_pages(image_path)
    except ImportError as exc:
        raise ValueError(f'Pillow not installed — cannot read image uploads: {exc}') from exc
    except Exception as exc:
        raise ValueError(f'Could not read image file: {exc}') from exc

    if not page_data:
        raise ValueError('Image produced no usable data — the file may be corrupt.')

    return _vision_extract_or_raise(
        page_data,
        'Vision extraction failed for image upload.',
        text_fallback_path=None,
    )


def parse_invoice_pdf(pdf_path: str) -> dict:
    """
    PRIMARY entry point — image-first pipeline for scanned invoices.

    Raises ValueError if vision extraction failed AND the result is completely
    empty (no fields, no line items). Caller should not store empty invoices.

    Set INVOICE_DEBUG=1 env var to save rendered images to /tmp/ for inspection.
    """
    _log(f'=== parse_invoice_pdf: {os.path.basename(pdf_path)} ===')
    _log(f'INVOICE_DEBUG={DEBUG}')

    # ── Step 1: Render pages ───────────────────────────────────────────────────
    try:
        page_data = _render_pages(pdf_path)
        _log(f'render OK: {len(page_data)} page(s)')
    except ImportError as exc:
        _log(f'RENDER FAILED — pypdfium2/Pillow not installed: {exc}')
        _log('  fix: pip install pypdfium2 pillow')
        result = _fallback_text(pdf_path)
        if is_empty_result(result):
            raise ValueError(
                f'pypdfium2 not installed and scanned PDF has no text layer. '
                f'Install pypdfium2 to enable vision extraction.'
            )
        return result
    except Exception as exc:
        _log(f'RENDER FAILED — {type(exc).__name__}: {exc}')
        _log(traceback.format_exc())
        result = _fallback_text(pdf_path)
        if is_empty_result(result):
            raise ValueError(f'PDF rendering failed: {exc}')
        return result

    if not page_data:
        _log('RENDER FAILED — no pages produced')
        raise ValueError('PDF rendered 0 pages — the file may be empty or corrupt.')

    return _vision_extract_or_raise(
        page_data,
        'Vision extraction failed and PDF has no readable text layer.',
        text_fallback_path=pdf_path,
    )


def parse_invoice_text(text: str) -> dict:
    """
    Legacy shim: regex extraction from pre-extracted text. Not suitable for
    scanned invoices. Retained for compatibility only.
    """
    _log(f'parse_invoice_text (legacy/regex): {len(text)} chars')
    return _normalise(_regex_extract(text))


# ── Local debug runner ────────────────────────────────────────────────────────

def test_invoice(pdf_path: str) -> None:
    """
    Run the full pipeline on one PDF and print a detailed report.
    Use this to verify the pipeline works before uploading via the UI.

    Usage (from project directory):
        python -c "from invoice_parser import test_invoice; test_invoice('path/to/invoice.pdf')"

    Or with debug images saved:
        INVOICE_DEBUG=1 python -c "from invoice_parser import test_invoice; test_invoice('uploads/my_invoice.pdf')"
    """
    print('\n' + '═' * 60)
    print('  INVOICE PIPELINE TEST')
    print('═' * 60)

    # Check environment
    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    print(f'\n  ANTHROPIC_API_KEY : {"SET (...%s)" % api_key[-6:] if api_key else "*** NOT SET — vision will fail ***"}')
    print(f'  INVOICE_DEBUG     : {DEBUG}')
    print(f'  PDF path          : {pdf_path}')
    print(f'  File exists       : {os.path.exists(pdf_path)}')

    if not os.path.exists(pdf_path):
        print('\n  ✗ File not found. Aborting.')
        return

    # Check pypdfium2
    try:
        import pypdfium2.version as _pdfv
        print(f'  pypdfium2         : OK (v{_pdfv.PYPDFIUM_INFO})')
    except ImportError:
        print('  pypdfium2         : *** NOT INSTALLED (pip install pypdfium2) ***')

    # Check anthropic
    try:
        import anthropic
        print(f'  anthropic SDK     : OK (v{anthropic.__version__})')
    except ImportError:
        print('  anthropic SDK     : *** NOT INSTALLED (pip install anthropic) ***')

    print('\n' + '─' * 60)

    # Run render step
    print('\n[1] RENDERING PAGES')
    try:
        page_data = _render_pages(pdf_path)
        print(f'    ✓ {len(page_data)} page(s) rendered')
        for i, (jb, w, h) in enumerate(page_data):
            print(f'      page {i+1}: {w}×{h}px, {len(jb)//1024} KB JPEG')
    except Exception as exc:
        print(f'    ✗ FAILED: {exc}')
        print(traceback.format_exc())
        return

    # Run vision step
    print('\n[2] VISION EXTRACTION')
    if not api_key:
        print('    ✗ SKIPPED — ANTHROPIC_API_KEY not set')
        return
    try:
        result = _claude_extract_images(page_data)
        print('    ✓ Vision extraction succeeded')
        print(f'\n    supplier_name           : {result.get("supplier_name")!r}')
        print(f'    supplier_invoice_number : {result.get("supplier_invoice_number")!r}')
        print(f'    invoice_date            : {result.get("invoice_date")!r}')
        print(f'    our_po_number           : {result.get("our_po_number")!r}')
        print(f'    total_amount            : {result.get("total_amount")!r}')
        print(f'    line items              : {len(result.get("lines", []))}')
        if result.get('lines'):
            print('\n    Line items:')
            for i, ln in enumerate(result['lines']):
                print(f'      {i+1}. [{ln.get("product_no") or "-"}] '
                      f'{ln.get("description_of_goods")!r}  '
                      f'hsn={ln.get("hsn_sac_code")}  batch={ln.get("batch_no")}  '
                      f'packs={ln.get("no_of_packs")} {ln.get("pack_unit")}  '
                      f'qty={ln.get("total_qty")} {ln.get("uom")}  '
                      f'price={ln.get("price_per_uom")}  amt={ln.get("amount")}')
    except Exception as exc:
        print(f'    ✗ FAILED: {type(exc).__name__}: {exc}')
        print(traceback.format_exc())
        return

    print('\n' + '═' * 60)
    print('  TEST COMPLETE')
    print('═' * 60 + '\n')

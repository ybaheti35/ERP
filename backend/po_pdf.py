"""
Generate Purchase Order PDFs by stamping ERP data onto the fixed blank template.

The visual layout (borders, logo, table grid, terms, signature) comes entirely
from backend/templates/po_format.pdf. This module only overlays text values.

Public API:
    generate_po_pdf(po: dict) -> bytes
    safe_po_pdf_filename(voucher_no: str) -> str
"""

from __future__ import annotations

import io
import os
import re
from datetime import datetime
from typing import Any, Optional

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfgen import canvas

from po_company_config import get_buyer_details, get_consignee_details

# ── Template ───────────────────────────────────────────────────────────────────

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(_BACKEND_DIR, 'templates', 'po_format.pdf')

# Blank template page size (Letter) measured from po_format.pdf
PAGE_W = 612.0
PAGE_H = 792.0

FONT = 'Helvetica'
FONT_BOLD = 'Helvetica-Bold'
FONT_SIZE = 7.0
FONT_SIZE_SM = 6.5
FONT_SIZE_LG = 8.0

MAX_LINE_ITEMS = 15


def _top_to_y(top: float) -> float:
    """Convert pdfplumber top-from-top coordinate to ReportLab bottom-left Y."""
    return PAGE_H - top


# Header / party field positions (ReportLab coordinates: origin bottom-left).
# Calibrated against backend/templates/po_format.pdf vector grid + filled sample.
PO_FIELD_COORDS = {
    'po_number':       (148.0, _top_to_y(120.0)),
    'po_date':         (365.0, _top_to_y(120.0)),
    'supplier_name':   (148.0, _top_to_y(146.0)),
    'supplier_addr_1': (148.0, _top_to_y(158.0)),
    'supplier_addr_2': (148.0, _top_to_y(168.0)),
    'supplier_addr_3': (148.0, _top_to_y(178.0)),
    'supplier_gstn':   (148.0, _top_to_y(188.5)),
    'supplier_contact':(148.0, _top_to_y(198.5)),
    'ship_name':       (360.0, _top_to_y(146.0)),
    'ship_addr_1':     (360.0, _top_to_y(158.0)),
    'ship_addr_2':     (360.0, _top_to_y(168.0)),
    'ship_addr_3':     (360.0, _top_to_y(178.0)),
    'ship_gstn':       (360.0, _top_to_y(188.5)),
    'ship_contact':    (360.0, _top_to_y(198.5)),
    'amount_in_words': (95.0,  _top_to_y(372.5)),
    'payment_terms':   (148.0, _top_to_y(391.0)),
    'total_qty':       (268.0, _top_to_y(353.5)),   # right edge of Qty cell
    'gross_amount':    (532.0, _top_to_y(363.5)),
    'total_gst':       (532.0, _top_to_y(373.0)),
    'freight':         (532.0, _top_to_y(382.5)),
    'advance':         (532.0, _top_to_y(392.0)),
    'round_off':       (532.0, _top_to_y(401.0)),
    'net_amount':      (532.0, _top_to_y(410.5)),
}

# The uploaded template currently contains some prefilled sample values (e.g. PO number/date,
# amount in words, payment terms, ₹0 totals). We don't want those to show through.
# These are simple white “mask” rectangles drawn on the overlay before writing dynamic text.
# (x, y, w, h) in ReportLab coordinates.
PO_MASK_BOXES = [
    # PO number + date row
    (145.0, _top_to_y(129.0) - 6.0, 250.0, 14.0),
    (350.0, _top_to_y(129.0) - 6.0, 170.0, 14.0),
    # Amount in words + Payment terms value area (template currently has sample values)
    # One wide mask is simpler + more robust than chasing exact baselines.
    (140.0, 385.0, 275.0, 35.0),
    # Right-side totals values (gross / gst / roundoff / net) where template shows ₹0
    (495.0, _top_to_y(389.0) - 6.0, 50.0, 60.0),
    # Total qty cell in the table footer row (template shows 0)
    (235.5, _top_to_y(369.0) - 6.0, 45.0, 14.0),
]

# Item table: vertical grid lines from the blank template (x0 edges).
# Columns: SR | Description | HSN | Qty | Unit | Rate | GST | CGST | SGST | IGST | Net
ITEM_TABLE = {
    'row_tops': [
        219.95, 228.71, 237.25, 245.89, 254.43,
        263.08, 271.61, 280.27, 288.79, 297.45,
        305.98, 314.63, 323.16, 331.81, 340.35, 348.88,
    ],
    'columns': {
        # (left_edge, right_edge) — used for alignment inside cells
        'sr_no':       (73.2, 121.3),
        'description': (121.3, 205.5),
        'hsn':         (205.5, 235.0),
        'qty':         (235.0, 276.3),
        'unit':        (276.3, 317.5),
        'rate':        (317.5, 358.5),
        'gst':         (358.5, 397.3),
        'cgst':        (397.3, 424.4),
        'sgst':        (424.4, 459.5),
        'igst':        (459.5, 498.8),
        'net_amount':  (498.8, 538.7),
    },
    'desc_max_width': 80.0,
}


# ── Formatting helpers ───────────────────────────────────────────────────────

def _blank(val: Any) -> str:
    """Missing fields stay blank (template already shows structure)."""
    if val is None:
        return ''
    s = str(val).strip()
    return s


def _fmt_date_display(raw: Optional[str]) -> str:
    if not raw:
        return ''
    s = str(raw).strip()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            dt = datetime.strptime(s[:10], fmt)
            return f'{dt.day}-{dt.strftime("%b")}-{dt.year}'
        except ValueError:
            continue
    return s


def _to_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        return float(str(val).replace(',', '').strip())
    except (TypeError, ValueError):
        return 0.0


def _fmt_qty(val: Any) -> str:
    n = _to_float(val)
    if val in (None, '') and n == 0:
        return ''
    if abs(n - round(n)) < 1e-9:
        return f'{int(round(n))}'
    return f'{n:,.3f}'


def _fmt_money(val: Any, force: bool = False) -> str:
    n = _to_float(val)
    if not force and val in (None, '') and n == 0:
        return ''
    return f'{n:,.2f}'


def _two_words(n: int) -> str:
    ones = (
        '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
        'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
        'Seventeen', 'Eighteen', 'Nineteen',
    )
    tens = ('', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety')
    if n < 20:
        return ones[n]
    if n < 100:
        return (tens[n // 10] + (' ' + ones[n % 10] if n % 10 else '')).strip()
    if n < 1000:
        return (ones[n // 100] + ' Hundred' + (' ' + _two_words(n % 100) if n % 100 else '')).strip()
    return str(n)


def _chunk_words(n: int, scale: str) -> str:
    if n == 0:
        return ''
    return (_two_words(n) + ' ' + scale).strip()


def inr_amount_to_words(amount: float) -> str:
    """Indian English words without INR prefix (template label already says Amount In Words)."""
    rupees = int(round(abs(amount)))
    if rupees == 0:
        return 'Zero Only'

    parts: list[str] = []
    crore = rupees // 10_000_000
    rupees %= 10_000_000
    lakh = rupees // 100_000
    rupees %= 100_000
    thousand = rupees // 1_000
    rest = rupees % 1_000

    for value, label in ((crore, 'Crore'), (lakh, 'Lakh'), (thousand, 'Thousand')):
        if value:
            parts.append(_chunk_words(value, label))
    if rest:
        parts.append(_two_words(rest))
    text = ' '.join(parts) + ' Only'
    if amount < 0:
        text = 'Minus ' + text
    return text


def safe_po_pdf_filename(voucher_no: str) -> str:
    safe = re.sub(r'[^\w.\-]+', '_', (voucher_no or 'PO').strip())
    return f'PO_{safe}.pdf'


def _truncate(c: canvas.Canvas, text: str, max_width: float, font: str, size: float) -> str:
    if not text:
        return ''
    c.setFont(font, size)
    if c.stringWidth(text, font, size) <= max_width:
        return text
    ell = '…'
    while text and c.stringWidth(text + ell, font, size) > max_width:
        text = text[:-1]
    return (text + ell) if text else ''


def _wrap_lines(c: canvas.Canvas, text: str, max_width: float, font: str, size: float,
                max_lines: int) -> list[str]:
    if not text:
        return []
    words = text.split()
    lines: list[str] = []
    cur = ''
    c.setFont(font, size)
    for w in words:
        trial = (cur + ' ' + w).strip()
        if c.stringWidth(trial, font, size) <= max_width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines and words:
        lines[-1] = _truncate(c, lines[-1], max_width, font, size)
    return lines


def _draw_left(c: canvas.Canvas, text: str, x: float, y: float,
               font: str = FONT, size: float = FONT_SIZE, max_width: float | None = None):
    if not text:
        return
    c.setFont(font, size)
    if max_width is not None:
        text = _truncate(c, text, max_width, font, size)
    c.drawString(x, y, text)


def _draw_right(c: canvas.Canvas, text: str, x_right: float, y: float,
                font: str = FONT, size: float = FONT_SIZE):
    if not text:
        return
    c.setFont(font, size)
    c.drawRightString(x_right, y, text)


def _draw_center(c: canvas.Canvas, text: str, x0: float, x1: float, y: float,
                 font: str = FONT, size: float = FONT_SIZE):
    if not text:
        return
    c.setFont(font, size)
    mid = (x0 + x1) / 2.0
    c.drawCentredString(mid, y, text)


def _row_baseline(row_index: int) -> float:
    tops = ITEM_TABLE['row_tops']
    top = tops[row_index]
    bottom = tops[row_index + 1]
    mid_top = (top + bottom) / 2.0
    return _top_to_y(mid_top) - 2.0


# ── Overlay drawing ────────────────────────────────────────────────────────────

def _draw_overlay(c: canvas.Canvas, po: dict) -> None:
    buyer = get_buyer_details()
    ship = get_consignee_details(buyer)

    coords = PO_FIELD_COORDS
    cols = ITEM_TABLE['columns']

    # Mask any prefilled sample values on the template
    c.saveState()
    c.setFillColorRGB(1, 1, 1)
    for x, y, w, h in PO_MASK_BOXES:
        c.rect(x, y, w, h, stroke=0, fill=1)
    c.restoreState()

    voucher = _blank(po.get('voucher_no'))
    po_date = _fmt_date_display(po.get('po_date'))

    _draw_left(c, voucher, *coords['po_number'], FONT_BOLD, FONT_SIZE_LG, max_width=200)
    _draw_left(c, po_date, *coords['po_date'], FONT_BOLD, FONT_SIZE_LG, max_width=120)

    # Order To = supplier (name only stored in ERP currently)
    supplier_name = _blank(po.get('supplier_name'))
    _draw_left(c, supplier_name, *coords['supplier_name'], FONT_BOLD, FONT_SIZE, max_width=200)
    # address / GSTN / contact not stored on PO — leave blank rather than invent

    # Ship To = buyer/company defaults when available
    _draw_left(c, _blank(ship.get('company_name') or buyer.get('company_name')),
               *coords['ship_name'], FONT_BOLD, FONT_SIZE, max_width=170)
    addr_lines = list(ship.get('address_lines') or [])[:3]
    addr_keys = ('ship_addr_1', 'ship_addr_2', 'ship_addr_3')
    for key, line in zip(addr_keys, addr_lines):
        _draw_left(c, line, *coords[key], FONT, FONT_SIZE_SM, max_width=170)
    _draw_left(c, _blank(ship.get('gstin')), *coords['ship_gstn'], FONT, FONT_SIZE_SM, max_width=170)
    # contact not in company config schema as phone — leave blank if unknown

    lines = po.get('lines') or []
    if len(lines) > MAX_LINE_ITEMS:
        raise ValueError(
            f'This PO has {len(lines)} line items but the template supports '
            f'at most {MAX_LINE_ITEMS}. Reduce line items or split the PO.'
        )

    total_qty = 0.0
    total_amt = 0.0

    for i, row in enumerate(lines):
        y = _row_baseline(i)
        desc = _blank(row.get('description_of_goods'))
        ci = _blank(row.get('ci_name'))
        if ci and desc:
            desc_text = f'{ci} — {desc}'
        else:
            desc_text = ci or desc

        qty = _to_float(row.get('quantity'))
        rate = _to_float(row.get('rate'))
        amount = _to_float(row.get('amount'))
        if amount == 0 and qty and rate:
            amount = round(qty * rate, 2)
        total_qty += qty
        total_amt += amount

        unit = _blank(row.get('unit'))
        hsn = _blank(row.get('hsn'))
        gst = _blank(row.get('gst') or row.get('gst_pct'))
        cgst = _blank(row.get('cgst'))
        sgst = _blank(row.get('sgst'))
        igst = _blank(row.get('igst'))

        _draw_center(c, str(i + 1), *cols['sr_no'], y, FONT, FONT_SIZE_SM)

        desc_x0, desc_x1 = cols['description']
        wrapped = _wrap_lines(
            c, desc_text, desc_x1 - desc_x0 - 4, FONT, FONT_SIZE_SM, max_lines=1
        )
        if wrapped:
            _draw_left(c, wrapped[0], desc_x0 + 2, y, FONT, FONT_SIZE_SM)

        _draw_center(c, hsn, *cols['hsn'], y, FONT, FONT_SIZE_SM)
        _draw_right(c, _fmt_qty(qty), cols['qty'][1] - 3, y, FONT, FONT_SIZE_SM)
        _draw_center(c, unit, *cols['unit'], y, FONT, FONT_SIZE_SM)
        _draw_right(c, _fmt_money(rate), cols['rate'][1] - 3, y, FONT, FONT_SIZE_SM)
        _draw_center(c, gst, *cols['gst'], y, FONT, FONT_SIZE_SM)
        _draw_right(c, cgst, cols['cgst'][1] - 2, y, FONT, FONT_SIZE_SM)
        _draw_right(c, sgst, cols['sgst'][1] - 2, y, FONT, FONT_SIZE_SM)
        _draw_right(c, igst, cols['igst'][1] - 2, y, FONT, FONT_SIZE_SM)
        _draw_right(c, _fmt_money(amount), cols['net_amount'][1] - 3, y, FONT, FONT_SIZE_SM)

    # Totals — GST/freight/advance not stored; leave blank when zero/missing
    _draw_right(c, _fmt_qty(total_qty) if lines else '', coords['total_qty'][0], coords['total_qty'][1],
                FONT_BOLD, FONT_SIZE_SM)

    words = inr_amount_to_words(total_amt) if lines else ''
    _draw_left(c, words, *coords['amount_in_words'], FONT, FONT_SIZE_SM, max_width=310)

    payment = _blank(po.get('terms_of_payment'))
    _draw_left(c, payment, *coords['payment_terms'], FONT, FONT_SIZE_SM, max_width=200)

    gross = total_amt
    freight = _to_float(po.get('freight'))
    advance = _to_float(po.get('advance'))
    round_off = _to_float(po.get('round_off'))
    total_gst = _to_float(po.get('total_gst'))
    net = gross + total_gst + freight - advance + round_off

    if lines:
        _draw_right(c, f'₹ {_fmt_money(gross, force=True)}', *coords['gross_amount'], FONT, FONT_SIZE_SM)
        if total_gst:
            _draw_right(c, f'₹ {_fmt_money(total_gst, force=True)}', *coords['total_gst'], FONT, FONT_SIZE_SM)
        if freight:
            _draw_right(c, _fmt_money(freight, force=True), *coords['freight'], FONT, FONT_SIZE_SM)
        if advance:
            _draw_right(c, _fmt_money(advance, force=True), *coords['advance'], FONT, FONT_SIZE_SM)
        if round_off:
            _draw_right(c, _fmt_money(round_off, force=True), *coords['round_off'], FONT, FONT_SIZE_SM)
        _draw_right(c, f'₹ {_fmt_money(net, force=True)}', *coords['net_amount'], FONT_BOLD, FONT_SIZE)


def _build_overlay_pdf(po: dict) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PAGE_W, PAGE_H))
    _draw_overlay(c, po)
    c.save()
    return buf.getvalue()


def generate_po_pdf(po: dict) -> bytes:
    """
    Stamp PO values onto backend/templates/po_format.pdf and return PDF bytes.
    """
    if not os.path.isfile(TEMPLATE_PATH):
        raise FileNotFoundError(f'PO template not found: {TEMPLATE_PATH}')

    overlay_bytes = _build_overlay_pdf(po)

    template = PdfReader(TEMPLATE_PATH)
    overlay = PdfReader(io.BytesIO(overlay_bytes))
    if not template.pages:
        raise ValueError('PO template has no pages')

    base_page = template.pages[0]
    overlay_page = overlay.pages[0]

    # Scale overlay (Letter) onto template page box if sizes differ slightly
    bw = float(base_page.mediabox.width)
    bh = float(base_page.mediabox.height)
    if abs(bw - PAGE_W) > 0.5 or abs(bh - PAGE_H) > 0.5:
        sx = bw / PAGE_W
        sy = bh / PAGE_H
        overlay_page.add_transformation(Transformation().scale(sx, sy))

    base_page.merge_page(overlay_page)

    writer = PdfWriter()
    writer.add_page(base_page)
    # Preserve any further template pages unchanged (blank template is 1 page)
    for extra in template.pages[1:]:
        writer.add_page(extra)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()

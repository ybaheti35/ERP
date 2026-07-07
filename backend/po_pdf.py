"""
Generate formal Purchase Order PDFs from stored PO records (ReportLab).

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

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle

from po_company_config import (
    format_party_block,
    get_buyer_details,
    get_consignee_details,
)

PAGE_W, PAGE_H = A4
MARGIN = 12 * mm
INNER_W = PAGE_W - 2 * MARGIN
BORDER = colors.black
FONT = 'Helvetica'
FONT_BOLD = 'Helvetica-Bold'
FONT_SIZE = 7.5
FONT_SIZE_SM = 6.8
FONT_SIZE_TITLE = 13
ROW_H = 11.5


# ── Formatting helpers ───────────────────────────────────────────────────────

def _dash(val: Any) -> str:
    if val is None:
        return '—'
    s = str(val).strip()
    return s if s else '—'


def _fmt_date_display(raw: Optional[str]) -> str:
    if not raw:
        return '—'
    s = str(raw).strip()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            dt = datetime.strptime(s[:10], fmt)
            return f'{dt.day}-{dt.strftime("%b")}-{dt.strftime("%y")}'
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
    if n == 0 and val in (None, '', 0):
        return '—'
    return f'{n:,.3f}'


def _fmt_rate(val: Any) -> str:
    n = _to_float(val)
    if n == 0 and val in (None, '', 0):
        return '—'
    return f'{n:,.2f}'


def _fmt_amount(val: Any) -> str:
    n = _to_float(val)
    if n == 0 and val in (None, '', 0):
        return '—'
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
    """Convert rupee amount to Indian English words, e.g. INR Three Lakh ... Only."""
    rupees = int(round(abs(amount)))
    if rupees == 0:
        return 'INR Zero Only'

    parts: list[str] = []
    crore = rupees // 10_000_000
    rupees %= 10_000_000
    lakh = rupees // 100_000
    rupees %= 100_000
    thousand = rupees // 1_000
    rupees %= 1_000
    hundred = rupees // 100
    rest = rupees % 100

    for value, label in ((crore, 'Crore'), (lakh, 'Lakh'), (thousand, 'Thousand')):
        if value:
            parts.append(_chunk_words(value, label))
    if hundred:
        parts.append(_chunk_words(hundred, 'Hundred'))
    if rest:
        parts.append(_two_words(rest))

    prefix = 'INR '
    if amount < 0:
        prefix = 'INR Minus '
    return prefix + ' '.join(parts) + ' Only'


def safe_po_pdf_filename(voucher_no: str) -> str:
    safe = re.sub(r'[^\w.\-]+', '_', (voucher_no or 'PO').strip())
    return f'PO_{safe}.pdf'


# ── Drawing helpers ────────────────────────────────────────────────────────────

def _draw_box_text(c: canvas.Canvas, x: float, y: float, w: float, h: float,
                   title: str, body_lines: list[str], title_size: float = FONT_SIZE):
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.5)
    c.rect(x, y, w, h, stroke=1, fill=0)
    ty = y + h - 4
    c.setFont(FONT_BOLD, title_size)
    c.drawString(x + 3, ty, title)
    c.setFont(FONT, FONT_SIZE_SM)
    line_y = ty - 9
    for line in body_lines[:8]:
        if line_y < y + 3:
            break
        c.drawString(x + 3, line_y, line[:95])
        line_y -= 8.5


def _meta_table(rows: list[tuple[str, str]], width: float) -> Table:
    styles = getSampleStyleSheet()
    label_style = ParagraphStyle(
        'meta_label', parent=styles['Normal'], fontName=FONT_BOLD,
        fontSize=FONT_SIZE_SM, leading=9,
    )
    value_style = ParagraphStyle(
        'meta_value', parent=styles['Normal'], fontName=FONT,
        fontSize=FONT_SIZE_SM, leading=9,
    )
    data = []
    for label, value in rows:
        data.append([
            Paragraph(label, label_style),
            Paragraph(_dash(value).replace('&', '&amp;'), value_style),
        ])
    col_w = [width * 0.42, width * 0.58]
    tbl = Table(data, colWidths=col_w)
    tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, BORDER),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))
    return tbl


def _items_table(lines: list[dict], total_qty: float, total_amt: float) -> Table:
    styles = getSampleStyleSheet()
    hdr = ParagraphStyle('hdr', parent=styles['Normal'], fontName=FONT_BOLD,
                         fontSize=FONT_SIZE_SM, alignment=TA_CENTER)
    cell = ParagraphStyle('cell', parent=styles['Normal'], fontName=FONT,
                          fontSize=FONT_SIZE_SM, alignment=TA_LEFT)
    cell_r = ParagraphStyle('cell_r', parent=cell, alignment=TA_RIGHT)
    cell_c = ParagraphStyle('cell_c', parent=cell, alignment=TA_CENTER)

    headers = [
        'SI\nNo.', 'Description of Goods', 'Due on', 'Quantity', 'Rate', 'per', 'Disc. %', 'Amount',
    ]
    data = [[Paragraph(h.replace('\n', '<br/>'), hdr) for h in headers]]

    for i, row in enumerate(lines, start=1):
        desc = _dash(row.get('description_of_goods'))
        if row.get('ci_name'):
            desc = f"{desc} ({row['ci_name']})"
        data.append([
            Paragraph(str(i), cell_c),
            Paragraph(desc.replace('&', '&amp;'), cell),
            Paragraph(_fmt_date_display(row.get('due_on')), cell_c),
            Paragraph(_fmt_qty(row.get('quantity')), cell_r),
            Paragraph(_fmt_rate(row.get('rate')), cell_r),
            Paragraph(_dash(row.get('unit')), cell_c),
            Paragraph(_dash(row.get('discount_pct')), cell_c),
            Paragraph(_fmt_amount(row.get('amount')), cell_r),
        ])

    if not lines:
        data.append([
            Paragraph('—', cell_c),
            Paragraph('No line items', cell),
            Paragraph('—', cell_c),
            Paragraph('—', cell_r),
            Paragraph('—', cell_r),
            Paragraph('—', cell_c),
            Paragraph('—', cell_c),
            Paragraph('—', cell_r),
        ])

    data.append([
        Paragraph('', cell),
        Paragraph('<b>Total</b>', cell_r),
        Paragraph('', cell),
        Paragraph(f'<b>{_fmt_qty(total_qty) if total_qty else "—"}</b>', cell_r),
        Paragraph('', cell),
        Paragraph('', cell),
        Paragraph('', cell),
        Paragraph(f'<b>{_fmt_amount(total_amt)}</b>', cell_r),
    ])

    col_widths = [
        INNER_W * 0.05,
        INNER_W * 0.34,
        INNER_W * 0.09,
        INNER_W * 0.12,
        INNER_W * 0.10,
        INNER_W * 0.07,
        INNER_W * 0.08,
        INNER_W * 0.15,
    ]
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, BORDER),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, BORDER),
        ('BACKGROUND', (0, 0), (-1, 0), colors.whitesmoke),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 2),
        ('RIGHTPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('FONTNAME', (0, -1), (-1, -1), FONT_BOLD),
    ]))
    return tbl


# ── Main generator ─────────────────────────────────────────────────────────────

def generate_po_pdf(po: dict) -> bytes:
    """
    Build a Purchase Order PDF from a PO dict (as returned by po_db.get_po_by_id).
    """
    buyer = get_buyer_details()
    consignee = get_consignee_details(buyer)
    supplier = {
        'company_name': po.get('supplier_name') or '',
        'address_lines': [],
        'gstin': '',
        'pan': '',
        'state_name': '',
        'state_code': '',
    }

    lines = po.get('lines') or []
    total_qty = sum(_to_float(r.get('quantity')) for r in lines)
    total_amt = sum(_to_float(r.get('amount')) for r in lines)
    if total_amt == 0:
        total_amt = sum(_to_float(r.get('quantity')) * _to_float(r.get('rate')) for r in lines)

    voucher = po.get('voucher_no') or ''
    po_date = _fmt_date_display(po.get('po_date'))
    ref_line = f'{voucher} dt. {po_date}' if voucher and po_date != '—' else _dash(voucher)

    meta_rows = [
        ('Voucher No.', voucher),
        ('Dated', po_date),
        ('Mode/Terms of Payment', po.get('terms_of_payment')),
        ('Reference No. & Date', ref_line),
        ('Other References', po.get('other_references')),
        ('Dispatched through', po.get('dispatched_through')),
        ('Destination', po.get('destination')),
        ('Terms of Delivery', po.get('terms_of_delivery')),
    ]

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f'Purchase Order {voucher}')
    y = PAGE_H - MARGIN

    # Header
    logo_path = buyer.get('logo_path') or ''
    if logo_path and os.path.isfile(logo_path):
        try:
            c.drawImage(logo_path, MARGIN, y - 14 * mm, width=28 * mm, height=12 * mm,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            c.setFont(FONT_BOLD, 10)
            c.drawString(MARGIN, y - 8, buyer.get('company_name', 'Satyam Polyplast'))
    else:
        c.setFont(FONT_BOLD, 10)
        c.drawString(MARGIN, y - 8, buyer.get('company_name', 'Satyam Polyplast'))

    c.setFont(FONT_BOLD, FONT_SIZE_TITLE)
    c.drawCentredString(PAGE_W / 2, y - 6, 'PURCHASE ORDER')
    c.setFont(FONT, FONT_SIZE)
    c.drawRightString(PAGE_W - MARGIN, y - 4, '(Original)')

    y -= 16 * mm

    left_w = INNER_W * 0.58
    right_w = INNER_W - left_w
    block_h = 24 * mm
    gap = 1.5 * mm

    supplier_lines = format_party_block(supplier) or ['—']
    if not supplier.get('company_name'):
        supplier_lines = ['—']

    _draw_box_text(c, MARGIN, y - block_h, left_w, block_h,
                   'Invoice To', format_party_block(buyer) or ['—'])
    _draw_box_text(c, MARGIN, y - 2 * block_h - gap, left_w, block_h,
                   'Consignee (Ship to)', format_party_block(consignee) or ['—'])
    _draw_box_text(c, MARGIN, y - 3 * block_h - 2 * gap, left_w, block_h,
                   'Supplier (Bill from)', supplier_lines)

    meta_tbl = _meta_table(meta_rows, right_w)
    mw, mh = meta_tbl.wrap(right_w, PAGE_H)
    meta_tbl.drawOn(c, MARGIN + left_w, y - mh)

    y = y - 3 * block_h - 2 * gap - 6 * mm

    items_tbl = _items_table(lines, total_qty, total_amt)
    iw, ih = items_tbl.wrap(INNER_W, PAGE_H)
    if y - ih < 55 * mm:
        c.showPage()
        y = PAGE_H - MARGIN
    items_tbl.drawOn(c, MARGIN, y - ih)
    y -= ih + 4 * mm

    words = inr_amount_to_words(total_amt)
    c.setFont(FONT_BOLD, FONT_SIZE_SM)
    c.drawString(MARGIN, y, 'Amount Chargeable (in words)')
    c.setFont(FONT, FONT_SIZE_SM)
    c.drawString(MARGIN, y - 9, words)
    c.setFont(FONT, FONT_SIZE_SM)
    c.drawRightString(PAGE_W - MARGIN, y, 'E. & O.E')
    c.setFont(FONT_BOLD, FONT_SIZE)
    c.drawRightString(PAGE_W - MARGIN, y - 10, _fmt_amount(total_amt))

    y -= 22 * mm
    c.setStrokeColor(BORDER)
    c.line(MARGIN, y + 8, PAGE_W - MARGIN, y + 8)

    pan = buyer.get('pan') or '—'
    c.setFont(FONT_BOLD, FONT_SIZE_SM)
    c.drawString(MARGIN, y - 2, "Company's PAN")
    c.setFont(FONT, FONT_SIZE_SM)
    c.drawString(MARGIN, y - 11, pan)

    decl = (
        'We declare that this purchase order shows the actual price of the goods '
        'described and that all particulars are true and correct.'
    )
    c.setFont(FONT, FONT_SIZE_SM)
    c.drawString(MARGIN, y - 24, decl)

    sign_name = buyer.get('company_name') or 'Satyam Polyplast'
    c.setFont(FONT, FONT_SIZE_SM)
    c.drawRightString(PAGE_W - MARGIN, y - 8, f'for {sign_name}')
    c.drawRightString(PAGE_W - MARGIN, y - 28, 'Authorised Signatory')

    c.setFont(FONT, FONT_SIZE_SM)
    c.drawCentredString(PAGE_W / 2, MARGIN - 2 + 8, 'This is a Computer Generated Document')

    c.showPage()
    c.save()
    return buf.getvalue()

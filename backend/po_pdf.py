"""
Generate Purchase Order PDFs from the fixed Excel template.

Flow:
  1. Load backend/templates/po_template.xlsx with openpyxl
  2. Fill predefined value cells only
  3. Convert filled workbook to PDF via LibreOffice headless

Public API:
    generate_po_pdf(po: dict) -> bytes
    safe_po_pdf_filename(voucher_no: str) -> str
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from typing import Any, Optional

from copy import copy

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.properties import PageSetupProperties

from po_company_config import get_buyer_details, get_consignee_details

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(_BACKEND_DIR, 'templates', 'po_template.xlsx')

ITEM_START_ROW = 19
ITEM_HEADER_ROW = 18
ITEM_END_ROW = 33
MAX_LINE_ITEMS = ITEM_END_ROW - ITEM_START_ROW + 1
# Description spans template columns C+D (HSN column removed from the PDF).
DESC_COL_WIDTH_CHARS = 17.63 + 13.0
LINE_HEIGHT_PT = 12.5         # wrapped 10pt Arial description line height
# Excel column width units are calibrated to the default-font digit width;
# uppercase Arial 10pt text fits only ~72% of that nominal character count.
TEXT_WIDTH_SAFETY = 0.72

# Labels stay in the workbook. Only these value cells are written.
PO_CELL_MAP = {
    'po_number': 'D8',            # label B8 "Purchase Order Number :"
    'po_date': 'I8',              # label H8 "Date: "
    'supplier_name': 'C10',       # label B10
    'supplier_address': 'C11',    # label B11; merge C11:G12
    'supplier_email': 'C13',      # label B13; merge C13:G13
    'supplier_gstn': 'C14',       # label B14
    'supplier_contact': 'C15',    # label B15
    # Top header (company/unit) area
    'unit_name': 'E2',            # merged E2:L2
    'unit_address': 'F3',         # text cell
    'unit_gstn': 'F5',            # text cell next to GSTN label
    'unit_contact_no': 'I5',      # numeric/text cell after Contact No.
    'unit_email': 'F6',           # text cell after Email
    'ship_name': 'I10',           # label H10
    'ship_address': 'I11',        # label H11; merge I11:L13
    'ship_gstn': 'I14',           # label H14; merge I14:L14
    'ship_contact': 'I15',        # label H15
    'total_qty': 'E34',
    'amount_in_words': 'E35',     # label B35
    'payment_terms': 'E36',       # label B36
    'terms_of_delivery': 'E37',   # label B37 "Terms of Delivery : "
    'remarks': 'E38',             # label B38; merge E38:I44
    'gross_amount': 'L35',        # label J35
    'total_gst': 'L36',           # label J36
    'freight': 'L37',             # label J37
    'advance': 'L38',             # label J38
    'round_off': 'L39',           # label J39
    'net_amount': 'L40',          # label J40
    'net_amount_label': 'J40',    # "Net Amount in INR/USD"
}

ITEM_COLUMNS = {
    'sr_no': 'B',
    'description': 'C',
    # Column D is reserved in the template for description overflow (HSN removed).
    'desc_span': 'D',
    'qty': 'E',
    'unit': 'F',
    'rate': 'G',
    'gst': 'H',
    'cgst': 'I',
    'sgst': 'J',
    'igst': 'K',
    'net_amount': 'L',
}

GST_RATE = 0.18
CGST_RATE = 0.09
SGST_RATE = 0.09


def _blank(val: Any) -> str:
    if val is None:
        return ''
    return str(val).strip()


def _to_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        return float(str(val).replace(',', '').strip())
    except (TypeError, ValueError):
        return 0.0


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


def _int_to_words_under_1000(n: int) -> str:
    if n <= 0:
        return ''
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
    return (ones[n // 100] + ' Hundred' + (' ' + _int_to_words_under_1000(n % 100) if n % 100 else '')).strip()


def _int_to_words_us(n: int) -> str:
    if n <= 0:
        return 'Zero'
    parts: list[str] = []
    for scale, label in (
        (1_000_000_000, 'Billion'),
        (1_000_000, 'Million'),
        (1_000, 'Thousand'),
    ):
        if n >= scale:
            parts.append(_int_to_words_under_1000(n // scale) + ' ' + label)
            n %= scale
    if n:
        parts.append(_int_to_words_under_1000(n))
    return ' '.join(p for p in parts if p)


def usd_amount_to_words(amount: float) -> str:
    dollars = int(round(abs(amount)))
    if dollars == 0:
        return 'Zero Dollars Only'
    text = _int_to_words_us(dollars) + ' Dollars Only'
    if amount < 0:
        text = 'Minus ' + text
    return text


def normalize_currency(raw: Any) -> str:
    cur = str(raw or 'INR').strip().upper()
    return 'USD' if cur == 'USD' else 'INR'


def _indian_group_integer(integer: str) -> str:
    if len(integer) <= 3:
        return integer
    last3 = integer[-3:]
    rest = integer[:-3]
    parts: list[str] = []
    while len(rest) > 2:
        parts.insert(0, rest[-2:])
        rest = rest[:-2]
    if rest:
        parts.insert(0, rest)
    return ','.join(parts + [last3])


def format_currency_amount(amount: float, currency: str) -> str:
    """Human-readable amount with symbol and locale grouping."""
    cur = normalize_currency(currency)
    neg = amount < 0
    n = abs(float(amount))
    integer, _, frac = f'{n:.2f}'.partition('.')
    if cur == 'USD':
        grouped = f'{int(integer):,}'
        text = f'${grouped}.{frac}'
    else:
        grouped = _indian_group_integer(integer)
        text = f'₹{grouped}.{frac}'
    return f'-{text}' if neg else text


def currency_number_format(currency: str) -> str:
    cur = normalize_currency(currency)
    if cur == 'USD':
        return '$#,##0.00'
    # Indian grouping needs explicit literal commas: plain '#,##,##0.00' is
    # rendered with Western grouping by LibreOffice.
    return (
        '[>=10000000]"₹"##\\,##\\,##\\,##0.00;'
        '[>=100000]"₹"##\\,##\\,##0.00;'
        '"₹"#,##0.00'
    )


def amount_to_words(amount: float, currency: str) -> str:
    return usd_amount_to_words(amount) if normalize_currency(currency) == 'USD' else inr_amount_to_words(amount)


def safe_po_pdf_filename(voucher_no: str) -> str:
    safe = re.sub(r'[^\w.\-]+', '_', (voucher_no or 'PO').strip())
    return f'PO_{safe}.pdf'


def _line_description(row: dict) -> str:
    # PDF display: description only. CI Name stays internal (form/DB/matching).
    return _blank(row.get('description_of_goods'))


def _estimate_desc_lines(text: str, chars_per_line: float = DESC_COL_WIDTH_CHARS) -> int:
    """Estimate wrapped line count for the Description column."""
    text = (text or '').strip()
    if not text:
        return 1
    width = max(8, int(chars_per_line))
    total = 0
    for para in text.split('\n'):
        para = para.strip()
        if not para:
            total += 1
            continue
        lines = 1
        cur = 0
        for word in para.split():
            wl = len(word)
            if cur == 0:
                cur = wl
            elif cur + 1 + wl <= width:
                cur += 1 + wl
            else:
                lines += 1
                cur = wl
        total += lines
    return max(1, total)


def _desc_width_chars(ws) -> float:
    """Effective characters per line for the merged C:D description cell,
    derived from the workbook's actual column widths."""
    default_w = float(ws.sheet_format.defaultColWidth or 12.63)
    total = 0.0
    for col in ('C', 'D'):
        w = ws.column_dimensions[col].width
        total += float(w) if w else default_w
    return total * TEXT_WIDTH_SAFETY


def _col_width_chars(ws, col: str) -> float:
    """Effective characters per line for a single column, from its actual width."""
    default_w = float(ws.sheet_format.defaultColWidth or 12.63)
    w = ws.column_dimensions[col].width
    return (float(w) if w else default_w) * TEXT_WIDTH_SAFETY


def _item_row_height(description: str, *, default_height: float, width_chars: float) -> float:
    """
    Increase a single item row height when the description wraps.
    Does not insert rows — only scales the existing Excel row.
    """
    text = (description or '').strip()
    lines = _estimate_desc_lines(text, chars_per_line=width_chars)
    if lines <= 1:
        return default_height
    return max(default_height, 6.0 + lines * LINE_HEIGHT_PT)


def _desc_alignment() -> Alignment:
    return Alignment(horizontal='center', vertical='center', wrap_text=True)


def _item_cell_alignment(col_key: str) -> Alignment:
    wrap = col_key == 'description'
    return Alignment(horizontal='center', vertical='center', wrap_text=wrap)


def _apply_item_table_center_alignment(ws) -> None:
    """Center-align item table headers and all item rows (populated and blank)."""
    cols = ITEM_COLUMNS
    header_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    cell_center = Alignment(horizontal='center', vertical='center', wrap_text=False)
    header_keys = (
        'sr_no', 'description', 'qty', 'unit', 'rate',
        'gst', 'cgst', 'sgst', 'igst', 'net_amount',
    )
    for col_key in header_keys:
        if col_key == 'description':
            for col in (cols['description'], cols['desc_span']):
                ws[f'{col}{ITEM_HEADER_ROW}'].alignment = header_center
        else:
            ws[f'{cols[col_key]}{ITEM_HEADER_ROW}'].alignment = header_center

    for r in range(ITEM_START_ROW, ITEM_END_ROW + 1):
        for col_key in header_keys:
            if col_key == 'description':
                ws[f"{cols['description']}{r}"].alignment = _desc_alignment()
            else:
                ws[f'{cols[col_key]}{r}'].alignment = cell_center


def _remove_signature_images(ws) -> None:
    """
    Remove the handwritten signature image(s) from the template.
    Keeps the surrounding blank spacing; signature text labels remain unchanged.
    """
    imgs = list(getattr(ws, '_images', []) or [])
    if not imgs:
        return

    # Heuristic: signature imagery is near the bottom of the template.
    # Remove images whose anchor top-left row is at/after ~40.
    kept = []
    for img in imgs:
        anchor = getattr(img, 'anchor', None)
        row1 = None
        try:
            if hasattr(anchor, '_from'):
                # openpyxl anchor row is 0-based
                r0 = getattr(anchor._from, 'row', None)
                row1 = int(r0) + 1 if r0 is not None else None
        except Exception:
            row1 = None

        if row1 is not None and row1 >= 40:
            continue
        kept.append(img)

    try:
        ws._images[:] = kept
    except Exception:
        ws._images = kept


def _apply_a4_print_layout(ws, last_row: int) -> None:
    """
    Force A4 portrait, horizontally centered, fit to one page.
    Also compute a tighter print area to avoid excessive whitespace and clipping.
    """
    try:
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
    except Exception:
        ws.page_setup.paperSize = 9  # Excel A4 fallback

    try:
        ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    except Exception:
        ws.page_setup.orientation = 'portrait'

    ws.print_options.horizontalCentered = True
    ws.print_options.verticalCentered = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True, autoPageBreaks=False)
    ws.page_setup.scale = None

    try:
        ws.page_margins = PageMargins(left=0.3, right=0.3, top=0.3, bottom=0.3, header=0.15, footer=0.15)
    except Exception:
        pass

    # Column A is completely blank in the template (no values, no borders).
    # Including it pushed the real content right of center, so print B:L only;
    # horizontal centering then balances the actual PO block on the page.
    ws.print_area = f"B1:L{last_row}"


def _apply_item_table_widths(ws) -> None:
    """
    Only widen amount columns so crore-scale values fit without '###'.
    All other columns keep the template's own widths: they also host the
    header labels (ADDRESS, Contact No., Name/Address) and the Terms &
    Conditions text, and narrowing them clips that content.
    """
    for col in ('I', 'J', 'K'):   # CGST / SGST / IGST
        ws.column_dimensions[col].width = 15.0
    ws.column_dimensions['L'].width = 16.5
    # Trim slack from Qty/Unit/Rate so the fit-to-width scale can rise,
    # enlarging the whole PO uniformly on A4. These stay wide enough for
    # their headers and typical values ("10,000", "Kgs", "₹1,170.40").
    ws.column_dimensions['E'].width = 10.5  # Qty
    ws.column_dimensions['F'].width = 9.0   # Unit
    ws.column_dimensions['G'].width = 11.5  # Rate/Unit


def _text_row_height(text: str, width_chars: float, default_height: float, *, min_lines: int = 1) -> float:
    lines = max(min_lines, _estimate_desc_lines(text, chars_per_line=width_chars))
    if lines <= 1:
        return default_height
    return max(default_height, 4.0 + lines * LINE_HEIGHT_PT)


# Real merged widths in the template (character units):
# supplier name/address C:G ≈ 17.6 + 4×12.6 ≈ 68; ship name/address I:L ≈ 4×12.6 ≈ 50.
SUPPLIER_BLOCK_CHARS = 62
SHIP_BLOCK_CHARS = 46


def _apply_supplier_ship_layout(
    ws,
    supplier_name: str,
    supplier_address: str,
    ship_name: str,
    ship_address: str,
    supplier_email: str = '',
) -> None:
    """
    Keep the template's supplier/ship geometry; only enable wrapping and grow
    row heights when a value genuinely needs more than the merged block offers.

    Order-to address uses rows 11-12; email uses row 13. Ship-to address still
    uses merged rows 11-13 so GSTN/Contact stay aligned on rows 14-15.
    """
    # Bottom-align names so they sit on the same baseline as the "Name" labels.
    name_align = Alignment(horizontal='left', vertical='bottom', wrap_text=True)
    addr_align = Alignment(horizontal='left', vertical='top', wrap_text=True)
    email_align = Alignment(horizontal='left', vertical='center', wrap_text=True)

    for coord in ('C10', 'I10'):
        ws[coord].alignment = name_align
    for coord in ('C11', 'I11'):
        ws[coord].alignment = addr_align
    ws['C13'].alignment = email_align

    default_height = float(ws.sheet_format.defaultRowHeight or 15.75)
    name_height = max(
        _text_row_height(supplier_name, SUPPLIER_BLOCK_CHARS, default_height),
        _text_row_height(ship_name, SHIP_BLOCK_CHARS, default_height),
    )
    if name_height > default_height:
        ws.row_dimensions[10].height = name_height

    # Supplier address: 2-row block; ship address: 3-row block.
    sup_addr_h = _text_row_height(
        supplier_address, SUPPLIER_BLOCK_CHARS, default_height, min_lines=2
    )
    ship_addr_h = _text_row_height(
        ship_address, SHIP_BLOCK_CHARS, default_height, min_lines=3
    )
    email_h = _text_row_height(
        supplier_email, SUPPLIER_BLOCK_CHARS, default_height, min_lines=1
    )
    # Match other Order-to values (name/address/contact inherit sheet Arial;
    # do not force a smaller size — wrap long emails at the same size).
    ref = ws['C15'].font or ws['C10'].font
    ws['C13'].font = copy(ref) if ref else Font(name='Arial')

    sup_per = max(default_height, sup_addr_h / 2.0)
    ship_per = max(default_height, ship_addr_h / 3.0)
    row11 = max(sup_per, ship_per)
    row12 = max(sup_per, ship_per)
    row13 = max(ship_per, email_h, default_height)

    # Only write heights when something needs more than the template default.
    if row11 > default_height or row12 > default_height or row13 > default_height:
        ws.row_dimensions[11].height = row11
        ws.row_dimensions[12].height = row12
        ws.row_dimensions[13].height = row13


def _run_layout_regression_checks(ws) -> None:
    """
    Guardrails for the specific regressions reported by the user.
    These are conservative checks on layout-critical cells/widths.
    """
    merged = {str(rng) for rng in ws.merged_cells.ranges}
    required_merges = {'C11:G12', 'C13:G13', 'I11:L13', 'I14:L14'}
    missing = sorted(required_merges - merged)
    if missing:
        raise ValueError(f'PO template regression: missing merged ranges {", ".join(missing)}')

    if (ws['B13'].value or '').strip().lower() != 'email':
        raise ValueError('PO template regression: B13 must be the Email label')

    default_col_width = float(ws.sheet_format.defaultColWidth or 8.43)
    min_widths = {
        'B': 7.0,   # Name / Address labels and SR. No.
        'L': 15.0,  # Net Amount and totals
    }
    for col, minimum in min_widths.items():
        width = ws.column_dimensions[col].width
        effective = default_col_width if width is None else width
        if effective < minimum:
            raise ValueError(f'PO template regression: column {col} width too small ({effective})')

    area = str(ws.print_area or '')
    if area:
        # Accept any structurally valid print area that:
        # - starts at row 1 in column A or B (column A is blank filler)
        # - reaches at least through column L
        # - reaches at least through row 58 (terms/totals section)
        m = re.search(r'\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+)', area)
        if not m:
            print(f"[po_pdf] warning: could not parse print area {area!r}", flush=True)
        else:
            start_col, start_row, end_col, end_row = m.groups()
            suspicious = (
                start_col not in ('A', 'B')
                or int(start_row) != 1
                or end_col < 'L'
                or int(end_row) < 58
            )
            if suspicious:
                print(f"[po_pdf] warning: suspicious print area {area!r}", flush=True)


def _ship_address_text(ship: dict) -> str:
    """Address lines only; GSTN goes in its own mapped cell (I14)."""
    return '\n'.join(ln for ln in (ship.get('address_lines') or []) if ln)


def _set_cell(ws, coord: str, value: Any, *, number_format: Optional[str] = None,
              alignment: Optional[Alignment] = None) -> None:
    cell = ws[coord]
    cell.value = value
    if number_format is not None:
        cell.number_format = number_format
    if alignment is not None:
        cell.alignment = alignment


def _merge_description_cells(ws) -> None:
    """Use the former C/D item cells as one description cell on every row."""
    existing_merges = {str(cell_range) for cell_range in ws.merged_cells.ranges}
    for row in range(ITEM_START_ROW, ITEM_END_ROW + 1):
        cell_range = f"C{row}:D{row}"
        if cell_range not in existing_merges:
            ws.merge_cells(cell_range)


def _fill_workbook(po: dict, dest_xlsx: str) -> dict:
    if not os.path.isfile(TEMPLATE_PATH):
        raise FileNotFoundError(f'PO Excel template not found: {TEMPLATE_PATH}')

    wb = load_workbook(TEMPLATE_PATH)
    ws = wb.active
    # Merge populated and blank item rows alike so no internal divider remains.
    _merge_description_cells(ws)
    _remove_signature_images(ws)
    _apply_item_table_widths(ws)

    lines = list(po.get('lines') or [])
    if len(lines) > MAX_LINE_ITEMS:
        raise ValueError('PO has too many items for the one-page template')

    currency = normalize_currency(po.get('currency'))
    money_fmt = currency_number_format(currency)
    net_label = f'Net Amount in {currency}'

    # Prefer saved unit snapshot on the PO header. Fall back to configured defaults.
    buyer = get_buyer_details()
    unit_name = _blank(po.get('unit_name')) or _blank(buyer.get('company_name'))
    unit_address = _blank(po.get('unit_address')) or '\n'.join(buyer.get('address_lines') or [])
    unit_gstn = _blank(po.get('unit_gstn')) or _blank(buyer.get('gstin'))
    unit_contact = _blank(po.get('unit_contact_no')) or _blank(buyer.get('contact')) or '9660111060'
    unit_email = _blank(po.get('unit_email')) or _blank(buyer.get('email'))

    _set_cell(ws, PO_CELL_MAP['po_number'], _blank(po.get('voucher_no')))
    _set_cell(ws, PO_CELL_MAP['po_date'], _fmt_date_display(po.get('po_date')))

    _set_cell(ws, PO_CELL_MAP['supplier_name'], _blank(po.get('supplier_name')))
    _set_cell(
        ws,
        PO_CELL_MAP['supplier_address'],
        _blank(po.get('supplier_address')),
        alignment=Alignment(horizontal='left', vertical='top', wrap_text=True),
    )
    supplier_email = _blank(po.get('supplier_email'))
    _set_cell(
        ws,
        PO_CELL_MAP['supplier_email'],
        supplier_email,
        alignment=Alignment(horizontal='left', vertical='center', wrap_text=True),
    )
    _set_cell(ws, PO_CELL_MAP['supplier_gstn'], _blank(po.get('supplier_gstn')))
    _set_cell(ws, PO_CELL_MAP['supplier_contact'], _blank(po.get('supplier_contact_no')))

    # Unit snapshot maps to BOTH top header and Ship To Detail.
    _set_cell(ws, PO_CELL_MAP['unit_name'], unit_name)
    _set_cell(ws, PO_CELL_MAP['unit_address'], unit_address)
    _set_cell(ws, PO_CELL_MAP['unit_gstn'], unit_gstn)
    _set_cell(ws, PO_CELL_MAP['unit_contact_no'], unit_contact)
    _set_cell(ws, PO_CELL_MAP['unit_email'], unit_email)

    ship_font = Font(name='Arial', size=10)
    _set_cell(ws, PO_CELL_MAP['ship_name'], unit_name)
    ws[PO_CELL_MAP['ship_name']].font = copy(ship_font)
    _set_cell(
        ws,
        PO_CELL_MAP['ship_address'],
        unit_address,
        alignment=Alignment(horizontal='left', vertical='top', wrap_text=True),
    )
    ws[PO_CELL_MAP['ship_address']].font = copy(ship_font)
    _set_cell(ws, PO_CELL_MAP['ship_gstn'], unit_gstn)
    ws[PO_CELL_MAP['ship_gstn']].font = copy(ship_font)
    _set_cell(ws, PO_CELL_MAP['ship_contact'], unit_contact)
    ws[PO_CELL_MAP['ship_contact']].font = copy(ship_font)
    _apply_supplier_ship_layout(
        ws,
        _blank(po.get('supplier_name')),
        _blank(po.get('supplier_address')),
        unit_name,
        unit_address,
        supplier_email,
    )

    total_qty = 0.0
    gross = 0.0
    total_gst_lines = 0.0
    total_cgst_lines = 0.0
    total_sgst_lines = 0.0
    total_igst_lines = 0.0
    default_item_row_height = float(ws.sheet_format.defaultRowHeight or 15.75)
    max_item_block_height = default_item_row_height * MAX_LINE_ITEMS
    item_row_heights: list[float] = []

    for i, row in enumerate(lines):
        r = ITEM_START_ROW + i
        qty = _to_float(row.get('quantity'))
        rate = _to_float(row.get('rate'))
        amount = _to_float(row.get('amount'))
        if amount == 0 and qty and rate:
            amount = round(qty * rate, 2)

        gst_percent = _to_float(row.get('gst_percent'))
        gst_label = _blank(row.get('gst_label'))
        cgst = _to_float(row.get('cgst_amount'))
        sgst = _to_float(row.get('sgst_amount'))
        igst = _to_float(row.get('igst_amount'))

        # Prefer persisted tax amounts / label. Auto-derive only for legacy
        # rows that have a GST% but no stored tax amounts.
        has_stored_tax = any(
            row.get(k) is not None and str(row.get(k)).strip() != ''
            for k in ('cgst_amount', 'sgst_amount', 'igst_amount')
        )
        if not has_stored_tax and gst_percent and gst_percent > 0:
            half = gst_percent / 2.0
            cgst = round(amount * (half / 100.0), 2)
            sgst = round(amount * (half / 100.0), 2)
            igst = 0.0
            if not gst_label:
                gst_label = f'{gst_percent:g}% GST'
        total_gst_lines += (cgst + sgst + igst)
        total_cgst_lines += cgst
        total_sgst_lines += sgst
        total_igst_lines += igst
        total_qty += qty
        gross += amount

        cols = ITEM_COLUMNS
        description = _line_description(row)
        row_height = _item_row_height(
            description,
            default_height=default_item_row_height,
            width_chars=_desc_width_chars(ws),
        )
        ws.row_dimensions[r].height = row_height
        item_row_heights.append(row_height)

        ws[f"{cols['sr_no']}{r}"] = i + 1
        ws[f"{cols['sr_no']}{r}"].alignment = _item_cell_alignment('sr_no')
        # Description spans C:D — HSN is no longer shown on the PO PDF.
        _set_cell(
            ws,
            f"{cols['description']}{r}",
            description or None,
            alignment=_desc_alignment(),
        )
        ws[f"{cols['qty']}{r}"] = qty
        ws[f"{cols['qty']}{r}"].alignment = _item_cell_alignment('qty')
        ws[f"{cols['unit']}{r}"] = _blank(row.get('unit'))
        ws[f"{cols['unit']}{r}"].alignment = _item_cell_alignment('unit')
        ws[f"{cols['rate']}{r}"] = rate
        ws[f"{cols['rate']}{r}"].alignment = _item_cell_alignment('rate')
        ws[f"{cols['gst']}{r}"] = gst_label or None
        ws[f"{cols['gst']}{r}"].alignment = _item_cell_alignment('gst')
        ws[f"{cols['cgst']}{r}"] = cgst if cgst else None
        ws[f"{cols['cgst']}{r}"].alignment = _item_cell_alignment('cgst')
        ws[f"{cols['sgst']}{r}"] = sgst if sgst else None
        ws[f"{cols['sgst']}{r}"].alignment = _item_cell_alignment('sgst')
        ws[f"{cols['igst']}{r}"] = igst if igst else None
        ws[f"{cols['igst']}{r}"].alignment = _item_cell_alignment('igst')
        ws[f"{cols['net_amount']}{r}"] = amount
        ws[f"{cols['net_amount']}{r}"].alignment = _item_cell_alignment('net_amount')

        ws[f"{cols['qty']}{r}"].number_format = '#,##0.###'
        ws[f"{cols['rate']}{r}"].number_format = money_fmt
        ws[f"{cols['cgst']}{r}"].number_format = money_fmt
        ws[f"{cols['sgst']}{r}"].number_format = money_fmt
        ws[f"{cols['igst']}{r}"].number_format = money_fmt
        ws[f"{cols['net_amount']}{r}"].number_format = money_fmt

    _apply_item_table_center_alignment(ws)

    if item_row_heights and sum(item_row_heights) > max_item_block_height:
        raise ValueError('PO item descriptions are too long for the one-page template')

    freight = _to_float(po.get('freight'))
    advance = _to_float(po.get('advance'))
    total_gst = round(total_gst_lines, 2) if lines else 0.0
    total_cgst = round(total_cgst_lines, 2) if lines else 0.0
    total_sgst = round(total_sgst_lines, 2) if lines else 0.0
    total_igst = round(total_igst_lines, 2) if lines else 0.0
    subtotal = gross + total_gst + freight - advance
    net_inr = float(round(subtotal))
    round_off = round(net_inr - subtotal, 2)

    if lines:
        _set_cell(ws, PO_CELL_MAP['total_qty'], total_qty, number_format='#,##0.###')
        words = amount_to_words(net_inr, currency)
        # Merge E35:I35 so long amounts wrap instead of being clipped by the
        # "Gross Amount" label in column J.
        words_range = 'E35:I35'
        if words_range not in {str(r) for r in ws.merged_cells.ranges}:
            ws.merge_cells(words_range)
        _set_cell(
            ws,
            PO_CELL_MAP['amount_in_words'],
            words,
            alignment=Alignment(horizontal='left', vertical='center', wrap_text=True),
        )
        label_align = ws['B35'].alignment
        ws['B35'].alignment = Alignment(
            horizontal=label_align.horizontal, vertical='center', wrap_text=label_align.wrap_text,
        )
        default_h = float(ws.sheet_format.defaultRowHeight or 15.75)
        words_h = _text_row_height(words, 42, default_h)
        if words_h > default_h:
            ws.row_dimensions[35].height = words_h
        _set_cell(ws, PO_CELL_MAP['payment_terms'], _blank(po.get('terms_of_payment')))
        _set_cell(ws, PO_CELL_MAP['net_amount_label'], net_label)
        for key, val in (
            ('gross_amount', gross),
            ('freight', freight),
            ('advance', advance),
            ('round_off', round_off),
            ('net_amount', net_inr),
        ):
            _set_cell(ws, PO_CELL_MAP[key], val, number_format=money_fmt)

        # Total GST is a breakdown, not one blended figure: CGST and SGST are
        # shown as their own totals (summed straight off each line's already
        # split amounts), not a single number the reader has to halve. IGST
        # only appears when a line actually used it (interstate supply).
        # Label and amount go on separate lines — "CGST: <amount>" together
        # is too wide for column L at this font and silently word-wraps,
        # which overflows the row into "Freight and Other Charges" below.
        gst_breakdown_lines = ['CGST', format_currency_amount(total_cgst, currency),
                                'SGST', format_currency_amount(total_sgst, currency)]
        if total_igst:
            gst_breakdown_lines += ['IGST', format_currency_amount(total_igst, currency)]
        gst_breakdown_text = '\n'.join(gst_breakdown_lines)
        _set_cell(
            ws,
            PO_CELL_MAP['total_gst'],
            gst_breakdown_text,
            alignment=Alignment(horizontal='center', vertical='center', wrap_text=True),
        )
        gst_row_height = _text_row_height(
            gst_breakdown_text, _col_width_chars(ws, 'L'), default_h,
            min_lines=len(gst_breakdown_lines),
        )
        if gst_row_height > default_h:
            ws.row_dimensions[36].height = gst_row_height
    else:
        _set_cell(ws, PO_CELL_MAP['payment_terms'], _blank(po.get('terms_of_payment')))
        _set_cell(ws, PO_CELL_MAP['net_amount_label'], net_label)

    _set_cell(ws, PO_CELL_MAP['terms_of_delivery'], _blank(po.get('terms_of_delivery')))

    # Center-align numerical totals for readability. total_gst is excluded —
    # it's the multi-line CGST/SGST(/IGST) breakdown text set above, which
    # needs wrap_text=True to render its line breaks; overwriting it here
    # with wrap_text=False would collapse it back to one line.
    totals_align = Alignment(horizontal='center', vertical='center', wrap_text=False)
    for key in (
        'total_qty',
        'gross_amount',
        'freight',
        'advance',
        'round_off',
        'net_amount',
    ):
        coord = PO_CELL_MAP.get(key)
        if coord:
            ws[coord].alignment = totals_align

    _set_cell(
        ws,
        PO_CELL_MAP['remarks'],
        _blank(po.get('remarks')),
        alignment=Alignment(horizontal='left', vertical='top', wrap_text=True),
    )

    # Do not write Terms and Conditions (rows 46+) or label cells.

    last_row = 58
    _apply_a4_print_layout(ws, last_row)
    _run_layout_regression_checks(ws)

    # Hide worksheet gridlines so PDF shows only real borders.
    ws.sheet_view.showGridLines = False
    ws.print_options.gridLines = False
    ws.print_options.gridLinesSet = True

    wb.save(dest_xlsx)
    wb.close()
    return {
        'total_qty': total_qty,
        'gross': gross,
        'total_gst': total_gst,
        'freight': freight,
        'advance': advance,
        'round_off': round_off,
        'net_inr': net_inr,
    }


def _find_soffice() -> str:
    env = (os.environ.get('LIBREOFFICE_PATH') or '').strip()
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    for candidate in (
        'soffice',
        'libreoffice',
        '/usr/bin/soffice',
        '/usr/bin/libreoffice',
        '/Applications/LibreOffice.app/Contents/MacOS/soffice',
    ):
        if os.path.isabs(candidate):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    raise RuntimeError(
        'LibreOffice is required to convert the PO Excel template to PDF, '
        'but soffice/libreoffice was not found. '
        'Install LibreOffice on the server (Docker image includes it) '
        'or set LIBREOFFICE_PATH to the soffice binary.'
    )


def _xlsx_to_pdf(xlsx_path: str, out_dir: str) -> str:
    soffice = _find_soffice()
    profile = os.path.join(out_dir, 'lo_profile')
    os.makedirs(profile, exist_ok=True)
    profile_uri = 'file://' + profile
    cmd = [
        soffice,
        '--headless',
        '--norestore',
        '--nolockcheck',
        '--nodefault',
        '--nofirststartwizard',
        f'-env:UserInstallation={profile_uri}',
        '--convert-to', 'pdf:calc_pdf_Export',
        '--outdir', out_dir,
        xlsx_path,
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b'').decode('utf-8', errors='replace')
        raise RuntimeError(f'LibreOffice PDF conversion failed: {err.strip() or proc.returncode}')

    base = os.path.splitext(os.path.basename(xlsx_path))[0] + '.pdf'
    pdf_path = os.path.join(out_dir, base)
    if not os.path.isfile(pdf_path):
        pdfs = [f for f in os.listdir(out_dir) if f.lower().endswith('.pdf')]
        if not pdfs:
            raise RuntimeError('LibreOffice finished but no PDF was produced')
        pdf_path = os.path.join(out_dir, pdfs[0])
    return pdf_path


def generate_po_pdf(po: dict) -> bytes:
    with tempfile.TemporaryDirectory(prefix='po_pdf_') as tmp:
        xlsx_path = os.path.join(tmp, 'po_filled.xlsx')
        _fill_workbook(po, xlsx_path)
        pdf_path = _xlsx_to_pdf(xlsx_path, tmp)
        with open(pdf_path, 'rb') as f:
            return f.read()

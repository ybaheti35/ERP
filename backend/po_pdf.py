"""
Generate Purchase Order PDFs from the fixed Excel template.

Flow:
  1. Load backend/templates/po_template.xlsx with openpyxl
  2. Fill dynamic cells (preserve formatting / merges / images)
  3. Convert the filled workbook to PDF via LibreOffice headless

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
from copy import copy
from datetime import datetime
from typing import Any, Optional

from openpyxl import load_workbook
from openpyxl.styles import Alignment

from po_company_config import get_buyer_details, get_consignee_details

# ── Paths / limits ─────────────────────────────────────────────────────────────

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(_BACKEND_DIR, 'templates', 'po_template.xlsx')

MAX_LINE_ITEMS = 15  # template rows 19–33 inclusive

# ── Cell map (Sheet1 of po_template.xlsx) ─────────────────────────────────────

PO_CELL_MAP = {
    'po_number': 'C8',
    'po_date': 'I8',
    'supplier_name': 'C10',       # merged C10:G10
    'supplier_address': 'C11',    # merged C11:G13
    'supplier_gstn': 'C14',
    'supplier_contact': 'C15',
    'ship_name': 'I10',           # merged I10:L10
    'ship_address': 'I11',        # merged I11:L14 (address; GSTN appended as lines)
    'ship_contact': 'I15',
    'amount_in_words': 'E35',
    'payment_terms': 'E36',
    'terms_of_delivery': 'E37',
    'total_qty': 'E34',
    'gross_amount': 'L35',
    'total_gst': 'L36',
    'freight': 'L37',
    'advance': 'L38',
    'round_off': 'L39',
    'net_amount': 'L40',
}

ITEM_START_ROW = 19
ITEM_END_ROW = 33
ITEM_COLUMNS = {
    'sr_no': 'B',
    'description': 'C',
    'hsn': 'D',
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


# ── Formatting helpers ─────────────────────────────────────────────────────────

def _blank(val: Any) -> str:
    if val is None:
        return ''
    s = str(val).strip()
    return s


def _dash_if_empty(val: Any) -> str:
    s = _blank(val)
    return s if s else '—'


def _to_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        return float(str(val).replace(',', '').strip())
    except (TypeError, ValueError):
        return 0.0


def _format_indian_int(n: int) -> str:
    s = str(abs(int(n)))
    if len(s) <= 3:
        out = s
    else:
        out = s[-3:]
        s = s[:-3]
        while s:
            out = s[-2:] + ',' + out
            s = s[:-2]
    return ('-' if n < 0 else '') + out


def _format_indian_number(val: Any, decimals: int = 2) -> str:
    x = _to_float(val)
    neg = x < 0
    x = abs(x)
    whole = int(x)
    if decimals <= 0:
        out = _format_indian_int(whole)
    else:
        frac_s = f'{x:.{decimals}f}'.split('.')[1]
        out = _format_indian_int(whole) + '.' + frac_s
    return ('-' if neg else '') + out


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
    """Indian English words for a whole-rupee amount."""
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


def _line_description(row: dict) -> str:
    desc = _blank(row.get('description_of_goods'))
    ci = _blank(row.get('ci_name'))
    if ci and desc:
        return f'{ci} — {desc}'
    return ci or desc


def _set_cell(ws, coord: str, value: Any, *, wrap: bool = False):
    cell = ws[coord]
    cell.value = value
    if wrap:
        align = copy(cell.alignment) if cell.alignment else Alignment()
        align.wrap_text = True
        cell.alignment = align


def _ship_address_block(ship: dict, contact: str) -> str:
    """Build ship-to address text; GSTN goes here because I11:L14 is merged."""
    lines = list(ship.get('address_lines') or [])
    gstin = _blank(ship.get('gstin'))
    if gstin:
        lines.append(f'GSTN: {gstin}')
    # Contact has its own cell I15; only append if contact cell won't be used
    return '\n'.join(ln for ln in lines if ln)


# ── Workbook fill ──────────────────────────────────────────────────────────────

def _fill_workbook(po: dict, dest_xlsx: str) -> dict:
    """
    Copy template → dest_xlsx and fill PO values.
    Returns computed totals dict for diagnostics.
    """
    if not os.path.isfile(TEMPLATE_PATH):
        raise FileNotFoundError(f'PO Excel template not found: {TEMPLATE_PATH}')

    # Keep VBA / images; data_only=False preserves formulas/formatting
    wb = load_workbook(TEMPLATE_PATH)
    ws = wb.active

    lines = list(po.get('lines') or [])
    if len(lines) > MAX_LINE_ITEMS:
        raise ValueError(
            f'This PO has {len(lines)} line items but the Excel template supports '
            f'at most {MAX_LINE_ITEMS}. Reduce line items or split the PO.'
        )

    buyer = get_buyer_details()
    ship = get_consignee_details(buyer)
    ship_contact = (
        _blank(os.environ.get('PO_COMPANY_CONTACT'))
        or _blank(os.environ.get('PO_CONSIGNEE_CONTACT'))
        or _blank(ship.get('contact'))
        or _blank(buyer.get('contact'))
        or '9660111060'
    )

    # Header fields
    _set_cell(ws, PO_CELL_MAP['po_number'], _blank(po.get('voucher_no')))
    _set_cell(ws, PO_CELL_MAP['po_date'], _fmt_date_display(po.get('po_date')))

    # Order To (supplier) — only name is stored in ERP today
    _set_cell(ws, PO_CELL_MAP['supplier_name'], _blank(po.get('supplier_name')))
    _set_cell(ws, PO_CELL_MAP['supplier_address'], '', wrap=True)
    _set_cell(ws, PO_CELL_MAP['supplier_gstn'], '')
    _set_cell(ws, PO_CELL_MAP['supplier_contact'], '')

    # Ship To (company defaults)
    ship_name = _blank(ship.get('company_name') or buyer.get('company_name'))
    _set_cell(ws, PO_CELL_MAP['ship_name'], ship_name)
    _set_cell(ws, PO_CELL_MAP['ship_address'], _ship_address_block(ship, ship_contact), wrap=True)
    _set_cell(ws, PO_CELL_MAP['ship_contact'], ship_contact)

    # Line items
    total_qty = 0.0
    gross = 0.0
    total_cgst = 0.0
    total_sgst = 0.0

    for i, row in enumerate(lines):
        r = ITEM_START_ROW + i
        qty = _to_float(row.get('quantity'))
        rate = _to_float(row.get('rate'))
        amount = _to_float(row.get('amount'))
        if amount == 0 and qty and rate:
            amount = round(qty * rate, 2)

        cgst = round(amount * CGST_RATE, 2)
        sgst = round(amount * SGST_RATE, 2)

        total_qty += qty
        gross += amount
        total_cgst += cgst
        total_sgst += sgst

        cols = ITEM_COLUMNS
        ws[f"{cols['sr_no']}{r}"] = i + 1
        ws[f"{cols['description']}{r}"] = _line_description(row)
        ws[f"{cols['description']}{r}"].alignment = Alignment(wrap_text=True, vertical='center')
        ws[f"{cols['hsn']}{r}"] = _blank(row.get('hsn'))
        ws[f"{cols['qty']}{r}"] = qty
        ws[f"{cols['unit']}{r}"] = _blank(row.get('unit'))
        ws[f"{cols['rate']}{r}"] = rate
        ws[f"{cols['gst']}{r}"] = '18% GST'
        ws[f"{cols['cgst']}{r}"] = cgst
        ws[f"{cols['sgst']}{r}"] = sgst
        ws[f"{cols['igst']}{r}"] = ''
        ws[f"{cols['net_amount']}{r}"] = amount

        # Number formats (Indian-style display in Excel/LibreOffice where supported)
        ws[f"{cols['qty']}{r}"].number_format = '#,##0.###'
        ws[f"{cols['rate']}{r}"].number_format = '#,##0.00'
        ws[f"{cols['cgst']}{r}"].number_format = '#,##0.00'
        ws[f"{cols['sgst']}{r}"].number_format = '#,##0.00'
        ws[f"{cols['net_amount']}{r}"].number_format = '#,##0.00'

    # Totals
    freight = _to_float(po.get('freight'))
    advance = _to_float(po.get('advance'))
    total_gst = round(total_cgst + total_sgst, 2)
    # Prefer exact 18% of gross to avoid floating drift
    if lines:
        total_gst = round(gross * GST_RATE, 2)
        total_cgst = round(gross * CGST_RATE, 2)
        total_sgst = round(gross * SGST_RATE, 2)

    subtotal = gross + total_gst + freight - advance
    net_inr = float(round(subtotal))
    round_off = round(net_inr - subtotal, 2)

    _set_cell(ws, PO_CELL_MAP['total_qty'], total_qty if lines else '')
    if lines:
        ws[PO_CELL_MAP['total_qty']].number_format = '#,##0.###'

    _set_cell(ws, PO_CELL_MAP['amount_in_words'], inr_amount_to_words(net_inr) if lines else '')
    _set_cell(ws, PO_CELL_MAP['payment_terms'], _blank(po.get('terms_of_payment')))
    _set_cell(ws, PO_CELL_MAP['terms_of_delivery'], _blank(po.get('terms_of_delivery')))

    if lines:
        for key, val in (
            ('gross_amount', gross),
            ('total_gst', total_gst),
            ('freight', freight),
            ('advance', advance),
            ('round_off', round_off),
            ('net_amount', net_inr),
        ):
            coord = PO_CELL_MAP[key]
            _set_cell(ws, coord, val)
            ws[coord].number_format = '#,##0.00'

    # Hide gridlines for print/view (borders in the template remain)
    try:
        ws.sheet_view.showGridLines = False
        ws.print_options.gridLines = False
        ws.page_setup.orientation = 'portrait'
        ws.page_setup.paperSize = 9  # A4
        ws.page_setup.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 1
    except Exception:
        pass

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


# ── LibreOffice conversion ─────────────────────────────────────────────────────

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
        # LibreOffice sometimes names oddly; pick any PDF in out_dir
        pdfs = [f for f in os.listdir(out_dir) if f.lower().endswith('.pdf')]
        if not pdfs:
            raise RuntimeError('LibreOffice finished but no PDF was produced')
        pdf_path = os.path.join(out_dir, pdfs[0])
    return pdf_path


def generate_po_pdf(po: dict) -> bytes:
    """Fill the Excel PO template and return PDF bytes."""
    with tempfile.TemporaryDirectory(prefix='po_pdf_') as tmp:
        xlsx_path = os.path.join(tmp, 'po_filled.xlsx')
        _fill_workbook(po, xlsx_path)
        pdf_path = _xlsx_to_pdf(xlsx_path, tmp)
        with open(pdf_path, 'rb') as f:
            return f.read()

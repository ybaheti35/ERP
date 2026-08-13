#!/usr/bin/env python3
"""
Build backend/templates/pi_template.xlsx — the blank Proforma Invoice layout.

Why a script and not a hand-made workbook
-----------------------------------------
The PO flow uses a template someone drew in Excel by hand. That works, but the
file is an opaque binary: a diff tells you nothing, a nudge to one column means
reopening Excel, and the only record of why a cell is where it is lives in
somebody's memory.

This template is generated from code instead. The layout below is the source of
truth, the .xlsx is a build artefact that happens to be committed so the server
never has to build it, and changing the form is a code change plus a re-run:

    python3 backend/scripts/build_pi_template.py

Geometry
--------
Every coordinate, colour and font size here was MEASURED off the real document
(Sample_pi.pdf), not eyeballed, so the generated form is the same form. The page
is A4 portrait; content spans x=14..581pt, and the column boundaries are exactly
the rules in that PDF:

  14 ─ 36 ────── 126 ─ 149 ───── 248 ── 306 ──── 389 ─ 432 ─── 492 ──── 581
   A     B          C     D         E      F        G     H       I

  Masthead        logo A:C          text D:I, divider = left border of D
  Shipment table  label A:B   value C:E   label F:H   value ... see below
  Item table      Sr A   Description B:E   Qty F   Rate G:H   Amount I

The 149 boundary exists solely so the vertical rule between the logo and the
masthead lands where the original draws it. Excel can only draw lines as cell
borders, so a rule the document needs has to be a column boundary.

What stays here and what the filler writes
------------------------------------------
Pure labels and all styling live in the template. Values are written by
pi_pdf.py. The exception is any line where the original mixes bold label and
regular value in ONE line of text — "Exporter IEC No. : 1309011401", "Address:
PO Box…", "Amount in words: … US DOLLAR". Those are written as rich text at fill
time, because a cell has one font and the document has two. LibreOffice carries
rich-text runs through the PDF conversion intact; this was tested, not assumed.
"""

from __future__ import annotations

import os
import sys

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_PATH = os.path.join(_BACKEND_DIR, 'templates', 'pi_template.xlsx')
ASSET_DIR = os.path.join(_BACKEND_DIR, 'templates', 'assets')

# ── Palette, measured from the source PDF ────────────────────────────────────
BRAND_BLUE = '009BE1'    # 0.0, 0.608, 0.882 — title, section heads, PI no/date
BODY = '2E2E2E'          # 0.18 grey-black — every body line
INK = '000000'           # masthead only
RULE = 'DDDDDD'          # 0.867 — table borders and section rules
HEAD_FILL = 'DBEDF7'     # 0.859, 0.929, 0.969 — item table header band
SIGN_RULE = '666666'     # 0.4 — the line the signature sits on

# ── Column widths in points ──────────────────────────────────────────────────
# Excel's width unit is ~5.25pt at the default font, so widths are stored as
# points/5.25 and the sheet comes out the size of the original.
PT_PER_WIDTH_UNIT = 5.25
COLUMN_POINTS = {
    'A': 22,    # Sr. No.
    'B': 90,    # label column / description
    'C': 23,    # narrow: carries the logo/masthead divider at x=149
    'D': 99,    # value column / description
    'E': 58,    # description tail
    'F': 83,    # Quantity
    'G': 43,    # Rate
    'H': 60,    # Rate tail
    'I': 89,    # Amount
}
LAST_COL = 'I'

# Helvetica in the source; Arial is the metric-compatible name both Excel and
# LibreOffice resolve, and it is what the PO template already uses.
FONT = 'Arial'

# Font sizes, measured. Named so the filler can build matching rich-text runs.
SZ_COMPANY = 9.4
SZ_MASTHEAD = 8.2
SZ_TITLE = 13.5
SZ_SECTION = 9.8
SZ_BODY = 9.0
SZ_SMALL = 7.5
SZ_ITEM_HEAD = 9.0


def pt(size, *, bold=False, color=BODY):
    return Font(name=FONT, size=size, bold=bold, color=color)


CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
LEFT_TOP = Alignment(horizontal='left', vertical='top', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center', wrap_text=True)
LEFT_NOWRAP = Alignment(horizontal='left', vertical='center', wrap_text=False)

_THIN = Side(style='thin', color=RULE)
_MED = Side(style='medium', color=RULE)
BOX = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
HEAD_BOX = Border(left=_THIN, right=_THIN, top=_MED, bottom=_THIN)
RULE_UNDER = Border(bottom=_THIN)
RULE_LEFT = Border(left=_THIN)
SIGN_UNDER = Border(bottom=Side(style='thin', color=SIGN_RULE))

HEAD_PATTERN = PatternFill('solid', fgColor=HEAD_FILL)

# ── Page 1 row plan ──────────────────────────────────────────────────────────
# Named so pi_pdf.py refers to landmarks, not magic numbers; a row inserted here
# cannot silently leave the filler writing into the wrong cell.
ROW_LOGO = 1
ROW_COMPANY_NAME = 1
ROW_COMPANY_ADDR = 2         # merged 2:3, wraps to two lines
ROW_COMPANY_IEC = 4          # rich text: bold labels, regular values
ROW_COMPANY_CONTACT = 5      # rich text
ROW_COMPANY_EMAIL = 6        # rich text; carries the rule under the masthead
ROW_TITLE = 7
ROW_PI_NO = 8                # rich text both sides; carries the rule beneath
ROW_GAP_1 = 9
ROW_PARTY_HEAD = 10
ROW_PARTY_NAME = 11
ROW_PARTY_ADDR = 12          # rich text; height set at fill time if it wraps
ROW_PARTY_PHONE = 13         # rich text
ROW_PARTY_EMAIL = 14         # rich text
ROW_GAP_2 = 15
ROW_SHIP_HEAD = 16
ROW_SHIP_FIRST = 17
ROW_SHIP_LAST = 20
ROW_ITEM_HEAD = 21
ROW_ITEM_FIRST = 22
ROW_ITEM_LAST = 33            # 12 line slots
ROW_TOTAL = 34
ROW_NET = 35
ROW_GAP_3 = 36
ROW_WORDS = 37                # rich text
ROW_SIGN_IMAGE = 39           # stamp anchors here, spans to ROW_SIGN_RULE
ROW_SIGN_RULE = 43            # the line the signature sits on
ROW_SIGN_TEXT = 44
ROW_PAGE1_END = 45

MAX_LINE_ITEMS = ROW_ITEM_LAST - ROW_ITEM_FIRST + 1

# ── Page 2 ───────────────────────────────────────────────────────────────────
# A SEPARATE WORKSHEET, not a page break. LibreOffice honours a manual break for
# cells but positions anchored pictures by absolute sheet offset, so the page-2
# letterhead drew itself onto the foot of page 1. One sheet per page removes
# that, and means hiding unused item rows on page 1 cannot shift page 2.
SHEET_PAGE1 = 'PI'
SHEET_PAGE2 = 'Terms'

ROW_P2_LOGO = 1
ROW_P2_COMPANY_NAME = 1
ROW_P2_COMPANY_ADDR = 2
ROW_P2_COMPANY_IEC = 4
ROW_P2_COMPANY_CONTACT = 5
ROW_P2_COMPANY_EMAIL = 6
ROW_P2_TITLE = 7
ROW_BANK_HEAD = 9
ROW_BANK_FIRST = 10           # 8 slots
ROW_BANK_LAST = 18
ROW_INSTR_HEAD = 20
ROW_INSTR_FIRST = 21          # 7 slots
ROW_INSTR_LAST = 27
ROW_TERMS_HEAD = 29
ROW_TERMS_FIRST = 30          # 6 slots
ROW_TERMS_LAST = 35
ROW_DOCS_HEAD = 37
ROW_DOCS_FIRST = 38           # 8 slots
ROW_DOCS_LAST = 45
ROW_P2_SIGN_IMAGE = 47
ROW_P2_SIGN_RULE = 51
ROW_P2_SIGN_TEXT = 52
ROW_P2_END = 54

# Bank and instruction labels are fixed text; only the values are filled. The
# separator is part of the label because the original mixes "-" and ":".
BANK_LABELS = [
    "Beneficiary's Name -",
    "Beneficiary's Bank Name -",
    "A/C No. -",
    "Beneficiary's Bank Swift Code/BIC:",
    # Domestic beneficiaries are identified by IFSC, not SWIFT. The slot is
    # hidden when empty, so an export PI never shows it.
    "IFSC:",
    "Correspondent Bank:",
    "Correspondent Bank's Swift Code:",
    "Correspondent Account Number:",
    "Bank Address:",
]

INSTRUCTION_LABELS = [
    'Container Size :',
    'Documents By :',
    'Any Courier Preference :',
    'Lead time of production :',
    'Packing Type :',
    'Bag Type :',
    'Bag Size :',
]

SHIPMENT_LABELS = [
    ('Shipment :', 'Pre-carriage By :'),
    ('Vessel/Flight :', 'Place of Receipt By Pre-carrier :'),
    ('Port of Loading :', 'Port of Discharge :'),
    ('Country of Origin :', 'Final Destination :'),
]


def _col(letter: str) -> int:
    return ord(letter) - ord('A') + 1


def _merge(ws, first_row, last_row, first_col, last_col):
    ws.merge_cells(start_row=first_row, end_row=last_row,
                   start_column=_col(first_col), end_column=_col(last_col))


def _put(ws, coord, value=None, *, font=None, align=None, border=None, fill=None):
    cell = ws[coord]
    if value is not None:
        cell.value = value
    if font:
        cell.font = font
    if align:
        cell.alignment = align
    if border:
        cell.border = border
    if fill:
        cell.fill = fill
    return cell


def _span(ws, row, first, last, *, value=None, font=None, align=None,
          border=None, fill=None):
    """
    Merge a span and style EVERY cell in it.

    Styling only the anchor is the classic merged-cell trap: Excel draws the
    border of each underlying cell, so a merged span with one styled cell comes
    out with three sides missing.
    """
    _merge(ws, row, row, first, last)
    for c in range(_col(first), _col(last) + 1):
        cell = ws.cell(row=row, column=c)
        if font:
            cell.font = font
        if align:
            cell.alignment = align
        if border:
            cell.border = border
        if fill:
            cell.fill = fill
    if value is not None:
        ws.cell(row=row, column=_col(first)).value = value
    return ws.cell(row=row, column=_col(first))


def _letterhead(ws, name_row, addr_row, iec_row, contact_row, email_row):
    """
    The masthead, identical on both pages.

    Left-aligned beside the logo with a vertical rule between them, and a
    horizontal rule underneath — both drawn as cell borders, because that is the
    only line Excel has.
    """
    # Logo well: columns A:C, with the divider as C's right edge at x=149.
    _merge(ws, name_row, email_row, 'A', 'C')
    for r in range(name_row, email_row + 1):
        ws.cell(row=r, column=_col('D')).border = RULE_LEFT

    _span(ws, name_row, 'D', LAST_COL,
          font=pt(SZ_COMPANY, bold=True, color=INK), align=LEFT)
    # Two rows: the address is long and wraps exactly as the original does.
    _merge(ws, addr_row, addr_row + 1, 'D', LAST_COL)
    _put(ws, f'D{addr_row}', font=pt(SZ_MASTHEAD, color=INK), align=LEFT_TOP,
         border=RULE_LEFT)
    for row in (iec_row, contact_row):
        _span(ws, row, 'D', LAST_COL, font=pt(SZ_MASTHEAD, color=INK), align=LEFT)
        ws.cell(row=row, column=_col('D')).border = RULE_LEFT
    # Last masthead line also carries the rule that closes the block.
    _span(ws, email_row, 'D', LAST_COL, font=pt(SZ_MASTHEAD, color=INK),
          align=LEFT, border=RULE_UNDER)
    ws.cell(row=email_row, column=_col('D')).border = Border(
        left=_THIN, bottom=_THIN)
    for c in range(_col('A'), _col('D')):
        ws.cell(row=email_row, column=c).border = RULE_UNDER

    ws.row_dimensions[name_row].height = 13
    ws.row_dimensions[addr_row].height = 10.5
    ws.row_dimensions[addr_row + 1].height = 10.5
    for r in (iec_row, contact_row, email_row):
        ws.row_dimensions[r].height = 11


def _title(ws, row):
    _span(ws, row, 'A', LAST_COL, value='Pro Forma Invoice',
          font=pt(SZ_TITLE, bold=True, color=BRAND_BLUE), align=CENTER)
    ws.row_dimensions[row].height = 24


def _signature(ws, image_row, rule_row, text_row, end_row):
    """Stamp, the line it sits on, and the caption beneath it."""
    _merge(ws, image_row, rule_row - 1, 'G', LAST_COL)
    _span(ws, rule_row, 'G', LAST_COL, border=SIGN_UNDER)
    _span(ws, text_row, 'G', LAST_COL, value='signature & stamp',
          font=pt(SZ_BODY), align=CENTER)
    for r in range(image_row, end_row + 1):
        ws.row_dimensions[r].height = 12


def build() -> str:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_PAGE1
    ws2 = wb.create_sheet(SHEET_PAGE2)

    for sheet in (ws, ws2):
        for letter, points in COLUMN_POINTS.items():
            sheet.column_dimensions[letter].width = round(points / PT_PER_WIDTH_UNIT, 2)

    # ── Page 1 ───────────────────────────────────────────────────────────────
    _letterhead(ws, ROW_COMPANY_NAME, ROW_COMPANY_ADDR, ROW_COMPANY_IEC,
                ROW_COMPANY_CONTACT, ROW_COMPANY_EMAIL)
    _title(ws, ROW_TITLE)

    # PI number and date. Both are one line of bold label plus a blue value, so
    # the filler writes them as rich text; the rule underneath closes the block.
    _span(ws, ROW_PI_NO, 'A', 'D', font=pt(SZ_BODY, bold=True), align=LEFT,
          border=RULE_UNDER)
    _span(ws, ROW_PI_NO, 'E', LAST_COL, font=pt(SZ_BODY, bold=True), align=LEFT,
          border=RULE_UNDER)
    ws.row_dimensions[ROW_PI_NO].height = 15
    ws.row_dimensions[ROW_GAP_1].height = 10

    # Consignee (left) and Buyer/Notify (right). Two independent parties: the
    # same company more often than not, but the form carries both because they
    # are not always the same.
    _span(ws, ROW_PARTY_HEAD, 'A', 'E', value='Consignee Name & Address :',
          font=pt(SZ_SECTION, bold=True, color=BRAND_BLUE), align=LEFT)
    _span(ws, ROW_PARTY_HEAD, 'F', LAST_COL, value='Buyer/Notify Name & Address :',
          font=pt(SZ_SECTION, bold=True, color=BRAND_BLUE), align=LEFT)
    ws.row_dimensions[ROW_PARTY_HEAD].height = 15

    for row, size, bold in ((ROW_PARTY_NAME, SZ_SMALL, True),
                            (ROW_PARTY_ADDR, SZ_BODY, False),
                            (ROW_PARTY_PHONE, SZ_BODY, False),
                            (ROW_PARTY_EMAIL, SZ_BODY, False)):
        _span(ws, row, 'A', 'E', font=pt(size, bold=bold), align=LEFT_TOP)
        _span(ws, row, 'F', LAST_COL, font=pt(size, bold=bold), align=LEFT_TOP)
        ws.row_dimensions[row].height = 11
    ws.row_dimensions[ROW_GAP_2].height = 14

    _span(ws, ROW_SHIP_HEAD, 'A', LAST_COL, value='Shipment Information :',
          font=pt(SZ_SECTION, bold=True, color=BRAND_BLUE), align=LEFT)
    ws.row_dimensions[ROW_SHIP_HEAD].height = 16

    # Spans follow the rules in the original exactly: 14 | 126 | 248 | 432 | 581.
    # Getting these wrong is not cosmetic — too narrow a value cell wraps
    # "UNITED ARAB EMIRATES" onto a second line and clips it.
    #
    # The LABELS are left empty and written at render time. An export PI and a
    # domestic one carry different shipment facts — a domestic dispatch has no
    # port of loading and no country of origin — so baking one set of labels in
    # would mean either a second template or a form that prints empty rows.
    for offset in range(ROW_SHIP_LAST - ROW_SHIP_FIRST + 1):
        row = ROW_SHIP_FIRST + offset
        _span(ws, row, 'A', 'B',                            # 14..126  label
              font=pt(SZ_BODY, bold=True), align=LEFT, border=BOX)
        _span(ws, row, 'C', 'D', font=pt(SZ_BODY), align=LEFT, border=BOX)   # 126..248
        _span(ws, row, 'E', 'G',                            # 248..432 label
              font=pt(SZ_BODY, bold=True), align=LEFT, border=BOX)
        _span(ws, row, 'H', LAST_COL, font=pt(SZ_BODY), align=LEFT, border=BOX)  # 432..581
        ws.row_dimensions[row].height = 12.5

    # Item table. Headings that name a unit or a currency are written at fill
    # time, because a PI may be priced per MT or per KG and in any currency.
    _span(ws, ROW_ITEM_HEAD, 'A', 'A', value='N°',
          font=pt(SZ_ITEM_HEAD, bold=True), align=CENTER, border=HEAD_BOX, fill=HEAD_PATTERN)
    _span(ws, ROW_ITEM_HEAD, 'B', 'E', value='Description of Goods',
          font=pt(SZ_ITEM_HEAD, bold=True), align=CENTER, border=HEAD_BOX, fill=HEAD_PATTERN)
    for first, last in (('F', 'F'), ('G', 'H'), ('I', LAST_COL)):
        _span(ws, ROW_ITEM_HEAD, first, last,
              font=pt(SZ_ITEM_HEAD, bold=True), align=CENTER, border=HEAD_BOX, fill=HEAD_PATTERN)
    ws.row_dimensions[ROW_ITEM_HEAD].height = 15

    for row in range(ROW_ITEM_FIRST, ROW_ITEM_LAST + 1):
        _span(ws, row, 'A', 'A', font=pt(SZ_BODY), align=CENTER, border=BOX)
        _span(ws, row, 'B', 'E', font=pt(SZ_BODY), align=LEFT, border=BOX)
        _span(ws, row, 'F', 'F', font=pt(SZ_BODY), align=CENTER, border=BOX)
        _span(ws, row, 'G', 'H', font=pt(SZ_BODY), align=RIGHT, border=BOX)
        _span(ws, row, 'I', LAST_COL, font=pt(SZ_BODY), align=RIGHT, border=BOX)
        ws.row_dimensions[row].height = 12.5

    # Totals. "Total" and the delivery term sit hard right against their
    # figures, exactly as the original sets them.
    _span(ws, ROW_TOTAL, 'A', 'E', value='Total',
          font=pt(SZ_BODY, bold=True), align=RIGHT, border=BOX)
    _span(ws, ROW_TOTAL, 'F', 'F', font=pt(SZ_BODY, bold=True), align=CENTER, border=BOX)
    _span(ws, ROW_TOTAL, 'G', 'H', font=pt(SZ_BODY, bold=True), align=RIGHT, border=BOX)
    _span(ws, ROW_TOTAL, 'I', LAST_COL, font=pt(SZ_BODY, bold=True), align=RIGHT, border=BOX)
    ws.row_dimensions[ROW_TOTAL].height = 13

    _span(ws, ROW_NET, 'A', 'H', font=pt(SZ_BODY, bold=True), align=RIGHT, border=BOX)
    _span(ws, ROW_NET, 'I', LAST_COL, font=pt(SZ_BODY, bold=True), align=RIGHT, border=BOX)
    ws.row_dimensions[ROW_NET].height = 13
    ws.row_dimensions[ROW_GAP_3].height = 10

    _span(ws, ROW_WORDS, 'A', LAST_COL, font=pt(SZ_BODY), align=LEFT)
    ws.row_dimensions[ROW_WORDS].height = 14

    _signature(ws, ROW_SIGN_IMAGE, ROW_SIGN_RULE, ROW_SIGN_TEXT, ROW_PAGE1_END)

    # ── Page 2 ───────────────────────────────────────────────────────────────
    _letterhead(ws2, ROW_P2_COMPANY_NAME, ROW_P2_COMPANY_ADDR, ROW_P2_COMPANY_IEC,
                ROW_P2_COMPANY_CONTACT, ROW_P2_COMPANY_EMAIL)
    _title(ws2, ROW_P2_TITLE)

    def section(head_row, title, first_row, last_row, labels=None):
        ws2.row_dimensions[head_row - 1].height = 8
        _span(ws2, head_row, 'A', LAST_COL, value=title,
              font=pt(SZ_SECTION, bold=True, color=BRAND_BLUE), align=LEFT)
        ws2.row_dimensions[head_row].height = 16
        for offset, row in enumerate(range(first_row, last_row + 1)):
            if labels is not None:
                _span(ws2, row, 'A', 'C',
                      value=labels[offset] if offset < len(labels) else None,
                      font=pt(SZ_SMALL, bold=True), align=LEFT)
                _span(ws2, row, 'D', LAST_COL, font=pt(SZ_SMALL), align=LEFT)
            else:
                _span(ws2, row, 'A', LAST_COL, font=pt(SZ_SMALL), align=LEFT)
            ws2.row_dimensions[row].height = 11

    section(ROW_BANK_HEAD, 'Bank Details :', ROW_BANK_FIRST, ROW_BANK_LAST, BANK_LABELS)
    section(ROW_INSTR_HEAD, 'Instructions :', ROW_INSTR_FIRST, ROW_INSTR_LAST, INSTRUCTION_LABELS)
    section(ROW_TERMS_HEAD, 'Terms & Conditions :', ROW_TERMS_FIRST, ROW_TERMS_LAST)
    section(ROW_DOCS_HEAD, 'Documents Required :', ROW_DOCS_FIRST, ROW_DOCS_LAST)
    # Terms are set at body size in the original, the rest at 7.5.
    for row in range(ROW_TERMS_FIRST, ROW_TERMS_LAST + 1):
        for c in range(_col('A'), _col(LAST_COL) + 1):
            ws2.cell(row=row, column=c).font = pt(SZ_BODY)

    _signature(ws2, ROW_P2_SIGN_IMAGE, ROW_P2_SIGN_RULE, ROW_P2_SIGN_TEXT, ROW_P2_END)

    # ── Print setup ──────────────────────────────────────────────────────────
    # Each sheet is exactly one printed page, so LibreOffice emits a two-page
    # PDF with no manual break to honour.
    for sheet, last_row in ((ws, ROW_PAGE1_END), (ws2, ROW_P2_END)):
        sheet.page_setup.orientation = 'portrait'
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_margins.left = 0.194     # 14pt, as measured
        sheet.page_margins.right = 0.194
        sheet.page_margins.top = 0.194
        sheet.page_margins.bottom = 0.194
        sheet.page_margins.header = 0
        sheet.page_margins.footer = 0
        sheet.print_area = f'A1:{LAST_COL}{last_row}'
        sheet.sheet_view.showGridLines = False

    # ── Images ───────────────────────────────────────────────────────────────
    # Anchored to a cell on their OWN sheet. Anchoring both pages' marks on one
    # sheet was what put the page-2 letterhead at the foot of page 1:
    # LibreOffice positions pictures by absolute sheet offset and a manual page
    # break does not move them.
    for sheet, anchor, filename, size in (
        (ws, f'A{ROW_LOGO}', 'pi_logo.jpg', (128, 41)),
        (ws, f'G{ROW_SIGN_IMAGE}', 'pi_sign.jpg', (135, 50)),
        (ws2, f'A{ROW_P2_LOGO}', 'pi_logo.jpg', (128, 41)),
        (ws2, f'G{ROW_P2_SIGN_IMAGE}', 'pi_sign.jpg', (135, 50)),
    ):
        path = os.path.join(ASSET_DIR, filename)
        if not os.path.isfile(path):
            print(f'  ! missing asset {path} — anchor {anchor} left blank', file=sys.stderr)
            continue
        img = XLImage(path)
        # Points to pixels at 96 DPI, which is what openpyxl's width/height mean.
        img.width = int(size[0] * 96 / 72)
        img.height = int(size[1] * 96 / 72)
        sheet.add_image(img, anchor)

    os.makedirs(os.path.dirname(TEMPLATE_PATH), exist_ok=True)
    wb.save(TEMPLATE_PATH)
    return TEMPLATE_PATH


def main() -> int:
    path = build()
    print(f'Wrote {path}')
    print(f'  {len(COLUMN_POINTS)} columns, {sum(COLUMN_POINTS.values())}pt wide '
          f'(A4 content width at 14pt margins is 567pt)')
    print(f'  {MAX_LINE_ITEMS} item rows ({ROW_ITEM_FIRST}..{ROW_ITEM_LAST})')
    print(f'  sheet "{SHEET_PAGE1}" rows 1..{ROW_PAGE1_END}, '
          f'sheet "{SHEET_PAGE2}" rows 1..{ROW_P2_END}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

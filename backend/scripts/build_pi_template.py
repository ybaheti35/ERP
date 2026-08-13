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
Every coordinate here was measured off the real document (Sample_pi.pdf) rather
than eyeballed, so the generated form lands on the same grid as the PI the
business already sends out. The page is A4 portrait; content spans x=14..581pt,
and the column boundaries are exactly the rules in that PDF:

    14 ── 36 ─────── 126 ─── 248 ── 306 ─── 389 ── 432 ─── 492 ─── 581
     A      B           C       D      E       F      G       H

    Shipment table   label A:B   value C:D   label D:F   value G:H
    Item table       Sr A   Description B:D   Qty E   Rate F:G   Amount H

Only labels and structure live in the template. Every value cell is left empty
and filled at render time by pi_pdf.py, which is the same division of labour the
PO template uses.
"""

from __future__ import annotations

import os
import sys

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, Side

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_PATH = os.path.join(_BACKEND_DIR, 'templates', 'pi_template.xlsx')
ASSET_DIR = os.path.join(_BACKEND_DIR, 'templates', 'assets')

# Column widths in points, taken straight from the rules in the source PDF.
# Excel's width unit is ~5.25pt wide at the default font, so widths are stored
# as points/5.25 and the sheet comes out the same size as the original.
PT_PER_WIDTH_UNIT = 5.25
COLUMN_POINTS = {
    'A': 22,    # Sr. No.
    'B': 90,    # description / labels
    'C': 122,   # description / values
    'D': 58,    # description tail / right-hand labels
    'E': 83,    # Quantity
    'F': 43,    # Rate
    'G': 60,    # Rate tail / right-hand values
    'H': 89,    # Amount
}
LAST_COL = 'H'

# Fonts. The source document is Helvetica; Arial is the metric-compatible name
# LibreOffice and Excel both resolve, and it is what the PO template already
# uses, so the two documents look like they came from the same office.
FONT = 'Arial'


def pt(size, *, bold=False, italic=False, color=None):
    return Font(name=FONT, size=size, bold=bold, italic=italic, color=color)


CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
CENTER_TOP = Alignment(horizontal='center', vertical='top', wrap_text=True)
LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
LEFT_TOP = Alignment(horizontal='left', vertical='top', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center', wrap_text=True)

THIN = Side(style='thin', color='000000')
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

# ── Row plan ─────────────────────────────────────────────────────────────────
# Named so pi_pdf.py can refer to landmarks instead of magic numbers, and so a
# row inserted here does not silently shift the filler's idea of the layout.

ROW_LOGO = 1                 # logo sits over rows 1-5 in column A:B
ROW_COMPANY_NAME = 1
ROW_COMPANY_ADDR = 2         # merged 2:3, wraps
ROW_COMPANY_IEC = 4
ROW_COMPANY_CONTACT = 5
ROW_COMPANY_EMAIL = 6
ROW_TITLE = 7                # "Pro Forma Invoice"
ROW_PI_NO = 8                # PI number left, date right
ROW_PARTY_HEAD = 9           # "Consignee Name & Address" / "Buyer/Notify ..."
ROW_PARTY_NAME = 10
ROW_PARTY_ADDR = 11          # merged 11:12
ROW_PARTY_PHONE = 13
ROW_PARTY_EMAIL = 14
ROW_SHIP_HEAD = 15           # "Shipment Information :"
ROW_SHIP_FIRST = 16          # four boxed rows, 16..19
ROW_SHIP_LAST = 19
ROW_ITEM_HEAD = 20
ROW_ITEM_FIRST = 21
ROW_ITEM_LAST = 32           # 12 line slots
ROW_TOTAL = 33
ROW_NET = 34
ROW_WORDS = 35
ROW_SIGN = 37                # signature image anchors here
ROW_PAGE1_END = 41

# ── Page 2 ───────────────────────────────────────────────────────────────────
# A SEPARATE WORKSHEET, not a page break. LibreOffice honours a manual row break
# for cells but positions anchored pictures by absolute sheet offset, so the
# page-2 letterhead drew itself onto the bottom of page 1. One sheet per page
# removes the whole class of problem, and it also means hiding unused item rows
# on page 1 cannot shift page 2 at all.
SHEET_PAGE1 = 'PI'
SHEET_PAGE2 = 'Terms'

ROW_P2_LOGO = 1
ROW_P2_COMPANY_NAME = 1
ROW_P2_COMPANY_ADDR = 2      # merged 2:3
ROW_P2_COMPANY_IEC = 4
ROW_P2_COMPANY_CONTACT = 5
ROW_P2_COMPANY_EMAIL = 6
ROW_P2_TITLE = 7
ROW_BANK_HEAD = 8
ROW_BANK_FIRST = 9           # 8 bank lines, 9..16
ROW_BANK_LAST = 16
ROW_INSTR_HEAD = 17
ROW_INSTR_FIRST = 18         # 7 instruction lines, 18..24
ROW_INSTR_LAST = 24
ROW_TERMS_HEAD = 25
ROW_TERMS_FIRST = 26         # 6 term lines, 26..31
ROW_TERMS_LAST = 31
ROW_DOCS_HEAD = 32
ROW_DOCS_FIRST = 33          # 8 document lines, 33..40
ROW_DOCS_LAST = 40
ROW_P2_SIGN = 42
ROW_P2_END = 46

MAX_LINE_ITEMS = ROW_ITEM_LAST - ROW_ITEM_FIRST + 1

# Bank detail labels are fixed text on the form; only the values are filled.
BANK_LABELS = [
    "Beneficiary's Name -",
    "Beneficiary's Bank Name -",
    "A/C No. -",
    "Beneficiary's Bank Swift Code/BIC:",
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


def _merge(ws, first_row, last_row, first_col, last_col):
    ws.merge_cells(
        start_row=first_row, end_row=last_row,
        start_column=_col(first_col), end_column=_col(last_col),
    )


def _col(letter: str) -> int:
    return ord(letter) - ord('A') + 1


def _put(ws, coord, value=None, *, font=None, align=None, border=None, number_format=None):
    cell = ws[coord]
    if value is not None:
        cell.value = value
    if font:
        cell.font = font
    if align:
        cell.alignment = align
    if border:
        cell.border = border
    if number_format:
        cell.number_format = number_format
    return cell


def _box_row(ws, row, spans):
    """Draw a bordered row made of merged spans: [(firstCol, lastCol), ...]."""
    for first, last in spans:
        _merge(ws, row, row, first, last)
        for col in range(_col(first), _col(last) + 1):
            ws.cell(row=row, column=col).border = BOX


def _letterhead(ws, name_row, addr_row, iec_row, contact_row, email_row):
    """
    The masthead, repeated on both pages.

    Labels are baked in; the company's own particulars are filled at render
    time from po_company_config, so the two documents cannot disagree about who
    Satyam is.
    """
    _merge(ws, name_row, name_row, 'C', LAST_COL)
    _put(ws, f'C{name_row}', font=pt(13, bold=True), align=CENTER)

    _merge(ws, addr_row, addr_row + 1, 'C', LAST_COL)
    _put(ws, f'C{addr_row}', font=pt(7.5), align=CENTER)

    _merge(ws, iec_row, iec_row, 'C', LAST_COL)
    _put(ws, f'C{iec_row}', font=pt(8), align=CENTER)

    _merge(ws, contact_row, contact_row, 'C', LAST_COL)
    _put(ws, f'C{contact_row}', font=pt(8), align=CENTER)

    _merge(ws, email_row, email_row, 'C', LAST_COL)
    _put(ws, f'C{email_row}', font=pt(8), align=CENTER)

    # The logo block on the left. Merged so the masthead text never runs under it.
    _merge(ws, name_row, email_row, 'A', 'B')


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
    ws.row_dimensions[ROW_COMPANY_NAME].height = 17
    ws.row_dimensions[ROW_COMPANY_ADDR].height = 11
    ws.row_dimensions[ROW_COMPANY_ADDR + 1].height = 11
    for r in (ROW_COMPANY_IEC, ROW_COMPANY_CONTACT, ROW_COMPANY_EMAIL):
        ws.row_dimensions[r].height = 11

    _merge(ws, ROW_TITLE, ROW_TITLE, 'A', LAST_COL)
    _put(ws, f'A{ROW_TITLE}', 'Pro Forma Invoice', font=pt(12, bold=True), align=CENTER)
    ws.row_dimensions[ROW_TITLE].height = 22

    # PI number and date.
    _merge(ws, ROW_PI_NO, ROW_PI_NO, 'A', 'B')
    _put(ws, f'A{ROW_PI_NO}', 'Pro Forma Invoice No.:', font=pt(9, bold=True), align=LEFT)
    _merge(ws, ROW_PI_NO, ROW_PI_NO, 'C', 'D')
    _put(ws, f'C{ROW_PI_NO}', font=pt(9, bold=True), align=LEFT)
    _merge(ws, ROW_PI_NO, ROW_PI_NO, 'E', 'F')
    _put(ws, f'E{ROW_PI_NO}', 'Date:', font=pt(9, bold=True), align=RIGHT)
    _merge(ws, ROW_PI_NO, ROW_PI_NO, 'G', LAST_COL)
    _put(ws, f'G{ROW_PI_NO}', font=pt(9, bold=True), align=LEFT)
    ws.row_dimensions[ROW_PI_NO].height = 16

    # Consignee (left) and Buyer/Notify (right). Two independent parties: they
    # are usually the same company but not always, which is the whole reason the
    # form carries both.
    _merge(ws, ROW_PARTY_HEAD, ROW_PARTY_HEAD, 'A', 'D')
    _put(ws, f'A{ROW_PARTY_HEAD}', 'Consignee Name & Address :', font=pt(9, bold=True), align=LEFT)
    _merge(ws, ROW_PARTY_HEAD, ROW_PARTY_HEAD, 'E', LAST_COL)
    _put(ws, f'E{ROW_PARTY_HEAD}', 'Buyer/Notify Name & Address :', font=pt(9, bold=True), align=LEFT)

    for row, label, height, bold in (
        (ROW_PARTY_NAME, None, 12, True),
        (ROW_PARTY_ADDR, None, 11, False),
        (ROW_PARTY_PHONE, None, 11, False),
        (ROW_PARTY_EMAIL, None, 11, False),
    ):
        last = row + 1 if row == ROW_PARTY_ADDR else row
        _merge(ws, row, last, 'A', 'D')
        _put(ws, f'A{row}', label, font=pt(8, bold=bold), align=LEFT_TOP)
        _merge(ws, row, last, 'E', LAST_COL)
        _put(ws, f'E{row}', label, font=pt(8, bold=bold), align=LEFT_TOP)
        ws.row_dimensions[row].height = height
        if last != row:
            ws.row_dimensions[last].height = height

    # Shipment information: four boxed rows of label/value/label/value.
    _merge(ws, ROW_SHIP_HEAD, ROW_SHIP_HEAD, 'A', LAST_COL)
    _put(ws, f'A{ROW_SHIP_HEAD}', 'Shipment Information :', font=pt(9, bold=True), align=LEFT)
    ws.row_dimensions[ROW_SHIP_HEAD].height = 18

    SHIPMENT_LABELS = [
        ('Shipment :', 'Pre-carriage By :'),
        ('Vessel/Flight :', 'Place of Receipt By Pre-carrier :'),
        ('Port of Loading :', 'Port of Discharge :'),
        ('Country of Origin :', 'Final Destination :'),
    ]
    for offset, (left_label, right_label) in enumerate(SHIPMENT_LABELS):
        row = ROW_SHIP_FIRST + offset
        _box_row(ws, row, [('A', 'B'), ('C', 'C'), ('D', 'F'), ('G', LAST_COL)])
        _put(ws, f'A{row}', left_label, font=pt(8, bold=True), align=LEFT)
        _put(ws, f'C{row}', font=pt(8), align=LEFT)
        _put(ws, f'D{row}', right_label, font=pt(8, bold=True), align=LEFT)
        _put(ws, f'G{row}', font=pt(8), align=LEFT)
        ws.row_dimensions[row].height = 13

    # Item table.
    _box_row(ws, ROW_ITEM_HEAD, [('A', 'A'), ('B', 'D'), ('E', 'E'), ('F', 'G'), ('H', 'H')])
    _put(ws, f'A{ROW_ITEM_HEAD}', 'N°', font=pt(8, bold=True), align=CENTER)
    _put(ws, f'B{ROW_ITEM_HEAD}', 'Description of Goods', font=pt(8, bold=True), align=CENTER)
    # Quantity and rate carry their unit in the heading; the unit itself is
    # written at render time because a PI may be priced per MT or per KG.
    _put(ws, f'E{ROW_ITEM_HEAD}', 'Quantity', font=pt(8, bold=True), align=CENTER)
    _put(ws, f'F{ROW_ITEM_HEAD}', 'Rate', font=pt(8, bold=True), align=CENTER)
    _put(ws, f'H{ROW_ITEM_HEAD}', 'Amount', font=pt(8, bold=True), align=CENTER)
    ws.row_dimensions[ROW_ITEM_HEAD].height = 15

    for row in range(ROW_ITEM_FIRST, ROW_ITEM_LAST + 1):
        _box_row(ws, row, [('A', 'A'), ('B', 'D'), ('E', 'E'), ('F', 'G'), ('H', 'H')])
        _put(ws, f'A{row}', font=pt(8), align=CENTER)
        _put(ws, f'B{row}', font=pt(8), align=LEFT)
        _put(ws, f'E{row}', font=pt(8), align=CENTER)
        _put(ws, f'F{row}', font=pt(8), align=RIGHT)
        _put(ws, f'H{row}', font=pt(8), align=RIGHT)
        ws.row_dimensions[row].height = 12.5

    # Totals. The label cell carries the delivery term ("FOB Amount"), which is
    # written at render time because it changes per PI.
    _box_row(ws, ROW_TOTAL, [('A', 'D'), ('E', 'E'), ('F', 'G'), ('H', 'H')])
    _put(ws, f'A{ROW_TOTAL}', 'Total', font=pt(9, bold=True), align=RIGHT)
    _put(ws, f'E{ROW_TOTAL}', font=pt(9, bold=True), align=CENTER)
    _put(ws, f'F{ROW_TOTAL}', font=pt(9, bold=True), align=CENTER)
    _put(ws, f'H{ROW_TOTAL}', font=pt(9, bold=True), align=RIGHT)
    ws.row_dimensions[ROW_TOTAL].height = 14

    _box_row(ws, ROW_NET, [('A', 'G'), ('H', 'H')])
    _put(ws, f'A{ROW_NET}', font=pt(9, bold=True), align=CENTER)
    _put(ws, f'H{ROW_NET}', font=pt(9, bold=True), align=RIGHT)
    ws.row_dimensions[ROW_NET].height = 14

    _merge(ws, ROW_WORDS, ROW_WORDS, 'A', LAST_COL)
    _put(ws, f'A{ROW_WORDS}', font=pt(9, bold=True), align=LEFT)
    ws.row_dimensions[ROW_WORDS].height = 22

    _merge(ws, ROW_SIGN, ROW_PAGE1_END, 'F', LAST_COL)
    _put(ws, f'F{ROW_SIGN}', font=pt(8), align=CENTER)
    for r in range(ROW_SIGN, ROW_PAGE1_END + 1):
        ws.row_dimensions[r].height = 13

    # ── Page 2 ───────────────────────────────────────────────────────────────
    _letterhead(ws2, ROW_P2_COMPANY_NAME, ROW_P2_COMPANY_ADDR, ROW_P2_COMPANY_IEC,
                ROW_P2_COMPANY_CONTACT, ROW_P2_COMPANY_EMAIL)
    ws2.row_dimensions[ROW_P2_COMPANY_NAME].height = 17
    for r in (ROW_P2_COMPANY_ADDR, ROW_P2_COMPANY_ADDR + 1, ROW_P2_COMPANY_IEC,
              ROW_P2_COMPANY_CONTACT, ROW_P2_COMPANY_EMAIL):
        ws2.row_dimensions[r].height = 11

    _merge(ws2, ROW_P2_TITLE, ROW_P2_TITLE, 'A', LAST_COL)
    _put(ws2, f'A{ROW_P2_TITLE}', 'Pro Forma Invoice', font=pt(12, bold=True), align=CENTER)
    ws2.row_dimensions[ROW_P2_TITLE].height = 24

    def section(head_row, title, first_row, last_row, labels=None, *, height=11):
        _merge(ws2, head_row, head_row, 'A', LAST_COL)
        _put(ws2, f'A{head_row}', title, font=pt(9, bold=True), align=LEFT)
        ws2.row_dimensions[head_row].height = 17
        for offset, row in enumerate(range(first_row, last_row + 1)):
            if labels is not None:
                # Label / value pair: the label is fixed, the value is filled.
                _merge(ws2, row, row, 'A', 'C')
                _put(ws2, f'A{row}',
                     labels[offset] if offset < len(labels) else None,
                     font=pt(8), align=LEFT)
                _merge(ws2, row, row, 'D', LAST_COL)
                _put(ws2, f'D{row}', font=pt(8), align=LEFT)
            else:
                # Free line: the whole row is one filled cell.
                _merge(ws2, row, row, 'A', LAST_COL)
                _put(ws2, f'A{row}', font=pt(8), align=LEFT)
            ws2.row_dimensions[row].height = height

    section(ROW_BANK_HEAD, 'Bank Details :', ROW_BANK_FIRST, ROW_BANK_LAST, BANK_LABELS)
    section(ROW_INSTR_HEAD, 'Instructions :', ROW_INSTR_FIRST, ROW_INSTR_LAST, INSTRUCTION_LABELS)
    section(ROW_TERMS_HEAD, 'Terms & Conditions :', ROW_TERMS_FIRST, ROW_TERMS_LAST)
    section(ROW_DOCS_HEAD, 'Documents Required :', ROW_DOCS_FIRST, ROW_DOCS_LAST)

    _merge(ws2, ROW_P2_SIGN, ROW_P2_END, 'F', LAST_COL)
    _put(ws2, f'F{ROW_P2_SIGN}', font=pt(8), align=CENTER)
    for r in range(ROW_P2_SIGN, ROW_P2_END + 1):
        ws2.row_dimensions[r].height = 13

    # ── Print setup ──────────────────────────────────────────────────────────
    # Each sheet is exactly one printed page, so LibreOffice emits a two-page
    # PDF without any manual break to honour.
    for sheet, last_row in ((ws, ROW_PAGE1_END), (ws2, ROW_P2_END)):
        sheet.page_setup.orientation = 'portrait'
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_margins.left = 0.2
        sheet.page_margins.right = 0.2
        sheet.page_margins.top = 0.25
        sheet.page_margins.bottom = 0.25
        sheet.page_margins.header = 0
        sheet.page_margins.footer = 0
        sheet.print_area = f'A1:{LAST_COL}{last_row}'
        sheet.sheet_view.showGridLines = False

    # ── Images ───────────────────────────────────────────────────────────────
    # Anchored to a cell on their own sheet. Anchoring both pages' marks on one
    # sheet was what put the page-2 letterhead at the foot of page 1: LibreOffice
    # positions pictures by absolute sheet offset and a manual page break does
    # not move them.
    for sheet, anchor, filename, size in (
        # 104pt wide, not the original's 128: the masthead text is centred in
        # C:H and its longest line reaches x=129, so a wider mark clips it.
        (ws, f'A{ROW_LOGO}', 'pi_logo.jpg', (104, 34)),
        (ws, f'F{ROW_SIGN}', 'pi_sign.jpg', (135, 50)),
        (ws2, f'A{ROW_P2_LOGO}', 'pi_logo.jpg', (104, 34)),
        (ws2, f'F{ROW_P2_SIGN}', 'pi_sign.jpg', (135, 50)),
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
    total_pt = sum(COLUMN_POINTS.values())
    print(f'Wrote {path}')
    print(f'  {len(COLUMN_POINTS)} columns, {total_pt}pt wide '
          f'(A4 content width is 567pt at 0.2in margins)')
    print(f'  {MAX_LINE_ITEMS} item rows ({ROW_ITEM_FIRST}..{ROW_ITEM_LAST})')
    print(f'  sheet "{SHEET_PAGE1}" rows 1..{ROW_PAGE1_END}, '
          f'sheet "{SHEET_PAGE2}" rows 1..{ROW_P2_END}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

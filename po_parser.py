"""
po_parser.py
============
Parse Satyam Polyplast purchase-order PDFs into structured dicts.

Public API:
    parse_po_text(text: str) -> dict
"""

import re

# ── Date helpers ───────────────────────────────────────────────────────────────

_MONTH = {
    'jan': '01', 'feb': '02', 'mar': '03', 'apr': '04',
    'may': '05', 'jun': '06', 'jul': '07', 'aug': '08',
    'sep': '09', 'oct': '10', 'nov': '11', 'dec': '12',
}

def _parse_date(raw):
    """Convert '5-Feb-26' or '6-Mar-2026' → 'YYYY-MM-DD'.  Returns raw string on failure."""
    if not raw:
        return None
    parts = raw.strip().split('-')
    if len(parts) != 3:
        return raw.strip()
    day, mon, yr = parts
    day = day.zfill(2)
    mon_num = _MONTH.get(mon.lower()[:3], mon)
    yr = ('20' + yr) if len(yr) == 2 else yr
    return f'{yr}-{mon_num}-{day}'


def _parse_num(raw):
    """Strip commas and convert to float.  Returns 0.0 on failure."""
    if raw is None:
        return 0.0
    try:
        return float(str(raw).replace(',', '').strip())
    except ValueError:
        return 0.0


# ── Line-item regex ────────────────────────────────────────────────────────────
#
# Each line looks like:
#   1 Yellow 129         5-Feb-26  2,500.000 kgs  625.00 kgs  15,62,500.00
#   6 Blue 15:1-2749     6-Mar-26    500.000 kgs  620.00 kgs   3,10,000.00
#
# Anchored to line-start with a serial number; date separates description from qty.

_LINE_RE = re.compile(
    r'^(\d+)\s+'          # serial no
    r'(.+?)\s+'           # description (non-greedy, stops before date)
    r'(\d{1,2}-[A-Za-z]{3}-\d{2,4})\s+'   # due-on date (DD-Mon-YY anchor)
    r'([\d,]+\.\d{3})\s+kgs?\s+'          # quantity  (3 decimals)
    r'([\d,]+\.\d{2})\s+kgs?\s+'          # rate      (2 decimals)
    r'([\d,]+\.\d{2})',                    # amount    (2 decimals)
    re.MULTILINE | re.IGNORECASE,
)


# ── Main parser ────────────────────────────────────────────────────────────────

def parse_po_text(text: str) -> dict:
    """
    Extract header fields and line items from a PO text dump.

    Returns:
        {
          "voucher_no":      str | None,
          "supplier_name":   str | None,
          "po_date":         "YYYY-MM-DD" | None,
          "terms_of_payment": str | None,
          "lines": [
            {
              "description_of_goods": str,
              "quantity":  float,
              "unit":      "kgs",
              "rate":      float,
              "amount":    float,
            },
            ...
          ]
        }
    """
    print(f'[po_parser] parsing text ({len(text)} chars)')

    # ── Voucher No ─────────────────────────────────────────────────────────────
    voucher_no = None
    m = re.search(r'(SS/PO/[\d-]+/\d+)', text)
    if m:
        voucher_no = m.group(1)
        print(f'[po_parser]   voucher_no  = {voucher_no}')
    else:
        print('[po_parser]   voucher_no  = NOT FOUND')

    # ── PO Date ────────────────────────────────────────────────────────────────
    po_date = None
    if voucher_no:
        # The date sits right after the voucher no on the same line
        m = re.search(
            re.escape(voucher_no) + r'\s+(\d{1,2}-[A-Za-z]{3}-\d{2,4})',
            text,
        )
        if m:
            po_date = _parse_date(m.group(1))
            print(f'[po_parser]   po_date     = {po_date}')
    if not po_date:
        print('[po_parser]   po_date     = NOT FOUND')

    # ── Terms of Payment ───────────────────────────────────────────────────────
    terms = None
    idx = text.find('Mode/Terms of Payment')
    if idx >= 0:
        window = text[idx: idx + 300]
        m = re.search(r'\b(\d+\s+[Dd]ays)\b', window)
        if m:
            terms = m.group(1)
    print(f'[po_parser]   terms       = {terms}')

    # ── Supplier Name ──────────────────────────────────────────────────────────
    supplier_name = None
    idx = text.find('Supplier (Bill from)')
    if idx >= 0:
        after = text[idx + len('Supplier (Bill from)'):].lstrip('\r\n ')
        for line in after.split('\n'):
            line = line.strip()
            if line:
                supplier_name = line
                break
    print(f'[po_parser]   supplier    = {supplier_name}')

    # ── Line Items ─────────────────────────────────────────────────────────────
    lines = []
    for m in _LINE_RE.finditer(text):
        item = {
            'description_of_goods': m.group(2).strip(),
            'quantity':             _parse_num(m.group(4)),
            'unit':                 'kgs',
            'rate':                 _parse_num(m.group(5)),
            'amount':               _parse_num(m.group(6)),
        }
        lines.append(item)
        print(f'[po_parser]   line item   = {item["description_of_goods"]} | '
              f'qty={item["quantity"]} | rate={item["rate"]} | amt={item["amount"]}')

    if not lines:
        print('[po_parser]   line items  = NONE FOUND')

    return {
        'voucher_no':      voucher_no,
        'supplier_name':   supplier_name,
        'po_date':         po_date,
        'terms_of_payment': terms,
        'lines':           lines,
    }

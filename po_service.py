"""
po_service.py
=============
Load PO-1.pdf and PO-2.pdf, extract text, parse, and return combined result.

Public API:
    get_sample_po_data() -> list[dict]
"""

import os
import pdfplumber
from po_parser import parse_po_text

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

PO_FILES = [
    os.path.join(BASE_DIR, 'PO-1.pdf'),
    os.path.join(BASE_DIR, 'PO-2.pdf'),
]


def _extract_text(pdf_path: str) -> str:
    """Extract all text from a PDF, concatenating pages with newlines."""
    print(f'[po_service] extracting text from: {os.path.basename(pdf_path)}')
    with pdfplumber.open(pdf_path) as pdf:
        pages = []
        for i, page in enumerate(pdf.pages):
            page_text = page.extract_text() or ''
            print(f'[po_service]   page {i + 1}: {len(page_text)} chars')
            pages.append(page_text)
    return '\n'.join(pages)


def get_sample_po_data() -> list:
    """
    Parse PO-1.pdf and PO-2.pdf.

    Returns:
        [
          { ...PO1 parsed dict... },
          { ...PO2 parsed dict... },
        ]

    Each dict has the shape produced by parse_po_text().
    Missing files or parse errors are caught; the entry will contain an
    'error' key instead of normal fields.
    """
    results = []
    for path in PO_FILES:
        filename = os.path.basename(path)
        print(f'[po_service] processing {filename}')
        try:
            if not os.path.exists(path):
                raise FileNotFoundError(f'{filename} not found in {BASE_DIR}')
            text = _extract_text(path)
            parsed = parse_po_text(text)
            parsed['source_file'] = filename
            results.append(parsed)
            print(f'[po_service] {filename}: OK — '
                  f'{len(parsed["lines"])} line items')
        except Exception as exc:
            print(f'[po_service] ERROR processing {filename}: {exc}')
            results.append({
                'source_file': filename,
                'error': str(exc),
                'lines': [],
            })
    return results


# ── Quick self-test ────────────────────────────────────────────────────────────
if __name__ == '__main__':
    import json
    data = get_sample_po_data()
    print('\n=== RESULT ===')
    print(json.dumps(data, indent=2, ensure_ascii=False))

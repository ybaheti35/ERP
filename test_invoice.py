#!/usr/bin/env python3
"""
test_invoice.py
===============
Run the full scanned-invoice extraction pipeline on one PDF and print a
detailed report. Use this BEFORE uploading via the UI to confirm the
pipeline is working.

Usage
-----
  # Basic run:
  python test_invoice.py path/to/invoice.pdf

  # With debug images saved to /tmp/:
  INVOICE_DEBUG=1 python test_invoice.py path/to/invoice.pdf

  # Quick environment check (no PDF needed):
  python test_invoice.py --check
"""

import os
import sys

# ── Environment check ─────────────────────────────────────────────────────────

def check_env():
    """Print the status of all required environment variables and packages."""
    print('\n' + '═' * 62)
    print('  INVOICE PIPELINE ENVIRONMENT CHECK')
    print('═' * 62)

    ok = True

    # API key
    api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    if api_key:
        print(f'  ✓ ANTHROPIC_API_KEY   set (...{api_key[-6:]})')
    else:
        print('  ✗ ANTHROPIC_API_KEY   NOT SET')
        print('      Fix: export ANTHROPIC_API_KEY=sk-ant-...')
        ok = False

    # pypdfium2
    try:
        import pypdfium2.version as _pdfv
        print(f'  ✓ pypdfium2           installed (v{_pdfv.PYPDFIUM_INFO})')
    except ImportError:
        print('  ✗ pypdfium2           NOT INSTALLED')
        print('      Fix: pip install pypdfium2')
        ok = False

    # Pillow
    try:
        from PIL import Image
        import PIL
        print(f'  ✓ Pillow              installed (v{PIL.__version__})')
    except ImportError:
        print('  ✗ Pillow              NOT INSTALLED')
        print('      Fix: pip install pillow')
        ok = False

    # anthropic SDK
    try:
        import anthropic
        print(f'  ✓ anthropic SDK       installed (v{anthropic.__version__})')
    except ImportError:
        print('  ✗ anthropic SDK       NOT INSTALLED')
        print('      Fix: pip install anthropic')
        ok = False

    # pydantic
    try:
        import pydantic
        print(f'  ✓ pydantic            installed (v{pydantic.__version__})')
    except ImportError:
        print('  ✗ pydantic            NOT INSTALLED')
        print('      Fix: pip install pydantic')
        ok = False

    print()
    if ok:
        print('  All checks passed. Pipeline should work.\n')
    else:
        print('  Some checks failed. Fix the items above and retry.\n')
    print('═' * 62 + '\n')
    return ok


# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    args = sys.argv[1:]

    if not args or args[0] in ('-h', '--help'):
        print(__doc__)
        sys.exit(0)

    if args[0] == '--check':
        sys.exit(0 if check_env() else 1)

    pdf_path = args[0]

    # Always print env check first
    check_env()

    # Import and run
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from invoice_parser import test_invoice
    test_invoice(pdf_path)

"""
Reusable buyer / consignee company details for generated Purchase Order PDFs.

Values can be overridden via environment variables (e.g. PO_COMPANY_NAME).
Leave fields blank when unknown; the PDF renderer shows "—" for empty values.
"""

from __future__ import annotations

import os
from copy import deepcopy
from typing import Any


def _env(key: str, default: str = '') -> str:
    return (os.environ.get(key) or default).strip()


# Defaults match the Excel PO template header / Unit-I block.
_DEFAULT_BUYER: dict[str, Any] = {
    'company_name': 'SATYAM PLASTFAB LTD. UNIT I',
    'address_lines': [
        'E-137, E-137-A BAGRU EXTN. PHASE -2, RIICO INDUSTRIAL AREA BAGRU, JAIPUR',
    ],
    'gstin': '08AAMCS1452R1ZN',
    'pan': '',
    'state_name': 'Rajasthan',
    'state_code': '08',
    'email': 'info@satyampolyplast.com',
    'contact': '9660111060',
    'logo_path': '',
}


def _build_buyer() -> dict[str, Any]:
    addr_raw = _env('PO_COMPANY_ADDRESS')
    if addr_raw:
        address_lines = [ln.strip() for ln in addr_raw.split('|') if ln.strip()]
    else:
        address_lines = list(_DEFAULT_BUYER['address_lines'])

    logo = _env('PO_COMPANY_LOGO_PATH')
    if not logo:
        candidate = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'frontend',
            'assets',
            'company-logo.png',
        )
        if os.path.isfile(candidate):
            logo = candidate

    return {
        'company_name': _env('PO_COMPANY_NAME', _DEFAULT_BUYER['company_name']),
        'address_lines': address_lines,
        'gstin': _env('PO_COMPANY_GSTIN', _DEFAULT_BUYER['gstin']),
        'pan': _env('PO_COMPANY_PAN', _DEFAULT_BUYER['pan']),
        'state_name': _env('PO_COMPANY_STATE_NAME', _DEFAULT_BUYER['state_name']),
        'state_code': _env('PO_COMPANY_STATE_CODE', _DEFAULT_BUYER['state_code']),
        'email': _env('PO_COMPANY_EMAIL', _DEFAULT_BUYER['email']),
        'contact': _env('PO_COMPANY_CONTACT', _DEFAULT_BUYER['contact']),
        'logo_path': logo,
    }


def get_buyer_details() -> dict[str, Any]:
    """Invoice-to / buyer block."""
    return deepcopy(_build_buyer())


def get_consignee_details(buyer: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Ship-to block. Defaults to buyer; override later via PO fields or env
    (PO_CONSIGNEE_NAME, PO_CONSIGNEE_ADDRESS, etc.) when supported.
    """
    if buyer is None:
        buyer = _build_buyer()

    name = _env('PO_CONSIGNEE_NAME') or buyer.get('company_name', '')
    addr_raw = _env('PO_CONSIGNEE_ADDRESS')
    if addr_raw:
        address_lines = [ln.strip() for ln in addr_raw.split('|') if ln.strip()]
    else:
        address_lines = list(buyer.get('address_lines') or [])

    return {
        'company_name': name,
        'address_lines': address_lines,
        'gstin': _env('PO_CONSIGNEE_GSTIN') or buyer.get('gstin', ''),
        'pan': buyer.get('pan', ''),
        'state_name': _env('PO_CONSIGNEE_STATE_NAME') or buyer.get('state_name', ''),
        'state_code': _env('PO_CONSIGNEE_STATE_CODE') or buyer.get('state_code', ''),
        'email': buyer.get('email', ''),
        'contact': _env('PO_CONSIGNEE_CONTACT') or buyer.get('contact', ''),
        'logo_path': '',
    }


def format_party_block(party: dict[str, Any]) -> list[str]:
    """Render a party dict as printable lines."""
    lines: list[str] = []
    name = (party.get('company_name') or '').strip()
    if name:
        lines.append(name)
    for ln in party.get('address_lines') or []:
        if ln:
            lines.append(ln)
    if party.get('gstin'):
        lines.append(f"GSTIN/UIN: {party['gstin']}")
    if party.get('pan'):
        lines.append(f"PAN/IT No: {party['pan']}")
    if party.get('state_name') or party.get('state_code'):
        state = party.get('state_name') or '—'
        code = party.get('state_code') or '—'
        lines.append(f"State Name: {state}, Code: {code}")
    if party.get('email'):
        lines.append(f"E-Mail: {party['email']}")
    return lines

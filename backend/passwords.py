"""
Password hashing.

Until now this system stored passwords in clear text and compared them with `!=`.
Anyone with a moment's read access to erp_users had every account in the company,
and because people reuse passwords, quite possibly their email too.

PBKDF2-HMAC-SHA256 from the standard library, so there is no new dependency to
install on the Render image. bcrypt or Argon2 would be marginally better but both
need a compiled wheel; PBKDF2 at this iteration count is entirely adequate for an
internal ERP and is what Django shipped as its default for years.

Stored format, self-describing so the parameters can change later without a
migration:

    pbkdf2_sha256$<iterations>$<salt-hex>$<hash-hex>

EXISTING PASSWORDS ARE UPGRADED ON LOGIN, NOT WIPED
verify() accepts a stored value that is still clear text, and when it matches it
returns a hash for the caller to write back. So the switch locks nobody out and
needs no password reset for the whole company: each account converts silently the
next time that person signs in. Once everyone has logged in once, set
ALLOW_LEGACY_PLAINTEXT_LOGIN=0 and the clear-text path is closed for good.

That transitional window is a deliberate trade. The alternative — forcing a reset
for every account at once — is more secure on paper and in practice gets rolled
back on the first morning somebody cannot get in.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

ALGORITHM = "pbkdf2_sha256"
# ~0.15s on a Render instance. High enough to make an offline attack on a stolen
# table expensive, low enough that login does not feel slow.
ITERATIONS = 240_000
SALT_BYTES = 16


def hash_password(raw: str) -> str:
    if raw is None:
        raise ValueError("Password is required.")
    raw = str(raw)
    if not raw:
        raise ValueError("Password is required.")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, ITERATIONS)
    return f"{ALGORITHM}${ITERATIONS}${salt.hex()}${digest.hex()}"


def is_hashed(stored: str | None) -> bool:
    return bool(stored) and str(stored).startswith(f"{ALGORITHM}$")


def legacy_plaintext_allowed() -> bool:
    """
    Whether a clear-text stored password may still be accepted.

    Left ON by default so this change cannot lock anybody out on deploy. Turn it
    off once every account has signed in once — after which a stored value that
    is not a hash simply never verifies.
    """
    return str(os.environ.get("ALLOW_LEGACY_PLAINTEXT_LOGIN") or "1").strip().lower() \
        not in ("0", "false", "no", "off")


def verify(raw: str | None, stored: str | None) -> tuple[bool, str | None]:
    """
    Check a password.

    Returns (ok, upgraded). `upgraded` is a hash the caller should write back to
    the row, and is only ever set when the stored value was clear text and
    matched — that is the lazy migration.
    """
    if not raw or not stored:
        return False, None
    raw = str(raw)
    stored = str(stored)

    if is_hashed(stored):
        try:
            _, iterations, salt_hex, expected_hex = stored.split("$", 3)
            digest = hashlib.pbkdf2_hmac(
                "sha256", raw.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
        except (ValueError, TypeError):
            # A corrupted hash must fail closed rather than raise into the
            # login handler and become a 500 that looks like an outage.
            return False, None
        return hmac.compare_digest(digest.hex(), expected_hex), None

    if not legacy_plaintext_allowed():
        return False, None
    # Clear text, from before this module existed. compare_digest rather than ==
    # so the legacy path is not a timing oracle either.
    if hmac.compare_digest(raw, stored):
        return True, hash_password(raw)
    return False, None

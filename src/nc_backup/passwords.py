"""Password hashing + verification for the gateway's local (browser) auth.

Pure stdlib, with no config/framework dependencies, so both the config layer
(which hashes a plaintext password when preparing the config) and the gateway
(which verifies logins) can use it without an import cycle.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

_PBKDF2_PREFIX = "pbkdf2_sha256$"
_PBKDF2_ITERATIONS = 200_000


def is_hashed(stored: str) -> bool:
    return stored.startswith(_PBKDF2_PREFIX)


def hash_password(plaintext: str, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """Produce a ``pbkdf2_sha256$iters$salt$hash`` string for `plaintext`."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", plaintext.encode(), salt, iterations)
    return f"{_PBKDF2_PREFIX}{iterations}${salt.hex()}${dk.hex()}"


def verify_password(supplied: str, stored: str) -> bool:
    """Constant-time password check; plaintext or ``pbkdf2_sha256$iters$salt$hash``."""
    if is_hashed(stored):
        try:
            _, iters, salt_hex, want_hex = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256", supplied.encode(), bytes.fromhex(salt_hex), int(iters)
            )
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(dk.hex(), want_hex)
    # Compare as bytes: hmac.compare_digest raises TypeError on a non-ASCII str,
    # which would turn a failed login into a crash for the plaintext fallback.
    return hmac.compare_digest(supplied.encode(), stored.encode())

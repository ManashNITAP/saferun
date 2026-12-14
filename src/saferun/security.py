"""API key generation and hashing (ADR 0017).

Keys are 32 random bytes (256 bits) encoded URL-safe, with a recognisable prefix.
We store only ``sha256(key)``. A fast hash is fine here, unlike for passwords:
bcrypt/argon2 exist to slow down guessing of *low-entropy human passwords*; nobody
can brute-force 2**256 possibilities, so a single SHA-256 lookup per request is
both safe and fast.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

KEY_PREFIX = "sr_"
DISPLAY_PREFIX_LEN = 8


def generate_api_key() -> str:
    """Return a new random API key, e.g. ``sr_Q2x...``."""
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(raw_key: str) -> str:
    """SHA-256 hex digest used as the lookup value in ``api_keys.key_hash``."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def display_prefix(raw_key: str) -> str:
    """The first few characters, stored to help humans recognise a key."""
    return raw_key[:DISPLAY_PREFIX_LEN]


def tokens_equal(a: str, b: str) -> bool:
    """Constant-time comparison (no timing side channel on the admin token)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

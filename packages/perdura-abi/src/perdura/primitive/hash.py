"""SHA-256 hashing primitives.

sha256_hex: compute the SHA-256 hex digest of a UTF-8 string.
sha256_hex_bytes: compute the SHA-256 hex digest of raw bytes.

Layer constraint: only imports from stdlib.  No perdura.kernel, perdura.actor,
perdura.strategy, perdura.schema imports.
"""

from __future__ import annotations

import hashlib


def sha256_hex(text: str) -> str:
    """Return the SHA-256 hex digest of *text* encoded as UTF-8.

    Args:
        text: The input string to hash.

    Returns:
        A 64-character lowercase hexadecimal string (SHA-256 digest).
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_hex_bytes(data: bytes) -> str:
    """Return the SHA-256 hex digest of raw *data*.

    Same algorithm as `sha256_hex`, exposed for callers that already hold
    bytes (e.g. file content read in binary mode) and must not force a UTF-8
    decode that would fail on binary or non-UTF-8 content.

    Args:
        data: The raw bytes to hash.

    Returns:
        A 64-character lowercase hexadecimal string (SHA-256 digest).
    """
    return hashlib.sha256(data).hexdigest()

"""Unit tests for primitive/hash.py — sha256_hex.

Test IDs: PH-01 ~ PH-05
"""

from __future__ import annotations

import hashlib

from perdura.primitive.hash import sha256_hex


class TestSha256Hex:
    def test_ph01_known_value(self):
        """PH-01: sha256_hex returns the correct digest for a known input."""
        expected = hashlib.sha256(b"hello").hexdigest()
        assert sha256_hex("hello") == expected

    def test_ph02_empty_string(self):
        """PH-02: sha256_hex handles the empty string."""
        expected = hashlib.sha256(b"").hexdigest()
        assert sha256_hex("") == expected

    def test_ph03_result_is_64_hex_chars(self):
        """PH-03: Output is always a 64-character lowercase hex string."""
        digest = sha256_hex("any string")
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)

    def test_ph04_unicode_encoded_as_utf8(self):
        """PH-04: Non-ASCII input is encoded as UTF-8 before hashing."""
        text = "héllo wörld"
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert sha256_hex(text) == expected

    def test_ph05_different_inputs_give_different_digests(self):
        """PH-05: Two distinct inputs produce distinct digests (collision sanity check)."""
        assert sha256_hex("foo") != sha256_hex("bar")

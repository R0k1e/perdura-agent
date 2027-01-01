"""Real raster bytes for tests that show an image.

`show()` decodes a raster before it publishes it, so a fixture that stands for
an image has to be one. These are built from the format's own structure rather
than with an imaging library, so a test of a registration path or of a sandbox
program can use them without importing one.
"""

from __future__ import annotations

import struct
import zlib


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def solid_png(red: int, green: int, blue: int, *, side: int = 2) -> bytes:
    """A `side` x `side` 8-bit RGB PNG of one colour."""
    row = b"\x00" + bytes((red, green, blue)) * side
    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(row * side))
        + _chunk(b"IEND", b"")
    )


def declared_png(width: int, height: int) -> bytes:
    """A PNG whose header declares `width` x `height` and holds a few rows.

    The decoder reads the declared size before any pixel, so this stands for
    an image of any size without the bytes of one.
    """
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 64))
        + _chunk(b"IEND", b"")
    )


TINY_PNG = solid_png(200, 30, 30)

__all__ = ["TINY_PNG", "declared_png", "solid_png"]

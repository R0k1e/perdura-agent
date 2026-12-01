"""Stable identity of the native Context SQLite persistence format."""

from __future__ import annotations

# SQLite application_id is a signed 32-bit integer field.  The value is the
# ASCII CTXD and is intentionally stable across future Context-format revisions.
PERSISTENCE_FORMAT_ID = 0x43545844

PERSISTENCE_FORMAT_REVISION = 1

__all__ = ["PERSISTENCE_FORMAT_ID", "PERSISTENCE_FORMAT_REVISION"]

"""Rows bound to one SQL statement, whatever their number."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from itertools import batched, chain


def bound_rows(
    connection: sqlite3.Connection,
    rows: Sequence[tuple[object, ...]],
    *,
    besides: int = 0,
) -> Iterator[tuple[str, tuple[object, ...], int]]:
    """Split equal-width rows into as few statements as bound values allow.

    Each part is the text after VALUES, its values and its number of rows.
    Values are bound, not inlined, so every value keeps its exact type; one
    statement binds at most the connection's variable limit, which only a
    batch far larger than any Command's reaches. `besides` is how many more
    values the statement binds.
    """

    if not rows:
        return
    limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - besides
    row = "(" + ", ".join("?" for _ in rows[0]) + ")"
    for part in batched(rows, max(1, limit // len(rows[0])), strict=False):
        yield ", ".join(row for _ in part), tuple(chain(*part)), len(part)


__all__ = ["bound_rows"]

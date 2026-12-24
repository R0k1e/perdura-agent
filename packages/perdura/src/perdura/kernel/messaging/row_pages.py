"""Go through a whole kind of rows without holding it."""

from collections.abc import Iterator

from perdura.kernel.messaging.rows import RowKind, RowPage, RowReader
from pydantic import BaseModel

_PAGE = 500


def each[RowT: BaseModel](rows: RowReader, kind: RowKind[RowT]) -> Iterator[RowT]:
    """Every row in the order it was first put, read page by page.

    For a report or an upgrade that reads a store on a connection of its own.
    Asked of a running Context it would hold up everything else.
    """

    after: int | None = None
    while page := rows.page(kind, RowPage(after=after, limit=_PAGE)):
        for number, row in page:
            after = number
            yield row


__all__ = ["each"]

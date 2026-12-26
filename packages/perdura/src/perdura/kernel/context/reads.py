"""How anything outside a Command reads a Context: by asking its rows.

A question is a plain function of the rows. It is answered from the store at one
committed position, on a thread, whether or not the Context has an owner. It
returns values and keeps nothing: a caller that needs a later answer asks again.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple, Protocol

from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import context_of
from perdura.kernel.messaging.rows import RowKind, RowPage, RowReader, RowStore
from perdura.primitive.identities import ContextId, LogPosition
from pydantic import BaseModel

# How many rows one page looks at when it leaves rows out.
_SCAN_PAGES = 8


class ContextRows(RowReader):
    """The rows of one Context at one committed position."""

    def __init__(self, store: RowStore, position: LogPosition) -> None:
        super().__init__(store)
        self.position = position
        self._context: ContextMetadata | None = None

    def seen_through(self, view: Callable[[RowStore], RowStore]) -> ContextRows:
        """The same position, as `view` shows its rows."""

        return ContextRows(view(self._store), self.position)

    @property
    def context(self) -> ContextMetadata:
        if self._context is None:
            self._context = context_of(self)
        return self._context


class ContextReads(Protocol):
    """Whoever can put a question to a Context."""

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Answer one question at one position. It opens no owner."""
        ...


class Page[RowT: BaseModel](NamedTuple):
    """Part of a long list, newest first.

    `before` continues it, and is None once nothing older is left. A page can
    hold fewer rows than asked for, even none, and still have a rest.
    """

    rows: tuple[RowT, ...]
    before: int | None


def newest_page[RowT: BaseModel](
    rows: RowReader,
    kind: RowKind[RowT],
    *,
    limit: int,
    before: int | None = None,
    lookup: tuple[str, str] | None = None,
    keep: Callable[[RowT], bool] | None = None,
) -> Page[RowT]:
    """The newest rows older than `before`, at most `limit` of them.

    `keep` leaves rows out. It bounds what one page reads, so a list that
    leaves most rows out still answers quickly.
    """

    if limit < 1:
        raise ValueError(f"A page holds at least one row; limit={limit}")
    found: list[RowT] = []
    for _ in range(1 if keep is None else _SCAN_PAGES):
        read = rows.page(
            kind,
            RowPage(lookup=lookup, before=before, limit=limit + 1, newest_first=True),
        )
        for number, row in read[:limit]:
            before = number
            if keep is None or keep(row):
                found.append(row)
                if len(found) == limit:
                    break
        if before is None or (len(read) <= limit and before == read[-1][0]):
            return Page(tuple(found), None)
        if len(found) == limit:
            break
    return Page(tuple(found), before)


__all__ = ["ContextReads", "ContextRows", "Page", "newest_page"]

"""A Context whose history a test states as values, held in rows and read there."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Self

from perdura.app.application_boundary import BoundaryCallContext
from perdura.infra.persistence.message_log.object_rows import (
    OBJECT_SCHEMA_SQL,
    SQLiteRows,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE, ContextTransaction
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import (
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.messaging.rows import RowPage, RowStore, StoredRow
from perdura.primitive.identities import ContextId, LogPosition
from pydantic import BaseModel


@dataclass
class CountedRows:
    """The rows of a store, counting each one a question reads."""

    store: RowStore
    read: int = 0

    def get(self, kind: str, key: str) -> StoredRow | None:
        self.read += 1
        return self.store.get(kind, key)

    def select(self, kind: str, page: RowPage) -> Iterator[StoredRow]:
        for row in self.store.select(kind, page):
            self.read += 1
            yield row

    def kinds(self) -> Iterable[str]:
        return self.store.kinds()

    def values(self, kind: str, lookup: str) -> Iterable[str]:
        return self.store.values(kind, lookup)

    def count(self, kind: str, lookup: tuple[str, str], after: int) -> int:
        return self.store.count(kind, lookup, after)

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterable[tuple[int, str]]:
        return self.store.keys(kind, lookup)

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        raise AssertionError("A question writes no row")

    def delete(self, kind: str, key: str) -> None:
        raise AssertionError("A question deletes no row")


def history_rows(state: ContextState) -> Iterator[BaseModel]:
    """The rows that hold what this history says, in the order it came to be."""

    record = state.record
    yield ContextMetadata.model_validate(
        {name: getattr(record, name) for name in ContextMetadata.model_fields}
    )
    communication = state.communication
    yield from communication.endpoints
    yield from communication.channels
    yield from communication.memberships
    yield from communication.messages
    yield from state.inbox.settled
    yield from state.inbox.entries
    yield from state.stored_configurations.records
    yield from state.code_runs.admissions
    yield from state.code_runs.turns
    yield from state.code_runs.records
    yield from state.code_runs.pending
    yield from state.code_runs.running
    yield from state.operations.operations
    yield from state.code_runs.settled
    if state.code_runs.namespace_view is not None:
        yield state.code_runs.namespace_view
    yield from state.archived_code_runs
    yield from state.work.items
    yield from state.delegations
    yield from state.events.subscriptions
    yield from state.schedules.schedules
    yield from state.resources.records
    for seq, version in enumerate(state.results.versions):
        yield StoredResultVersion(seq=seq, version=version)
    for seq, publication in enumerate(state.results.completions):
        yield StoredResultPublication(seq=seq, publication=publication)


def _message_number(rows: ContextRows, *, message_id: str) -> int:
    return rows.number(MESSAGE, message_id) or 0


class HeldRows:
    """One Context's rows in memory."""

    def __init__(self, rows: Iterable[BaseModel], position: LogPosition) -> None:
        self._connection = sqlite3.connect(":memory:", check_same_thread=False)
        self._connection.executescript(";\n".join(OBJECT_SCHEMA_SQL.values()))
        self.position = position
        self.rows_read = 0
        self.put(*rows)

    @classmethod
    def of(cls, state: ContextState) -> HeldRows:
        held = cls(history_rows(state), state.log_position)
        for cursor in state.communication.channel_read_cursors:
            through = str(cursor.through_message_id)
            number = held.ask(partial(_message_number, message_id=through))
            held.put(cursor.model_copy(update={"through_index": number}))
        held.rows_read = 0
        return held

    def _store(self) -> SQLiteRows:
        return SQLiteRows(self._connection, self.position)

    def put(self, *rows: BaseModel) -> None:
        ContextTransaction(self._store(), self.position).put(*rows)

    def ask[AnswerT](self, question: Callable[[ContextRows], AnswerT]) -> AnswerT:
        counted = CountedRows(self._store())
        answer = question(ContextRows(counted, self.position))
        self.rows_read += counted.read
        return answer


@dataclass
class _Held:
    held: Mapping[ContextId, HeldRows] = field(default_factory=dict)

    @classmethod
    def of(cls, *states: ContextState) -> Self:
        return cls({state.record.context_id: HeldRows.of(state) for state in states})

    @property
    def rows_read(self) -> int:
        return sum(rows.rows_read for rows in self.held.values())


class HeldContexts(_Held):
    """The Contexts of an Instance, asked as its diagnostics ask them."""

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.held)

    def require_available(self, context_id: ContextId) -> None:
        if context_id not in self.held:
            raise KeyError(context_id)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return self.held[context_id].ask(question)


class AskedContexts(_Held):
    """The same, for a use case that names its caller first."""

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        del call
        return self.held[context_id].ask(question)

    async def now(self, call: BoundaryCallContext, context_id: ContextId) -> ContextNow:
        return await self.read(call, context_id, context_now)


__all__ = ["AskedContexts", "CountedRows", "HeldContexts", "HeldRows", "history_rows"]

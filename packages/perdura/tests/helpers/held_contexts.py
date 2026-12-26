"""Contexts whose rows a test states, held in memory and asked as a Host asks them."""

import sqlite3
from collections.abc import Callable, Iterable

from perdura.infra.persistence.message_log.object_rows import (
    OBJECT_SCHEMA_SQL,
    SQLiteRows,
)
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.models import ContextMetadata, ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction
from perdura.primitive.identities import ContextId, LogPosition

_START = LogPosition(0)


class HeldContext:
    """One Context: who it is, what it declares, and the rows a test adds."""

    def __init__(self, record: ContextRecord) -> None:
        self.context_id = record.context_id
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        for statement in OBJECT_SCHEMA_SQL.values():
            connection.execute(statement)
        self._connection = connection
        self._store = SQLiteRows(connection, LogPosition(1))
        self.write(
            lambda tx: write_first_rows(
                tx,
                ContextMetadata.model_validate(
                    record.model_dump(mode="python", exclude={"declarations"})
                ),
                record.declarations,
            )
        )

    def write(self, change: Callable[[ContextTransaction], object]) -> None:
        """All of the change, or nothing when it is refused."""

        with self._connection:
            change(ContextTransaction(self._store, _START))

    def damage(self, kind: str, key: str) -> None:
        """Make one stored row unreadable."""

        with self._connection:
            changed = self._connection.execute(
                "UPDATE object SET body = ? WHERE kind = ? AND key = ?",
                (b"{}", kind, key),
            )
        assert changed.rowcount == 1

    def ask[AnswerT](
        self,
        question: Callable[[ContextRows], AnswerT],
        *,
        position: LogPosition = _START,
    ) -> AnswerT:
        return question(ContextRows(self._store, position))


class HeldContexts:
    """Several Contexts, and in `asked` whom each question went to."""

    def __init__(self, contexts: Iterable[HeldContext]) -> None:
        self._contexts = {item.context_id: item for item in contexts}
        self.asked: list[ContextId] = []

    def add(self, context: HeldContext) -> None:
        self._contexts[context.context_id] = context

    def at(self, context_id: ContextId) -> HeldContext:
        return self._contexts[context_id]

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        self.asked.append(context_id)
        return self.at(context_id).ask(question)

    async def now(self, context_id: ContextId) -> ContextNow:
        return self.now_at_once(context_id)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        return self.at(context_id).ask(context_now)


__all__ = ["HeldContext", "HeldContexts"]

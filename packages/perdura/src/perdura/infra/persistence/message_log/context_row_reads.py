"""Questions to a Context's stored rows, with or without its owner."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Lock

from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.operation import translate_sqlite_errors
from perdura.infra.persistence.message_log.schema import (
    readonly_uri,
    require_no_earlier_format,
)
from perdura.infra.persistence.message_log.snapshot_rows import SnapshotRows
from perdura.infra.persistence.message_log.stored_facts import StoredFacts
from perdura.infra.process.exhausted_resource import require_free_descriptors
from perdura.kernel.context.reads import ContextRows, StandingAnswers
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import StoreRefused
from perdura.kernel.messaging.rows import CONTEXT_ROW_KIND
from perdura.primitive.identities import ContextId, LogPosition

_OPEN_SNAPSHOT_SQL = (
    "SELECT (SELECT COALESCE(MAX(seq), 0) FROM message_log), "
    "number, key, body, checksum "
    "FROM object WHERE kind = ? LIMIT 2"
)


class ContextRowReader:
    """Answers questions on the last committed rows of one Context's store.

    Its connections only read. They wait for no writer, see every commit whose
    submitter was answered, and never see half of one. Opening a store costs
    more than most questions, so a connection stays open for the next one until
    `close`: as many as there were questions at the same time. Each serves one
    question at a time and holds no snapshot between two.
    """

    def __init__(
        self,
        path: Path,
        context_id: ContextId,
        *,
        definitions: EffectiveMessageDefinitionRegistry | None = None,
        owner_database: Path | None = None,
    ) -> None:
        """With `definitions` a question may ask the log beside the rows."""

        self._path = path
        self._context_id = context_id
        self._definitions = definitions
        self._database = path if owner_database is None else owner_database
        self._lock = Lock()
        self._idle: list[sqlite3.Connection] = []
        self._closed = False

    def read[AnswerT](
        self,
        question: Callable[[ContextRows], AnswerT],
        answers: StandingAnswers | None = None,
    ) -> AnswerT:
        """Answer from the rows, and from `answers` if they are of the same position."""

        with translate_sqlite_errors(location="read_context_rows", path=self._path):
            connection = self._take()
            try:
                answer = question(self._snapshot(connection, answers))
                connection.rollback()
            except sqlite3.OperationalError:
                # Says why nothing can be asked of it: its tables are older ones.
                with closing(connection):
                    require_no_earlier_format(connection, path=self._path)
                raise
            except BaseException:
                connection.close()
                raise
            self._keep(connection)
            return answer

    @property
    def is_open(self) -> bool:
        """Whether a connection waits here for the next question."""

        return bool(self._idle)

    def close(self) -> None:
        """Keep no connection from here on; a question still in one closes it."""

        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()

    def _take(self) -> sqlite3.Connection:
        with self._lock:
            if self._idle:
                return self._idle.pop()
        require_free_descriptors()
        return sqlite3.connect(
            readonly_uri(self._path), uri=True, check_same_thread=False
        )

    def _keep(self, connection: sqlite3.Connection) -> None:
        with self._lock:
            if not self._closed:
                self._idle.append(connection)
                return
        connection.close()

    def _snapshot(
        self, connection: sqlite3.Connection, answers: StandingAnswers | None
    ) -> ContextRows:
        connection.execute("BEGIN")
        owners = connection.execute(_OPEN_SNAPSHOT_SQL, (CONTEXT_ROW_KIND,)).fetchall()
        if len(owners) > 1:
            raise ValueError("A store belongs to more than one Context")
        owner = LogOwnerId(str(owners[0][2])) if owners else None
        if owner != LogOwnerId(str(self._context_id)):
            raise StoreRefused(
                path=self._path,
                scope=MessageScope.CONTEXT,
                reason=(
                    "the store holds no rows of this Context; "
                    f"requested={self._context_id!r} stored={owner!r}"
                ),
            )
        high_water, number, key, body, checksum = owners[0]
        position = LogPosition(int(high_water))
        rows = SnapshotRows(
            connection,
            position,
            owner_database=self._database,
            context_row=(number, key, body, checksum),
        )
        return ContextRows(
            rows,
            position,
            answers=answers,
            read_ahead=rows.read_ahead,
            facts=None
            if self._definitions is None
            else StoredFacts(
                connection,
                path=self._path,
                definitions=self._definitions,
                scope=MessageScope.CONTEXT,
                owner_database=self._database,
            ),
        )


def read_context_rows[AnswerT](
    path: Path,
    context_id: ContextId,
    question: Callable[[ContextRows], AnswerT],
    *,
    definitions: EffectiveMessageDefinitionRegistry | None = None,
    owner_database: Path | None = None,
    answers: StandingAnswers | None = None,
) -> AnswerT:
    """Answer one question on a store that is closed again after it.

    For a scratch copy, `owner_database` names the store it was made of.
    """

    with closing(
        ContextRowReader(
            path, context_id, definitions=definitions, owner_database=owner_database
        )
    ) as reader:
        return reader.read(question, answers)


__all__ = ["ContextRowReader", "read_context_rows"]

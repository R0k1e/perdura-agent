"""Questions to a Context's stored rows, with or without its owner."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.current_state_record import HIGH_WATER_QUERY
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.operation import translate_sqlite_errors
from perdura.infra.persistence.message_log.schema import readonly_uri, row_owner_on
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.message_log import ActorCurrentStateInvalid
from perdura.primitive.identities import ContextId, LogPosition


def read_context_rows[AnswerT](
    path: Path,
    context_id: ContextId,
    question: Callable[[ContextRows], AnswerT],
    *,
    owner_database: Path | None = None,
) -> AnswerT:
    """Answer one question on the last committed rows of one Context's store.

    The connection is its own and only reads. It waits for no writer, sees every
    commit whose submitter was answered, and never sees half of one. For a
    scratch copy, `owner_database` names the store it was made of.
    """

    with translate_sqlite_errors(location="read_context_rows", path=path):
        connection = sqlite3.connect(readonly_uri(path), uri=True)
        try:
            connection.execute("BEGIN")
            owner = row_owner_on(connection)
            if owner != ActorStateOwnerId(str(context_id)):
                raise ActorCurrentStateInvalid(
                    path=path,
                    scope=MessageScope.CONTEXT,
                    reason=(
                        "the store holds no rows of this Context; "
                        f"requested={context_id!r} stored={owner!r}"
                    ),
                )
            (high_water,) = connection.execute(HIGH_WATER_QUERY).fetchone()
            position = LogPosition(int(high_water))
            rows = SQLiteRows(connection, position, owner_database=owner_database)
            return question(ContextRows(rows, position))
        finally:
            connection.close()


__all__ = ["read_context_rows"]

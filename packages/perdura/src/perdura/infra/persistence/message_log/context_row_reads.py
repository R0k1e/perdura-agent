"""Questions to a Context's stored rows, with or without its owner."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.object_rows import (
    SQLiteRows,
    read_stored_row,
)
from perdura.infra.persistence.message_log.operation import translate_sqlite_errors
from perdura.infra.persistence.message_log.schema import (
    readonly_uri,
    require_no_earlier_format,
)
from perdura.infra.process.exhausted_resource import require_free_descriptors
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import StoreRefused
from perdura.kernel.messaging.rows import CONTEXT_ROW_KIND
from perdura.primitive.identities import ContextId, LogPosition

_OPEN_SNAPSHOT_SQL = (
    "SELECT (SELECT COALESCE(MAX(seq), 0) FROM message_log), "
    "number, key, body, checksum "
    "FROM object WHERE kind = ? LIMIT 2"
)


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

    require_free_descriptors()
    database = path if owner_database is None else owner_database
    with translate_sqlite_errors(location="read_context_rows", path=path):
        connection = sqlite3.connect(readonly_uri(path), uri=True)
        try:
            connection.execute("BEGIN")
            owners = connection.execute(
                _OPEN_SNAPSHOT_SQL, (CONTEXT_ROW_KIND,)
            ).fetchall()
            if len(owners) > 1:
                raise ValueError("A store belongs to more than one Context")
            owner = LogOwnerId(str(owners[0][2])) if owners else None
            if owner != LogOwnerId(str(context_id)):
                raise StoreRefused(
                    path=path,
                    scope=MessageScope.CONTEXT,
                    reason=(
                        "the store holds no rows of this Context; "
                        f"requested={context_id!r} stored={owner!r}"
                    ),
                )
            high_water, number, key, body, checksum = owners[0]
            position = LogPosition(int(high_water))
            context_row = read_stored_row(
                number, CONTEXT_ROW_KIND, key, body, checksum, database
            )
            rows = SQLiteRows(
                connection,
                position,
                owner_database=database,
                context_row=context_row,
            )
            return question(ContextRows(rows, position))
        except sqlite3.OperationalError:
            # Says why nothing can be asked of it: its tables are older ones.
            require_no_earlier_format(connection, path=path)
            raise
        finally:
            connection.close()


__all__ = ["read_context_rows"]

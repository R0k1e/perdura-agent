"""Read-only diagnostics access to current-generation Context MessageLogs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.infra.persistence.message_log.codec import (
    decode_history_record,
    stored_row,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.recorded_posts import with_recorded_post
from perdura.infra.persistence.message_log.schema import (
    HIGH_WATER_QUERY,
    readonly_uri,
    validate_existing_store,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import context_of
from perdura.kernel.messaging.log_owner import (
    LogOwnerId,
)
from perdura.primitive.identities import LogPosition, MessageId
from pydantic import JsonValue

type DiagnosticsMessageRecord = MessageHistoryRecord


class SqliteDiagnosticsMessageLogReader:
    """Read one exact MessageLog through a coherent read-only snapshot."""

    def __init__(self, path: Path) -> None:
        self._path = path.resolve(strict=False)

    @property
    def path(self) -> Path:
        return self._path

    def read[AnswerT](self, question: Callable[[ContextRows], AnswerT]) -> AnswerT:
        """Put one question to a stored Context, whether or not a Host runs it."""

        validate_existing_store(self._path)
        with closing(sqlite3.connect(readonly_uri(self._path), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            position = LogPosition(connection.execute(HIGH_WATER_QUERY).fetchone()[0])
            return question(ContextRows(SQLiteRows(connection, position), position))

    def read_beside_messages[AnswerT](
        self,
        named: Callable[[ContextRows], Sequence[MessageId]],
        question: Callable[
            [ContextRows, dict[MessageId, DiagnosticsMessageRecord]], AnswerT
        ],
    ) -> AnswerT:
        """Put a question that also needs logged Messages, all at one position."""

        validate_existing_store(self._path)
        with closing(sqlite3.connect(readonly_uri(self._path), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            position = LogPosition(connection.execute(HIGH_WATER_QUERY).fetchone()[0])
            rows = ContextRows(SQLiteRows(connection, position), position)
            owner = LogOwnerId(str(context_of(rows).context_id))
            return question(rows, self._records_on(connection, named(rows), owner))

    def _records_on(
        self,
        connection: sqlite3.Connection,
        message_ids: Sequence[MessageId],
        owner: LogOwnerId,
    ) -> dict[MessageId, DiagnosticsMessageRecord]:
        found: dict[MessageId, DiagnosticsMessageRecord] = {}
        for row in connection.execute(
            "SELECT * FROM message_log WHERE message_id IN "
            "(SELECT value FROM json_each(?))",
            (json.dumps(list(message_ids)),),
        ):
            record = decode_history_record(
                stored_row(row, path=self._path, scope=MessageScope.CONTEXT),
                scope=MessageScope.CONTEXT,
                owner_id=owner,
            )
            found[record.message_id] = record
        return found

    def iter_records(
        self, *, through: LogPosition | None = None, owner_id: str | None = None
    ) -> Iterator[DiagnosticsMessageRecord]:
        """Decode one committed row at a time under an ordinary read transaction."""

        validate_existing_store(self._path)
        with closing(sqlite3.connect(readonly_uri(self._path), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            high_water = LogPosition(connection.execute(HIGH_WATER_QUERY).fetchone()[0])
            rows = ContextRows(SQLiteRows(connection, high_water), high_water)
            actual_owner = LogOwnerId(str(context_of(rows).context_id))
            if owner_id is not None and str(actual_owner) != owner_id:
                raise ValueError("Diagnostics history owner changed")
            if through is not None and high_water < through:
                raise ValueError("Diagnostics captured history is unavailable")
            position = high_water if through is None else through
            for row in connection.execute(
                "SELECT * FROM message_log WHERE seq <= ? ORDER BY seq", (position,)
            ):
                yield with_recorded_post(
                    rows,
                    decode_history_record(
                        stored_row(row, path=self._path, scope=MessageScope.CONTEXT),
                        scope=MessageScope.CONTEXT,
                        owner_id=actual_owner,
                    ),
                )


def iter_context_roots(store_root: Path) -> Iterator[Path]:
    """Yield only directories that own a current Context MessageLog path."""

    contexts = store_root / "contexts"
    if contexts.is_symlink() or not contexts.is_dir():
        return
    for candidate in sorted(contexts.iterdir(), key=lambda path: path.name):
        if (
            not candidate.is_symlink()
            and candidate.is_dir()
            and (candidate / "domain.db").is_file()
        ):
            yield candidate


def run_ids(records: tuple[DiagnosticsMessageRecord, ...]) -> tuple[str, ...]:
    found: set[str] = set()
    for record in records:
        _collect_ids(_said_by(record), "run_id", found)
    return tuple(sorted(found))


def inference_ids(records: tuple[DiagnosticsMessageRecord, ...]) -> tuple[str, ...]:
    """The native Inference identities the records name."""

    found: set[str] = set()
    for record in records:
        said = _said_by(record)
        _collect_ids(said, "inference_id", found)
        # An admission and submitted code name their Inference by its origin.
        for origin in ("origin", "inference_origin"):
            _collect_origins(said, origin, found)
    return tuple(sorted(found))


def code_run_ids(record: DiagnosticsMessageRecord) -> frozenset[str]:
    found: set[str] = set()
    _collect_ids(_said_by(record), "code_run_id", found)
    return frozenset(found)


def _said_by(record: DiagnosticsMessageRecord) -> JsonValue:
    """The record's own fields and those of the Message it names."""

    return [record.data, None if record.posted is None else record.posted.message]


def _collect_origins(value: JsonValue, key: str, found: set[str]) -> None:
    if isinstance(value, dict):
        origin = value.get(key)
        if isinstance(origin, dict) and isinstance(
            identity := origin.get("operation_id"), str
        ):
            found.add(identity)
        for item in value.values():
            _collect_origins(item, key, found)
    elif isinstance(value, list):
        for item in value:
            _collect_origins(item, key, found)


def _collect_ids(value: JsonValue, key: str, found: set[str]) -> None:
    if isinstance(value, dict):
        candidate = value.get(key)
        if isinstance(candidate, str):
            found.add(candidate)
        for item in value.values():
            _collect_ids(item, key, found)
        return
    if isinstance(value, list):
        for item in value:
            _collect_ids(item, key, found)


__all__ = [
    "DiagnosticsMessageRecord",
    "SqliteDiagnosticsMessageLogReader",
    "code_run_ids",
    "inference_ids",
    "iter_context_roots",
    "run_ids",
]

"""Read-only diagnostics access to current-generation Context MessageLogs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.infra.persistence.message_log.codec import (
    decode_history_record,
    stored_row,
)
from perdura.infra.persistence.message_log.current_state_record import (
    CURRENT_STATE_ROOT_QUERY,
    HIGH_WATER_QUERY,
    read_current_state_on,
)
from perdura.infra.persistence.message_log.schema import (
    readonly_uri,
    validate_existing_store,
)
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
)
from perdura.primitive.identities import LogPosition, MessageId
from pydantic import BaseModel, ConfigDict, JsonValue

type DiagnosticsMessageRecord = MessageHistoryRecord


class DiagnosticsContextSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    state: ContextState
    records: tuple[DiagnosticsMessageRecord, ...]


class SqliteDiagnosticsMessageLogReader:
    """Read one exact MessageLog through a coherent read-only snapshot."""

    def __init__(self, path: Path) -> None:
        self._path = path.resolve(strict=False)

    @property
    def path(self) -> Path:
        return self._path

    def read_snapshot(self) -> DiagnosticsContextSnapshot:
        state = self.read_state()
        return DiagnosticsContextSnapshot(
            state=state,
            records=tuple(
                self.iter_records(
                    through=state.log_position, owner_id=str(state.record.context_id)
                )
            ),
        )

    def read_state(self) -> ContextState:
        validate_existing_store(self._path)
        with closing(sqlite3.connect(readonly_uri(self._path), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            identity = connection.execute(CURRENT_STATE_ROOT_QUERY).fetchone()
            if identity is None:
                raise ValueError(
                    f"Diagnostics current-state root is absent: {self._path}"
                )
            scope = MessageScope(identity[0])
            if scope is not MessageScope.CONTEXT:
                raise ValueError("Diagnostics requires a native Context store")
            materialization = read_current_state_on(
                connection, path=self._path, scope=scope
            )
            state = assemble_context_state(materialization)
        return state

    def read_records(
        self, message_ids: Sequence[MessageId]
    ) -> dict[MessageId, DiagnosticsMessageRecord]:
        """The committed Messages with these ids, those the log holds."""

        validate_existing_store(self._path)
        found: dict[MessageId, DiagnosticsMessageRecord] = {}
        with closing(sqlite3.connect(readonly_uri(self._path), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            identity = connection.execute(CURRENT_STATE_ROOT_QUERY).fetchone()
            if (
                identity is None
                or MessageScope(identity[0]) is not MessageScope.CONTEXT
            ):
                raise ValueError("Diagnostics requires a native Context store")
            owner = ActorStateOwnerId(identity[1])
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
            identity = connection.execute(CURRENT_STATE_ROOT_QUERY).fetchone()
            if (
                identity is None
                or MessageScope(identity[0]) is not MessageScope.CONTEXT
            ):
                raise ValueError("Diagnostics requires a native Context store")
            actual_owner = ActorStateOwnerId(identity[1])
            if owner_id is not None and str(actual_owner) != owner_id:
                raise ValueError("Diagnostics history owner changed")
            high_water = connection.execute(HIGH_WATER_QUERY).fetchone()
            if high_water is None or (through is not None and high_water[0] < through):
                raise ValueError("Diagnostics captured history is unavailable")
            position = high_water[0] if through is None else through
            for row in connection.execute(
                "SELECT * FROM message_log WHERE seq <= ? ORDER BY seq", (position,)
            ):
                yield decode_history_record(
                    stored_row(row, path=self._path, scope=MessageScope.CONTEXT),
                    scope=MessageScope.CONTEXT,
                    owner_id=actual_owner,
                )

    def read_all(self) -> tuple[DiagnosticsMessageRecord, ...]:
        return self.read_snapshot().records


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
        _collect_ids(record.data, "run_id", found)
    return tuple(sorted(found))


def inference_ids(records: tuple[DiagnosticsMessageRecord, ...]) -> tuple[str, ...]:
    """The native Inference identities the records name."""

    found: set[str] = set()
    for record in records:
        _collect_ids(record.data, "inference_id", found)
    return tuple(sorted(found))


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


def render_jsonl(records: tuple[DiagnosticsMessageRecord, ...]) -> str:
    return "".join(
        json.dumps(record.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        + "\n"
        for record in records
    )


__all__ = [
    "DiagnosticsMessageRecord",
    "SqliteDiagnosticsMessageLogReader",
    "inference_ids",
    "iter_context_roots",
    "render_jsonl",
    "run_ids",
]

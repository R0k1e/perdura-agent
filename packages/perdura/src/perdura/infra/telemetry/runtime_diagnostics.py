"""SQLite boundary for bounded typed runtime diagnostics."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from threading import Lock
from typing import Protocol
from uuid import uuid4

from loguru import logger
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId

# The diagnostics store owns its own Instance-root file. `traces.db` is the file
# an earlier release shared between spans and diagnostics; a current Host never
# opens or writes it, and the storage gate still admits it where it exists.
RUNTIME_DIAGNOSTIC_DATABASE_NAME = "runtime-diagnostics.db"
LEGACY_TRACE_DATABASE_NAME = "traces.db"


def resolve_runtime_diagnostic_database_path(instance_dir: Path) -> Path:
    """Return the Instance-owned diagnostics database location.

    Observation databases live as direct children of the Instance root: the
    storage generation gate admits them only at that depth.
    """
    return instance_dir / RUNTIME_DIAGNOSTIC_DATABASE_NAME


# The recency indexes carry the listing order in full, so pruning the oldest
# records and reading one Run or Step newest-first each walk an index instead
# of sorting the table; they replace the two indexes this schema drops.
RUNTIME_DIAGNOSTIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_diagnostics (
    diagnostic_id TEXT PRIMARY KEY,
    severity      TEXT NOT NULL,
    code          TEXT NOT NULL,
    occurred_at   REAL NOT NULL,
    summary       TEXT NOT NULL,
    context_id   TEXT,
    run_id       TEXT,
    step_id       TEXT,
    operation_id  TEXT,
    trace_id      TEXT,
    inserted_at   REAL NOT NULL,
    attempt       INTEGER,
    provider      TEXT,
    delay_ms      REAL,
    provider_category TEXT,
    provider_code     TEXT,
    cause_type        TEXT,
    host_runtime_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_runtime_diagnostics_recency
    ON runtime_diagnostics (occurred_at, diagnostic_id);
CREATE INDEX IF NOT EXISTS idx_runtime_diagnostics_run_recency
    ON runtime_diagnostics (context_id, run_id, occurred_at, diagnostic_id);
CREATE INDEX IF NOT EXISTS idx_runtime_diagnostics_operation_recency
    ON runtime_diagnostics (context_id, operation_id, occurred_at, diagnostic_id);
CREATE INDEX IF NOT EXISTS idx_runtime_diagnostics_step_recency
    ON runtime_diagnostics (context_id, step_id, occurred_at, diagnostic_id);
CREATE INDEX IF NOT EXISTS idx_runtime_diagnostics_context_recency
    ON runtime_diagnostics (context_id, occurred_at, diagnostic_id);
"""

_INSERT_SQL = """
INSERT INTO runtime_diagnostics (
    diagnostic_id, severity, code, occurred_at, summary, run_id,
    step_id, operation_id, trace_id, inserted_at, attempt, provider, delay_ms,
    provider_category, provider_code, cause_type, context_id, host_runtime_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# The table as this store writes it, and the one earlier shape it still opens:
# the same columns before a record named the Host run that stored it. A
# writer adds that column in place and keeps every record; a reader reads the
# earlier records as stored by no known Host run.
_COLUMNS = (
    "diagnostic_id",
    "severity",
    "code",
    "occurred_at",
    "summary",
    "context_id",
    "run_id",
    "step_id",
    "operation_id",
    "trace_id",
    "inserted_at",
    "attempt",
    "provider",
    "delay_ms",
    "provider_category",
    "provider_code",
    "cause_type",
    "host_runtime_id",
)
_COLUMNS_BEFORE_HOST_RUN = _COLUMNS[:-1]
_ADD_HOST_RUN_SQL = "ALTER TABLE runtime_diagnostics ADD COLUMN host_runtime_id TEXT"
_HOST_RUN_COLUMN = "host_runtime_id"
_NO_HOST_RUN_COLUMN = "NULL AS host_runtime_id"

_SELECT_COLUMNS_SQL = """
SELECT diagnostic_id, severity, code, occurred_at, summary, run_id,
       step_id, operation_id, trace_id, attempt, provider, delay_ms,
       provider_category, provider_code, cause_type, context_id, {host}
FROM runtime_diagnostics
"""
_SELECT_ORDER_SQL = "ORDER BY occurred_at DESC, diagnostic_id DESC LIMIT ?"
# One static statement per filter shape, so each reads through the index whose
# leading column is its filter and whose order is the listing's order.
# Each named Run's newest records, ranked newest-first within the Run so one
# statement answers what separate per-Run reads would.
_SELECT_EXECUTIONS_SQL = """
SELECT diagnostic_id, severity, code, occurred_at, summary, run_id,
       step_id, operation_id, trace_id, attempt, provider, delay_ms,
       provider_category, provider_code, cause_type, context_id, {host}
FROM (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY {identity}
        ORDER BY occurred_at DESC, diagnostic_id DESC
    ) AS run_rank
    FROM runtime_diagnostics
    WHERE context_id = ? AND {identity} IN (SELECT value FROM json_each(?))
)
WHERE run_rank <= ?
ORDER BY occurred_at DESC, diagnostic_id DESC
"""

_COUNT_SQL = "SELECT COUNT(*) FROM runtime_diagnostics"
# Deletes the oldest records beyond the retention bound, walking the recency
# index from its old end, so pruning costs the records it removes.
_PRUNE_OLDEST_SQL = """
DELETE FROM runtime_diagnostics
WHERE diagnostic_id IN (
    SELECT diagnostic_id
    FROM runtime_diagnostics
    ORDER BY occurred_at ASC, diagnostic_id ASC
    LIMIT ?
)
"""


class RuntimeDiagnosticSink(Protocol):
    """Transparent sink for one already-decided runtime observation."""

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class RuntimeDiagnosticReads(Protocol):
    """The recorded diagnostics of one owner, newest first."""

    @property
    def host_runtime_id(self) -> str | None:
        """The Host run that records here now."""
        ...

    def list_records(
        self,
        *,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        operation_id: OperationId | None = None,
        limit: int = 500,
    ) -> tuple[RuntimeDiagnosticRecord, ...]: ...


class BindableRuntimeDiagnosticSink(RuntimeDiagnosticSink):
    """Buffer startup diagnostics until instance config resolves the real store.

    Listeners hear each diagnostic once the store holds it; reads answer
    nothing until a store that can be read is bound.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._target: RuntimeDiagnosticSink | None = None
        self._reads: RuntimeDiagnosticReads | None = None
        self._pending: tuple[RuntimeDiagnosticDraft, ...] = ()
        self._listeners: tuple[Callable[[RuntimeDiagnosticDraft], None], ...] = ()

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        with self._lock:
            target = self._target
            if target is None:
                self._pending = (*self._pending, diagnostic)
                return
            listeners = self._listeners
        target.publish(diagnostic)
        for listener in listeners:
            listener(diagnostic)

    def listen(self, listener: Callable[[RuntimeDiagnosticDraft], None]) -> None:
        """Hear every diagnostic published after the store is bound."""

        with self._lock:
            self._listeners = (*self._listeners, listener)

    def bind(
        self,
        target: RuntimeDiagnosticSink,
        *,
        reads: RuntimeDiagnosticReads | None = None,
    ) -> None:
        with self._lock:
            if self._target is not None:
                raise ValueError(
                    "BindableRuntimeDiagnosticSink.bind: target is already bound"
                )
            pending = self._pending
            self._pending = ()
            self._target = target
            self._reads = reads
        for diagnostic in pending:
            target.publish(diagnostic)

    def latest_inference_record(
        self, context_id: ContextId, run_id: RunId
    ) -> RuntimeDiagnosticRecord | None:
        """The newest diagnostic this Host run recorded for one Inference, if any.

        A request an earlier Host run was making ended with that Host.
        """

        reads = self._reads
        if reads is None:
            return None
        records = reads.list_records(context_id=context_id, run_id=run_id, limit=1)
        if not records or records[0].host_runtime_id != reads.host_runtime_id:
            return None
        return records[0]

    def latest_native_inference_record(
        self, context_id: ContextId, inference_id: OperationId
    ) -> RuntimeDiagnosticRecord | None:
        """Read the exact native Inference diagnostic of the current Host."""
        reads = self._reads
        if reads is None:
            return None
        records = reads.list_records(
            context_id=context_id, operation_id=inference_id, limit=1
        )
        if not records or records[0].host_runtime_id != reads.host_runtime_id:
            return None
        return records[0]


class SQLiteRuntimeDiagnosticStore(RuntimeDiagnosticSink):
    """Persist diagnostics through one connection that runtime threads share.

    The connection is opened on first use and every use of it holds the
    store's lock. The table is observation-only state in its own database, so it
    uses WAL and synchronous=NORMAL durability: a crash
    of the process keeps every committed record, and a power loss may drop the
    last ones.

    The database lives in a directory its owner keeps, a Host's Instance root.
    The store never creates that directory: a first use after the root was
    removed fails as an observation instead of bringing the root back.

    A Host's store stamps each record it writes with `host_runtime_id`, the
    Host run's own identity, so a reader can tell which Host run recorded it.
    """

    def __init__(
        self,
        db_path: Path,
        *,
        retention_max_records: int,
        read_only: bool = False,
        storage_guard: Callable[[], None] | None = None,
        host_runtime_id: str | None = None,
    ) -> None:
        if retention_max_records < 1:
            raise ValueError(
                "SQLiteRuntimeDiagnosticStore: retention_max_records must be >= 1; "
                f"actual={retention_max_records!r} db_path={db_path!s}"
            )
        self._db_path = db_path
        self.host_runtime_id = host_runtime_id
        self._host_column = _HOST_RUN_COLUMN
        self._storage_guard = storage_guard
        self._read_only = read_only
        self._retention_max_records = retention_max_records
        self._lock = Lock()
        self._connection: sqlite3.Connection | None = None
        self._closed = False
        self._has_table = True
        # How many records the table holds, counted once per opened connection
        # and then kept by the store itself, so a publish knows whether it
        # overflowed retention without counting the table.
        self._retained_records = 0

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        """Best-effort observation boundary; storage failure never changes runtime."""

        try:
            with self._lock:
                connection = self._open_connection()
                retained_records = self._retained_records + 1
                overflow = retained_records - self._retention_max_records
                with connection:
                    connection.execute(
                        _INSERT_SQL,
                        (
                            uuid4().hex,
                            diagnostic.severity.value,
                            diagnostic.code.value,
                            diagnostic.occurred_at,
                            diagnostic.summary,
                            None
                            if diagnostic.run_id is None
                            else str(diagnostic.run_id),
                            None
                            if diagnostic.step_id is None
                            else str(diagnostic.step_id),
                            None
                            if diagnostic.operation_id is None
                            else str(diagnostic.operation_id),
                            diagnostic.trace_id,
                            diagnostic.occurred_at,
                            diagnostic.attempt,
                            diagnostic.provider,
                            diagnostic.delay_ms,
                            diagnostic.provider_category,
                            diagnostic.provider_code,
                            diagnostic.cause_type,
                            None
                            if diagnostic.context_id is None
                            else str(diagnostic.context_id),
                            self.host_runtime_id,
                        ),
                    )
                    if overflow > 0:
                        connection.execute(_PRUNE_OLDEST_SQL, (overflow,))
                self._retained_records = retained_records - max(overflow, 0)
        except Exception as error:
            logger.error(
                "Runtime diagnostic persistence failed | location={} reason={} "
                "context=code:{} run_id:{} step_id:{}",
                "SQLiteRuntimeDiagnosticStore.publish",
                f"{type(error).__name__}: {error}",
                diagnostic.code.value,
                diagnostic.run_id,
                diagnostic.step_id,
            )

    def list_records(
        self,
        *,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        operation_id: OperationId | None = None,
        limit: int = 500,
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        if limit < 1:
            raise ValueError(
                "SQLiteRuntimeDiagnosticStore.list_records: limit must be >= 1; "
                f"actual={limit!r} db_path={self._db_path!s}"
            )
        if context_id is None and (
            run_id is not None or step_id is not None or operation_id is not None
        ):
            raise ValueError(
                "Run, Step and Operation diagnostic filters require their Context"
            )
        filters: list[str] = []
        values: list[str | int] = []
        for name, value in (
            ("context_id", context_id),
            ("run_id", run_id),
            ("step_id", step_id),
            ("operation_id", operation_id),
        ):
            if value is not None:
                filters.append(f"{name} = ?")
                values.append(str(value))
        where = "" if not filters else " WHERE " + " AND ".join(filters)
        parameters = (*values, limit)
        with self._lock:
            connection = self._open_connection()
            if not self._has_table:
                return ()
            # The opened table decides how the Host run column reads.
            sql = (
                _SELECT_COLUMNS_SQL.format(host=self._host_column)
                + where
                + " "
                + _SELECT_ORDER_SQL
            )
            rows = connection.execute(sql, parameters).fetchall()
        return tuple(_record(row) for row in rows)

    def list_run_records(
        self,
        context_id: ContextId,
        run_ids: tuple[RunId, ...],
        *,
        limit: int = 500,
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]:
        """Each Run's newest `limit` records, as `list_records` gives one Run."""

        if limit < 1:
            raise ValueError(
                "SQLiteRuntimeDiagnosticStore.list_run_records: limit must be "
                f">= 1; actual={limit!r} db_path={self._db_path!s}"
            )
        with self._lock:
            connection = self._open_connection()
            if not self._has_table:
                return {}
            rows = connection.execute(
                _SELECT_EXECUTIONS_SQL.format(
                    host=self._host_column, identity="run_id"
                ),
                (
                    str(context_id),
                    json.dumps([str(run_id) for run_id in run_ids]),
                    limit,
                ),
            ).fetchall()
        grouped: dict[RunId, list[RuntimeDiagnosticRecord]] = {}
        for row in rows:
            record = _record(row)
            if record.run_id is not None:
                grouped.setdefault(record.run_id, []).append(record)
        return {run_id: tuple(records) for run_id, records in grouped.items()}

    def list_operation_records(
        self,
        context_id: ContextId,
        operation_ids: tuple[OperationId, ...],
        *,
        limit: int = 500,
    ) -> Mapping[OperationId, tuple[RuntimeDiagnosticRecord, ...]]:
        """Each exact Operation's newest diagnostics in one bounded read."""
        if limit < 1:
            raise ValueError("Operation diagnostic limit must be positive")
        with self._lock:
            connection = self._open_connection()
            if not self._has_table:
                return {}
            rows = connection.execute(
                _SELECT_EXECUTIONS_SQL.format(
                    host=self._host_column, identity="operation_id"
                ),
                (
                    str(context_id),
                    json.dumps([str(identity) for identity in operation_ids]),
                    limit,
                ),
            ).fetchall()
        grouped: dict[OperationId, list[RuntimeDiagnosticRecord]] = {}
        for row in rows:
            record = _record(row)
            if record.operation_id is not None:
                grouped.setdefault(record.operation_id, []).append(record)
        return {identity: tuple(records) for identity, records in grouped.items()}

    def close(self) -> None:
        """Release the connection; the store accepts no further use."""

        with self._lock:
            self._closed = True
            connection = self._connection
            self._connection = None
            if connection is not None:
                connection.close()

    def _open_connection(self) -> sqlite3.Connection:
        """The store's one connection, opened and brought to the current shape once."""

        if self._closed:
            raise ValueError(
                "SQLiteRuntimeDiagnosticStore: the store is closed; "
                f"db_path={self._db_path!s}"
            )
        connection = self._connection
        if connection is not None:
            return connection
        if self._storage_guard is not None:
            self._storage_guard()
        opened = (
            sqlite3.connect(
                readonly_uri(self._db_path),
                uri=True,
                timeout=1.0,
                check_same_thread=False,
            )
            if self._read_only
            else sqlite3.connect(self._db_path, timeout=1.0, check_same_thread=False)
        )
        try:
            existing = tuple(
                str(row[1])
                for row in opened.execute("PRAGMA table_info(runtime_diagnostics)")
            )
            if existing and existing not in (_COLUMNS, _COLUMNS_BEFORE_HOST_RUN):
                raise ValueError("Runtime diagnostic store has an unsupported schema")
            host_column = _HOST_RUN_COLUMN
            if self._read_only:
                opened.execute("PRAGMA query_only=ON")
                has_table = bool(existing)
                if existing == _COLUMNS_BEFORE_HOST_RUN:
                    host_column = _NO_HOST_RUN_COLUMN
            else:
                opened.execute("PRAGMA journal_mode=WAL")
                opened.execute("PRAGMA synchronous=NORMAL")
                with opened:
                    if existing == _COLUMNS_BEFORE_HOST_RUN:
                        opened.execute(_ADD_HOST_RUN_SQL)
                with opened:
                    opened.executescript(RUNTIME_DIAGNOSTIC_SCHEMA)
                has_table = True
            retained_records = (
                int(opened.execute(_COUNT_SQL).fetchone()[0]) if has_table else 0
            )
        except BaseException:
            opened.close()
            raise
        self._retained_records = retained_records
        self._has_table = has_table
        self._host_column = host_column
        self._connection = opened
        return opened


def _record(row: tuple[object, ...]) -> RuntimeDiagnosticRecord:
    return RuntimeDiagnosticRecord(
        diagnostic_id=str(row[0]),
        context_id=None if row[15] is None else ContextId(str(row[15])),
        severity=RuntimeDiagnosticSeverity(str(row[1])),
        code=RuntimeDiagnosticCode(str(row[2])),
        occurred_at=float(str(row[3])),
        summary=str(row[4]),
        run_id=None if row[5] is None else RunId(str(row[5])),
        step_id=None if row[6] is None else StepId(str(row[6])),
        operation_id=None if row[7] is None else OperationId(str(row[7])),
        trace_id=None if row[8] is None else str(row[8]),
        attempt=None if row[9] is None else int(str(row[9])),
        provider=None if row[10] is None else str(row[10]),
        delay_ms=None if row[11] is None else float(str(row[11])),
        provider_category=None if row[12] is None else str(row[12]),
        provider_code=None if row[13] is None else str(row[13]),
        cause_type=None if row[14] is None else str(row[14]),
        host_runtime_id=None if row[16] is None else str(row[16]),
    )


__all__ = [
    "LEGACY_TRACE_DATABASE_NAME",
    "RUNTIME_DIAGNOSTIC_DATABASE_NAME",
    "RUNTIME_DIAGNOSTIC_SCHEMA",
    "BindableRuntimeDiagnosticSink",
    "RuntimeDiagnosticSink",
    "SQLiteRuntimeDiagnosticStore",
    "resolve_runtime_diagnostic_database_path",
]

"""Runtime trace database ownership and read access."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import aiosqlite
from perdura.abi.json import JsonObject
from perdura.abi.observability import SpanRecord, TraceSummary
from perdura.infra.persistence.message_log.generation_upgrade import (
    GenerationMigrator,
    GenerationUpgradeRejection,
    build_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.operation import run_on_connection_thread
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, Field

# Instance-root database names. The storage generation gate admits observation
# databases only as direct children of the instance root, so this is the single
# authority both the runtime writer and that gate read.
TRACE_DATABASE_NAME = "traces.db"

TRACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    span_id          TEXT PRIMARY KEY,
    trace_id         TEXT NOT NULL,
    parent_span_id   TEXT,
    name             TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT '',
    start_ns         INTEGER NOT NULL,
    end_ns           INTEGER NOT NULL,
    duration_ns      INTEGER NOT NULL,
    status_code      TEXT NOT NULL DEFAULT 'UNSET',
    status_message   TEXT NOT NULL DEFAULT '',
    service_name     TEXT NOT NULL DEFAULT '',
    run_id          TEXT NOT NULL DEFAULT '',
    context_id           TEXT NOT NULL DEFAULT '',
    runtime_identity TEXT NOT NULL DEFAULT '',
    attributes_json  TEXT NOT NULL DEFAULT '{}',
    resource_json    TEXT NOT NULL DEFAULT '{}',
    inserted_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans (trace_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_context ON spans (context_id, start_ns DESC);
CREATE INDEX IF NOT EXISTS idx_spans_run ON spans (context_id, run_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_root
    ON spans (start_ns DESC) WHERE parent_span_id IS NULL;
CREATE TABLE IF NOT EXISTS trace_retention_state (
    singleton            INTEGER PRIMARY KEY CHECK (singleton = 1),
    retention_max_traces INTEGER NOT NULL,
    pruned_trace_count   INTEGER NOT NULL DEFAULT 0,
    history_known        INTEGER NOT NULL DEFAULT 1,
    updated_at           REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trace_retention_prunes (
    context_id              TEXT NOT NULL,
    run_id             TEXT NOT NULL,
    pruned_trace_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (context_id, run_id)
);
"""

TRACE_SCHEMA_REVISION = 1
# The oldest trace schema revision an adjacent step upgrades from.
TRACE_SCHEMA_BASELINE = 1
TRACE_SCHEMA_UPGRADES: tuple[GenerationMigrator, ...] = ()


class TraceSchemaUpgradeRejected(ValueError):
    """The trace database is outside the registered schema history."""


def initialize_trace_schema(connection: sqlite3.Connection) -> None:
    """Initialize or upgrade the shared reader/exporter schema atomically."""

    spans = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'spans'"
    ).fetchone()
    revision = connection.execute("PRAGMA user_version").fetchone()[0]
    chain = build_generation_migrator_chain(
        TRACE_SCHEMA_UPGRADES,
        baseline=TRACE_SCHEMA_BASELINE,
        current=TRACE_SCHEMA_REVISION,
    )
    # Diagnostics may initialize this shared database before its first span.
    source_revision = chain.current if spans is None and revision == 0 else revision
    plan = chain.plan_upgrade(source_revision)
    if isinstance(plan, GenerationUpgradeRejection):
        raise TraceSchemaUpgradeRejected(
            f"unsupported trace schema: revision={revision} reason={plan.reason.value}"
        )
    connection.execute("BEGIN IMMEDIATE")
    try:
        for step in plan.steps:
            step.upgrade(connection)
        for statement in TRACE_SCHEMA.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("SELECT runtime_identity FROM spans LIMIT 0")
        connection.execute(f"PRAGMA user_version = {chain.current}")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


TRACE_INSERT_SQL = """
INSERT OR REPLACE INTO spans (
    span_id, trace_id, parent_span_id, name, kind, start_ns, end_ns,
    duration_ns, status_code, status_message, service_name, run_id, context_id,
    runtime_identity, attributes_json, resource_json, inserted_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
# Read once, when the exporter opens: the latest span start of every retained
# trace, which is what retention orders traces by. From then on the exporter
# keeps this map itself, so a batch never re-aggregates the table.
TRACE_LATEST_START_SQL = """
SELECT trace_id, MAX(start_ns) FROM spans GROUP BY trace_id
"""
TRACE_DELETE_SQL = "DELETE FROM spans WHERE trace_id = ?"
TRACE_ROOT_IDENTITY_SQL = """
SELECT context_id, run_id FROM spans
WHERE trace_id = ? AND parent_span_id IS NULL
"""
# A listing picks the root spans its filters match first and aggregates only
# their traces, so a Context/Run listing does not read unrelated spans. Each
# filter shape is its own static statement, letting SQLite use the index that
# matches it.
_TRACE_SUMMARY_SELECT_SQL = """
SELECT root.trace_id, root.name, root.context_id, root.run_id, root.status_code,
       MIN(span.start_ns) AS start_ns,
       MAX(span.end_ns) - MIN(span.start_ns),
       COUNT(*)
FROM spans AS root
JOIN spans AS span ON span.trace_id = root.trace_id
WHERE root.parent_span_id IS NULL
"""
_TRACE_SUMMARY_ORDER_SQL = """
GROUP BY root.span_id
ORDER BY start_ns DESC
LIMIT ?
"""
_TRACE_SUMMARY_SQL = "\n".join((_TRACE_SUMMARY_SELECT_SQL, _TRACE_SUMMARY_ORDER_SQL))
_CONTEXT_TRACE_SUMMARY_SQL = "\n".join(
    (_TRACE_SUMMARY_SELECT_SQL, "AND root.context_id = ?", _TRACE_SUMMARY_ORDER_SQL)
)
_RUN_TRACE_SUMMARY_SQL = "\n".join(
    (_TRACE_SUMMARY_SELECT_SQL, "AND root.run_id = ?", _TRACE_SUMMARY_ORDER_SQL)
)
_CONTEXT_RUN_TRACE_SUMMARY_SQL = "\n".join(
    (
        _TRACE_SUMMARY_SELECT_SQL,
        "AND root.context_id = ? AND root.run_id = ?",
        _TRACE_SUMMARY_ORDER_SQL,
    )
)


_SPAN_COLUMNS_SQL = """
SELECT span.span_id, span.trace_id, span.parent_span_id, span.name,
       span.start_ns, span.end_ns, span.duration_ns, span.status_code,
       span.status_message, span.service_name,
       COALESCE(NULLIF(span.context_id, ''), root.context_id),
       COALESCE(NULLIF(span.run_id, ''), root.run_id), span.attributes_json
FROM spans AS span
LEFT JOIN spans AS root
    ON root.trace_id = span.trace_id AND root.parent_span_id IS NULL
"""
_SPAN_ORDER_SQL = "ORDER BY span.start_ns ASC"
_TRACE_SPANS_SQL = "\n".join(
    (_SPAN_COLUMNS_SQL, "WHERE span.trace_id = ?", _SPAN_ORDER_SQL)
)
# Only the span that opens a trace carries the Context and Run it ran under; its
# children are identified by the trace they belong to. Select the Run's traces
# first, then return every span belonging to those traces in one statement.
_RUN_SPANS_SQL = "\n".join(
    (
        _SPAN_COLUMNS_SQL,
        "WHERE span.trace_id IN (",
        "    SELECT trace_id FROM spans WHERE context_id = ? AND run_id = ?",
        ")",
        _SPAN_ORDER_SQL,
    )
)
# idx_spans_context admits a trace from any span that records the Context.
# Rows that leave the column empty are not a second lookup: the span
# projection's COALESCE assigns them to the trace root.
_CONTEXT_TRACE_IDS_SQL = """
SELECT trace_id
FROM spans
WHERE context_id = ?
GROUP BY trace_id
ORDER BY MAX(start_ns) DESC
LIMIT ?
"""


class TraceRetentionState(BaseModel):
    """Observable trace-retention history for one export scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    history_known: bool
    retention_max_traces: int | None = Field(default=None, ge=1)
    pruned_trace_count: int = Field(default=0, ge=0)


class KernelTraceStore:
    """Async read store for the runtime-owned ``traces.db`` database.

    The database lives in a directory its owner keeps, a Host's Instance root;
    the store never creates that directory.
    """

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self._db_path = db_path
        self._read_only = read_only
        self._has_spans = True
        self._conn: aiosqlite.Connection | None = None
        self._init_lock = asyncio.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    async def open(self) -> None:
        if self._conn is not None:
            return
        async with self._init_lock:
            if self._conn is not None:
                return
            try:
                conn = (
                    await aiosqlite.connect(
                        readonly_uri(self._db_path), uri=True, timeout=1.0
                    )
                    if self._read_only
                    else await aiosqlite.connect(str(self._db_path))
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise RuntimeError(
                    "KernelTraceStore.open: operation=open phase=startup "
                    f"db_path={self._db_path!s} cause={type(exc).__name__}: {exc}"
                ) from exc
            try:
                if self._read_only:
                    await conn.execute("PRAGMA query_only=ON")
                    async with conn.execute("PRAGMA user_version") as cursor:
                        revision = await cursor.fetchone()
                    async with conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='spans'"
                    ) as cursor:
                        spans_table = await cursor.fetchone()
                    has_spans = spans_table is not None
                    if revision is None or revision[0] != (
                        TRACE_SCHEMA_REVISION if has_spans else 0
                    ):
                        raise TraceSchemaUpgradeRejected(
                            "Trace read requires the current schema"
                        )
                    if has_spans:
                        await conn.execute("SELECT runtime_identity FROM spans LIMIT 0")
                else:
                    await run_on_connection_thread(conn, initialize_trace_schema)
                    async with conn.execute("PRAGMA journal_mode=WAL") as cursor:
                        await cursor.fetchall()
                    await conn.commit()
                    has_spans = True
            except asyncio.CancelledError:
                await conn.close()
                raise
            except Exception as exc:
                await conn.close()
                raise RuntimeError(
                    "KernelTraceStore.open: operation=schema_init phase=startup "
                    f"db_path={self._db_path!s} cause={type(exc).__name__}: {exc}"
                ) from exc
            self._conn = conn
            self._has_spans = has_spans

    async def close(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                await conn.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise RuntimeError(
                    "KernelTraceStore.close: operation=close phase=shutdown "
                    f"db_path={self._db_path!s} cause={type(exc).__name__}: {exc}"
                ) from exc

    async def list_recent_traces(
        self,
        limit: int = 50,
        *,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
    ) -> list[TraceSummary]:
        if limit < 1:
            raise ValueError(
                "KernelTraceStore.list_recent_traces: limit must be >= 1, "
                f"got {limit} for db_path={self._db_path!s}"
            )
        await self.open()
        if not self._has_spans:
            return []
        conn = self._require_connection("list recent traces")
        sql: str
        parameters: tuple[str | int, ...]
        match (context_id, run_id):
            case (None, None):
                sql, parameters = _TRACE_SUMMARY_SQL, (limit,)
            case (selected_context, None):
                sql, parameters = (
                    _CONTEXT_TRACE_SUMMARY_SQL,
                    (
                        str(selected_context),
                        limit,
                    ),
                )
            case (None, selected_run):
                sql, parameters = _RUN_TRACE_SUMMARY_SQL, (str(selected_run), limit)
            case (selected_context, selected_run):
                sql, parameters = (
                    _CONTEXT_RUN_TRACE_SUMMARY_SQL,
                    (str(selected_context), str(selected_run), limit),
                )
        cursor = await conn.execute(sql, parameters)
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            TraceSummary(
                trace_id=str(row[0]),
                root_name=str(row[1]),
                context_id=ContextId(str(row[2])) if row[2] else None,
                run_id=RunId(str(row[3])) if row[3] else None,
                status=str(row[4]),
                start_ns=int(row[5]),
                duration_ns=int(row[6]),
                span_count=int(row[7]),
            )
            for row in rows
        ]

    async def get_trace_spans(self, trace_id: str) -> list[SpanRecord]:
        return await self._spans(_TRACE_SPANS_SQL, (trace_id,), "get trace spans")

    async def retention_state(
        self,
        *,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
    ) -> TraceRetentionState:
        """Return retention evidence without changing the bounded span store.

        A database created before the retention ledger existed has no state row;
        its prior pruning history is therefore explicitly reported as unknown.
        """

        if run_id is not None and context_id is None:
            raise ValueError(
                "KernelTraceStore.retention_state: run_id requires context_id"
            )
        await self.open()
        if not self._has_spans:
            return TraceRetentionState(history_known=True)
        conn = self._require_connection("read retention state")
        state_cursor = await conn.execute(
            """
            SELECT retention_max_traces, pruned_trace_count, history_known
            FROM trace_retention_state
            WHERE singleton = 1
            """
        )
        state_row = await state_cursor.fetchone()
        await state_cursor.close()
        if state_row is None:
            return TraceRetentionState(history_known=False)

        if run_id is not None and context_id is not None:
            count_sql = (
                "SELECT COALESCE(pruned_trace_count, 0) "
                "FROM trace_retention_prunes WHERE context_id = ? AND run_id = ?"
            )
            count_parameters = (str(context_id), str(run_id))
        elif context_id is not None:
            count_sql = (
                "SELECT COALESCE(SUM(pruned_trace_count), 0) "
                "FROM trace_retention_prunes WHERE context_id = ?"
            )
            count_parameters = (str(context_id),)
        else:
            count_sql = (
                "SELECT COALESCE(SUM(pruned_trace_count), 0) "
                "FROM trace_retention_prunes"
            )
            count_parameters = ()
        count_cursor = await conn.execute(count_sql, count_parameters)
        count_row = await count_cursor.fetchone()
        await count_cursor.close()
        return TraceRetentionState(
            history_known=bool(state_row[2]),
            retention_max_traces=int(state_row[0]),
            pruned_trace_count=int(count_row[0] if count_row is not None else 0),
        )

    async def list_run_spans(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
    ) -> list[SpanRecord]:
        """Every retained span of one Run, in one indexed read.

        Correlating Steps with their spans is a per-Run question, so it is one
        query rather than a trace listing followed by a read per trace.
        """
        return await self._spans(
            _RUN_SPANS_SQL,
            (str(context_id), str(run_id)),
            "list run spans",
        )

    async def list_context_spans(
        self,
        *,
        context_ids: tuple[ContextId, ...],
        limit: int,
    ) -> list[SpanRecord]:
        """Return spans whose effective Context is one of ``context_ids``.

        Effective Context is the span's own Context when that column is set,
        and otherwise the trace root's Context. The trace root does not have
        to be selected. At most ``limit`` traces are admitted, walking
        ``context_ids`` in order and taking each Context's newest owning
        spans first. Spans of any other Context on an admitted trace are
        omitted. Results are grouped by admitted trace in that order.
        """

        if limit < 1:
            raise ValueError(
                "KernelTraceStore.list_context_spans: limit must be >= 1, "
                f"got {limit} for db_path={self._db_path!s}"
            )
        if not context_ids:
            return []
        await self.open()
        if not self._has_spans:
            return []
        selected_ids = set(context_ids)
        admitted_trace_ids = await self._admit_context_trace_ids(context_ids, limit)
        owned: list[SpanRecord] = []
        seen_span_ids: set[str] = set()
        for trace_id in admitted_trace_ids:
            spans = await self._spans(
                _TRACE_SPANS_SQL, (trace_id,), "list context spans"
            )
            for span in spans:
                if span.context_id not in selected_ids or span.span_id in seen_span_ids:
                    continue
                seen_span_ids.add(span.span_id)
                owned.append(span)
        return owned

    async def _admit_context_trace_ids(
        self,
        context_ids: tuple[ContextId, ...],
        limit: int,
    ) -> list[str]:
        conn = self._require_connection("list context spans")
        admitted: list[str] = []
        seen: set[str] = set()
        for context_id in context_ids:
            if len(admitted) >= limit:
                break
            # The caller's whole ceiling, not the remaining room. Traces
            # already admitted for an earlier Context can sit at the front of
            # this Context's newest rows.
            cursor = await conn.execute(
                _CONTEXT_TRACE_IDS_SQL, (str(context_id), limit)
            )
            rows = await cursor.fetchall()
            await cursor.close()
            for row in rows:
                trace_id = str(row[0])
                if trace_id in seen:
                    continue
                seen.add(trace_id)
                admitted.append(trace_id)
                if len(admitted) >= limit:
                    break
        return admitted

    async def _spans(
        self,
        sql: str,
        parameters: tuple[str, ...],
        operation: str,
    ) -> list[SpanRecord]:
        await self.open()
        if not self._has_spans:
            return []
        conn = self._require_connection(operation)
        cursor = await conn.execute(sql, parameters)
        rows = await cursor.fetchall()
        await cursor.close()
        return [_span_record(row) for row in rows]

    def _require_connection(self, operation: str) -> aiosqlite.Connection:
        conn = self._conn
        if conn is None:
            raise RuntimeError(
                "KernelTraceStore: trace database is not open "
                f"operation={operation!r} db_path={self._db_path!s}"
            )
        return conn


def _span_record(row: aiosqlite.Row) -> SpanRecord:
    return SpanRecord(
        span_id=str(row[0]),
        trace_id=str(row[1]),
        parent_span_id=None if row[2] is None else str(row[2]),
        name=str(row[3]),
        start_ns=int(str(row[4])),
        end_ns=int(str(row[5])),
        duration_ns=int(str(row[6])),
        status_code=str(row[7]),
        status_message=str(row[8]),
        service_name=str(row[9]),
        context_id=ContextId(str(row[10])) if row[10] else None,
        run_id=RunId(str(row[11])) if row[11] else None,
        attributes=_decode_attributes(row[12]),
    )


def _decode_attributes(payload: object) -> JsonObject:
    if not isinstance(payload, str) or not payload:
        return {}
    decoded = json.loads(payload)
    if not isinstance(decoded, dict):
        return {}
    return {str(key): value for key, value in decoded.items()}

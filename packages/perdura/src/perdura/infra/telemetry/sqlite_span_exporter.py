"""In-process OTel SpanExporter that persists spans to the runtime traces.db.

Capture is local-only: spans are written to SQLite so the perdura Tracing dashboard
can render Context/Run call-chain waterfalls without an external collector.

The exporter runs inside the BatchSpanProcessor's dedicated export thread, which
calls ``export`` synchronously and outside the asyncio event loop. It therefore
owns the single trace-database writer connection (``check_same_thread=False``).
"""

from __future__ import annotations

import heapq
import json
import sqlite3
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from opentelemetry.sdk.resources import SERVICE_NAME
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanContext
from perdura.infra.telemetry.trace_store import (
    TRACE_DELETE_SQL,
    TRACE_INSERT_SQL,
    TRACE_LATEST_START_SQL,
    TRACE_ROOT_IDENTITY_SQL,
    initialize_trace_schema,
)

_TRACE_WAL_RETAINED_BYTES = 4 * 1024 * 1024

_RUN_ID_KEY = "perdura.run_id"
_CONTEXT_ID_KEY = "perdura.context_id"
_RUNTIME_IDENTITY_KEY = "perdura.runtime_identity"


class SQLiteSpanExporter(SpanExporter):
    """Persist OpenTelemetry spans into the runtime traces.db ``spans`` table."""

    def __init__(self, db_path: Path, *, retention_max_traces: int) -> None:
        if retention_max_traces < 1:
            raise ValueError(
                "SQLiteSpanExporter retention_max_traces must be >= 1, "
                f"got {retention_max_traces} for db_path={db_path!s}"
            )
        self._db_path = db_path
        self._retention_max_traces = retention_max_traces
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        try:
            initialize_trace_schema(conn)
            conn.execute("PRAGMA journal_mode=WAL").close()
            conn.execute("PRAGMA synchronous=NORMAL").close()
            # This limits reusable allocation after SQLite can reset the WAL.
            # A live reader still retains the frames its snapshot needs.
            conn.execute(
                f"PRAGMA journal_size_limit={_TRACE_WAL_RETAINED_BYTES}"
            ).close()
        except BaseException:
            conn.close()
            raise
        existing_span_count = int(
            conn.execute("SELECT COUNT(*) FROM spans").fetchone()[0]
        )
        retention_state = conn.execute(
            """
            SELECT retention_max_traces, history_known
            FROM trace_retention_state
            WHERE singleton = 1
            """
        ).fetchone()
        if retention_state is None:
            conn.execute(
                """
                INSERT INTO trace_retention_state (
                    singleton, retention_max_traces, pruned_trace_count,
                    history_known, updated_at
                ) VALUES (1, ?, 0, ?, ?)
                """,
                (
                    retention_max_traces,
                    int(existing_span_count == 0),
                    time.time(),
                ),
            )
        else:
            conn.execute(
                """
                UPDATE trace_retention_state
                SET retention_max_traces = ?, updated_at = ?
                WHERE singleton = 1
                """,
                (retention_max_traces, time.time()),
            )
        conn.commit()
        self._trace_latest_start: dict[str, int] = {
            str(trace_id): int(latest_start)
            for trace_id, latest_start in conn.execute(TRACE_LATEST_START_SQL)
        }
        self._conn = conn

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        rows = [
            self._row(span, ctx)
            for span in spans
            if (ctx := span.get_span_context()) is not None
        ]
        if not rows:
            return SpanExportResult.SUCCESS
        self._conn.executemany(TRACE_INSERT_SQL, rows)
        for row in rows:
            trace_id, start_ns = row[1], row[5]
            latest = self._trace_latest_start.get(trace_id)
            if latest is None or start_ns > latest:
                self._trace_latest_start[trace_id] = start_ns
        # Retention orders traces by their latest span start. Only a batch that
        # carries the retained trace count past the bound prunes, and it deletes
        # exactly the oldest traces beyond it, so the spans table never holds
        # more than retention_max_traces traces after a batch commits.
        excess = len(self._trace_latest_start) - self._retention_max_traces
        if excess > 0:
            self._prune(
                tuple(
                    trace_id
                    for trace_id, _latest in heapq.nsmallest(
                        excess,
                        self._trace_latest_start.items(),
                        key=lambda item: (item[1], item[0]),
                    )
                )
            )
        self._conn.commit()
        return SpanExportResult.SUCCESS

    def _prune(self, trace_ids: tuple[str, ...]) -> None:
        pruned_identities: list[tuple[str, str]] = []
        for trace_id in trace_ids:
            identity = self._conn.execute(
                TRACE_ROOT_IDENTITY_SQL, (trace_id,)
            ).fetchone()
            if identity is not None:
                pruned_identities.append((str(identity[0]), str(identity[1])))
            self._conn.execute(TRACE_DELETE_SQL, (trace_id,))
            del self._trace_latest_start[trace_id]
        self._conn.execute(
            """
            UPDATE trace_retention_state
            SET pruned_trace_count = pruned_trace_count + ?,
                updated_at = ?
            WHERE singleton = 1
            """,
            (len(trace_ids), time.time()),
        )
        for (context_id, run_id), count in Counter(pruned_identities).items():
            self._conn.execute(
                """
                INSERT INTO trace_retention_prunes (
                    context_id, run_id, pruned_trace_count
                ) VALUES (?, ?, ?)
                ON CONFLICT(context_id, run_id) DO UPDATE SET
                    pruned_trace_count = trace_retention_prunes.pruned_trace_count
                        + excluded.pruned_trace_count
                """,
                (context_id, run_id, count),
            )

    def shutdown(self) -> None:
        self._conn.close()

    def _row(
        self, span: ReadableSpan, ctx: SpanContext
    ) -> tuple[
        str,
        str,
        str | None,
        str,
        str,
        int,
        int,
        int,
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        float,
    ]:
        parent = span.parent
        attributes = dict(span.attributes or {})
        start_ns = int(span.start_time or 0)
        end_ns = int(span.end_time or 0)
        resource_attrs = (
            dict(span.resource.attributes) if span.resource is not None else {}
        )
        service_name = str(resource_attrs.get(SERVICE_NAME, ""))
        return (
            format(ctx.span_id, "016x"),
            format(ctx.trace_id, "032x"),
            format(parent.span_id, "016x") if parent is not None else None,
            span.name,
            span.kind.name if span.kind is not None else "",
            start_ns,
            end_ns,
            max(0, end_ns - start_ns),
            span.status.status_code.name,
            span.status.description or "",
            service_name,
            str(attributes.get(_RUN_ID_KEY, "")),
            str(attributes.get(_CONTEXT_ID_KEY, "")),
            str(attributes.get(_RUNTIME_IDENTITY_KEY, "")),
            json.dumps({str(k): v for k, v in attributes.items()}, default=str),
            json.dumps({str(k): v for k, v in resource_attrs.items()}, default=str),
            time.time(),
        )

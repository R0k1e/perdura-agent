from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_work import SQLiteWorkMeter, install_sqlite_work_meter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
)
from perdura.infra.persistence.message_log.generation_upgrade import GenerationMigrator
from perdura.infra.telemetry import trace_store
from perdura.infra.telemetry.sqlite_span_exporter import SQLiteSpanExporter
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.primitive.identities import ContextId, RunId


def test_trace_wal_recycles_oversized_allocation_after_the_reader_leaves(
    tmp_path: Path,
) -> None:
    path = tmp_path / "traces.db"
    wal = path.with_suffix(".db-wal")
    retained_bytes = 4 * 1024 * 1024
    exporter = SQLiteSpanExporter(path, retention_max_traces=10)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("wal-recycling")
    try:
        with tracer.start_as_current_span("seed"):
            pass
        with closing(sqlite3.connect(path)) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT COUNT(*) FROM spans").fetchone() == (1,)
            with tracer.start_as_current_span(
                "large", attributes={"padding": "x" * (retained_bytes + 4096)}
            ):
                pass
            assert wal.stat().st_size > retained_bytes
            assert reader.execute("SELECT COUNT(*) FROM spans").fetchone() == (1,)
            reader.rollback()
            with tracer.start_as_current_span("checkpoint"):
                pass
            with tracer.start_as_current_span("recycle"):
                pass
            assert wal.stat().st_size <= retained_bytes
            assert reader.execute("SELECT COUNT(*) FROM spans").fetchone() == (4,)
    finally:
        provider.shutdown()


async def test_trace_writer_persists_concurrent_spans(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"

    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=100)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(
        BatchSpanProcessor(
            exporter,
            schedule_delay_millis=1,
            max_export_batch_size=8,
            max_queue_size=64,
        )
    )
    tracer = provider.get_tracer("concurrency-test")

    async def emit_spans() -> None:
        for index in range(40):
            with tracer.start_as_current_span(f"span-{index}"):
                pass
            await asyncio.sleep(0)

    await emit_spans()
    assert provider.force_flush(int(RUNTIME_OBSERVATION_BUDGET_SECONDS * 1000)) is True
    provider.shutdown()

    assert await _span_count(traces_db) == 40


@pytest.mark.asyncio
async def test_trace_queries_are_newest_first_bounded_and_empty_safe(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=10)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("query-contract")
    for index in range(3):
        with tracer.start_as_current_span(
            f"root-{index}",
            attributes={
                "perdura.context_id": f"context-{index}",
                "perdura.run_id": f"run-{index}",
            },
        ):
            pass
    provider.shutdown()

    store = KernelTraceStore(traces_db)
    summaries = await store.list_recent_traces(limit=2)
    assert len(summaries) == 2
    assert summaries[0].root_name == "root-2"
    assert summaries[1].root_name == "root-1"
    assert await store.get_trace_spans("does-not-exist") == []
    await store.close()


@pytest.mark.asyncio
async def test_run_spans_are_read_once_across_every_trace_of_that_run(
    tmp_path: Path,
) -> None:
    """Correlating Steps with spans is one Run-scoped read, not one per trace."""
    traces_db = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=100)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("run-spans-contract")
    for index in range(3):
        with tracer.start_as_current_span(
            "step",
            attributes={
                "perdura.context_id": "context-1",
                "perdura.run_id": "run-1",
                "perdura.step_id": f"step-{index}",
            },
        ):
            with tracer.start_as_current_span("step.execute"):
                pass
    with tracer.start_as_current_span(
        "step",
        attributes={
            "perdura.context_id": "context-1",
            "perdura.run_id": "run-2",
            "perdura.step_id": "other-step",
        },
    ):
        pass
    provider.shutdown()

    store = KernelTraceStore(traces_db)
    spans = await store.list_run_spans(
        context_id=ContextId("context-1"), run_id=RunId("run-1")
    )

    assert {span.name for span in spans} == {"step", "step.execute"}
    assert len({span.trace_id for span in spans}) == 3
    # A child span records no Run of its own; it belongs to the Run through
    # the trace its root opened, which is exactly what this read follows.
    assert {str(span.run_id) for span in spans} == {"run-1"}
    assert {str(span.context_id) for span in spans} == {"context-1"}
    assert [span.start_ns for span in spans] == sorted(span.start_ns for span in spans)
    assert (
        await store.list_run_spans(
            context_id=ContextId("context-1"), run_id=RunId("run-9")
        )
        == []
    )
    await store.close()


@pytest.mark.asyncio
async def test_trace_retention_removes_whole_old_trace_without_orphan_spans(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=2)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("retention-contract")
    first_trace_id: str | None = None
    for index in range(3):
        with tracer.start_as_current_span(
            f"root-{index}",
            attributes={"perdura.context_id": "context", "perdura.run_id": "run"},
        ) as span:
            if index == 0:
                first_trace_id = format(span.get_span_context().trace_id, "032x")
            with tracer.start_as_current_span(f"child-{index}"):
                pass
    provider.shutdown()

    assert first_trace_id is not None
    store = KernelTraceStore(traces_db)
    summaries = await store.list_recent_traces(limit=10)
    assert len(summaries) == 2
    assert await store.get_trace_spans(first_trace_id) == []
    retention = await store.retention_state(
        context_id=ContextId("context"), run_id=RunId("run")
    )
    assert retention.history_known is True
    assert retention.retention_max_traces == 2
    assert retention.pruned_trace_count == 1
    await store.close()


@pytest.mark.asyncio
async def test_legacy_trace_database_reports_unknown_retention_history(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=2)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("legacy-retention-contract").start_as_current_span(
        "root",
        attributes={"perdura.context_id": "context", "perdura.run_id": "run"},
    ):
        pass
    provider.shutdown()

    connection = sqlite3.connect(traces_db)
    try:
        connection.execute("DROP TABLE trace_retention_prunes")
        connection.execute("DROP TABLE trace_retention_state")
        connection.commit()
    finally:
        connection.close()

    store = KernelTraceStore(traces_db)
    retention = await store.retention_state(
        context_id=ContextId("context"), run_id=RunId("run")
    )
    assert retention.history_known is False
    assert retention.retention_max_traces is None
    assert retention.pruned_trace_count == 0
    await store.close()


async def _span_count(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT COUNT(*) FROM spans").fetchone()
    finally:
        conn.close()
    if row is None:
        raise RuntimeError("missing row count for table='spans'")
    return int(row[0])


def _held_traces(
    monkeypatch: pytest.MonkeyPatch, traces_db: Path, retained: int
) -> tuple[SQLiteWorkMeter, TracerProvider]:
    """An exporter at its retention bound, every trace one root span of Context "old"."""

    meter = install_sqlite_work_meter(monkeypatch)
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=retained)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("export-cost")
    for index in range(retained):
        with tracer.start_as_current_span(
            f"held-{index}",
            attributes={"perdura.context_id": "old", "perdura.run_id": f"t-{index}"},
        ):
            pass
    return meter, provider


def _export_one_new_trace(provider: TracerProvider) -> None:
    with provider.get_tracer("export-cost").start_as_current_span(
        "new", attributes={"perdura.context_id": "new", "perdura.run_id": "t"}
    ):
        pass


@pytest.mark.asyncio
async def test_a_span_batch_costs_its_spans_not_the_retained_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-A-SPAN-BATCH-COSTS-ITS-SPANS: one batch that opens a trace and so
    prunes the oldest does the same SQLite work at 10 and at 200 retained
    traces, and still prunes exactly the oldest trace with its evidence."""

    steps: dict[int, int] = {}
    for retained in (10, 200):
        traces_db = tmp_path / f"traces-{retained}.db"
        meter, provider = _held_traces(monkeypatch, traces_db, retained)
        steps[retained] = meter.measure(
            lambda provider=provider: _export_one_new_trace(provider)
        )
        provider.shutdown()

        store = KernelTraceStore(traces_db)
        summaries = await store.list_recent_traces(limit=retained + 1)
        assert len(summaries) == retained
        assert summaries[0].root_name == "new"
        pruned = await store.retention_state(
            context_id=ContextId("old"), run_id=RunId("t-0")
        )
        assert pruned.pruned_trace_count == 1
        await store.close()

    assert steps[200] <= steps[10] + 200, steps


@pytest.mark.asyncio
async def test_a_context_trace_listing_aggregates_only_that_contexts_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-A-TRACE-LISTING-AGGREGATES-WHAT-IT-LISTS: a Context-filtered listing
    does the same SQLite work whether other Contexts hold 10 or 400 spans, and
    lists the same summaries an unfiltered listing does for that Context."""

    steps: dict[int, int] = {}
    for other_spans in (10, 400):
        traces_db = tmp_path / f"traces-{other_spans}.db"
        meter = install_sqlite_work_meter(monkeypatch)
        exporter = SQLiteSpanExporter(traces_db, retention_max_traces=1000)
        provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("listing-cost")
        for index in range(other_spans // 2):
            with tracer.start_as_current_span(
                f"other-{index}",
                attributes={
                    "perdura.context_id": "other",
                    "perdura.run_id": f"other-run-{index}",
                },
            ):
                with tracer.start_as_current_span("child"):
                    pass
        for index in range(2):
            with tracer.start_as_current_span(
                f"mine-{index}",
                attributes={
                    "perdura.context_id": "mine",
                    "perdura.run_id": "mine-run",
                },
            ):
                with tracer.start_as_current_span("child"):
                    pass
        provider.shutdown()

        store = KernelTraceStore(traces_db)
        everything = await store.list_recent_traces(limit=1000)
        meter.reset()
        mine = await store.list_recent_traces(limit=10, context_id=ContextId("mine"))
        steps[other_spans] = meter.steps
        assert mine == [
            summary for summary in everything if summary.context_id == "mine"
        ]
        assert [summary.span_count for summary in mine] == [2, 2]
        assert mine == await store.list_recent_traces(
            limit=10, context_id=ContextId("mine"), run_id=RunId("mine-run")
        )
        await store.close()

    assert steps[400] <= steps[10] + 200, steps


@pytest.mark.asyncio
async def test_context_spans_follow_effective_context_across_trace_roots(
    tmp_path: Path,
) -> None:
    """A selected span is readable when its trace root belongs elsewhere.

    The outside root also carries an empty-context child, which stays with
    the root, and an unrelated child. A selected root's empty-context child
    stays with that root. A selected span with no Run is still returned.
    ``list_recent_traces(context_id=...)`` continues to follow the root.
    """

    traces_db = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=100)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("context-span-ownership")
    with tracer.start_as_current_span(
        "outside-root",
        attributes={"perdura.context_id": "outside", "perdura.run_id": "outside-run"},
    ):
        with tracer.start_as_current_span("outside-inherited"):
            pass
        with tracer.start_as_current_span(
            "selected-child",
            attributes={
                "perdura.context_id": "selected",
                "perdura.run_id": "selected-run",
            },
        ):
            pass
        with tracer.start_as_current_span(
            "unrelated-child",
            attributes={
                "perdura.context_id": "unrelated",
                "perdura.run_id": "unrelated-run",
            },
        ):
            pass
    with tracer.start_as_current_span(
        "selected-root",
        attributes={"perdura.context_id": "selected", "perdura.run_id": "selected-run"},
    ):
        with tracer.start_as_current_span("inherited-child"):
            pass
    with tracer.start_as_current_span(
        "no-run-root",
        attributes={"perdura.context_id": "selected"},
    ):
        pass
    provider.shutdown()

    store = KernelTraceStore(traces_db)
    owned = await store.list_context_spans(
        context_ids=(ContextId("selected"), ContextId("unrelated")),
        limit=10,
    )
    assert {span.name for span in owned} == {
        "selected-child",
        "selected-root",
        "inherited-child",
        "no-run-root",
        "unrelated-child",
    }
    by_name = {span.name: span for span in owned}
    assert by_name["selected-child"].context_id == ContextId("selected")
    assert by_name["selected-child"].run_id == RunId("selected-run")
    assert by_name["inherited-child"].context_id == ContextId("selected")
    assert by_name["inherited-child"].run_id == RunId("selected-run")
    assert by_name["no-run-root"].run_id is None
    assert by_name["unrelated-child"].context_id == ContextId("unrelated")
    outside = await store.list_context_spans(
        context_ids=(ContextId("outside"),),
        limit=10,
    )
    assert {span.name for span in outside} == {"outside-root", "outside-inherited"}
    newest = await store.list_context_spans(
        context_ids=(ContextId("selected"),),
        limit=1,
    )
    assert {span.name for span in newest} == {"no-run-root"}
    rooted = await store.list_recent_traces(limit=10, context_id=ContextId("selected"))
    assert {summary.root_name for summary in rooted} == {"selected-root", "no-run-root"}
    assert await store.list_context_spans(context_ids=(), limit=10) == []
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", ("reader", "exporter"))
async def test_trace_open_applies_registered_adjacent_schema_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    opener: str,
) -> None:
    path = tmp_path / "traces.db"
    initial = SQLiteSpanExporter(path, retention_max_traces=10)
    initial.shutdown()
    source = trace_store.TRACE_SCHEMA_REVISION
    target = source + 1

    def upgrade(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE test_upgrade_evidence (value TEXT)")
        connection.execute("INSERT INTO test_upgrade_evidence VALUES ('upgraded')")

    monkeypatch.setattr(trace_store, "TRACE_SCHEMA_REVISION", target)
    monkeypatch.setattr(
        trace_store,
        "TRACE_SCHEMA_UPGRADES",
        (
            GenerationMigrator(
                from_generation=source, to_generation=target, upgrade=upgrade
            ),
        ),
    )
    if opener == "reader":
        store = KernelTraceStore(path)
        await store.open()
        await store.close()
    else:
        exporter = SQLiteSpanExporter(path, retention_max_traces=10)
        exporter.shutdown()
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT value FROM test_upgrade_evidence"
        ).fetchall() == [("upgraded",)]
        assert connection.execute("PRAGMA user_version").fetchone() == (target,)


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", ("reader", "exporter"))
async def test_trace_open_refuses_unknown_schema_without_rewriting(
    tmp_path: Path,
    opener: str,
) -> None:
    path = tmp_path / "traces.db"
    exporter = SQLiteSpanExporter(path, retention_max_traces=10)
    exporter.shutdown()
    with sqlite3.connect(path) as connection:
        connection.execute(
            f"PRAGMA user_version = {trace_store.TRACE_SCHEMA_REVISION + 1}"
        )
    before = path.read_bytes()
    if opener == "reader":
        store = KernelTraceStore(path)
        with pytest.raises(RuntimeError, match="unsupported trace schema"):
            await store.open()
        await store.close()
    else:
        with pytest.raises(ValueError, match="unsupported trace schema"):
            SQLiteSpanExporter(path, retention_max_traces=10)
    assert path.read_bytes() == before

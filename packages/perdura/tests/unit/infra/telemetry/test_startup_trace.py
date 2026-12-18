"""In-memory Host startup clock and one-shot span emit."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Tracer
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.infra.telemetry import startup
from perdura.infra.telemetry.startup import (
    active,
    startup_session,
    try_active,
)
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from returns.result import Success


@pytest.fixture()
def span_recorder() -> Generator[tuple[InMemorySpanExporter, Tracer]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    with patch(
        "perdura.infra.telemetry.startup.get_tracer",
        return_value=tracer,
    ):
        yield exporter, tracer
    provider.shutdown()


def _span_named(exporter: InMemorySpanExporter, name: str) -> ReadableSpan:
    return next(span for span in exporter.get_finished_spans() if span.name == name)


def test_an_empty_session_snapshots_zero() -> None:
    with startup_session() as started:
        snapshot = started.snapshot()
    assert snapshot.duration_ns == 0
    assert snapshot.phases == ()


def test_a_contiguous_phase_records_its_interval() -> None:
    with startup_session() as started:
        with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
            pass
        snapshot = started.snapshot()
    assert len(snapshot.phases) == 1
    phase = snapshot.phases[0]
    assert phase.name is RuntimeStartupPhaseName.CONFIG_LOAD
    assert phase.duration_ns == phase.end_ns - phase.start_ns
    assert phase.duration_ns >= 0
    assert snapshot.duration_ns == phase.duration_ns


@pytest.mark.parametrize("wall_step_ns", (-1_000_000_000, 1_000_000_000))
def test_wall_adjustment_does_not_change_phase_or_cli_elapsed_time(
    monkeypatch: pytest.MonkeyPatch,
    span_recorder: tuple[InMemorySpanExporter, Tracer],
    wall_step_ns: int,
) -> None:
    epoch_ns = 1_793_935_687_599_948_000
    wall_ns = epoch_ns
    elapsed_ns = 0
    monkeypatch.setattr(startup, "time_ns", lambda: wall_ns)
    monkeypatch.setattr(startup, "monotonic_ns", lambda: elapsed_ns)
    exporter, _tracer = span_recorder

    with startup_session() as started:
        started.mark_cli_run_start()
        with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
            wall_ns += wall_step_ns
            elapsed_ns = 55_800_000
        started.mark_first_inference()
        started.emit_host_spans()
        snapshot = started.snapshot()

    phase = snapshot.phases[0]
    assert phase.start_ns == epoch_ns
    assert phase.end_ns == epoch_ns + elapsed_ns
    assert phase.duration_ns == elapsed_ns
    assert snapshot.duration_ns == elapsed_ns
    for name in ("cli.run", "host.startup", "host.startup.config_load"):
        span = _span_named(exporter, name)
        assert span.start_time == epoch_ns
        assert span.end_time == epoch_ns + elapsed_ns


def test_a_first_yield_cut_stops_before_the_caller_continues() -> None:
    with startup_session() as started:
        cut = started.start(RuntimeStartupPhaseName.STORE_OPEN)
        cut.stop()
        after = started.snapshot().phases[0].end_ns
        cut.stop()
        assert started.snapshot().phases[0].end_ns == after


def test_starting_the_same_phase_twice_is_refused() -> None:
    with startup_session() as started:
        started.start(RuntimeStartupPhaseName.STORE_RECOVER)
        with pytest.raises(ValueError, match="phase already started"):
            started.start(RuntimeStartupPhaseName.STORE_RECOVER)


def test_nested_sessions_adopt_the_active_record() -> None:
    with startup_session() as outer:
        with startup_session() as inner:
            assert inner is outer
            assert active() is outer
        assert try_active() is outer
    assert try_active() is None


def test_a_sibling_host_session_keeps_its_own_record() -> None:
    with startup_session() as first:
        with first.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
            pass
        with startup_session() as second:
            assert second is not first
            with second.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                pass
            assert active() is second
            assert [phase.name for phase in second.snapshot().phases] == [
                RuntimeStartupPhaseName.CONFIG_LOAD
            ]
        assert try_active() is first
        assert [phase.name for phase in first.snapshot().phases] == [
            RuntimeStartupPhaseName.CONFIG_LOAD
        ]
    assert try_active() is None


def test_emit_writes_the_host_tree_once(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = span_recorder
    with startup_session() as started:
        with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
            pass
        with started.phase(RuntimeStartupPhaseName.PROVIDER_INIT):
            pass
        started.emit_host_spans()
        started.emit_host_spans()
    names = [span.name for span in exporter.get_finished_spans()]
    assert names.count("host.startup") == 1
    assert names.count("host.startup.config_load") == 1
    assert names.count("host.startup.provider_init") == 1
    root = _span_named(exporter, "host.startup")
    child = _span_named(exporter, "host.startup.config_load")
    assert child.parent is not None
    assert child.parent.span_id == root.context.span_id
    assert child.attributes is None or "perdura.context_id" not in child.attributes
    assert child.attributes is None or "perdura.run_id" not in child.attributes


def test_cli_run_emits_once_at_first_inference(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = span_recorder
    with startup_session() as started:
        started.mark_cli_run_start()
        started.mark_first_inference()
        started.mark_first_inference()
        started.finish_cli_run()
    names = [span.name for span in exporter.get_finished_spans()]
    assert names.count("cli.run") == 1


def test_cli_run_closes_on_session_exit_when_inference_never_arrives(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = span_recorder
    with startup_session() as started:
        started.mark_cli_run_start()
    names = [span.name for span in exporter.get_finished_spans()]
    assert names.count("cli.run") == 1


def test_envelope_duration_spans_overlapping_phases() -> None:
    with startup_session() as started:
        started.record(RuntimeStartupPhaseName.STORE_OPEN, 100, 400)
        started.record(RuntimeStartupPhaseName.PLUGIN_DECLARATION, 200, 300)
        snapshot = started.snapshot()
    assert snapshot.duration_ns == 300
    assert [phase.name for phase in snapshot.phases] == [
        RuntimeStartupPhaseName.STORE_OPEN,
        RuntimeStartupPhaseName.PLUGIN_DECLARATION,
    ]


@pytest.mark.asyncio
async def test_complete_marks_first_inference_when_a_cli_session_is_active(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, _tracer = span_recorder

    class ImmediateLLM:
        async def complete(self, messages, **kwargs):
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    service = RetryWrappedLLMService(
        ImmediateLLM(),
        RetryConfig(max_attempts=1, wait_min=0.0, wait_max=0.0),
    )
    with startup_session() as started:
        started.mark_cli_run_start()
        await service.complete((), deadline=create_local_deadline(30.0))
        await service.complete((), deadline=create_local_deadline(30.0))
    names = [span.name for span in exporter.get_finished_spans()]
    assert names.count("cli.run") == 1


@pytest.mark.asyncio
async def test_complete_is_silent_when_no_startup_session_is_bound() -> None:
    class ImmediateLLM:
        async def complete(self, messages, **kwargs):
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    service = RetryWrappedLLMService(
        ImmediateLLM(),
        RetryConfig(max_attempts=1, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=create_local_deadline(30.0))
    assert result.unwrap().content == "ok"
    assert try_active() is None


def test_overlapping_hosts_keep_their_record_when_the_first_host_closes() -> None:
    first_ready = Event()
    second_ready = Event()
    first_closed = Event()

    def first_host():
        try:
            with startup_session() as started:
                with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                    pass
                first_ready.set()
                assert second_ready.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                assert active() is started
        finally:
            first_closed.set()
        return try_active()

    def second_host():
        assert first_ready.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        with startup_session() as started:
            with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                pass
            second_ready.set()
            assert first_closed.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert active() is started
        return try_active()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(first_host)
        second = executor.submit(second_host)
        assert first.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS) is None
        assert second.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS) is None
    assert try_active() is None


@pytest.mark.asyncio
async def test_overlapping_tasks_restore_their_own_startup_binding() -> None:
    first_ready = asyncio.Event()
    second_ready = asyncio.Event()
    first_closed = asyncio.Event()

    async def first_host():
        try:
            with startup_session() as started:
                with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                    pass
                first_ready.set()
                await second_ready.wait()
                assert active() is started
        finally:
            first_closed.set()
        assert try_active() is None

    async def second_host():
        await first_ready.wait()
        with startup_session() as started:
            with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                pass
            second_ready.set()
            await first_closed.wait()
            assert active() is started
        assert try_active() is None

    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(first_host())
            tasks.create_task(second_host())
    assert try_active() is None


def test_startup_phase_timings_reach_the_host_log_once() -> None:
    lines: list[str] = []
    sink_id = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    try:
        with startup_session() as started:
            with started.phase(RuntimeStartupPhaseName.CONFIG_LOAD):
                pass
            with started.phase(RuntimeStartupPhaseName.STORE_OPEN):
                pass
            started.emit_host_spans()
            started.emit_host_spans()
    finally:
        logger.remove(sink_id)

    startup_lines = [line for line in lines if "startup" in line.lower()]
    assert len(startup_lines) == 1
    for phase in (
        RuntimeStartupPhaseName.CONFIG_LOAD,
        RuntimeStartupPhaseName.STORE_OPEN,
    ):
        assert phase.value in startup_lines[0]

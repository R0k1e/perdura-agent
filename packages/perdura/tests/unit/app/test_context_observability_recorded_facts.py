"""Telemetry of recorded work keeps its measured duration, or the lack of one."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.histories_on_rows import (
    DiagnosticReads,
    WorkedContext,
    open_released,
    open_worked_context,
    released_records,
)
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.primitive.identities import InferenceAddress

pytestmark = pytest.mark.anyio


def _usage(step: int) -> UsageMetrics:
    return UsageMetrics(
        input_tokens=1_000 + 37 * step,
        cached_input_tokens=800 + 11 * step,
        cache_write_input_tokens=5,
        output_tokens=40 + step,
    )


async def _worked(
    path: Path, *, inferences: int, steps: int, thought: float, ran: tuple[float, ...]
) -> WorkedContext:
    context = await open_worked_context(path)
    for number in range(inferences):
        inference = await context.answers(
            await context.hears(f"job-{number}"), inference_id=f"run-{number}"
        )
        for step in range(steps):
            await context.thinks_and_runs(
                f"code-{number}-{step}",
                inference,
                _usage(step),
                turn=step,
                thought=thought,
                ran=ran[step] if step < len(ran) else 0.0,
                reads_a_file=True,
            )
        await context.concludes(inference, turn=steps)
    return context


@pytest.fixture
async def worked(tmp_path: Path) -> AsyncIterator[WorkedContext]:
    context = await _worked(
        tmp_path / "work.db", inferences=2, steps=4, thought=1.5, ran=(0.051,)
    )
    yield context
    await context.close()


async def test_an_inference_sums_its_own_recorded_usage_and_operations(
    worked: WorkedContext,
) -> None:
    provider = ObservabilityQueryProvider(DiagnosticReads(worked.store))
    context_id = worked.store.context_id
    address = InferenceAddress("run-0")

    context = await provider.context_summary(context_id)
    summary = next(item for item in context.inferences if item.inference_id == address)

    # Its four turns, and the answer that concluded it with three and one.
    assert summary.usage.input_tokens == sum(1_000 + 37 * i for i in range(4)) + 3
    assert summary.usage.cached_input_tokens == sum(800 + 11 * i for i in range(4))
    assert summary.usage.cache_write_input_tokens == 20
    assert summary.usage.output_tokens == sum(40 + i for i in range(4)) + 1
    assert summary.code_run_count == 4
    assert summary.operations.call_count == 4
    assert sum(row.call_count for row in summary.operations.by_name) == 4
    # Four decisions of 1.5 s and the one CodeRun that took 51 ms.
    assert summary.compute_ms == 4 * 1500 + 51
    own = await provider.inference_series(context_id, address)
    assert own.summary == summary


async def test_a_measured_zero_duration_remains_zero(tmp_path: Path) -> None:
    context = await _worked(
        tmp_path / "zero.db", inferences=1, steps=2, thought=0.0, ran=()
    )

    view = await ObservabilityQueryProvider(
        DiagnosticReads(context.store)
    ).inference_series(context.store.context_id, InferenceAddress("run-0"))

    assert view.summary.compute_ms == 0
    await context.close()


async def test_a_closed_context_still_shows_its_telemetry(
    worked: WorkedContext,
) -> None:
    provider = ObservabilityQueryProvider(DiagnosticReads(worked.store))
    open_view = await provider.context_summary(worked.store.context_id)

    await worked.closes()

    closed_view = await provider.context_summary(worked.store.context_id)
    assert closed_view.code_run_count == 8
    assert closed_view.inferences == open_view.inferences


async def test_released_work_without_code_spends_zero_and_has_no_compute_measurement(
    tmp_path: Path,
) -> None:
    released = await open_released("model_never_answered", tmp_path)
    (context_id,) = released.context_ids()
    provider = ObservabilityQueryProvider(DiagnosticReads(*released.stores.values()))

    context = await provider.context_summary(context_id)
    (summary,) = context.inferences

    assert summary.usage.input_tokens == 0
    assert summary.usage.cached_input_tokens == 0
    assert summary.usage.output_tokens == 0
    assert summary.operations.call_count == 0
    assert summary.compute_ms is None
    assert context.code_run_count == 1  # the Step, as v0.1.4 counted it
    series = await provider.inference_series(context_id, summary.inference_id)
    assert series.summary == summary
    await released.close()


async def test_released_compute_sums_its_own_measured_decision_and_execution_durations(
    tmp_path: Path,
) -> None:
    decisions = [
        operation
        for operation in released_records("three_steps", "context.operation")
        if operation["request"]["name"] == "model.infer"
    ]
    executions = [
        step["execution"]["execution_ms"]
        for step in released_records("three_steps", "context.step")
    ]
    assert len(decisions) == len(executions) == 3
    released = await open_released("three_steps", tmp_path)
    (context_id,) = released.context_ids()

    context = await ObservabilityQueryProvider(
        DiagnosticReads(*released.stores.values())
    ).context_summary(context_id)

    (summary,) = context.inferences
    assert context.code_run_count == summary.code_run_count == 3
    # Three recorded requests, each ten in and five out, none of them twice.
    assert summary.usage.input_tokens == 30
    assert summary.usage.output_tokens == 15
    measured = sum(
        (float(str(item["terminal_at"])) - float(str(item["requested_at"]))) * 1000
        for item in decisions
    ) + sum(executions)
    assert summary.compute_ms == pytest.approx(measured, abs=len(decisions) * 2)
    await released.close()

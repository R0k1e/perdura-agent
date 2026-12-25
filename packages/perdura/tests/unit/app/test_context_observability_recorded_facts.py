"""Telemetry of released work keeps its measured duration, or the lack of one."""

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextObservabilityReads
from helpers.upgraded_history import upgraded, upgraded_state
from perdura.abi.execution.syscall import OperationState
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.context.models import ContextLifecycle
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.primitive.identities import OccurredAt, RunId


def _executing_for(state: ContextState, seconds: tuple[float, ...]) -> ContextState:
    """The state with each of its first CodeRuns having run for these seconds."""

    records = state.code_runs.records
    return state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "records": (
                        *(
                            record.model_copy(
                                update={
                                    "started_at": OccurredAt(100.0),
                                    "settled_at": OccurredAt(100.0 + took),
                                }
                            )
                            for record, took in zip(records, seconds, strict=False)
                        ),
                        *records[len(seconds) :],
                    )
                }
            )
        }
    )


@pytest.mark.anyio
async def test_an_inference_sums_its_own_recorded_usage_and_operations() -> None:
    fixture = long_context(
        runs=2,
        steps_per_run=4,
        messages_per_run=0,
    )
    run_id = RunId("run-0")
    provider = ObservabilityQueryProvider(
        LongContextObservabilityReads(upgraded(fixture))
    )
    context = await provider.context_summary(LONG_CONTEXT_ID)
    summary = next(item for item in context.inferences if item.inference_id == run_id)
    assert summary.usage.input_tokens == sum(1_000 + 37 * index for index in range(4))
    assert summary.usage.cached_input_tokens == sum(
        800 + 11 * index for index in range(4)
    )
    assert summary.usage.cache_write_input_tokens == 20
    assert summary.usage.output_tokens == sum(40 + index for index in range(4))
    assert summary.code_run_count == 4
    assert summary.operations.call_count == 4
    assert sum(row.call_count for row in summary.operations.by_name) == 4
    own = await provider.inference_series(LONG_CONTEXT_ID, run_id)
    assert own.summary == summary


@pytest.mark.anyio
async def test_released_work_without_code_spends_zero_and_has_no_compute_measurement() -> (
    None
):
    fixture = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    )
    run = fixture.state.runs[0].model_copy(update={"step_ids": ()})
    state = fixture.state.model_copy(
        update={
            "runs": (run,),
            "steps": (),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
        }
    )
    reads = LongContextObservabilityReads(
        LongContext(state=upgraded_state(state), log={})
    )
    provider = ObservabilityQueryProvider(reads)
    series = await provider.inference_series(LONG_CONTEXT_ID, run.invocation.run_id)
    assert series.summary.usage.input_tokens == 0
    assert series.summary.usage.cached_input_tokens == 0
    assert series.summary.usage.output_tokens == 0
    assert series.summary.operations.call_count == 0
    assert series.summary.compute_ms is None
    context = await provider.context_summary(LONG_CONTEXT_ID)
    assert context.inferences == (series.summary,)
    assert context.code_run_count == 0


@pytest.mark.anyio
async def test_released_compute_sums_its_own_measured_decision_and_execution_durations() -> (
    None
):
    fixture = long_context(
        runs=2,
        steps_per_run=2,
        messages_per_run=0,
    )
    state = _executing_for(upgraded_state(fixture.state), (0.051, 0.0))
    provider = ObservabilityQueryProvider(
        LongContextObservabilityReads(LongContext(state=state, log=fixture.log))
    )
    series = await provider.inference_series(LONG_CONTEXT_ID, RunId("run-0"))
    assert series.summary.compute_ms == 3051
    context = await provider.context_summary(LONG_CONTEXT_ID)
    assert (
        next(
            run for run in context.inferences if run.inference_id == RunId("run-0")
        ).compute_ms
        == 3051
    )


@pytest.mark.anyio
async def test_a_measured_zero_duration_remains_zero() -> None:
    fixture = long_context(
        runs=1,
        steps_per_run=2,
        messages_per_run=0,
    )
    state = _executing_for(upgraded_state(fixture.state), (0.0, 0.0))
    state = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "turns": tuple(
                        turn.model_copy(update={"requested_at": turn.completed_at})
                        for turn in state.code_runs.turns
                    )
                }
            )
        }
    )
    view = await ObservabilityQueryProvider(
        LongContextObservabilityReads(LongContext(state=state, log={}))
    ).inference_series(LONG_CONTEXT_ID, RunId("run-0"))
    assert view.summary.compute_ms == 0


@pytest.mark.anyio
async def test_a_closed_context_still_shows_its_telemetry() -> None:
    fixture = upgraded(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    record = fixture.state.record.model_copy(
        update={"lifecycle": ContextLifecycle.CLOSED}
    )
    closed = LongContext(
        state=fixture.state.model_copy(update={"record": record}), log=fixture.log
    )
    open_view = await ObservabilityQueryProvider(
        LongContextObservabilityReads(fixture)
    ).context_summary(LONG_CONTEXT_ID)
    closed_view = await ObservabilityQueryProvider(
        LongContextObservabilityReads(closed)
    ).context_summary(LONG_CONTEXT_ID)
    assert closed_view.code_run_count == 2
    assert closed_view.inferences == open_view.inferences

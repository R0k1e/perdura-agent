"""Run telemetry preserves measured duration and an empty Run's lack of it."""

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextObservabilityReads
from perdura.abi.execution.syscall import OperationState
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.primitive.identities import RunId


@pytest.mark.anyio
async def test_an_inference_sums_its_own_recorded_usage_and_operations() -> None:
    fixture = long_context(
        runs=2,
        steps_per_run=4,
        messages_per_run=0,
    )
    run_id = RunId("run-0")
    provider = ObservabilityQueryProvider(LongContextObservabilityReads(fixture))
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
async def test_run_without_steps_spends_zero_and_has_no_compute_measurement() -> None:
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
    reads = LongContextObservabilityReads(LongContext(state=state, log={}))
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
async def test_run_compute_sums_its_own_measured_decision_and_execution_durations() -> (
    None
):
    fixture = long_context(
        runs=2,
        steps_per_run=2,
        messages_per_run=0,
    )
    first, second = fixture.state.steps_of(RunId("run-0"))
    assert first.execution is not None and second.execution is not None
    steps = tuple(
        step.model_copy(
            update={
                "execution": step.execution.model_copy(
                    update={
                        "execution_ms": 51.0 if step.step_id == first.step_id else 0.0
                    }
                )
            }
        )
        if step.step_id in {first.step_id, second.step_id}
        and step.execution is not None
        else step
        for step in fixture.state.steps
    )
    state = fixture.state.model_copy(update={"steps": steps})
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
    first = fixture.state.steps[0]
    assert first.execution is not None
    step = first.model_copy(
        update={"execution": first.execution.model_copy(update={"execution_ms": 0.0})}
    )
    run = fixture.state.runs[0].model_copy(update={"step_ids": (step.step_id,)})
    state = fixture.state.model_copy(
        update={
            "steps": (step,),
            "runs": (run,),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
        }
    )
    view = await ObservabilityQueryProvider(
        LongContextObservabilityReads(LongContext(state=state, log={}))
    ).inference_series(LONG_CONTEXT_ID, run.invocation.run_id)
    assert view.summary.compute_ms == 0

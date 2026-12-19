"""CADOC crossing uses only the owning Context's recorded provider evidence."""

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import validated_conversation_state
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.cadoc_jump import (
    MeasuredStepUsage,
    ordinary_jump_window,
    should_jump,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


def _series(
    start: int,
    count: int,
    *,
    origin_input: int,
    origin_cached: int,
    per_step: int,
) -> tuple[MeasuredStepUsage, ...]:
    samples = []
    for offset in range(count):
        index = start + offset
        prompt = origin_input + offset * per_step
        cached = origin_cached + max(0, offset - 1) * per_step
        samples.append(
            MeasuredStepUsage(
                step_index=index,
                input_tokens=prompt,
                cached_input_tokens=min(cached, prompt),
            )
        )
    return tuple(samples)


@pytest.mark.parametrize(
    ("count", "origin_input", "origin_cached", "per_step", "expected"),
    [
        pytest.param(10, 1000, 800, 100, False, id="short"),
        pytest.param(24, 90000, 5760, 7000, True, id="fat"),
        pytest.param(12, 22000, 5760, 400, False, id="thin"),
    ],
)
@given(start=st.integers(min_value=0, max_value=10000))
@example(start=0)
@example(start=74)
@example(start=138)
def test_series_crossing_is_independent_of_the_absolute_step_index(
    count: int,
    origin_input: int,
    origin_cached: int,
    per_step: int,
    expected: bool,
    start: int,
) -> None:
    samples = _series(
        start,
        count,
        origin_input=origin_input,
        origin_cached=origin_cached,
        per_step=per_step,
    )
    assert should_jump(samples, cycle_start_index=start, bound=10) is expected


def test_missing_cached_tokens_do_not_jump() -> None:
    samples = tuple(
        MeasuredStepUsage(step_index=index, input_tokens=1000 + index * 500)
        for index in range(20)
    )
    assert should_jump(samples, cycle_start_index=0, bound=10) is False


def test_empty_series_does_not_jump() -> None:
    assert should_jump((), cycle_start_index=0, bound=10) is False


def test_zero_growth_does_not_cross() -> None:
    samples = tuple(
        MeasuredStepUsage(
            step_index=index,
            input_tokens=8_000,
            cached_input_tokens=7_000,
        )
        for index in range(20)
    )
    assert should_jump(samples, cycle_start_index=0, bound=10) is False


def _fat_context(count: int) -> tuple[tuple[StepProjection, ...], ContextState]:
    context_id = ContextId("context-cadoc")
    run_id = RunId("run-cadoc")
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="CADOC",
                instructions="Measured crossing",
            ),
        )
    )
    initial = admit_run(
        initial,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("admission"),
        ),
        ContextLineage(nodes=(initial.record,)),
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    samples = _series(
        0, count, origin_input=90_000, origin_cached=5_760, per_step=7_000
    )
    steps = tuple(
        StepProjection(
            step_id=StepId(f"step-{index}"),
            context_id=context_id,
            run_id=run_id,
            seq=StepSeq(index),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId(f"step-{index}-started"),
            started_at=OccurredAt(float(index)),
            inbox_message_ids=(),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            terminal_message_id=MessageId(f"step-{index}-ended"),
            terminal_at=OccurredAt(float(index) + 0.5),
            retained_turn_window=RetainedTurnWindow.jumping(
                bound=10, ceiling=40, floor=0
            ),
        )
        for index in range(count)
    )
    operations = tuple(
        OperationRecord(
            host_handle_source_operation_id=None,
            operation_id=OperationId(f"op-{sample.step_index}"),
            context_id=context_id,
            run_id=run_id,
            origin=StepOperationOrigin(step_id=StepId(f"step-{sample.step_index}")),
            request=SyscallRequest(
                name=MODEL_INFER_SYSCALL,
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            request_message_id=MessageId(f"op-{sample.step_index}-requested"),
            requested_at=OccurredAt(float(sample.step_index)),
            deadline_at=None,
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            terminal_message_id=MessageId(f"op-{sample.step_index}-settled"),
            terminal_at=OccurredAt(float(sample.step_index) + 0.1),
            result=SyscallResult(
                value=ModelCompletion(
                    content="ok",
                    usage=UsageMetrics(
                        input_tokens=sample.input_tokens,
                        output_tokens=1,
                        cached_input_tokens=sample.cached_input_tokens,
                    ),
                    finish_reason="stop",
                ).model_dump(mode="json")
            ),
        )
        for sample in samples
    )
    run = initial.run(run_id).model_copy(
        update={
            "phase": RunPhase.RUNNING,
            "attempt": AttemptOrdinal(1),
            "step_ids": tuple(step.step_id for step in steps),
            "started_at": OccurredAt(0),
        }
    )
    state = validated_conversation_state(
        initial,
        {
            "runs": (run,),
            "steps": steps,
            "operations": OperationState(operations=operations),
        },
    )
    return steps, state


def test_ordinary_jump_window_follows_the_ceiling_span_without_usage() -> None:
    steps, state = _fat_context(1)
    state = state.model_copy(update={"operations": OperationState()})
    window = RetainedTurnWindow.jumping(bound=10, ceiling=40, floor=0)
    next_window = ordinary_jump_window(
        state,
        current_window=window,
        next_index=15,
        prior_steps=steps,
    )
    assert next_window.floor == 0
    assert next_window is window


def test_ordinary_jump_window_jumps_on_cadoc_before_the_ceiling() -> None:
    steps, state = _fat_context(24)
    window = RetainedTurnWindow.jumping(bound=10, ceiling=40, floor=0)
    assert window.advance(24).floor == 0
    next_window = ordinary_jump_window(
        state,
        current_window=window,
        next_index=24,
        prior_steps=steps,
    )
    assert next_window.floor == window.jump_to_bound(24).floor
    assert window.floor == 0

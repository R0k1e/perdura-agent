"""Native Run budget crossings preserve measured anchors and append-only windows."""

from __future__ import annotations

import pytest
from helpers.conversation_state import conversation_of
from helpers.long_context_history import MODEL_ID, long_context
from helpers.namespace_snapshots import (
    namespace_observation,
    namespace_snapshot,
    retained_turn,
)
from helpers.native_run_communication import FamilyContext
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallResult,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.code_history_state import advance_code_history_window
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.execution.step_prompt_record import derive_step_prompt_record
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.execution.usage import (
    most_recent_measured_input_tokens,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.context_budget_unrelievable import (
    RecordContextBudgetUnrelievable,
)
from perdura.kernel.run.continuation import RunContinuation
from perdura.kernel.run.continuation_planner import (
    CurrentStateRunContinuationPlanner,
    RunStepAdmission,
)
from perdura.kernel.run.maintenance_continuation import no_maintenance_continuation
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.special_requests import RequestRunCompression
from perdura.kernel.run.transcript import run_generation_turns
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_BOUND = 10
_CEILING = 40
_CONTEXT_WINDOW = 128_000
_OBSERVATION_CHARACTERS = 30_000
# A failed Compression turn contributes its failure fact. This measured
# anchor stays above the fit after that turn and the indexed jump.
_UNRELIEVABLE_INPUT_TOKENS = 57_000


def _fixture(
    step_count: int,
    *,
    measured_input_tokens: int | None = None,
    recorded_floor: int = 0,
    growth: bool = False,
    crossings: tuple[ContextBudgetCrossing, ...] = (),
    unbounded: bool = False,
) -> ContextState:
    recorded = long_context(
        runs=1, steps_per_run=step_count + 1, messages_per_run=0
    ).state
    steps = recorded.steps[:-1]
    run = recorded.runs[0]
    turns = tuple(
        retained_turn(
            str(run.invocation.run_id), index, mailbox='{"text":"m"}', completion=None
        ).model_copy(update={"observations_content": "o" * _OBSERVATION_CHARACTERS})
        for index in range(step_count)
    )
    prompts = []
    operations = []
    for index, step in enumerate(steps):
        operation = recorded.operations.operations[0].model_copy(
            update={
                "operation_id": OperationId(
                    derive_operation_id(
                        step_id=str(step.step_id),
                        operation_ordinal=DECISION_OPERATION_ORDINAL,
                    )
                ),
                "origin": StepOperationOrigin(step_id=step.step_id),
                "request_message_id": MessageId(f"decision-{index}"),
            }
        )
        retained = turns[recorded_floor:index] if growth else turns[:index]
        snapshot = namespace_snapshot(
            observation=namespace_observation(total_bytes=0),
            mailbox='{"text":"m"}',
            retained=retained,
        ).model_copy(
            update={
                "observations_content": "o" * _OBSERVATION_CHARACTERS,
                "current_step_index": StepSeq(index),
                "current_inbox_message_ids": step.inbox_message_ids,
            }
        )
        prompts.append(derive_step_prompt_record(snapshot, step_id=step.step_id))
        operation = operation.model_copy(
            update={
                "phase": OperationPhase.REQUEST_COMMITTED,
                "outcome": None,
                "terminal_message_id": None,
                "terminal_at": None,
                "result": None,
            }
        )
        if measured_input_tokens is not None and index == step_count - 1:
            completion = ModelCompletion(
                content=f"Step {index} done.",
                finish_reason="stop",
                usage=UsageMetrics(
                    input_tokens=measured_input_tokens,
                    cached_input_tokens=0,
                    output_tokens=1,
                    total_tokens=measured_input_tokens + 1,
                ),
            )
            operation = operation.model_copy(
                update={
                    "phase": OperationPhase.SETTLED,
                    "outcome": OperationOutcome.SUCCEEDED,
                    "terminal_message_id": MessageId(f"measured-{index}"),
                    "terminal_at": OccurredAt(100 + index),
                    "result": SyscallResult(value=completion.model_dump(mode="json")),
                }
            )
        operations.append(operation)
    window = (
        RetainedTurnWindow.unbounded()
        if unbounded
        else RetainedTurnWindow.jumping(
            bound=_BOUND, ceiling=_CEILING, floor=recorded_floor
        )
    )
    history = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=steps[-1].seq,
        retained_turn_window=window,
        steps=steps[:-1],
    )
    current_run = run.model_copy(
        update={"step_ids": tuple(step.step_id for step in steps)}
    )
    return ContextState.model_validate(
        recorded.model_copy(
            update={
                "runs": (current_run,),
                "steps": steps,
                "operations": OperationState(operations=tuple(operations)),
                "step_prompts": StepPromptState(records=tuple(prompts)),
                "conversation": conversation_of(
                    steps,
                    code_history=history,
                    latest_window=window,
                    crossings=crossings,
                ),
            }
        ).model_dump(mode="python")
    )


def _planner(
    *,
    isolate_from_maintenance: bool = False,
    keep_steps: int = 1,
    context_window: int = _CONTEXT_WINDOW,
    window: RetainedTurnWindow | None = None,
    mode: CompactablePrefixMode = CompactablePrefixMode.CODE_HISTORY_INDEX,
) -> CurrentStateRunContinuationPlanner:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    options = (
        {"maintenance_planner": no_maintenance_continuation}
        if isolate_from_maintenance
        else {}
    )
    return CurrentStateRunContinuationPlanner(
        message_definitions=definitions,
        retained_turn_window=(
            RetainedTurnWindow.jumping(bound=_BOUND, ceiling=_CEILING, floor=0)
            if window is None
            else window
        ),
        compactable_prefix_mode=mode,
        context_budget_measured_factor=0.95,
        context_budget_estimated_factor=0.92,
        model_context_windows={MODEL_ID: context_window},
        code_context_keep_steps=keep_steps,
        replay_retained_calls=False,
        **options,
    )


def _plan(
    state: ContextState,
    planner: CurrentStateRunContinuationPlanner,
    run: RunRecord | None = None,
):
    run = state.runs[0] if run is None else run
    return planner.plan(
        state,
        run,
        enabling_message_id=state.steps[-1].terminal_message_id,
        occurred_at=state.steps[-1].terminal_at,
    )


@pytest.mark.anyio
async def test_large_observations_under_budget_keep_the_floor() -> None:
    state = _fixture(9)
    admission = _plan(state, _planner())
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor == 0


@pytest.mark.anyio
async def test_large_observations_under_budget_keep_the_floor_with_measured_tokens() -> (
    None
):
    state = _fixture(9, measured_input_tokens=67000)
    assert most_recent_measured_input_tokens(state, MODEL_ID) == 67000
    admission = _plan(state, _planner())
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor == 0


@pytest.mark.anyio
async def test_a_crossing_the_bound_answers_jumps_directly_with_the_fallback_anchor() -> (
    None
):
    state = _fixture(15)
    admission = _plan(state, _planner(isolate_from_maintenance=True))
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.bound == _BOUND
    assert admission.retained_turn_window.ceiling == _CEILING
    assert admission.retained_turn_window.floor == 5
    assert state.conversation.context_budget_crossings == ()


@pytest.mark.anyio
async def test_a_budget_jump_without_headroom_takes_no_maintenance_first() -> None:
    state = _fixture(15, measured_input_tokens=113000)
    assert most_recent_measured_input_tokens(state, MODEL_ID) == 113000
    admission = _plan(state, _planner())
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor == 5


def _after_compression(state: ContextState) -> ContextState:
    """The same conversation whose latest Step was a Compression Step that
    failed, so its turn stays and no other compaction is available now."""

    last = state.steps[-1]
    assert last.terminal is not None
    last = last.model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "terminal": last.terminal.model_copy(
                update={
                    "kind": StepTerminalKind.FAILED,
                    "output": None,
                    "error": StepError(
                        category=ErrorCategory.INPUT_VALIDATION,
                        developer=DeveloperDiagnostic(summary="not shorter"),
                        agent_sentence="not shorter",
                        location="test",
                    ),
                    "failure_origin": StepFailureOrigin.LIVE,
                }
            ),
        }
    )
    return state.model_copy(update={"steps": (*state.steps[:-1], last)})


@pytest.mark.anyio
async def test_a_crossing_the_jump_cannot_answer_compacts_what_it_evicts() -> None:
    state = _fixture(15, measured_input_tokens=55000)
    continuation = _plan(
        state, _planner(context_window=40_000, isolate_from_maintenance=True)
    )
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.source_step_range.start_step_index == StepSeq(0)
    assert request.plan.source_step_range.end_step_index <= StepSeq(4)


@pytest.mark.anyio
async def test_an_unrelievable_crossing_records_its_projection_and_lands_at_the_fit() -> (
    None
):
    state = _after_compression(
        _fixture(15, measured_input_tokens=_UNRELIEVABLE_INPUT_TOKENS)
    )
    planner = _planner(context_window=40_000)
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    assert isinstance(continuation.command.data, RecordContextBudgetUnrelievable)
    recorded = continuation.command.data.crossing
    assert recorded.step_index == StepSeq(15)
    assert recorded.context_window == 40_000
    assert recorded.projected_tokens > 40_000 * 0.92
    family = FamilyContext(state)
    await family.submit(continuation.command)
    admission = _plan(family.state, planner)
    assert isinstance(admission, RunStepAdmission)
    floor = admission.retained_turn_window.floor
    assert floor is not None
    assert 5 < floor < 15


@pytest.mark.anyio
async def test_steady_growth_jumps_rarely_and_only_appends_between_moves() -> None:
    floors: list[int] = []
    retained_sequences: list[tuple[int, ...]] = []
    recorded_floor = 0
    crossings = ()
    planner = _planner(isolate_from_maintenance=True, keep_steps=1000)
    for step_count in range(1, 41):
        state = _fixture(
            step_count,
            recorded_floor=recorded_floor,
            growth=True,
            crossings=crossings,
        )
        admission = _plan(state, planner)
        if isinstance(admission, RunContinuation):
            assert isinstance(admission.command.data, RecordContextBudgetUnrelievable)
            family = FamilyContext(state)
            await family.submit(admission.command)
            state = family.state
            crossings = state.conversation.context_budget_crossings
            admission = _plan(state, planner)
        assert isinstance(admission, RunStepAdmission)
        window = admission.retained_turn_window
        recorded_floor = int(window.floor or 0)
        floors.append(recorded_floor)
        turns = run_generation_turns(
            state, prior_steps=state.steps, history=state.conversation.code_history
        )
        retained_sequences.append(
            tuple(int(turn.step_index) for turn in window.retain(turns))
        )
    for index in range(1, len(floors)):
        if floors[index] != floors[index - 1]:
            assert index + 1 >= len(floors) or floors[index + 1] == floors[index]
        else:
            previous_sequence = retained_sequences[index - 1]
            current_sequence = retained_sequences[index]
            assert current_sequence[: len(previous_sequence)] == previous_sequence


@pytest.mark.anyio
async def test_a_later_run_reads_the_crossing_an_earlier_run_recorded() -> None:
    """The crossing and the floor it moved belong to the conversation: a Run
    admitted after the recording Run settled lands at the same fit and records
    no second crossing."""

    state = _after_compression(
        _fixture(15, measured_input_tokens=_UNRELIEVABLE_INPUT_TOKENS)
    )
    planner = _planner(context_window=40_000)
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    family = FamilyContext(state)
    await family.submit(continuation.command)
    recorded = family.state
    continuing = _plan(recorded, planner)
    assert isinstance(continuing, RunStepAdmission)
    first = recorded.runs[0]
    settled = first.model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "settled_at": OccurredAt(1_000),
            "transition_message_id": MessageId("first-run-settled"),
            "transitioned_at": OccurredAt(1_000),
        }
    )
    later = first.model_copy(
        update={
            "invocation": first.invocation.model_copy(
                update={
                    "run_id": RunId("later-run"),
                    "operation_id": OperationId("later-run-admission"),
                }
            ),
            "step_ids": (),
            "transition_message_id": MessageId("later-run-started"),
        }
    )
    handed_over = ContextState.model_validate(
        recorded.model_copy(update={"runs": (settled, later)}).model_dump(mode="python")
    )

    admission = _plan(handed_over, planner, later)

    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window == continuing.retained_turn_window
    assert (
        handed_over.conversation.context_budget_crossings
        == recorded.conversation.context_budget_crossings
    )


_SUMMARY = CompactablePrefixMode.RETAINED_TURNS_SUMMARY


def _with_summary(state: ContextState, *, through: int) -> ContextState:
    """The conversation after a Compression Step summarized Steps 0-through,
    that Step being the latest one."""

    last = state.steps[-1].model_copy(update={"mode": StepMode.COMPRESSION})
    return state.model_copy(
        update={
            "steps": (*state.steps[:-1], last),
            "conversation": state.conversation.model_copy(
                update={
                    "code_history": CodeHistoryState(
                        compacted_text="What the early Steps printed.",
                        compacted_until_step_index=StepSeq(through),
                        compacted_prefix_mode=_SUMMARY,
                    )
                }
            ),
        }
    )


@pytest.mark.anyio
async def test_an_unbounded_crossing_summarizes_every_turn_before_the_step() -> None:
    state = _fixture(20, measured_input_tokens=150_000, unbounded=True)
    planner = _planner(
        isolate_from_maintenance=True,
        keep_steps=10,
        window=RetainedTurnWindow.unbounded(),
        mode=_SUMMARY,
    )
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.mode is _SUMMARY
    assert request.plan.keep_steps == 0
    assert request.plan.source_step_range.start_step_index == StepSeq(0)
    assert request.plan.source_step_range.end_step_index == StepSeq(19)


@pytest.mark.anyio
async def test_an_unbounded_crossing_a_summary_cannot_answer_narrows_one_prompt() -> (
    None
):
    state = _after_compression(
        _fixture(20, measured_input_tokens=150_000, unbounded=True)
    )
    planner = _planner(
        context_window=40_000, window=RetainedTurnWindow.unbounded(), mode=_SUMMARY
    )
    crossing = _plan(state, planner)
    assert isinstance(crossing, RunContinuation)
    assert isinstance(crossing.command.data, RecordContextBudgetUnrelievable)
    family = FamilyContext(state)
    await family.submit(crossing.command)
    admission = _plan(family.state, planner)
    assert isinstance(admission, RunStepAdmission)
    narrowed = admission.retained_turn_window
    assert narrowed.mode is RetainedTurnWindowMode.BOUNDED
    assert narrowed.bound is not None and narrowed.bound < 20


@pytest.mark.anyio
async def test_a_summarizing_jump_asks_for_the_summary_of_what_it_evicts() -> None:
    state = _fixture(6)
    planner = _planner(
        isolate_from_maintenance=True,
        window=RetainedTurnWindow.jumping(bound=2, ceiling=4, floor=0),
        mode=_SUMMARY,
    )
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.mode is _SUMMARY
    # The Step after the Compression Step lands at floor 5, so the summary
    # covers every turn below it and the window's turns stay raw.
    assert request.plan.source_step_range.end_step_index == StepSeq(4)
    assert request.plan.keep_steps == 1


@pytest.mark.anyio
async def test_after_its_summary_a_summarizing_floor_lands_where_the_summary_ends() -> (
    None
):
    state = _with_summary(_fixture(7), through=4)
    planner = _planner(
        isolate_from_maintenance=True,
        window=RetainedTurnWindow.jumping(bound=2, ceiling=4, floor=0),
        mode=_SUMMARY,
    )
    admission = _plan(state, planner)
    assert isinstance(admission, RunStepAdmission)
    window = admission.retained_turn_window
    assert window.floor == 5
    history = advance_code_history_window(
        state.conversation.code_history,
        current_step_index=StepSeq(7),
        retained_turn_window=window,
        steps=state.steps,
    )
    assert history.raw_tail == ()


@pytest.mark.anyio
@pytest.mark.parametrize("shape", ["unbounded", "indexed", "summarized"])
@pytest.mark.parametrize("compression_just_ran", [False, True])
async def test_a_crossing_that_does_not_fit_is_never_admitted_silently(
    shape: str, compression_just_ran: bool
) -> None:
    state = _fixture(
        15,
        measured_input_tokens=_UNRELIEVABLE_INPUT_TOKENS,
        unbounded=shape == "unbounded",
    )
    if compression_just_ran:
        state = _after_compression(state)
    planner = _planner(
        isolate_from_maintenance=True,
        context_window=40_000,
        window=RetainedTurnWindow.unbounded() if shape == "unbounded" else None,
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX
        if shape == "indexed"
        else _SUMMARY,
    )
    outcome = _plan(state, planner)
    assert isinstance(outcome, RunContinuation)
    expected = (
        RecordContextBudgetUnrelievable
        if compression_just_ran
        else RequestRunCompression
    )
    assert isinstance(outcome.command.data, expected)

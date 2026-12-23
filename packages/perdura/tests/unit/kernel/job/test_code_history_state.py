"""Run-owned persisted Code History, bounded windows and exact compaction."""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    project_context_batch,
    state_with_active_step,
)
from helpers.historical_step_commands import StartStep
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import (
    CodeHistoryEntry,
    CodeHistoryState,
    apply_code_history_compaction,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionResult,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.code_history_state import (
    advance_code_history_window,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.special_requests import RequestRunCompression
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError


@pytest.mark.parametrize("missing_field", ("mode", "source_characters"))
def test_a_recorded_compaction_plan_requires_its_current_dimensions(
    missing_field: str,
) -> None:
    recorded = _compression_plan().model_dump(mode="json")
    del recorded[missing_field]

    with pytest.raises(ValidationError) as refused:
        CodeHistoryCompactionPlan.model_validate(recorded)

    assert refused.value.errors()[0]["loc"] == (missing_field,)
    assert refused.value.errors()[0]["type"] == "missing"


def _step(
    index: int,
    *,
    failed: bool = False,
    code: bool = True,
    mode: StepMode = StepMode.NORMAL,
    failure_location: str = "agent_code:2",
    stated_sentence: str | None = None,
) -> StepProjection:
    tool_calls = (
        ToolCallRecord(
            tool_name="mail.send",
            invocation_key=f"action-{index}",
            args={},
            result={"external_ref": f"message-{index}"},
            duration_ms=1.0,
        ),
        ToolCallRecord(
            tool_name="mail.preview",
            invocation_key=f"failed-action-{index}",
            args={},
            result=None,
            duration_ms=1.0,
            error="preview failed",
        ),
    )
    output = StepOutput(value=python_value_ref("step-output"))
    terminal = StepTerminal(
        kind=StepTerminalKind.FAILED if failed else StepTerminalKind.COMPLETED,
        output=None if failed else output,
        error=(
            StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                # Developer text that differs from the sentence: an entry that
                # states it would be reading the wrong field.
                developer=DeveloperDiagnostic(
                    summary="[committed_step] Line 2 failed; operation_id='op-2'"
                ),
                location=failure_location,
                agent_sentence=stated_sentence or "Line 2 failed",
                expected=stated_sentence is not None,
                stated_by_tool_result=stated_sentence is not None,
            )
            if failed
            else None
        ),
        execution_result=None,
        failure_origin=StepFailureOrigin.LIVE if failed else None,
    )
    return StepProjection(
        step_id=StepId(f"step-{index}"),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"step-{index}-started"),
        started_at=OccurredAt(float(index + 1)),
        inbox_message_ids=(),
        mode=mode,
        execution=(
            StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=CONTEXT_ID,
                    run_id=RUN_ID,
                    step_id=StepId(f"step-{index}"),
                    step_index=index,
                ),
                canonical_code=f"value_{index} = {index}\nraise RuntimeError()\n",
                execution_result=None if failed else output,
                text_output=StepTextOutput(),
                tool_calls=tool_calls,
            )
            if code
            else None
        ),
        terminal_message_id=MessageId(f"step-{index}-terminal"),
        terminal_at=OccurredAt(float(index + 2)),
        terminal=terminal,
    )


_STEP_27_CODE = (
    "rows = _pending_rows\n"
    'tagged = [r for r in rows if r["tags"]]\n'
    'await ops_channel.send(text="writing")\n'
    "seen = set()\n"
    "for row in tagged:\n"
    '    seen.add(row["path"])\n'
    '    await wiki.write(path=row["path"], tags=row["tags"], title=row["t"])\n'
    'await ops_channel.send(text="done")'
)


# These Steps are identical filler for the code-history window; the
# no-progress limit is not what this module is about.
_EXECUTION_CONFIG = ExecutionConfig(
    runtime_operation_timeout_seconds=30, max_code_runs_without_progress=1_000
)


def _apply(state: ContextState, name: str, command) -> ContextState:
    definition = next(
        item for item in context_commands(_EXECUTION_CONFIG) if str(item.name) == name
    )
    assert definition.authorizer(command, state)
    return project_context_batch(state, definition.decision(command, state))


def _finish_active(
    state: ContextState, *, compacted: str | None = None
) -> ContextState:
    step = state.active_step(RUN_ID)
    assert step is not None
    output = StepOutput(value=None)
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=step.step_id,
            step_index=int(step.seq),
        ),
        canonical_code=f"value_{int(step.seq)} = {int(step.seq)}\nraise RuntimeError()\n",
        execution_result=output,
        text_output=StepTextOutput(),
        code_history_compaction_result=compacted,
    )
    return _apply(
        state,
        "run.record_step_exit",
        RecordStepExit(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=step.step_id,
            attempt=step.attempt,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED, output=output, error=None
            ),
            transition=RunContinue(),
            execution=execution,
            message_id=MessageId(f"exit-{int(step.seq)}"),
            occurred_at=OccurredAt(10 + int(step.seq) * 2),
            source=SOURCE,
        ),
    )


def _start_next(
    state: ContextState,
    *,
    window: RetainedTurnWindow,
    mode: StepMode = StepMode.NORMAL,
    plan: CodeHistoryCompactionPlan | None = None,
) -> ContextState:
    run = run_by_id(state, RUN_ID)
    index = state.next_step_seq()
    lane = pending_lane_from(context_message_registry())
    return _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=StepId(f"step-{int(index)}"),
            seq=index,
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(state, run, mode, lane),
            wake_message_ids=next_step_wake_message_ids(
                state, run, lane, context_message_registry()
            ),
            mode=mode,
            retained_turn_window=window,
            code_history_compaction=plan,
            message_id=MessageId(f"start-{int(index)}"),
            occurred_at=OccurredAt(9 + int(index) * 2),
            source=SOURCE,
        ),
    )


def _ended_context(count: int) -> ContextState:
    assert count > 0
    state = state_with_active_step()
    for index in range(count):
        if index:
            state = _start_next(state, window=RetainedTurnWindow.unbounded())
        state = _finish_active(state)
    return state


def _compression_plan() -> CodeHistoryCompactionPlan:
    return CodeHistoryCompactionPlan(
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        source_characters=0,
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(0),
        ),
        keep_steps=0,
    )


def test_compression_request_rejects_foreign_task_lineage() -> None:
    state = _ended_context(1)
    original = state.model_dump(mode="python")
    command = RequestRunCompression(
        context_id=CONTEXT_ID,
        run_id=RunId("foreign-run"),
        plan=_compression_plan(),
        message_id=MessageId("foreign-request"),
        occurred_at=OccurredAt(20),
        source=SOURCE,
    )
    definition = next(
        item
        for item in context_commands(_EXECUTION_CONFIG)
        if str(item.name) == "run.request_compression"
    )
    with pytest.raises(ValueError, match="Run is absent: foreign-run"):
        definition.decision(command, state)
    assert not definition.authorizer(
        command.model_copy(update={"context_id": ContextId("foreign-context")}), state
    )
    assert state.model_dump(mode="python") == original


def test_compression_request_rejects_ambiguous_direct_and_lineage_requests() -> None:
    state = _ended_context(1)
    command = RequestRunCompression(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        plan=_compression_plan(),
        message_id=MessageId("compression-request"),
        occurred_at=OccurredAt(20),
        source=SOURCE,
    )
    pending = _apply(state, "run.request_compression", command)
    original = pending.model_dump(mode="python")
    with pytest.raises(ValueError, match="already has this special request pending"):
        _apply(
            pending,
            "run.request_compression",
            command.model_copy(
                update={
                    "message_id": MessageId("second-request"),
                    "plan": command.plan.model_copy(update={"keep_steps": 1}),
                }
            ),
        )
    assert pending.model_dump(mode="python") == original


def test_completed_compaction_step_atomically_replaces_the_persisted_prefix() -> None:
    state = _ended_context(5)
    plan = CodeHistoryCompactionPlan(
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        source_characters=0,
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        keep_steps=2,
    )
    requested = _apply(
        state,
        "run.request_compression",
        RequestRunCompression(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            plan=plan,
            message_id=MessageId("compression-request"),
            occurred_at=OccurredAt(20),
            source=SOURCE,
        ),
    )
    opened = _start_next(
        requested,
        window=RetainedTurnWindow.bounded(0),
        mode=StepMode.COMPRESSION,
        plan=plan,
    )
    active = opened.active_step(RUN_ID)
    assert active is not None and active.code_history_compaction == plan
    settled = _finish_active(opened, compacted="Steps 0-2 initialize the workflow.")
    compacted = settled.conversation.code_history
    assert compacted.compacted_until_step_index == StepSeq(2)
    assert compacted.compacted_text == "Steps 0-2 initialize the workflow."
    assert tuple(int(entry.step_index) for entry in compacted.raw_tail) == (3, 4)
    assert requested.conversation.code_history.compacted_until_step_index is None


def test_reduce_job_code_history_records_the_task_s_latest_window() -> None:
    state = _ended_context(9)
    window = RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=3
    )
    opened = _start_next(state, window=window)
    assert opened.conversation.latest_window == window
    active = opened.active_step(RUN_ID)
    assert active is not None and active.retained_turn_window == window


def test_the_latest_window_advances_with_each_further_step_started() -> None:
    state = _ended_context(9)
    first_window = RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=0
    )
    state = _start_next(state, window=first_window)
    assert state.conversation.latest_window == first_window
    for index in range(9, 31):
        state = _finish_active(state)
        state = _start_next(
            state,
            window=(
                RetainedTurnWindow(
                    mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=21
                )
                if index == 30
                else first_window
            ),
        )
    assert state.conversation.latest_window == RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=21
    )


def test_window_advance_appends_only_newly_evicted_code_bearing_steps() -> None:
    steps = (_step(0), _step(1, code=False), _step(2, failed=True), _step(3))

    first = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(3),
        retained_turn_window=RetainedTurnWindow.bounded(2),
        steps=steps,
    )
    second = advance_code_history_window(
        first,
        current_step_index=StepSeq(5),
        retained_turn_window=RetainedTurnWindow.bounded(2),
        steps=steps,
    )

    assert tuple(int(entry.step_index) for entry in first.raw_tail) == (0,)
    assert tuple(int(entry.step_index) for entry in second.raw_tail) == (0, 2)
    failed = second.raw_tail[-1]
    assert failed.executed_line_count == 1
    assert failed.failure_summary == "Line 2 failed"


def test_window_replay_appends_one_code_bearing_step_exactly_once() -> None:
    steps = (_step(0), _step(1), _step(2))

    advanced = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(3),
        retained_turn_window=RetainedTurnWindow.bounded(2),
        steps=steps,
    )
    replayed = advance_code_history_window(
        advanced,
        current_step_index=StepSeq(3),
        retained_turn_window=RetainedTurnWindow.bounded(2),
        steps=steps,
    )

    history = replayed
    assert tuple(entry.step_id for entry in history.raw_tail) == (StepId("step-0"),)
    assert history.raw_tail[0].canonical_code == ("value_0 = 0\nraise RuntimeError()\n")
    assert replayed == advanced


def test_window_replay_skips_steps_already_covered_by_compacted_cursor() -> None:
    steps = tuple(_step(index) for index in range(5))
    state = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(5),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=steps,
    )
    compacted = apply_code_history_compaction(
        state,
        result=CodeHistoryCompactionResult(
            source_step_range=CodeHistorySourceRange(
                start_step_index=StepSeq(0),
                end_step_index=StepSeq(2),
            ),
            range_anchored_intent_index="Steps 0-2 initialized the workflow.",
        ),
        keep_steps=2,
    )

    replayed = advance_code_history_window(
        compacted,
        current_step_index=StepSeq(5),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=steps,
    )
    advanced = advance_code_history_window(
        compacted,
        current_step_index=StepSeq(6),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=(*steps, _step(5)),
    )

    assert replayed == compacted
    assert tuple(int(entry.step_index) for entry in advanced.raw_tail) == (3, 4, 5)


def _five_evicted_steps() -> CodeHistoryState:
    return advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(6),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=tuple(_step(index) for index in range(5)),
    )


def test_context_compaction_step_never_enters_normal_code_history() -> None:
    state = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(2),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=(_step(0, mode=StepMode.COMPRESSION),),
    )

    assert state.raw_tail == ()


def _property_entry(index: int, *, failed: bool) -> CodeHistoryEntry:
    intent = f"intent for step {index}" if index % 2 == 0 else None
    if not failed:
        return CodeHistoryEntry(
            step_id=StepId(f"prop-step-{index}"),
            step_index=StepSeq(index),
            canonical_code=f"value_{index} = {index}",
            terminal_outcome=StepTerminalKind.COMPLETED,
            intent_summary=intent,
        )
    return CodeHistoryEntry(
        step_id=StepId(f"prop-step-{index}"),
        step_index=StepSeq(index),
        canonical_code=f"value_{index} = {index}\nraise RuntimeError('boom {index}')",
        terminal_outcome=StepTerminalKind.FAILED,
        intent_summary=intent,
        failure_location="generated.py:2",
        failure_summary=f"RuntimeError: boom {index}",
        executed_line_count=1,
    )


def test_a_failure_its_tool_result_stated_is_remembered_as_that_sentence() -> None:
    """EXPFAIL-READERS-001: once the Step leaves the retained window its tool
    result row is gone too, so this entry is the only surviving account of the
    failure -- and it states the Agent sentence, not the developer text."""
    steps = (
        _step(0, failed=True, stated_sentence='complete() refused for "ship it".'),
        _step(1, failed=True),
        _step(2),
        _step(3),
    )

    history = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(4),
        retained_turn_window=RetainedTurnWindow.bounded(2),
        steps=steps,
    )

    stated, unstated = history.raw_tail
    assert stated.failure_summary == 'complete() refused for "ship it".'
    assert unstated.failure_summary == "Line 2 failed"


def test_window_advance_draws_no_boundary_for_a_kernel_refusal_location() -> None:
    """A kernel-internal location embedding a colon and digits is not misread
    as an Agent code line number -- the regression guard for the regex
    hardening, exercised through the exact production path (`code_history_entry_from_step`
    via `advance_code_history_window`), not a direct call to the private
    computation that used to live here."""
    steps = (_step(0, failed=True, failure_location="commands.py:123:helper"),)

    advanced = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(1),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=steps,
    )

    failed = advanced.raw_tail[-1]
    assert failed.executed_line_count is None


def test_no_code_failed_step_is_excluded_during_window_advance_and_replay() -> None:
    failed_without_code = _step(0, failed=True, code=False)

    advanced = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(2),
        retained_turn_window=RetainedTurnWindow.bounded(1),
        steps=(failed_without_code,),
    )
    replayed = advance_code_history_window(
        advanced,
        current_step_index=StepSeq(2),
        retained_turn_window=RetainedTurnWindow.bounded(1),
        steps=(failed_without_code,),
    )

    assert advanced.raw_tail == ()
    assert replayed == advanced

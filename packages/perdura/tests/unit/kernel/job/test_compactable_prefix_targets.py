"""One compactable-prefix authority, read through both of its configurations.

A bounded window with a retrievable past indexes Code History; every other run
summarizes its retained turns instead: without retrieval nothing could read the
index back, and an unbounded window never evicts a Step into Code History.
These state what the two modes share -- the prefix rule, the trigger, the
rendered source -- and the two things they do not: what the replacement is
rendered into, and which source the "strictly shorter" proof reads.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.app.ablation_surfaces import (
    compactable_prefix_mode,
    retained_turn_window,
)
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.execution.code_history import (
    CodeHistoryState,
    apply_compacted_prefix,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionResult,
    CodeHistorySourceRange,
    CompactablePrefixMode,
    CompactionReplacement,
    CompactionTarget,
)
from perdura.kernel.execution.code_history_state import (
    CompactionNotShorter,
    advance_code_history_window,
    compacted_code_history,
    complete_code_history_compaction,
    render_code_history,
    render_compacted_transcript,
)
from perdura.kernel.execution.compactable_prefix import (
    CompactableSource,
    CompactableSourceEntry,
    build_compaction_request,
    compaction_budget_crossed,
    plan_compactable_prefix,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT = LONG_CONTEXT_ID
_RUN = RunId("run-0")
_SUMMARY = "Steps 0-2 gathered the inputs."


def _source(mode: CompactablePrefixMode, *, count: int) -> CompactableSource:
    return CompactableSource(
        mode=mode,
        entries=tuple(
            CompactableSourceEntry(
                step_index=StepSeq(index),
                rendered_text=f"entry {index}",
            )
            for index in range(count)
        ),
    )


def _normal_step(index: int) -> StepProjection:
    output = StepOutput(value=python_value_ref("step-output"))
    return StepProjection(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=StepId(f"{_RUN}:step-{index}"),
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        mode=StepMode.NORMAL,
        started_message_id=MessageId(f"{_RUN}:step-{index}:started"),
        inbox_message_ids=(),
        started_at=OccurredAt(float(index)),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=runtime_context(
                context_id=_CONTEXT,
                run_id=_RUN,
                step_id=StepId(f"{_RUN}:step-{index}"),
                step_index=index,
            ),
            canonical_code=f"value = {index}\n",
            execution_result=output,
            text_output="",
        ),
        terminal_message_id=MessageId(f"{_RUN}:step-{index}:terminal"),
        terminal_at=OccurredAt(float(index) + 0.5),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=output,
            error=None,
        ),
    )


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_the_code_history_index_needs_a_bounded_window_and_a_retrievable_past(
    level: AblationLevel,
) -> None:
    policy = AblationPolicy(level=level)
    mode = compactable_prefix_mode(
        policy,
        window=retained_turn_window(
            policy, observation_window=10, observation_window_ceiling=30
        ),
    )

    if policy.context_bounded and policy.past_is_retrievable:
        assert mode is CompactablePrefixMode.CODE_HISTORY_INDEX
        assert mode.target is CompactionTarget.CODE_HISTORY
        assert mode.replacement is CompactionReplacement.RANGE_ANCHORED_INDEX
    else:
        assert mode is CompactablePrefixMode.RETAINED_TURNS_SUMMARY
        assert mode.target is CompactionTarget.RETAINED_TURNS
        assert mode.replacement is CompactionReplacement.SUMMARY_DISCARD


def test_an_unbounded_window_never_selects_an_index_that_cannot_fill() -> None:
    retrievable = compactable_prefix_mode(
        AblationPolicy(), window=RetainedTurnWindow.unbounded()
    )

    assert retrievable is CompactablePrefixMode.RETAINED_TURNS_SUMMARY


@pytest.mark.parametrize("mode", list(CompactablePrefixMode))
def test_both_modes_select_the_same_prefix_and_render_the_same_source(
    mode: CompactablePrefixMode,
) -> None:
    source = _source(mode, count=5)

    plan = plan_compactable_prefix(source, keep_steps=2)

    assert plan is not None
    assert plan.mode is mode
    assert plan.source_step_range == CodeHistorySourceRange(
        start_step_index=StepSeq(0),
        end_step_index=StepSeq(2),
    )
    request = build_compaction_request(source, plan=plan)
    assert request.source_text == "entry 0\n\nentry 1\n\nentry 2"
    assert plan.source_characters == len(request.source_text)


@pytest.mark.parametrize("mode", list(CompactablePrefixMode))
def test_a_prefix_shorter_than_the_retained_tail_is_no_prefix(
    mode: CompactablePrefixMode,
) -> None:
    assert plan_compactable_prefix(_source(mode, count=2), keep_steps=2) is None


def test_the_trigger_is_not_one_of_the_dimensions() -> None:
    """Both modes ask the one budget question, and it takes no mode at all."""

    within = compaction_budget_crossed(
        context_window=100,
        context_budget_measured_factor=0.95,
        context_budget_estimated_factor=0.92,
        measured_input_tokens=None,
        estimated_input_tokens=10,
    )
    crossed = compaction_budget_crossed(
        context_window=100,
        context_budget_measured_factor=0.95,
        context_budget_estimated_factor=0.92,
        measured_input_tokens=None,
        estimated_input_tokens=93,
    )

    assert not within
    assert crossed


def test_an_unbounded_window_evicts_no_step_into_code_history() -> None:
    state = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(6),
        retained_turn_window=RetainedTurnWindow.unbounded(),
        steps=tuple(_normal_step(index) for index in range(5)),
    )

    assert state.raw_tail == ()
    assert render_code_history(state) is None


def test_a_summarized_transcript_replaces_the_prefix_outside_code_history() -> None:
    compacted = apply_compacted_prefix(
        CodeHistoryState(),
        CodeHistoryCompactionResult(
            source_step_range=CodeHistorySourceRange(
                start_step_index=StepSeq(0),
                end_step_index=StepSeq(2),
            ),
            range_anchored_intent_index=_SUMMARY,
        ),
        keep_steps=2,
        mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
    )

    assert compacted.compacted_until_step_index == StepSeq(2)
    assert compacted.compacted_text == _SUMMARY
    assert compacted.raw_tail == ()
    assert compacted.compacted_prefix_mode is (
        CompactablePrefixMode.RETAINED_TURNS_SUMMARY
    )
    transcript = render_compacted_transcript(compacted)
    assert transcript is not None
    assert _SUMMARY in transcript
    assert transcript.startswith("# Compacted Steps 0-2 (Agent-authored summary)")
    assert render_code_history(compacted) is None


def test_a_code_history_index_stays_inside_the_python_block() -> None:
    state = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(6),
        retained_turn_window=RetainedTurnWindow.bounded(0),
        steps=tuple(_normal_step(index) for index in range(5)),
    )
    plan = CodeHistoryCompactionPlan(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        keep_steps=2,
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        source_characters=0,
    )
    compacted = complete_code_history_compaction(
        state, _completed_compression(plan, _SUMMARY)
    )

    rendered = render_code_history(compacted)

    assert rendered is not None
    assert rendered.startswith("# Compacted Steps 0-2 (Agent-authored summary)")
    assert _SUMMARY in rendered
    assert render_compacted_transcript(compacted) is None


def test_a_state_that_compacted_nothing_cannot_state_a_mode() -> None:
    with pytest.raises(ValueError, match="compacted nothing cannot state one"):
        CodeHistoryState(
            compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
        )


def _completed_compression(plan: CodeHistoryCompactionPlan, summary: str):
    output = StepOutput(value=python_value_ref("step-output"))
    step_id = StepId(f"{_RUN}:step-5")
    completed = _normal_step(5).model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "code_history_compaction": plan,
            "inbox_message_ids": (MessageId("compression-request"),),
            "execution": StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=_CONTEXT,
                    run_id=_RUN,
                    step_id=step_id,
                    step_index=5,
                ),
                canonical_code=f"return {summary!r}\n",
                execution_result=output,
                text_output="",
                code_history_compaction_result=summary,
            ),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=output,
                error=None,
            ),
        }
    )
    return completed


def _transcript_plan(source_characters: int) -> CodeHistoryCompactionPlan:
    return CodeHistoryCompactionPlan(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        keep_steps=2,
        mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
        source_characters=source_characters,
    )


def test_a_transcript_compaction_is_proved_against_the_source_it_replaced() -> None:
    plan = _transcript_plan(len(_SUMMARY) + 1)

    compacted = compacted_code_history(
        CodeHistoryState(), plan=plan, compacted_text=_SUMMARY
    )

    assert isinstance(compacted, CodeHistoryState)
    assert compacted.compacted_text == _SUMMARY
    assert compacted.compacted_prefix_mode is (
        CompactablePrefixMode.RETAINED_TURNS_SUMMARY
    )


def test_a_transcript_compaction_that_did_not_shorten_is_not_applied() -> None:
    plan = _transcript_plan(len(_SUMMARY))

    outcome = compacted_code_history(
        CodeHistoryState(), plan=plan, compacted_text=_SUMMARY
    )

    assert outcome == CompactionNotShorter(
        target=CompactionTarget.RETAINED_TURNS,
        before_characters=len(_SUMMARY),
        after_characters=len(_SUMMARY),
    )

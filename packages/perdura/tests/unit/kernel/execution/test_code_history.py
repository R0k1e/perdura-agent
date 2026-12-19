from __future__ import annotations

import pytest
from perdura.kernel.execution.code_history import (
    CodeHistoryEntry,
    CodeHistoryState,
    append_code_history_entry,
    apply_code_history_compaction,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionResult,
    CodeHistorySourceRange,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.primitive.identities import StepId, StepSeq
from pydantic import ValidationError


def _completed(index: int) -> CodeHistoryEntry:
    return CodeHistoryEntry(
        step_id=StepId(f"step-{index}"),
        step_index=StepSeq(index),
        canonical_code=f"value_{index} = {index}",
        terminal_outcome=StepTerminalKind.COMPLETED,
    )


def _failed(index: int) -> CodeHistoryEntry:
    return CodeHistoryEntry(
        step_id=StepId(f"step-{index}"),
        step_index=StepSeq(index),
        canonical_code=f"value_{index} = {index}\nraise RuntimeError('boom')",
        terminal_outcome=StepTerminalKind.FAILED,
        failure_location="generated.py:2",
        failure_summary="RuntimeError: boom",
        executed_line_count=1,
    )


def test_code_history_models_are_frozen_and_forbid_extra_fields() -> None:
    state = CodeHistoryState()

    with pytest.raises(ValidationError, match="frozen"):
        state.__setattr__("compacted_text", "changed")
    with pytest.raises(ValidationError, match="extra_forbidden"):
        CodeHistoryState.model_validate(
            {
                "compacted_text": "",
                "compacted_until_step_index": None,
                "raw_tail": [],
                "legacy_steps": [],
            }
        )


def test_code_history_entry_requires_canonical_code_and_terminal_payload_shape() -> (
    None
):
    with pytest.raises(ValidationError, match="canonical_code"):
        CodeHistoryEntry(
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            canonical_code="  \n",
            terminal_outcome=StepTerminalKind.COMPLETED,
        )

    with pytest.raises(ValidationError, match="completed entry forbids"):
        CodeHistoryEntry(
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            canonical_code="value = 1",
            terminal_outcome=StepTerminalKind.COMPLETED,
            failure_location="generated.py:1",
            executed_line_count=0,
        )

    with pytest.raises(ValidationError, match="completed entry forbids"):
        CodeHistoryEntry(
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            canonical_code="value = 1",
            terminal_outcome=StepTerminalKind.COMPLETED,
            failure_summary="RuntimeError: boom",
        )

    with pytest.raises(ValidationError, match="failed entry requires"):
        CodeHistoryEntry(
            step_id=StepId("step-1"),
            step_index=StepSeq(1),
            canonical_code="raise RuntimeError()",
            terminal_outcome=StepTerminalKind.FAILED,
        )

    with pytest.raises(ValidationError, match="terminal_outcome"):
        CodeHistoryEntry(
            step_id=StepId("step-2"),
            step_index=StepSeq(2),
            canonical_code="raise RuntimeError()",
            terminal_outcome=StepTerminalKind.ERROR,
        )


def test_code_history_entry_failed_without_a_recorded_reason_is_admitted() -> None:
    """An entry appended before the reason was recorded states where it stopped.

    The rule that a failed Step's reason is recorded governs building an entry,
    not reading one: bytes written before the field existed cannot carry it.
    """

    entry = CodeHistoryEntry(
        step_id=StepId("step-1"),
        step_index=StepSeq(1),
        canonical_code="raise RuntimeError()",
        terminal_outcome=StepTerminalKind.FAILED,
        failure_location="generated.py:1",
        executed_line_count=0,
    )

    assert entry.failure_location == "generated.py:1"
    assert entry.failure_summary is None


def test_code_history_entry_failure_summary_must_be_non_empty_when_present() -> None:
    with pytest.raises(ValidationError, match="failure_summary must be non-empty"):
        CodeHistoryEntry(
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            canonical_code="raise RuntimeError()",
            terminal_outcome=StepTerminalKind.FAILED,
            failure_location="generated.py:1",
            failure_summary="  ",
            executed_line_count=0,
        )


def test_code_history_entry_executed_line_count_may_be_unknown_on_a_failed_entry() -> (
    None
):
    """A failure location with no line number is a legitimate unknown, not an error."""

    entry = CodeHistoryEntry(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        canonical_code="raise RuntimeError()",
        terminal_outcome=StepTerminalKind.FAILED,
        failure_location="sandbox_exec_result",
        failure_summary="RuntimeError: boom",
    )

    assert entry.executed_line_count is None


def test_code_history_entry_executed_line_count_must_be_non_negative() -> None:
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        CodeHistoryEntry(
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            canonical_code="raise RuntimeError()",
            terminal_outcome=StepTerminalKind.FAILED,
            failure_location="generated.py:1",
            failure_summary="RuntimeError: boom",
            executed_line_count=-1,
        )


def test_code_history_entry_intent_summary_defaults_to_absent() -> None:
    entry = _completed(0)

    assert entry.intent_summary is None

    with_intent = entry.model_copy(update={"intent_summary": "set up the fixture"})
    assert with_intent.intent_summary == "set up the fixture"


def test_append_includes_success_and_failure_once_and_excludes_no_code() -> None:
    initial = CodeHistoryState()
    after_success = append_code_history_entry(initial, _completed(0))
    after_failure = append_code_history_entry(after_success, _failed(1))

    assert after_failure.raw_tail == (_completed(0), _failed(1))
    assert append_code_history_entry(after_failure, _failed(1)) is after_failure
    assert append_code_history_entry(after_failure, None) is after_failure


def test_append_rejects_conflicting_duplicate_and_non_increasing_step() -> None:
    state = append_code_history_entry(CodeHistoryState(), _completed(2))
    conflicting_duplicate = _completed(2).model_copy(
        update={"canonical_code": "different = True"}
    )

    with pytest.raises(ValueError, match="conflicting duplicate"):
        append_code_history_entry(state, conflicting_duplicate)
    with pytest.raises(ValueError, match="strictly increasing"):
        append_code_history_entry(state, _completed(1))


def test_state_rejects_invalid_order_duplicate_identity_and_cursor_overlap() -> None:
    with pytest.raises(ValidationError, match="strictly increasing"):
        CodeHistoryState(raw_tail=(_completed(1), _completed(0)))
    with pytest.raises(ValidationError, match="StepIds must be unique"):
        CodeHistoryState(
            raw_tail=(
                _completed(0),
                _completed(1).model_copy(update={"step_id": StepId("step-0")}),
            )
        )
    with pytest.raises(ValidationError, match="after compacted cursor"):
        CodeHistoryState(
            compacted_text="index",
            compacted_until_step_index=StepSeq(1),
            raw_tail=(_completed(1),),
        )
    with pytest.raises(ValidationError, match="must both be absent or present"):
        CodeHistoryState(compacted_text="index")


def test_compaction_atomically_replaces_prefix_and_preserves_exact_tail() -> None:
    state = CodeHistoryState(raw_tail=tuple(_completed(index) for index in range(5)))
    result = CodeHistoryCompactionResult(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        range_anchored_intent_index="Steps 0-2 initialized the working dataset.",
    )

    compacted = apply_code_history_compaction(state, result, keep_steps=2)

    assert compacted == CodeHistoryState(
        compacted_text="Steps 0-2 initialized the working dataset.",
        compacted_until_step_index=StepSeq(2),
        raw_tail=(_completed(3), _completed(4)),
    )
    assert state.compacted_text == ""
    assert state.raw_tail == tuple(_completed(index) for index in range(5))


def test_compaction_retains_steps_appended_after_its_source_was_selected() -> None:
    state = CodeHistoryState(raw_tail=tuple(_completed(index) for index in range(6)))
    result = CodeHistoryCompactionResult(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(2),
        ),
        range_anchored_intent_index="Summary of the original source.",
    )

    compacted = apply_code_history_compaction(state, result, keep_steps=2)

    assert compacted.compacted_until_step_index == StepSeq(2)
    assert compacted.raw_tail == (_completed(3), _completed(4), _completed(5))


def test_subsequent_compaction_range_stays_anchored_at_step_zero() -> None:
    state = CodeHistoryState(
        compacted_text="Steps 0-2 initialized the working dataset.",
        compacted_until_step_index=StepSeq(2),
        raw_tail=(_completed(3), _completed(4), _completed(5)),
    )
    result = CodeHistoryCompactionResult(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(4),
        ),
        range_anchored_intent_index=(
            "Steps 0-4 initialized and transformed the dataset."
        ),
    )

    compacted = apply_code_history_compaction(state, result, keep_steps=1)

    assert compacted.compacted_until_step_index == StepSeq(4)
    assert compacted.raw_tail == (_completed(5),)


@pytest.mark.parametrize(
    ("result", "keep_steps", "message"),
    [
        (
            CodeHistoryCompactionResult(
                source_step_range=CodeHistorySourceRange(
                    start_step_index=StepSeq(1),
                    end_step_index=StepSeq(2),
                ),
                range_anchored_intent_index="wrong start",
            ),
            2,
            "start at Step 0",
        ),
        (
            CodeHistoryCompactionResult(
                source_step_range=CodeHistorySourceRange(
                    start_step_index=StepSeq(0),
                    end_step_index=StepSeq(3),
                ),
                range_anchored_intent_index="wrong end",
            ),
            2,
            "range end",
        ),
    ],
)
def test_invalid_compaction_anchor_does_not_mutate_state(
    result: CodeHistoryCompactionResult,
    keep_steps: int,
    message: str,
) -> None:
    state = CodeHistoryState(raw_tail=tuple(_completed(index) for index in range(5)))
    before = state.model_dump_json()

    with pytest.raises(ValueError, match=message):
        apply_code_history_compaction(state, result, keep_steps=keep_steps)

    assert state.model_dump_json() == before


def test_compaction_rejects_empty_prefix_and_negative_tail_size() -> None:
    state = CodeHistoryState(raw_tail=(_completed(0), _completed(1)))
    result = CodeHistoryCompactionResult(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=StepSeq(0),
        ),
        range_anchored_intent_index="Step 0 initialized state.",
    )

    with pytest.raises(ValueError, match="keep_steps must be non-negative"):
        apply_code_history_compaction(state, result, keep_steps=-1)
    with pytest.raises(ValueError, match="non-empty compactable prefix"):
        apply_code_history_compaction(state, result, keep_steps=2)

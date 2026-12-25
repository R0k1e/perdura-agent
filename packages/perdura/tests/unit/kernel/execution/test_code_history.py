from __future__ import annotations

import pytest
from perdura.kernel.execution.code_history import (
    CodeHistoryEntry,
    CodeHistoryState,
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

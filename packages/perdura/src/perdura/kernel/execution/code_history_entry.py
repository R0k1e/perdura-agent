"""The Code History entry one ended Step contributes when it is evicted."""

from __future__ import annotations

from perdura.abi.execution.agent_failure import agent_error_text
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.code_history import CodeHistoryEntry
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.observation_render import (
    executed_line_count,
    to_single_line,
)
from perdura.kernel.run.projections import StepProjection


def code_history_entry_from_step(step: StepProjection) -> CodeHistoryEntry | None:
    """The entry an ended, code-bearing Step leaves, or None when it leaves none."""

    if step.mode is StepMode.COMPRESSION:
        return None
    execution = step.execution
    terminal = step.terminal
    if execution is None or terminal is None:
        return None
    if terminal.kind is StepTerminalKind.ERROR:
        return None
    if terminal.kind is StepTerminalKind.COMPLETED:
        return CodeHistoryEntry(
            step_id=step.step_id,
            step_index=step.seq,
            canonical_code=execution.canonical_code,
            terminal_outcome=terminal.kind,
            intent_summary=execution.intent_summary,
        )
    error = terminal.error
    if error is None:
        raise ValueError(
            "code_history_entry.code_history_entry_from_step: failed Step requires "
            f"error; step_id={step.step_id!r}"
        )
    return CodeHistoryEntry(
        step_id=step.step_id,
        step_index=step.seq,
        canonical_code=execution.canonical_code,
        terminal_outcome=terminal.kind,
        intent_summary=execution.intent_summary,
        failure_location=error.location,
        failure_summary=to_single_line(
            agent_error_text(error, stated_by_row=False) or ""
        ),
        executed_line_count=executed_line_count(failure_location=error.location),
    )


__all__ = ["code_history_entry_from_step"]

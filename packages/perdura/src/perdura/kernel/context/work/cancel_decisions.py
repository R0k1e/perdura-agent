"""The pure cancel decision and the outcome rule it enforces.

The cancel path owns one decision and the rule that makes a ``failed``
cancel carry the Agent's own account.
"""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    WorkCancelled,
    WorkItemRecord,
    WorkState,
)
from perdura.kernel.context.work.records import WORK_CANCELLATION_NOTE_CHARS
from perdura.kernel.context.work.refusal_sentences import (
    failed_cancel_without_a_note_sentence,
    over_long_cancel_note_sentence,
)
from perdura.kernel.context.work.state import WorkRefusal, require_phase


def decide_cancel_work_item(
    command: CancelWorkItem,
    state: WorkState,
) -> WorkCancelled:
    """Cancel one WorkItem, stating how the work ended.

    The outcome is orthogonal to ``reason`` (who cancelled). A `failed` cancel
    says the work was attempted and the goal was not met, and the Agent's own
    account of what it tried is what the runtime commits as durable evidence,
    so a `failed` cancel without one is refused here -- the one authority for
    what a valid cancel is -- rather than accepted bare.
    """

    item = state.require(command.work_item_id)
    require_phase(item, "cancel", call="cancel")
    _require_cancel_note(item, command)
    return WorkCancelled(
        run_id=command.run_id,
        step_id=command.step_id,
        work_item_id=command.work_item_id,
        reason=command.reason,
        result=command.result,
        note=command.note,
    )


def _require_cancel_note(item: WorkItemRecord, command: CancelWorkItem) -> None:
    """A `failed` cancel carries the Agent's account, within its bound.

    `abandoned` states nothing about an attempt, so it owes no account and a
    note beside it is optional. The bound is the one constant declared beside
    the outcome vocabulary, read here and nowhere else.
    """

    if command.result is not WorkCancellationOutcome.FAILED:
        return
    note = command.note
    if note is None or not note.strip():
        raise WorkRefusal(
            "decide_cancel_work_item: a failed cancel requires a note",
            agent_sentence=failed_cancel_without_a_note_sentence(
                item.goal, note_chars=WORK_CANCELLATION_NOTE_CHARS
            ),
        )
    if len(note) > WORK_CANCELLATION_NOTE_CHARS:
        raise WorkRefusal(
            "decide_cancel_work_item: cancel note exceeds "
            f"WORK_CANCELLATION_NOTE_CHARS; length={len(note)} "
            f"bound={WORK_CANCELLATION_NOTE_CHARS}",
            agent_sentence=over_long_cancel_note_sentence(
                item.goal, note_chars=WORK_CANCELLATION_NOTE_CHARS
            ),
        )

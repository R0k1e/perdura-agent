"""The pure cancel decision and the outcome rule it enforces.

The cancel path owns one decision and the bound on the Agent's optional
account of how the work ended.
"""

from __future__ import annotations

from perdura.kernel.context.work.models import (
    CancelWorkItem,
    WorkCancelled,
    WorkItemRecord,
    WorkState,
)
from perdura.kernel.context.work.records import WORK_CANCELLATION_NOTE_CHARS
from perdura.kernel.context.work.refusal_sentences import (
    over_long_cancel_note_sentence,
)
from perdura.kernel.context.work.state import WorkRefusal, require_phase


def decide_cancel_work_item(
    command: CancelWorkItem,
    state: WorkState,
) -> WorkCancelled:
    """Cancel one WorkItem, stating how the work ended.

    The outcome is orthogonal to ``reason`` (who cancelled). A `failed` cancel
    says the work was attempted and the goal was not met; the Agent's account
    of it is optional and bounded.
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
    """A cancel's optional account stays within its bound.

    The bound is the one constant declared beside the outcome vocabulary,
    read here and nowhere else.
    """

    note = command.note
    if note is not None and len(note) > WORK_CANCELLATION_NOTE_CHARS:
        raise WorkRefusal(
            "decide_cancel_work_item: cancel note exceeds "
            f"WORK_CANCELLATION_NOTE_CHARS; length={len(note)} "
            f"bound={WORK_CANCELLATION_NOTE_CHARS}",
            agent_sentence=over_long_cancel_note_sentence(
                item.goal, note_chars=WORK_CANCELLATION_NOTE_CHARS
            ),
        )

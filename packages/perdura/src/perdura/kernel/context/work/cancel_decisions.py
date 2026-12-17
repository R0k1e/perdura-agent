"""The pure cancel decision and the outcome rule it enforces.

A sibling of ``wait_decisions``: the cancel path owns one decision, the
scheduling coupling that decision alone needs, and the rule that makes a
``failed`` cancel carry the Agent's own account. Splitting it out keeps
``decisions`` to the decisions that share no other module's dependency.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    ScheduleCancelled,
    ScheduleCancelReason,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import decide_cancel_schedule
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
from perdura.kernel.context.work.wait_decisions import pending_work_deadline


@dataclass(frozen=True)
class CancelWorkDecision:
    work_cancelled: WorkCancelled
    schedule_cancelled: ScheduleCancelled | None


def decide_cancel_work_item(
    command: CancelWorkItem,
    state: WorkState,
    schedules: ScheduleState,
) -> CancelWorkDecision:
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
    schedule = pending_work_deadline(item, schedules)
    schedule_cancelled = None
    if schedule is not None:
        schedule_cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule.schedule_id,
                reason=ScheduleCancelReason.OWNER_CANCELLED,
            ),
            schedules,
        )
    return CancelWorkDecision(
        work_cancelled=WorkCancelled(
            run_id=command.run_id,
            step_id=command.step_id,
            work_item_id=command.work_item_id,
            reason=command.reason,
            result=command.result,
            note=command.note,
        ),
        schedule_cancelled=schedule_cancelled,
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

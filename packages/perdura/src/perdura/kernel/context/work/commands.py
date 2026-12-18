"""Canonical Job-scope Work Commands and deterministic Message batches."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.cancel_decisions import decide_cancel_work_item
from perdura.kernel.context.work.command_messages import message as _message
from perdura.kernel.context.work.command_messages import summarised as _summarised_batch
from perdura.kernel.context.work.decisions import (
    decide_complete_work_item,
    decide_create_work_item,
    decide_start_work_item,
    decide_update_work_item,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkState,
)
from perdura.kernel.context.work.publications import ResultPublication
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.identities import CommandName

CREATE_WORK = CommandName("work.create")
START_WORK = CommandName("work.start")
UPDATE_WORK = CommandName("work.update")
COMPLETE_WORK = CommandName("work.complete")
CANCEL_WORK = CommandName("work.cancel")


DEFAULT_WORK_OPERATIONS = NativeOperationState()


def _summarised(
    state_messages: tuple[Message, ...], work: WorkState
) -> tuple[Message, ...]:
    return _summarised_batch(state_messages, work)


def decide_create(
    command: CreateWorkItem,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: NativeOperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    """Commit the WorkItem the command already states, including its refs."""

    payload = decide_create_work_item(command, work)
    return _summarised(
        (_message(WORK_CREATED, command.message_id, command.occurred_at, payload),),
        work,
    )


def decide_start(
    command: StartWorkItem,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: NativeOperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    payload = decide_start_work_item(command, work)
    return _summarised(
        (_message(WORK_STARTED, command.message_id, command.occurred_at, payload),),
        work,
    )


def decide_update(
    command: UpdateWorkItem,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: NativeOperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    payload = decide_update_work_item(command, work)
    return (_message(WORK_UPDATED, command.message_id, command.occurred_at, payload),)


def decide_complete(
    command: CompleteWorkItem,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: NativeOperationState = DEFAULT_WORK_OPERATIONS,
    publication: ResultPublication | None = None,
) -> tuple[Message, ...]:
    payload = decide_complete_work_item(command, work)
    if publication is not None:
        payload = payload.model_copy(update={"publication": publication})
    return _summarised(
        (_message(WORK_COMPLETED, command.message_id, command.occurred_at, payload),),
        work,
    )


def decide_cancel(
    command: CancelWorkItem,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: NativeOperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    payload = decide_cancel_work_item(command, work)
    return _summarised(
        (_message(WORK_CANCELLED, command.message_id, command.occurred_at, payload),),
        work,
    )


__all__ = [
    "CANCEL_WORK",
    "COMPLETE_WORK",
    "CREATE_WORK",
    "DEFAULT_WORK_OPERATIONS",
    "START_WORK",
    "UPDATE_WORK",
    "decide_cancel",
    "decide_complete",
    "decide_create",
    "decide_start",
    "decide_update",
]

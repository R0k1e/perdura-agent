"""Canonical Job-scope Work Commands that register, resolve, settle, withdraw or fire a wait."""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message import Message
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.command_messages import message as _message
from perdura.kernel.context.work.command_messages import summarised
from perdura.kernel.context.work.commands import DEFAULT_WORK_OPERATIONS
from perdura.kernel.context.work.messages import (
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_REGISTERED,
    WORK_WAIT_REPLY_REFUSED,
    WORK_WAIT_WITHDRAWN,
)
from perdura.kernel.context.work.models import (
    FireWorkDeadline,
    RegisterWorkWait,
    ResolveWorkWait,
    WithdrawWorkWait,
    WorkState,
    WorkWaitResolved,
)
from perdura.kernel.context.work.reply_refusal import (
    RecordInboundReplyRefusal,
    WorkWaitReplyRefused,
    decide_refuse_wait,
)
from perdura.kernel.context.work.wait import (
    DeadlineWaitReason,
    DeadlineWorkWait,
    MessageMatchWaitReason,
    MessageWorkWait,
    OperationEndWaitReason,
    OperationWorkWait,
    WaitSettlementReason,
    settle_wait,
)
from perdura.kernel.context.work.wait_decisions import (
    decide_fire_deadline,
    decide_register_wait,
    decide_resolve_operation_wait,
    decide_resolve_wait,
    decide_withdraw_wait,
)
from perdura.kernel.run.wait_message_view import RunWaitMessageViews
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId


def decide_register_work_wait(
    command: RegisterWorkWait,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    decision = decide_register_wait(
        command,
        work,
        schedules,
        operations,
    )
    # A replaced wait is retracted in this same batch, before the registration
    # that replaces it, so the reducers see the held wait cleared and then the
    # new one set and a reader of the log never sees the WorkItem holding
    # neither. Both facts derive their identity from the registration's own
    # MessageId, the way an immediately-settled registration already derives
    # its resolution below: the Command carries no separate identity for a
    # replacement it cannot know about when it is constructed.
    replacement: tuple[Message, ...] = ()
    if decision.replaced is not None:
        replacement = (
            _message(
                WORK_WAIT_WITHDRAWN,
                MessageId(f"{command.message_id}:replaced"),
                command.occurred_at,
                decision.replaced,
            ),
        )
        if decision.replaced_schedule_cancelled is not None:
            replacement = (
                *replacement,
                _message(
                    SCHEDULE_CANCELLED,
                    MessageId(f"{command.message_id}:replaced-schedule-cancelled"),
                    command.occurred_at,
                    decision.replaced_schedule_cancelled,
                ),
            )
    wait_message = _message(
        WORK_WAIT_REGISTERED,
        command.message_id,
        command.occurred_at,
        decision.work_wait_registered,
    )
    if decision.schedule_registered is None:
        # A deadline-bearing Operation wait may already be terminal when the
        # command reaches this owner.  The command was constructed with stable
        # schedule identities, but there is no schedule to register after the
        # terminal fact is observed.  Consume the unused identity instead of
        # rejecting an otherwise valid atomic registration.
        if (
            command.schedule_message_id is not None
            and decision.work_wait_resolved is None
        ):
            raise ValueError(
                "work.wait_commands.decide_register_work_wait: non-deadline wait cannot "
                "carry schedule_message_id"
            )
        messages: tuple[Message, ...] = (*replacement, wait_message)
        if decision.work_wait_resolved is not None:
            messages = (
                *messages,
                *settle_wait(
                    work,
                    schedules,
                    _reason_for_registered_wait(
                        command.wait,
                        resolved=decision.work_wait_resolved,
                        message_id=MessageId(f"{command.message_id}:resolved"),
                        occurred_at=command.occurred_at,
                        caused_by=decision.work_wait_resolved.resolution_ids[0],
                    ),
                ),
            )
        return summarised(messages, work)
    schedule_message_id = command.schedule_message_id
    if schedule_message_id is None:
        raise ValueError(
            "work.wait_commands.decide_register_work_wait: deadline requires a stable "
            "schedule_message_id"
        )
    messages = (
        *replacement,
        wait_message,
        _message(
            SCHEDULE_REGISTERED,
            schedule_message_id,
            command.occurred_at,
            decision.schedule_registered,
        ),
    )
    return summarised(messages, work)


def decide_record_inbound_reply_refusal(
    command: RecordInboundReplyRefusal,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    """Mint the waiter-facing refusal fact. Writes no WorkItem state."""

    return (
        _message(
            WORK_WAIT_REPLY_REFUSED,
            command.message_id,
            command.occurred_at,
            WorkWaitReplyRefused(
                outbound_message_id=command.outbound_message_id,
                owner_context_id=command.owner_context_id,
                reason=command.reason,
                cause=command.cause,
            ),
        ),
    )


def decide_refuse_work_wait(
    *,
    work_item_id: WorkItemId,
    registration_id: MessageId,
    refusal_message_id: MessageId,
    outbound_message_id: MessageId,
    message_id: MessageId,
    occurred_at: OccurredAt,
    work: WorkState,
    schedules: ScheduleState,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
    deadline_cancel_message_id: MessageId | None,
) -> tuple[Message, ...]:
    """Commit ``WorkWaitResolved(wake_reason=refused)`` from the refusal fact."""

    decision = decide_refuse_wait(
        work_item_id=work_item_id,
        registration_id=registration_id,
        refusal_message_id=refusal_message_id,
        outbound_message_id=outbound_message_id,
        state=work,
        schedules=schedules,
    )
    if decision.schedule_cancelled is None and deadline_cancel_message_id is not None:
        raise ValueError(
            "work.wait_commands.decide_refuse_work_wait: unexpected deadline "
            "cancellation MessageId"
        )
    if decision.schedule_cancelled is not None and deadline_cancel_message_id is None:
        raise ValueError(
            "work.wait_commands.decide_refuse_work_wait: pending deadline requires a "
            "stable deadline_cancel_message_id"
        )
    return summarised(
        settle_wait(
            work,
            schedules,
            MessageMatchWaitReason(
                resolved=decision.work_wait_resolved,
                message_id=message_id,
                occurred_at=occurred_at,
                caused_by=refusal_message_id,
                schedule_cancelled=decision.schedule_cancelled,
                deadline_cancel_message_id=deadline_cancel_message_id,
            ),
        ),
        work,
    )


def decide_resolve_work_wait(
    command: ResolveWorkWait,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
    views: RunWaitMessageViews,
    caused_by: MessageId | None = None,
) -> tuple[Message, ...]:
    decision = decide_resolve_wait(
        command,
        work,
        schedules,
        views=views,
    )
    if (
        decision.schedule_cancelled is None
        and command.deadline_cancel_message_id is not None
    ):
        raise ValueError(
            "work.wait_commands.decide_resolve_work_wait: unexpected deadline "
            "cancellation MessageId"
        )
    if (
        decision.schedule_cancelled is not None
        and command.deadline_cancel_message_id is None
    ):
        raise ValueError(
            "work.wait_commands.decide_resolve_work_wait: pending deadline requires a "
            "stable deadline_cancel_message_id"
        )
    return summarised(
        settle_wait(
            work,
            schedules,
            MessageMatchWaitReason(
                resolved=decision.work_wait_resolved,
                message_id=command.message_id,
                occurred_at=command.occurred_at,
                caused_by=command.resolution_ids[0] if caused_by is None else caused_by,
                schedule_cancelled=decision.schedule_cancelled,
                deadline_cancel_message_id=command.deadline_cancel_message_id,
            ),
        ),
        work,
    )


def decide_settle_operation_wait(
    *,
    work_item_id,
    registration_id,
    operation_ids,
    message_id: MessageId,
    occurred_at: OccurredAt,
    work: WorkState,
    schedules: ScheduleState,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
    deadline_cancel_message_id: MessageId | None = None,
) -> tuple[Message, ...]:
    decision = decide_resolve_operation_wait(
        work_item_id=work_item_id,
        registration_id=registration_id,
        resolution_ids=operation_ids,
        message_id=message_id,
        occurred_at=occurred_at,
        state=work,
        schedules=schedules,
        operations=operations,
    )
    if decision.schedule_cancelled is not None and deadline_cancel_message_id is None:
        raise ValueError(
            "decide_settle_operation_wait: pending deadline requires a stable "
            "deadline cancellation MessageId"
        )
    if decision.schedule_cancelled is None and deadline_cancel_message_id is not None:
        raise ValueError(
            "decide_settle_operation_wait: unexpected deadline cancellation MessageId"
        )
    return summarised(
        settle_wait(
            work,
            schedules,
            OperationEndWaitReason(
                resolved=decision.work_wait_resolved,
                message_id=message_id,
                occurred_at=occurred_at,
                caused_by=decision.work_wait_resolved.resolution_ids[0],
                schedule_cancelled=decision.schedule_cancelled,
                deadline_cancel_message_id=deadline_cancel_message_id,
            ),
        ),
        work,
    )


def decide_withdraw_work_wait(
    command: WithdrawWorkWait,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    decision = decide_withdraw_wait(
        command,
        work,
        schedules,
    )
    withdrawn_message = _message(
        WORK_WAIT_WITHDRAWN,
        command.message_id,
        command.occurred_at,
        decision.work_wait_withdrawn,
    )
    if decision.schedule_cancelled is None:
        item = work.require(command.work_item_id)
        wait = item.active_wait.wait if item.active_wait is not None else None
        wait_has_deadline = isinstance(wait, DeadlineWorkWait) or (
            isinstance(wait, (MessageWorkWait, OperationWorkWait))
            and wait.deadline_at is not None
        )
        # The deadline may have fired between the executor snapshot and this
        # owner decision.  Its cancellation identity is then stale but harmless:
        # the schedule is already terminal and the wait withdrawal remains valid.
        if command.deadline_cancel_message_id is not None and not wait_has_deadline:
            raise ValueError(
                "work.wait_commands.decide_withdraw_work_wait: unexpected deadline "
                "cancellation MessageId"
            )
        return (withdrawn_message,)
    schedule_message_id = command.deadline_cancel_message_id
    if schedule_message_id is None:
        raise ValueError(
            "work.wait_commands.decide_withdraw_work_wait: pending deadline requires a "
            "stable deadline_cancel_message_id"
        )
    return (
        withdrawn_message,
        _message(
            SCHEDULE_CANCELLED,
            schedule_message_id,
            command.occurred_at,
            decision.schedule_cancelled,
        ),
    )


def decide_fire_work_deadline(
    command: FireWorkDeadline,
    work: WorkState,
    schedules: ScheduleState,
    *,
    operations: OperationState = DEFAULT_WORK_OPERATIONS,
) -> tuple[Message, ...]:
    decision = decide_fire_deadline(command, work, schedules)
    schedule_message = _message(
        SCHEDULE_FIRED,
        command.schedule_message_id,
        command.fired_at,
        decision.schedule_fired,
    )
    if decision.work_wait_resolved is not None:
        return summarised(
            (
                schedule_message,
                *settle_wait(
                    work,
                    schedules,
                    DeadlineWaitReason(
                        resolved=decision.work_wait_resolved,
                        message_id=command.work_message_id,
                        occurred_at=command.fired_at,
                        caused_by=command.schedule_message_id,
                    ),
                ),
            ),
            work,
        )
    if decision.work_wait_deadline_noticed is None:
        raise ValueError(
            "work.wait_commands.decide_fire_work_deadline: decision resolved neither "
            "a wait nor a deadline notice"
        )
    return summarised(
        (
            schedule_message,
            _message(
                WORK_WAIT_DEADLINE_NOTICED,
                command.work_message_id,
                command.fired_at,
                decision.work_wait_deadline_noticed,
                caused_by=command.schedule_message_id,
            ),
        ),
        work,
    )


def _reason_for_registered_wait(
    wait: DeadlineWorkWait | MessageWorkWait | OperationWorkWait,
    *,
    resolved: object,
    message_id: MessageId,
    occurred_at: OccurredAt,
    caused_by: MessageId,
) -> WaitSettlementReason:
    payload = resolved if isinstance(resolved, WorkWaitResolved) else None
    if payload is None:
        raise TypeError(
            "work.wait_commands: a registered wait resolution requires WorkWaitResolved"
        )
    if isinstance(wait, DeadlineWorkWait):
        return DeadlineWaitReason(
            resolved=payload,
            message_id=message_id,
            occurred_at=occurred_at,
            caused_by=caused_by,
        )
    if isinstance(wait, OperationWorkWait):
        return OperationEndWaitReason(
            resolved=payload,
            message_id=message_id,
            occurred_at=occurred_at,
            caused_by=caused_by,
        )
    return MessageMatchWaitReason(
        resolved=payload,
        message_id=message_id,
        occurred_at=occurred_at,
        caused_by=caused_by,
    )


__all__ = [
    "decide_fire_work_deadline",
    "decide_record_inbound_reply_refusal",
    "decide_refuse_work_wait",
    "decide_register_work_wait",
    "decide_resolve_work_wait",
    "decide_settle_operation_wait",
    "decide_withdraw_work_wait",
]

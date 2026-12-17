"""Settlement planning for OperationState-backed Work waits.

An Operation wait settles in the batch that makes its last awaited Operation
terminal, so no reader after that commit sees a satisfied wait as still held.
A wait registered after its Operations were already terminal has no such batch
ahead of it. The exit of the Step that registered it settles it when that
exit would otherwise record ``task.idle``, so the outcome line resumes the
Task. When a wake is already pending, the next admission settles the wait
it still finds. The next NORMAL Step admission also settles a wait a later
Step finds still held, including one a store written before this rule left
satisfied but unsettled. Every writer plans through
`plan_operation_wait_resolutions` and commits through
`settle_operation_waits`, so a wait is settled by one decision whichever
writer reaches it.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    reduce_schedule_message,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.identity import derive_work_wait_resolution_command_id
from perdura.kernel.context.work.messages import WORK_WAIT_RESOLVED, reduce_work_message
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.context.work.wait import (
    OperationWorkWait,
    WaitSatisfaction,
    operation_wait_satisfaction,
)
from perdura.kernel.context.work.wait_commands import decide_settle_operation_wait
from perdura.kernel.context.work.wait_decisions import pending_work_deadline
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.messages import (
    SYSCALL_CANCELLED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
    SyscallSettledInError,
    SyscallSucceeded,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict

OPERATION_TERMINAL_MESSAGE_NAMES: frozenset[MessageName] = frozenset(
    {
        SYSCALL_SUCCEEDED,
        SYSCALL_FAILED,
        SYSCALL_CANCELLED,
        SYSCALL_TIMED_OUT,
        SYSCALL_OUTCOME_UNKNOWN,
    }
)

# What a settlement adds to the batch it joins, for a definition that declares
# its emissions by name.
OPERATION_WAIT_SETTLEMENT_MESSAGE_NAMES: tuple[MessageName, ...] = (
    WORK_WAIT_RESOLVED,
    SCHEDULE_CANCELLED,
    CONTEXT_CHANGED,
)


class PlannedOperationWaitResolution(BaseModel):
    """One Operation wait whose named Operations are all terminal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    registration_id: MessageId
    operation_ids: tuple[OperationId, ...]
    fact_message_id: MessageId
    deadline_cancel_message_id: MessageId | None


def plan_operation_wait_resolutions(
    *,
    work: WorkState,
    schedules: ScheduleState,
    operations: OperationState,
    covering: frozenset[OperationId] | None = None,
) -> tuple[PlannedOperationWaitResolution, ...]:
    """Plan every held Operation wait the current Operation ledger satisfies.

    ``covering`` narrows it to waits that name one of those Operations (the
    batch that made them terminal). ``None`` narrows nothing.
    """

    planned: list[PlannedOperationWaitResolution] = []
    for item in sorted(
        work.waiting_items(), key=lambda candidate: str(candidate.work_item_id)
    ):
        registration = item.active_wait
        if registration is None:
            continue
        if not isinstance(registration.wait, OperationWorkWait):
            continue
        if covering is not None and covering.isdisjoint(
            registration.wait.operation_ids
        ):
            continue
        if (
            operation_wait_satisfaction(registration.wait, operations)
            is not WaitSatisfaction.SATISFIED
        ):
            continue
        records = tuple(
            operations.require(operation_id)
            for operation_id in registration.wait.operation_ids
        )
        terminal_ids = tuple(
            record.terminal_message_id
            for record in records
            if record.terminal_message_id is not None
        )
        resolution_command_id = derive_work_wait_resolution_command_id(
            registration.registration_id,
            terminal_ids,
        )
        planned.append(
            PlannedOperationWaitResolution(
                work_item_id=item.work_item_id,
                registration_id=registration.registration_id,
                operation_ids=registration.wait.operation_ids,
                fact_message_id=derive_message_id(resolution_command_id, 0),
                deadline_cancel_message_id=(
                    derive_message_id(resolution_command_id, 1)
                    if pending_work_deadline(item, schedules) is not None
                    else None
                ),
            )
        )
    return tuple(planned)


def settle_operation_waits(
    planned: tuple[PlannedOperationWaitResolution, ...],
    *,
    work: WorkState,
    schedules: ScheduleState,
    operations: OperationState,
    occurred_at: OccurredAt,
) -> tuple[tuple[Message, ...], WorkState, ScheduleState]:
    """Commit each planned settlement in order, reading the state it leaves."""

    ordered: list[Message] = []
    for resolution in planned:
        messages = decide_settle_operation_wait(
            work_item_id=resolution.work_item_id,
            registration_id=resolution.registration_id,
            operation_ids=resolution.operation_ids,
            message_id=resolution.fact_message_id,
            occurred_at=occurred_at,
            deadline_cancel_message_id=resolution.deadline_cancel_message_id,
            work=work,
            schedules=schedules,
            operations=operations,
        )
        for message in messages:
            if message.meta.name == SCHEDULE_CANCELLED:
                schedules = reduce_schedule_message(schedules, message)
            elif message.meta.name != CONTEXT_CHANGED:
                work = reduce_work_message(work, message)
            ordered.append(message)
    return tuple(ordered), work, schedules


def plan_operation_terminal_settlement(
    state: BaseModel,
    batch: tuple[Message, ...],
) -> tuple[Message, ...]:
    """The wait settlements the Operation terminals in ``batch`` complete.

    ``state`` is the Job state the batch is decided against. Only a wait that
    names an Operation this batch makes terminal is settled here: a wait whose
    Operations were all terminal before is left to the registering Step's
    exit, exactly as it was registered.
    """

    terminals = tuple(
        message
        for message in batch
        if message.meta.name in OPERATION_TERMINAL_MESSAGE_NAMES
    )
    if not terminals:
        return ()
    current = require_closed_frozen_model_instance(
        state,
        model_type=ContextState,
        location="job.operation_wait_admission.terminal_settlement.state",
    )
    covering = frozenset(_terminal_operation_id(message) for message in terminals)
    if not any(
        item.active_wait is not None
        and isinstance(item.active_wait.wait, OperationWorkWait)
        and not covering.isdisjoint(item.active_wait.wait.operation_ids)
        for item in current.work.waiting_items()
    ):
        return ()
    operations = current.operations
    for message in terminals:
        operations = reduce_syscall_message(operations, message)
    planned = plan_operation_wait_resolutions(
        work=current.work,
        schedules=current.schedules,
        operations=operations,
        covering=covering,
    )
    settled, _, _ = settle_operation_waits(
        planned,
        work=current.work,
        schedules=current.schedules,
        operations=operations,
        occurred_at=terminals[-1].meta.at,
    )
    return settled


def _terminal_operation_id(message: Message) -> OperationId:
    payload = message.data
    if not isinstance(payload, SyscallSucceeded | SyscallSettledInError):
        raise ValueError(
            "job.operation_wait_admission: an Operation terminal Message carries "
            f"no terminal payload; name={message.meta.name!r} "
            f"payload_type={type(payload).__qualname__!r}"
        )
    return payload.operation_id


__all__ = [
    "OPERATION_TERMINAL_MESSAGE_NAMES",
    "OPERATION_WAIT_SETTLEMENT_MESSAGE_NAMES",
    "PlannedOperationWaitResolution",
    "plan_operation_terminal_settlement",
    "plan_operation_wait_resolutions",
    "settle_operation_waits",
]

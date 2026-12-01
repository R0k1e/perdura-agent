"""Context command registry preserves Work deadline batches and identities."""

import pytest
from helpers.context_definitions import context_commands
from helpers.long_context_history import long_context
from helpers.work_item_grounding import grounding_refs
from perdura.abi.notice.message import Message
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import ScheduleId, SchedulePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import REGISTER_WORK_WAIT
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_WAIT_REGISTERED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CreateWorkItem,
    FireWorkDeadline,
    RegisterWorkWait,
    StartWorkItem,
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkCancelled,
    WorkItemId,
    WorkPhase,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import DeadlineWorkWait
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.primitive.identities import CommandId, MessageId, OccurredAt, RunId
from pydantic import BaseModel, ValidationError


def _decide(name: str, data: BaseModel, state: ContextState) -> tuple[Message, ...]:
    definition = next(
        definition
        for definition in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(definition.name) == name
    )
    assert definition.authorizer(data, state)
    return definition.decision(data, state)


def _reduce(state: ContextState, messages: tuple[Message, ...]) -> ContextState:
    for message in messages:
        definition = next(
            definition
            for definition in context_message_definitions()
            if definition.name == message.meta.name
        )
        resulting = definition.reducer(state, message)
        if not isinstance(resulting, ContextState):
            raise TypeError("Context command must preserve its aggregate")
        state = resulting
    return state


def _active_state() -> ContextState:
    context = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    initial = context.model_copy(update={"work": WorkState()})
    created = _reduce(
        initial,
        _decide(
            "work.create",
            CreateWorkItem(
                work_item_id=WorkItemId("work"),
                context_id=initial.record.context_id,
                goal="goal",
                initial_refs=grounding_refs(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId("work-created"),
                occurred_at=OccurredAt(1.0),
            ),
            initial,
        ),
    )
    return _reduce(
        created,
        _decide(
            "work.start",
            StartWorkItem(
                work_item_id=WorkItemId("work"),
                message_id=MessageId("work-started"),
                occurred_at=OccurredAt(2.0),
            ),
            created,
        ),
    )


def test_deadline_commands_emit_atomic_stable_message_batches_and_replay() -> None:
    active = _active_state()
    registration_command = RegisterWorkWait(
        run_id=active.runs[0].invocation.run_id,
        work_item_id=WorkItemId("work"),
        wait=DeadlineWorkWait(due_at=OccurredAt(10.0)),
        deadline_schedule_id=ScheduleId("deadline"),
        message_id=MessageId("wait-registered"),
        occurred_at=OccurredAt(3.0),
        schedule_message_id=MessageId("schedule-registered"),
    )

    registration_batch = _decide("work.register_wait", registration_command, active)

    assert tuple(message.meta.name for message in registration_batch) == (
        WORK_WAIT_REGISTERED,
        SCHEDULE_REGISTERED,
    )
    assert tuple(message.meta.id for message in registration_batch) == (
        MessageId("wait-registered"),
        MessageId("schedule-registered"),
    )
    waiting = _reduce(active, registration_batch)
    waiting_item = waiting.work.require(WorkItemId("work"))
    assert waiting_item.phase is WorkPhase.ACTIVE
    assert waiting_item.active_wait is not None
    assert (
        waiting_item.active_wait.registration_id,
        waiting_item.active_wait.run_id,
        waiting_item.active_wait.wait,
    ) == (
        registration_command.message_id,
        registration_command.run_id,
        registration_command.wait,
    )
    assert (
        waiting.schedules.require(ScheduleId("deadline")).phase is SchedulePhase.PENDING
    )
    cancelled_batch = _decide(
        "work.cancel",
        CancelWorkItem(
            work_item_id=WorkItemId("work"),
            reason=WorkCancellationReason.REQUESTED,
            message_id=MessageId("work-cancelled"),
            occurred_at=OccurredAt(4.0),
            deadline_cancel_message_id=MessageId("schedule-cancelled"),
        ),
        waiting,
    )
    assert tuple(message.meta.name for message in cancelled_batch) == (
        WORK_CANCELLED,
        SCHEDULE_CANCELLED,
        CONTEXT_CHANGED,
    )
    # CANCEL-OUTCOME-003: a Command that states no outcome commits the
    # default, so the batch a Work cancel already produced is unchanged.
    assert (
        WorkCancelled.model_validate(cancelled_batch[0].data).result
        is WorkCancellationOutcome.ABANDONED
    )
    assert WorkCancelled.model_validate(cancelled_batch[0].data).note is None
    fired_batch = _decide(
        "work.fire_deadline",
        FireWorkDeadline(
            work_item_id=WorkItemId("work"),
            registration_id=MessageId("wait-registered"),
            schedule_id=ScheduleId("deadline"),
            schedule_message_id=MessageId("schedule-fired"),
            work_message_id=MessageId("wait-resolved"),
            fired_at=OccurredAt(10.0),
        ),
        waiting,
    )

    assert tuple(message.meta.name for message in fired_batch) == (
        SCHEDULE_FIRED,
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
    )
    fired = _reduce(waiting, fired_batch)
    assert fired.work.require(WorkItemId("work")).active_wait is None
    assert fired.schedules.require(ScheduleId("deadline")).phase is SchedulePhase.FIRED
    cancelled = _reduce(waiting, cancelled_batch)
    assert (
        cancelled.schedules.require(ScheduleId("deadline")).phase
        is SchedulePhase.CANCELLED
    )
    assert cancelled.work.require(WorkItemId("work")).active_wait is None
    assert tuple(message.meta.id for message in cancelled_batch[:2]) == (
        MessageId("work-cancelled"),
        MessageId("schedule-cancelled"),
    )
    assert tuple(message.meta.id for message in fired_batch[:2]) == (
        MessageId("schedule-fired"),
        MessageId("wait-resolved"),
    )
    assert (
        _decide("work.register_wait", registration_command, active)
        == registration_batch
    )


def test_work_command_catalog_closes_and_fingerprint_is_clock_free() -> None:
    definitions = tuple(
        definition
        for definition in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(definition.name).startswith("work.")
    )
    registry = CommandDefinitionRegistry()
    for definition in definitions:
        registry.register(definition)
    registry.close()
    active = _active_state()
    data = RegisterWorkWait(
        run_id=active.runs[0].invocation.run_id,
        work_item_id=WorkItemId("work"),
        wait=DeadlineWorkWait(due_at=OccurredAt(10.0)),
        deadline_schedule_id=ScheduleId("deadline"),
        message_id=MessageId("wait-registered"),
        occurred_at=OccurredAt(3.0),
        schedule_message_id=MessageId("schedule-registered"),
    )
    command = Command(
        command_id=CommandId("command"), name=REGISTER_WORK_WAIT, data=data
    )
    later = Command(
        command_id=CommandId("later"),
        name=REGISTER_WORK_WAIT,
        data=data.model_copy(update={"occurred_at": OccurredAt(8.0)}),
    )
    assert registry.fingerprint(command) == registry.fingerprint(later)
    registration = next(
        definition
        for definition in definitions
        if definition.name == REGISTER_WORK_WAIT
    )
    assert registration.authorizer(data, active)
    assert (
        registration.authorizer(
            data.model_copy(update={"run_id": RunId("unknown")}), active
        )
        is False
    )


def test_deadline_schedule_identity_is_all_or_nothing() -> None:
    with pytest.raises(ValidationError, match="requires both"):
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work"),
            wait=DeadlineWorkWait(due_at=OccurredAt(10.0)),
            deadline_schedule_id=ScheduleId("deadline"),
            message_id=MessageId("wait-registered"),
            occurred_at=OccurredAt(3.0),
        )

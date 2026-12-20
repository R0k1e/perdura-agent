"""Message and Command definitions for Job-owned Event subscriptions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    FireEventTimer,
    RecordExternalEventFire,
    RegisterEventSubscription,
    ResumeEventSubscription,
    UpdateEventSubscription,
)
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
    decide_cancel_event_subscription,
    decide_fire_event_timer,
    decide_record_external_event_fire,
    decide_record_missed_event_timer,
    decide_register_event_subscription,
    decide_resume_event_subscription,
    decide_update_event_subscription,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_PAYLOADS,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    EVENT_TIMER_MISSED,
)
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    SOURCE_FAILURE_MESSAGE_NAMES,
    RecordSourceFailure,
    decide_record_source_failure,
)
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel

type EventDecisionFields = tuple[EventState, ScheduleState, ContextRecord]


def owner_ended(record: ContextRecord, owner_context_id: ContextId) -> bool:
    if record.context_id != owner_context_id:
        raise ValueError("Event subscription belongs to another Context")
    return record.lifecycle is ContextLifecycle.CLOSED


class EventStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> EventDecisionFields: ...


class EventMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


@dataclass(frozen=True)
class EventCommandDependencies:
    state_selector: EventStateSelector


@dataclass(frozen=True)
class _Authorizer:
    state_selector: EventStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        del data
        self.state_selector(state)
        return True


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: EventCommandDependencies

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=f"event_definitions.decision {self.input_model.__qualname__}",
        )
        events, schedules, tasks_and_steps = self.dependencies.state_selector(state)
        if isinstance(command, RegisterEventSubscription):
            return decide_register_event_subscription(
                command,
                events,
                schedules,
                owner_ended=owner_ended(
                    tasks_and_steps, command.subscription.owner_context_id
                ),
            )
        if isinstance(command, UpdateEventSubscription):
            return decide_update_event_subscription(command, events, schedules)
        if isinstance(command, CancelEventSubscription):
            return decide_cancel_event_subscription(command, events, schedules)
        if isinstance(command, ResumeEventSubscription):
            return decide_resume_event_subscription(command, events, schedules)
        if isinstance(command, FireEventTimer):
            return decide_fire_event_timer(command, events, schedules)
        if isinstance(command, RecordMissedEventTimer):
            return decide_record_missed_event_timer(command, events, schedules)
        if isinstance(command, RecordExternalEventFire):
            return decide_record_external_event_fire(command, events)
        if isinstance(command, RecordSourceFailure):
            return decide_record_source_failure(command)
        raise ValueError(
            "event_definitions: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


def event_message_definitions(
    reducer: EventMessageReducer,
) -> tuple[MessageDefinition, ...]:
    definitions: list[MessageDefinition] = []
    for name, payload in EVENT_PAYLOADS:
        definitions.append(
            MessageDefinition(
                name=name,
                scope=MessageScope.CONTEXT,
                payload=payload,
                schema_version=context_message_version(name),
                migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(name),
                reducer=reducer,
            )
        )
    return tuple(definitions)


def event_command_definitions(
    dependencies: EventCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription,
            (
                EVENT_SUBSCRIPTION_REGISTERED,
                EVENT_SUBSCRIPTION_CANCELLED,
            ),
        ),
        (
            UPDATE_EVENT_SUBSCRIPTION,
            UpdateEventSubscription,
            (
                EVENT_SUBSCRIPTION_UPDATED,
                SCHEDULE_CANCELLED,
                SCHEDULE_REGISTERED,
            ),
        ),
        (
            CANCEL_EVENT_SUBSCRIPTION,
            CancelEventSubscription,
            (EVENT_SUBSCRIPTION_CANCELLED, SCHEDULE_CANCELLED),
        ),
        (
            RESUME_EVENT_SUBSCRIPTION,
            ResumeEventSubscription,
            (EVENT_SUBSCRIPTION_RESUMED, SCHEDULE_REGISTERED),
        ),
        (
            RECORD_EXTERNAL_EVENT_FIRE,
            RecordExternalEventFire,
            (EVENT_FIRED, EVENT_SOURCE_CONDITION_FAILED),
        ),
        (
            RECORD_SOURCE_FAILURE,
            RecordSourceFailure,
            SOURCE_FAILURE_MESSAGE_NAMES,
        ),
        (
            FIRE_EVENT_TIMER,
            FireEventTimer,
            (EVENT_FIRED,),
        ),
        (
            RECORD_MISSED_EVENT_TIMER,
            RecordMissedEventTimer,
            (EVENT_TIMER_MISSED, SCHEDULE_CANCELLED, SCHEDULE_REGISTERED),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=default_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=_Decision(input_model, dependencies),
            emitted_message_names=emitted,
        )
        for name, input_model, emitted in specifications
    )


__all__ = [
    "EventCommandDependencies",
    "EventDecisionFields",
    "event_command_definitions",
    "event_message_definitions",
    "owner_ended",
]

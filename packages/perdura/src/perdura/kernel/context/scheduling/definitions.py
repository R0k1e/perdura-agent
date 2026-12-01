"""Internal Schedule definitions owned by the Job registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_PAYLOADS,
)
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import decide_cancel_schedule
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel

CANCEL_SCHEDULE = CommandName("schedule.cancel")


class ScheduleMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


class ScheduleStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> ScheduleState: ...


@dataclass(frozen=True)
class _Authorizer:
    state_selector: ScheduleStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        command = require_closed_frozen_model_instance(
            data,
            model_type=CancelSchedule,
            location="scheduling.definitions.authorizer",
        )
        schedules = self.state_selector(state)
        record = schedules.get(command.schedule_id)
        return (
            command.message_id is not None
            and command.occurred_at is not None
            and record is not None
            and record.phase.value == "pending"
        )


@dataclass(frozen=True)
class _Decision:
    state_selector: ScheduleStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=CancelSchedule,
            location="scheduling.definitions.decision",
        )
        if command.message_id is None or command.occurred_at is None:
            raise ValueError(
                "standalone schedule.cancel requires message_id and occurred_at"
            )
        payload = decide_cancel_schedule(command, self.state_selector(state))
        return (
            Message(
                meta=MessageMeta(
                    id=command.message_id,
                    name=SCHEDULE_CANCELLED,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("actor:job:schedule"),
                    ),
                    at=command.occurred_at,
                ),
                data=payload,
            ),
        )


def schedule_command_definitions(
    state_selector: ScheduleStateSelector,
) -> tuple[CommandDefinition, ...]:
    model_type = CancelSchedule
    return (
        CommandDefinition(
            name=CANCEL_SCHEDULE,
            actor_scope=ActorScope.CONTEXT,
            input_model=model_type,
            fingerprint_projector=default_fingerprint_projector(model_type),
            authorizer=_Authorizer(state_selector),
            decision=_Decision(state_selector),
            emitted_message_names=(SCHEDULE_CANCELLED,),
        ),
    )


def schedule_message_definitions(
    reducer: ScheduleMessageReducer,
) -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        )
        for name, payload in SCHEDULE_PAYLOADS
    )


__all__ = [
    "CANCEL_SCHEDULE",
    "ScheduleMessageReducer",
    "schedule_command_definitions",
    "schedule_message_definitions",
]

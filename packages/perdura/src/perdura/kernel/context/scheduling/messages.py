"""Canonical internal Schedule Message payload catalog and reducer adapter."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.scheduling.models import (
    ScheduleCancelled,
    ScheduleFired,
    ScheduleRegistered,
    ScheduleState,
)
from perdura.kernel.context.scheduling.names import SCHEDULE_CANCELLED
from perdura.kernel.context.scheduling.reducer import (
    ScheduleTransitionError,
    reduce_schedule_cancelled,
    reduce_schedule_fired,
    reduce_schedule_registered,
)
from pydantic import BaseModel

SCHEDULE_REGISTERED = parse_message_name("schedule.registered")
SCHEDULE_FIRED = parse_message_name("schedule.fired")

SCHEDULE_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (SCHEDULE_REGISTERED, ScheduleRegistered),
    (SCHEDULE_CANCELLED, ScheduleCancelled),
    (SCHEDULE_FIRED, ScheduleFired),
)


def reduce_schedule_message(state: BaseModel, message: Message) -> ScheduleState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=ScheduleState,
        location="scheduling.messages.reduce_schedule_message.state",
    )
    if message.meta.name == SCHEDULE_REGISTERED:
        return reduce_schedule_registered(
            current,
            _payload(message, ScheduleRegistered),
        )
    if message.meta.name == SCHEDULE_CANCELLED:
        return reduce_schedule_cancelled(
            current,
            _payload(message, ScheduleCancelled),
        )
    if message.meta.name == SCHEDULE_FIRED:
        return reduce_schedule_fired(current, _payload(message, ScheduleFired))
    raise ScheduleTransitionError(
        "scheduling.messages.reduce_schedule_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message.meta.name!r}"
    )


def _payload[PayloadT: BaseModel](
    message: Message,
    model_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location=(
            "scheduling.messages.reduce_schedule_message.data "
            f"message_id={message.meta.id!r}"
        ),
    )


__all__ = [
    "SCHEDULE_CANCELLED",
    "SCHEDULE_FIRED",
    "SCHEDULE_PAYLOADS",
    "SCHEDULE_REGISTERED",
    "reduce_schedule_message",
]

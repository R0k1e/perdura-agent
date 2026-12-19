"""Canonical Work Message payload catalog and state reducer adapter."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkState,
    WorkUpdated,
)
from perdura.kernel.context.work.reducer import (
    reduce_work_cancelled,
    reduce_work_completed,
    reduce_work_created,
    reduce_work_started,
    reduce_work_updated,
)
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.kernel.context.work.state import WorkTransitionError
from pydantic import BaseModel

WORK_CREATED = parse_message_name("work.created")
WORK_STARTED = parse_message_name("work.started")
WORK_UPDATED = parse_message_name("work.updated")
WORK_CANCELLED = parse_message_name("work.cancelled")


WORK_MESSAGE_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (WORK_CREATED, WorkCreated),
    (WORK_STARTED, WorkStarted),
    (WORK_UPDATED, WorkUpdated),
    (WORK_COMPLETED, WorkCompleted),
    (WORK_CANCELLED, WorkCancelled),
)

WORK_MESSAGE_DEFINITION_HISTORY: tuple[
    tuple[MessageName, int, type[BaseModel]],
    ...,
] = (
    (WORK_CREATED, 1, WorkCreated),
    (WORK_STARTED, 1, WorkStarted),
    (WORK_UPDATED, 1, WorkUpdated),
    (WORK_COMPLETED, 1, WorkCompleted),
    (WORK_CANCELLED, 1, WorkCancelled),
)


def reduce_work_message(state: BaseModel, message: Message) -> WorkState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=WorkState,
        location="work.messages.reduce_work_message.state",
    )
    name = message.meta.name
    if name == WORK_CREATED:
        return reduce_work_created(current, _payload(message, WorkCreated))
    if name == WORK_STARTED:
        return reduce_work_started(current, _payload(message, WorkStarted))
    if name == WORK_UPDATED:
        return reduce_work_updated(current, _payload(message, WorkUpdated))
    if name == WORK_COMPLETED:
        return reduce_work_completed(
            current, _payload(message, WorkCompleted), message.meta.id
        )
    if name == WORK_CANCELLED:
        return reduce_work_cancelled(
            current, _payload(message, WorkCancelled), message.meta.id
        )
    raise WorkTransitionError(
        "work.messages.reduce_work_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={name!r}"
    )


def _payload[PayloadT: BaseModel](
    message: Message,
    model_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location=(
            f"work.messages.reduce_work_message.data message_id={message.meta.id!r}"
        ),
    )


__all__ = [
    "WORK_CANCELLED",
    "WORK_COMPLETED",
    "WORK_CREATED",
    "WORK_MESSAGE_DEFINITION_HISTORY",
    "WORK_MESSAGE_PAYLOADS",
    "WORK_STARTED",
    "WORK_UPDATED",
    "reduce_work_message",
]

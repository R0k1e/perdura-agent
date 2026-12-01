"""Canonical Work Message payload catalog and state reducer adapter."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.work.condition_failure import WorkWaitConditionFailed
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkState,
    WorkUpdated,
    WorkWaitDeadlineNoticed,
    WorkWaitRegistered,
    WorkWaitResolved,
    WorkWaitWithdrawn,
)
from perdura.kernel.context.work.reducer import (
    reduce_wait_condition_failed,
    reduce_wait_deadline_noticed,
    reduce_wait_registered,
    reduce_wait_reply_refused,
    reduce_wait_resolved,
    reduce_wait_withdrawn,
    reduce_work_cancelled,
    reduce_work_completed,
    reduce_work_created,
    reduce_work_started,
    reduce_work_updated,
)
from perdura.kernel.context.work.reply_refusal import (
    WORK_WAIT_REPLY_REFUSED,
    WorkWaitReplyRefused,
)
from perdura.kernel.context.work.runtime_message import (
    WORK_COMPLETED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.state import WorkTransitionError
from pydantic import BaseModel

WORK_CREATED = parse_message_name("work.created")
WORK_STARTED = parse_message_name("work.started")
WORK_UPDATED = parse_message_name("work.updated")
WORK_CANCELLED = parse_message_name("work.cancelled")
WORK_WAIT_REGISTERED = parse_message_name("work.wait.registered")
WORK_WAIT_WITHDRAWN = parse_message_name("work.wait.withdrawn")
WORK_WAIT_DEADLINE_NOTICED = parse_message_name("work.wait.deadline_noticed")
# The one Work fact with a presentation of its own: it carries the stored
# expression and why it could not be evaluated, neither of which a
# `job.changed` WorkChangeLine has a slot for (WAIT-VIEW-004).
WORK_WAIT_CONDITION_FAILED = parse_message_name("work.wait.condition_failed")


WORK_MESSAGE_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (WORK_CREATED, WorkCreated),
    (WORK_STARTED, WorkStarted),
    (WORK_UPDATED, WorkUpdated),
    (WORK_COMPLETED, WorkCompleted),
    (WORK_CANCELLED, WorkCancelled),
    (WORK_WAIT_REGISTERED, WorkWaitRegistered),
    (WORK_WAIT_RESOLVED, WorkWaitResolved),
    (WORK_WAIT_WITHDRAWN, WorkWaitWithdrawn),
    (WORK_WAIT_DEADLINE_NOTICED, WorkWaitDeadlineNoticed),
    (WORK_WAIT_CONDITION_FAILED, WorkWaitConditionFailed),
    (WORK_WAIT_REPLY_REFUSED, WorkWaitReplyRefused),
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
    (WORK_WAIT_REGISTERED, 1, WorkWaitRegistered),
    (WORK_WAIT_RESOLVED, 1, WorkWaitResolved),
    (WORK_WAIT_WITHDRAWN, 1, WorkWaitWithdrawn),
    (WORK_WAIT_DEADLINE_NOTICED, 1, WorkWaitDeadlineNoticed),
    (WORK_WAIT_CONDITION_FAILED, 1, WorkWaitConditionFailed),
    (WORK_WAIT_REPLY_REFUSED, 1, WorkWaitReplyRefused),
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
        return reduce_work_completed(current, _payload(message, WorkCompleted))
    if name == WORK_CANCELLED:
        return reduce_work_cancelled(current, _payload(message, WorkCancelled))
    if name == WORK_WAIT_REGISTERED:
        return reduce_wait_registered(
            current,
            _payload(message, WorkWaitRegistered),
            registration_id=message.meta.id,
        )
    if name == WORK_WAIT_RESOLVED:
        return reduce_wait_resolved(current, _payload(message, WorkWaitResolved))
    if name == WORK_WAIT_WITHDRAWN:
        return reduce_wait_withdrawn(current, _payload(message, WorkWaitWithdrawn))
    if name == WORK_WAIT_DEADLINE_NOTICED:
        return reduce_wait_deadline_noticed(
            current, _payload(message, WorkWaitDeadlineNoticed)
        )
    if name == WORK_WAIT_CONDITION_FAILED:
        return reduce_wait_condition_failed(
            current, _payload(message, WorkWaitConditionFailed)
        )
    if name == WORK_WAIT_REPLY_REFUSED:
        return reduce_wait_reply_refused(
            current, _payload(message, WorkWaitReplyRefused)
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
    "WORK_WAIT_CONDITION_FAILED",
    "WORK_WAIT_DEADLINE_NOTICED",
    "WORK_WAIT_REGISTERED",
    "WORK_WAIT_REPLY_REFUSED",
    "WORK_WAIT_RESOLVED",
    "WORK_WAIT_WITHDRAWN",
    "reduce_work_message",
]

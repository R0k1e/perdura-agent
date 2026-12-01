"""Typed Work wait facts carried by the Step that consumes their outcomes."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.work.runtime_message import (
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.runtime_message import (
    message as work_message,
)
from perdura.kernel.messaging.projected_identity import projected_id, projected_slot
from perdura.kernel.run.messages import StepStarted, WaitResolutionAtAdmission
from perdura.primitive.identities import MessageId

_SLOT = "wait_resolved"


def admission_wait_id(step_message_id: MessageId, ordinal: int) -> MessageId:
    return projected_id(step_message_id, _SLOT, ordinal)


def admission_wait_anchor(message_id: MessageId) -> tuple[MessageId, int] | None:
    slot = projected_slot(message_id)
    if slot is None or slot[1] != _SLOT:
        return None
    return slot[0], slot[2]


def admission_wait_message(
    anchor: Message, index: int, entry: WaitResolutionAtAdmission
) -> Message:
    return work_message(
        WORK_WAIT_RESOLVED,
        admission_wait_id(anchor.meta.id, index),
        anchor.meta.at,
        entry.data,
        caused_by=entry.caused_by,
    )


def admission_wait_messages(anchor: Message) -> tuple[Message, ...]:
    if not isinstance(anchor.data, StepStarted):
        return ()
    return tuple(
        admission_wait_message(anchor, index, entry)
        for index, entry in enumerate(anchor.data.wait_resolutions)
    )

"""The runtime-sourced Work Message constructor and the completion name."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId
from pydantic import BaseModel

WORK_COMPLETED = parse_message_name("work.completed")


def message(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    data: BaseModel,
    *,
    caused_by: MessageId | None = None,
) -> Message:
    """Build the runtime-sourced Message used by a Work command."""

    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job:work"),
            ),
            at=occurred_at,
            caused_by=caused_by,
        ),
        data=data,
    )


__all__ = ["WORK_COMPLETED", "message"]

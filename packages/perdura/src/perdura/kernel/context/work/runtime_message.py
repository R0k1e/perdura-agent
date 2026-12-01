"""Runtime-sourced Work messages that wait settlement can build.

``work.models`` imports ``wait``, and the Work message catalog imports
``work.models``. The constructor and the resolution name therefore live here,
where neither side has to import the other.
"""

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

WORK_WAIT_RESOLVED = parse_message_name("work.wait.resolved")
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


__all__ = ["WORK_COMPLETED", "WORK_WAIT_RESOLVED", "message"]

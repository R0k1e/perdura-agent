"""Inbox entries for state fixtures that do not commit the Message they stand for."""

from perdura.abi.execution.run_inbox_delivery import InputClaim
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel

_FIRST = LogPosition(1)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:inbox"),
)


def inbox_entry(
    message_id: MessageId,
    *,
    source_context_id: ContextId,
    source_message_id: MessageId | None = None,
    channel_id: ChannelId | None = None,
    position: LogPosition = _FIRST,
    claimed_by: InputClaim | None = None,
    name: str = "communication.message_posted",
    body: BaseModel | None = None,
) -> InboxEntry:
    """One input whose frame carries `body`, or an empty one, under `name`."""

    return InboxEntry(
        message_id=message_id,
        position=position,
        source_context_id=source_context_id,
        source_message_id=source_message_id or message_id,
        channel_id=channel_id,
        claimed_by=claimed_by,
        frame=RunInboxFrame(
            message_id=message_id,
            schema_version=SchemaVersion(1),
            meta=MessageMeta(
                id=message_id,
                name=parse_message_name(name),
                at=OccurredAt(int(position)),
                source=_SOURCE,
            ),
            payload={} if body is None else body.model_dump(mode="json"),
        ),
    )


__all__ = ["inbox_entry"]

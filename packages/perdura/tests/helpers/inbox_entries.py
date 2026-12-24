"""Inbox entries for state fixtures that do not commit the Message they stand for."""

from perdura.abi.execution.run_inbox_delivery import InputClaim
from perdura.abi.json import JsonObject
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
    payload: JsonObject | None = None,
) -> InboxEntry:
    """One input whose frame carries this body, or an empty one, under `name`."""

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
            payload={} if payload is None else payload,
        ),
    )


def instructions_input(
    message_id: MessageId,
    *,
    context_id: ContextId,
    position: LogPosition = _FIRST,
    claimed_by: InputClaim | None = None,
) -> InboxEntry:
    """The input a Context gets when its own instructions change."""

    return inbox_entry(
        message_id,
        source_context_id=context_id,
        position=position,
        claimed_by=claimed_by,
        name="context.metadata_changed",
        payload={"context_id": str(context_id), "previous_instructions": "Before."},
    )


__all__ = ["inbox_entry", "instructions_input"]

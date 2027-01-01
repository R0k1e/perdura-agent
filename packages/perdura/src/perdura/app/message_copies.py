"""Give another Agent its own copy of a Message, files included.

Each Context's store holds its own row of a Message and its own files, so an
Agent keeps what it was told when the one that told it is deleted.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message import MessageSource
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    PostedCommunicationMessage,
)
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ReceiveContextMessage,
)
from perdura.kernel.context.routing import DeliveryRouting
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    EndpointId,
    MessageId,
)

# What one copied file is registered for; a retry finds it under the same name.
RECEIVED_FILE = "context.received.file"
ROUTED_FILE = "context.routed.file"


async def copy_files(
    resources: Callable[[ContextId], ResourceApplicationService],
    posted: PostedCommunicationMessage,
    *,
    source_id: ContextId,
    target_id: ContextId,
    command_id: CommandId,
    intent: str,
) -> tuple[ResourceAttachment, ...]:
    """Register the files of one Context's Message among another's, once each."""

    source, target = resources(source_id), resources(target_id)
    copied = []
    for attachment in posted.attachments:
        record = await source.resolve_record(attachment.resource_id)
        resource_id = await target.register(
            idempotency_key=IdempotencyKey(
                derive_intent_digest(
                    intent, str(command_id), str(attachment.resource_id)
                )
            ),
            data=source.content(record),
            media_type=record.media_type,
            occurred_at=posted.occurred_at,
        )
        copied.append(ResourceAttachment(resource_id=resource_id, name=attachment.name))
    return tuple(copied)


def receive_copy(
    command_id: CommandId,
    message: PostedCommunicationMessage,
    *,
    received_as: MessageId,
    routing: DeliveryRouting,
    channel: ChannelDefinition,
    endpoints: tuple[CommunicationEndpoint, ...],
    members: tuple[EndpointId, ...],
    source: MessageSource,
) -> Command:
    """The Command that gives the routed Context this Message as its own."""

    return Command(
        command_id=command_id,
        name=RECEIVE_CONTEXT_MESSAGE,
        data=ReceiveContextMessage(
            context_id=routing.target_context_id,
            source_context_id=routing.source_context_id,
            message=message,
            channel=channel,
            endpoints=endpoints,
            members=members,
            routing=routing,
            message_id=received_as,
            occurred_at=message.occurred_at,
            source=source,
        ),
    )


__all__ = ["RECEIVED_FILE", "ROUTED_FILE", "copy_files", "receive_copy"]

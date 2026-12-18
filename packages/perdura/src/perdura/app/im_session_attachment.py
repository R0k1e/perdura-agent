"""Attach one admitted IM session to a Context's own conversation.

The one sequence that makes an IM session a member of a Context Channel: an
Agent's attach call runs it under its Step, and ingress runs it for a pending
activation when the session's first message arrives. Each command's identity
is derived from the caller's own operation, so a retry commits nothing new.
"""

from __future__ import annotations

from typing import Protocol

from perdura.abi.plugin.endpoint import (
    im_session_endpoint_id,
    im_setup_person_endpoint_id,
)
from perdura.abi.plugin.gateway import IM_UNTITLED_CONVERSATION_LABEL
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    REMOVE_MEMBER,
    AddChannelMember,
    CreateChannel,
    RemoveChannelMember,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    OccurredAt,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest


class IMSessionAttachmentTarget(Protocol):
    """The Context an attachment commits to, under its caller's identities."""

    @property
    def context_id(self) -> ContextId: ...

    async def communication(self) -> CommunicationState: ...

    def command_id(self, operation: str) -> CommandId: ...

    def clock(self) -> OccurredAt: ...

    async def submit(self, command: Command) -> None: ...


def im_session_channel_id(context_id: ContextId, endpoint_id: EndpointId) -> ChannelId:
    """The Channel one Context holds for one IM session."""

    return ChannelId(
        short_id_from_digest(
            ObjectKind.CHANNEL,
            sha256_hex(f"context-session:{len(context_id)}:{context_id}:{endpoint_id}"),
        )
    )


def im_session_conversation_name(title: str, display_name: str) -> str:
    """One label for the session's Endpoint and its Channel."""

    return title.strip() or display_name.strip() or IM_UNTITLED_CONVERSATION_LABEL


async def attach_im_session(
    target: IMSessionAttachmentTarget,
    *,
    descriptor: ImEndpointDescriptor,
    member_endpoint_id: EndpointId,
) -> ChannelId:
    """Make the session and ``member_endpoint_id`` the members of its Channel.

    A second attach of the same session moves its membership here instead of
    adding one, so inbound ingress always resolves to a single route.
    """

    if descriptor.owner_context_id != target.context_id:
        raise PermissionError("IM attachment descriptor names another Context")
    if descriptor.session is None:
        if not descriptor.setup_person:
            raise ValueError("IM attachment descriptor names no provider recipient")
        endpoint_id = im_setup_person_endpoint_id(
            descriptor.platform, descriptor.connection, descriptor.setup_person
        )
    else:
        endpoint_id = im_session_endpoint_id(
            descriptor.platform, descriptor.connection, descriptor.session
        )
    channel_id = im_session_channel_id(target.context_id, endpoint_id)
    await _ensure_endpoint(
        target,
        CommunicationEndpoint(endpoint_id=endpoint_id, descriptor=descriptor),
    )
    state = await target.communication()
    if not any(
        channel.definition.channel_id == channel_id for channel in state.channels
    ):
        command_id = target.command_id("communication.channel.create_im_session")
        await target.submit(
            Command(
                command_id=command_id,
                name=CREATE_CHANNEL,
                data=CreateChannel(
                    # The platform, connection and session belong to the IM
                    # Endpoint added as a member below, which already holds
                    # them; the Channel carries only its own name.
                    channel=ChannelDefinition(
                        channel_id=channel_id,
                        name=ChannelName(descriptor.name),
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=target.clock(),
                ),
            )
        )
    state = await target.communication()
    for stale_channel_id in tuple(
        membership.channel_id
        for membership in state.memberships
        if membership.endpoint_id == endpoint_id and membership.channel_id != channel_id
    ):
        command_id = target.command_id(
            f"communication.channel.remove_member:{stale_channel_id}:{endpoint_id}"
        )
        await target.submit(
            Command(
                command_id=command_id,
                name=REMOVE_MEMBER,
                data=RemoveChannelMember(
                    channel_id=stale_channel_id,
                    endpoint_id=endpoint_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=target.clock(),
                ),
            )
        )
    await ensure_channel_member(target, channel_id=channel_id, endpoint_id=endpoint_id)
    await ensure_channel_member(
        target, channel_id=channel_id, endpoint_id=member_endpoint_id
    )
    return channel_id


async def ensure_channel_member(
    target: IMSessionAttachmentTarget,
    *,
    channel_id: ChannelId,
    endpoint_id: EndpointId,
) -> None:
    if (await target.communication()).is_member(channel_id, endpoint_id):
        return
    command_id = target.command_id(
        f"communication.channel.add_member:{channel_id}:{endpoint_id}"
    )
    await target.submit(
        Command(
            command_id=command_id,
            name=ADD_MEMBER,
            data=AddChannelMember(
                channel_id=channel_id,
                endpoint_id=endpoint_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=target.clock(),
            ),
        )
    )


async def _ensure_endpoint(
    target: IMSessionAttachmentTarget, endpoint: CommunicationEndpoint
) -> None:
    state = await target.communication()
    existing = next(
        (
            item.endpoint
            for item in state.endpoints
            if item.endpoint.endpoint_id == endpoint.endpoint_id
        ),
        None,
    )
    if existing is not None:
        registered = existing.descriptor
        admitted = endpoint.descriptor
        comparable = registered
        if isinstance(registered, ImEndpointDescriptor) and isinstance(
            admitted, ImEndpointDescriptor
        ):
            comparable = registered.model_copy(update={"name": admitted.name})
        if comparable != admitted:
            raise PermissionError(
                "Registered endpoint differs from the admitted provider identity"
            )
        return
    command_id = target.command_id(
        f"communication.channel.register:{endpoint.endpoint_id}"
    )
    await target.submit(
        Command(
            command_id=command_id,
            name=REGISTER_ENDPOINT,
            data=RegisterEndpoint(
                endpoint=endpoint,
                message_id=derive_message_id(command_id, 0),
                occurred_at=target.clock(),
            ),
        )
    )


__all__ = [
    "IMSessionAttachmentTarget",
    "attach_im_session",
    "ensure_channel_member",
    "im_session_channel_id",
    "im_session_conversation_name",
]

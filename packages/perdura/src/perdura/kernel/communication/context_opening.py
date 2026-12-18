"""Initial native communication facts committed with the Context opening."""

from hashlib import sha256

from perdura.abi.notice.message import Message
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.channel_commands import (
    AddChannelMember,
    CreateChannel,
    decide_add_member,
    decide_create_channel,
)
from perdura.kernel.communication.endpoint_commands import (
    RegisterEndpoint,
    decide_register_endpoint,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest


def operator_channel_id(context_id: ContextId) -> ChannelId:
    return ChannelId(
        short_id_from_digest(
            ObjectKind.CHANNEL,
            sha256(f"operator-channel\x00{context_id}".encode()).hexdigest(),
        )
    )


def parent_context_channel_id(
    context_id: ContextId, parent_context_id: ContextId
) -> ChannelId:
    return ChannelId(
        short_id_from_digest(
            ObjectKind.CHANNEL,
            sha256(
                f"parent-context-channel\x00{context_id}\x00{parent_context_id}".encode()
            ).hexdigest(),
        )
    )


def opening_communication_facts(
    *,
    responsible: ContextEndpointDescriptor,
    parent_endpoint: ContextEndpointDescriptor | None,
    opening_message_id: MessageId,
    occurred_at: OccurredAt,
    communication: CommunicationState,
) -> tuple[Message, ...]:
    context_id = responsible.context_id
    command_id = derive_downstream_command_id(
        opening_message_id, CommandName("communication.open_context")
    )
    facts: list[Message] = []
    current = communication

    def append(batch: tuple[Message, ...]) -> None:
        nonlocal current
        for message in batch:
            current = reduce_communication(current, message)
            facts.append(message)

    def register(endpoint: CommunicationEndpoint) -> None:
        append(
            decide_register_endpoint(
                RegisterEndpoint(
                    endpoint=endpoint,
                    message_id=derive_message_id(command_id, len(facts)),
                    occurred_at=occurred_at,
                ),
                current,
            )
        )

    def channel(channel_id: ChannelId, name: str, endpoints: tuple) -> None:
        append(
            decide_create_channel(
                CreateChannel(
                    channel=ChannelDefinition(
                        channel_id=channel_id, name=ChannelName(name)
                    ),
                    message_id=derive_message_id(command_id, len(facts)),
                    occurred_at=occurred_at,
                ),
                current,
            )
        )
        for endpoint in endpoints:
            append(
                decide_add_member(
                    AddChannelMember(
                        channel_id=channel_id,
                        endpoint_id=endpoint,
                        message_id=derive_message_id(command_id, len(facts)),
                        occurred_at=occurred_at,
                    ),
                    current,
                )
            )

    own_endpoint = context_endpoint_id(context_id)
    register(CommunicationEndpoint(endpoint_id=own_endpoint, descriptor=responsible))
    if parent_endpoint is not None:
        parent = context_endpoint_id(parent_endpoint.context_id)
        register(CommunicationEndpoint(endpoint_id=parent, descriptor=parent_endpoint))
        channel(
            parent_context_channel_id(context_id, parent_endpoint.context_id),
            "Parent conversation",
            (own_endpoint, parent),
        )
    dashboard = dashboard_endpoint_id(context_id)
    register(
        CommunicationEndpoint(
            endpoint_id=dashboard,
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform="dashboard",
                connection="default",
                session=context_id,
                name="Operator",
                owner_context_id=context_id,
                profile_id=None,
                profile_owner=None,
            ),
        )
    )
    channel(operator_channel_id(context_id), "Conversation", (own_endpoint, dashboard))
    return tuple(facts)

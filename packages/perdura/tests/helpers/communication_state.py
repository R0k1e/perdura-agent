"""Build communication state the way the runtime builds it: members first.

A Channel carries no kind, so who is in it is what makes it a Context's operator
Channel, an IM session, or a group. A fixture that creates a Channel without its
memberships describes a state the runtime never produces, and every membership
query would read it as belonging to nobody.

A Context's complete state holds every Message; its current view holds only
some (`perdura.kernel.context.held_messages`). A fixture that stands for the
complete state builds it through `complete_communication` or `with_messages`.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    CommunicationState,
    EndpointProjection,
)
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, OccurredAt

from helpers.context_execution import responsible_descriptor


def complete_communication(
    *,
    messages: Iterable[PostedCommunicationMessage] = (),
    endpoints: tuple[EndpointProjection, ...] = (),
    channels: tuple[ChannelProjection, ...] = (),
    memberships: tuple[ChannelMembership, ...] = (),
    channel_read_cursors: tuple[ChannelReadCursor, ...] = (),
) -> CommunicationState:
    """A complete communication slice: it holds every Message, each at its order."""

    return CommunicationState(
        endpoints=endpoints,
        channels=channels,
        memberships=memberships,
        messages=tuple(messages),
        channel_read_cursors=channel_read_cursors,
    )


def with_messages(
    communication: CommunicationState,
    messages: Iterable[PostedCommunicationMessage],
) -> CommunicationState:
    """The same complete slice, holding exactly these Messages.

    A current view holds only some Messages, so replacing them would describe
    a state the runtime never produces; it is refused.
    """

    if communication.held is not None:
        raise AssertionError(
            "with_messages: a current view holds only some Messages; "
            "build the fixture from a complete state"
        )
    return communication.model_copy(update={"messages": tuple(messages)})


def context_endpoint(context_id: str, *, at: float = 1.0) -> EndpointProjection:
    return EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=context_endpoint_id(ContextId(context_id)),
            descriptor=responsible_descriptor(ContextId(context_id)),
        ),
        registered_at=OccurredAt(at),
    )


def dashboard_endpoint(context_id: str, *, at: float = 1.0) -> EndpointProjection:
    return EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=dashboard_endpoint_id(context_id),
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform="dashboard",
                connection="default",
                session=context_id,
                name="Dashboard",
                owner_context_id=ContextId(context_id),
                profile_id=None,
                profile_owner=None,
            ),
        ),
        registered_at=OccurredAt(at),
    )


def channel_with_members(
    channel_id: ChannelId,
    name: str,
    members: tuple[EndpointProjection, ...],
    *,
    at: float = 1.0,
    is_open: bool = True,
) -> CommunicationState:
    """One Channel, its member Endpoints, and the memberships that join them."""

    return CommunicationState(
        endpoints=members,
        channels=(
            ChannelProjection(
                definition=ChannelDefinition(
                    channel_id=channel_id,
                    name=ChannelName(name),
                ),
                created_at=OccurredAt(at),
                is_open=is_open,
            ),
        ),
        memberships=tuple(
            ChannelMembership(
                channel_id=channel_id,
                endpoint_id=member.endpoint.endpoint_id,
            )
            for member in members
        ),
    )


def operator_channel_state(
    context_id: str,
    *,
    channel_id: ChannelId | None = None,
    name: str = "Context UI",
    at: float = 1.0,
) -> CommunicationState:
    """The Channel one Context shares with its operator, exactly as provisioning builds it."""

    resolved_channel_id = channel_id or operator_channel_id(ContextId(context_id))
    return channel_with_members(
        resolved_channel_id,
        name,
        (context_endpoint(context_id, at=at), dashboard_endpoint(context_id, at=at)),
        at=at,
    )


def merge_communication_states(*states: CommunicationState) -> CommunicationState:
    """Concatenate disjoint slices, keeping each Endpoint registered once."""

    endpoints: list[EndpointProjection] = []
    seen: set[EndpointId] = set()
    for state in states:
        for endpoint in state.endpoints:
            if endpoint.endpoint.endpoint_id in seen:
                continue
            seen.add(endpoint.endpoint.endpoint_id)
            endpoints.append(endpoint)
    return complete_communication(
        endpoints=tuple(endpoints),
        channels=tuple(channel for state in states for channel in state.channels),
        memberships=tuple(
            membership for state in states for membership in state.memberships
        ),
        messages=tuple(message for state in states for message in state.all_messages()),
    )


__all__ = [
    "channel_with_members",
    "complete_communication",
    "context_endpoint",
    "dashboard_endpoint",
    "merge_communication_states",
    "operator_channel_state",
    "with_messages",
]

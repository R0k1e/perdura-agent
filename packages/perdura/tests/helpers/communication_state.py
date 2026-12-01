"""Build communication state the way the runtime builds it: members first.

A Channel carries no kind, so who is in it is what makes it a Context's operator
Channel, an IM session, or a group. A fixture that creates a Channel without its
memberships describes a state the runtime never produces, and every membership
query would read it as belonging to nobody.
"""

from __future__ import annotations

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
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    CommunicationState,
    EndpointProjection,
)
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, OccurredAt

from helpers.context_execution import responsible_descriptor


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
    return CommunicationState(
        endpoints=tuple(endpoints),
        channels=tuple(channel for state in states for channel in state.channels),
        memberships=tuple(
            membership for state in states for membership in state.memberships
        ),
        messages=tuple(message for state in states for message in state.messages),
    )


__all__ = [
    "channel_with_members",
    "context_endpoint",
    "dashboard_endpoint",
    "merge_communication_states",
    "operator_channel_state",
]

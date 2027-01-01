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

from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.channel_records import (
    EndpointProjection,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.primitive.identities import ContextId, OccurredAt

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


__all__ = [
    "context_endpoint",
    "dashboard_endpoint",
]

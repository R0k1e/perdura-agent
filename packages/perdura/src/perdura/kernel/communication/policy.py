"""Pure default policies for communication authorization and delivery facts."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.kernel.communication.command_support import runtime_message
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
    ProviderTarget,
)
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.kernel.delivery.requests import send_request
from perdura.kernel.resource.errors import ResourceNotRegistered, ResourceScopeMismatch
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    ResourceId,
)


def validate_registered_context_resources(
    sender_endpoint_id: EndpointId,
    resource_ids: tuple[ResourceId, ...],
    resources: ResourceState,
) -> None:
    """Require every attachment to exist in the owning Job Resource state."""

    if resources.scope is not ResourceScope.CONTEXT:
        raise ResourceScopeMismatch(
            "validate_registered_context_resources: expected Job Resource state; "
            f"actual_scope={resources.scope.value!r} "
            f"sender_endpoint_id={sender_endpoint_id!r} "
            f"resource_ids={resource_ids!r}"
        )
    for resource_id in dict.fromkeys(resource_ids):
        if resources.get(resource_id) is None:
            raise ResourceNotRegistered(
                resource_id=resource_id,
                scope=resources.scope.value,
                location="validate_registered_context_resources",
                context=(
                    f"sender_endpoint_id={sender_endpoint_id!r} "
                    f"resource_ids={resource_ids!r}"
                ),
            )


def plan_provider_deliveries(
    command: PostCommunicationMessage,
    state: CommunicationState,
) -> tuple[OutboundDelivery, ...]:
    """The external recipients a Message goes out to.

    A Dashboard reads the committed Message itself, so nothing is sent to it.
    """

    if command.code_run_id is not None:
        _require_checked_accounts(command, state)
    planned: list[OutboundDelivery] = []
    if command.delivery_targets:
        for direct_target in command.delivery_targets:
            state.endpoint(direct_target.endpoint_id)
            if not state.is_member(command.channel_id, direct_target.endpoint_id):
                raise ValueError(
                    "plan_provider_deliveries: delivery endpoint must belong to the "
                    "target Channel; "
                    f"channel_id={command.channel_id!r} "
                    f"endpoint_id={direct_target.endpoint_id!r}"
                )
            endpoint_ids = _provider_endpoint_ids(direct_target.provider_target)
            for endpoint_id in endpoint_ids:
                state.endpoint(endpoint_id)
                if not state.is_member(command.channel_id, endpoint_id):
                    raise ValueError(
                        "plan_provider_deliveries: direct target endpoint must belong "
                        "to the target Channel; "
                        f"channel_id={command.channel_id!r} endpoint_id={endpoint_id!r}"
                    )
        return tuple(
            OutboundDelivery(
                endpoint_id=target.endpoint_id,
                provider_target=target.provider_target,
                activation=command.greets_for,
            )
            for target in command.delivery_targets
            if not (
                isinstance(target.provider_target, ImDeliveryTarget)
                and target.provider_target.provider == DASHBOARD_PLATFORM
            )
        )
    for membership in state.memberships:
        if (
            membership.channel_id != command.channel_id
            or membership.endpoint_id == command.sender_endpoint_id
        ):
            continue
        endpoint = state.endpoint(membership.endpoint_id).endpoint
        descriptor = endpoint.descriptor
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.platform == DASHBOARD_PLATFORM
        ):
            continue
        if descriptor.setup_person and descriptor.session is None:
            continue
        target = descriptor.session or descriptor.connection
        planned.append(
            OutboundDelivery(
                endpoint_id=endpoint.endpoint_id,
                provider_target=ImDeliveryTarget(
                    kind=DeliveryTargetKind.IM,
                    binding=HostControlDeliveryBinding(),
                    provider=descriptor.platform,
                    chat_id=target,
                    profile_id=descriptor.profile_id,
                    profile_owner=descriptor.profile_owner,
                ),
            )
        )
    return tuple(planned)


def requested_sends(
    command: PostCommunicationMessage,
    state: CommunicationState,
    context_id: ContextId,
) -> tuple[Message, ...]:
    """Request each send of a Message, in the commit that posts it."""

    return tuple(
        runtime_message(
            message_id=fact_id,
            name=SYSCALL_REQUESTED,
            occurred_at=command.occurred_at,
            payload=request,
            caused_by=command.message_id,
        )
        for delivery in plan_provider_deliveries(command, state)
        for fact_id, request in (
            send_request(context_id, command.message_id, delivery),
        )
    )


def _require_checked_accounts(
    command: PostCommunicationMessage, state: CommunicationState
) -> None:
    """Refuse code's post to an external chat whose account nobody checked.

    The Host itself posts on a Channel without naming an account; code never
    does, so a missing target means the caller skipped the permission check.
    """

    checked = {
        target.endpoint_id
        for target in command.delivery_targets
        if isinstance(target.provider_target, ImDeliveryTarget)
        and isinstance(target.provider_target.binding, PreparedAccountDeliveryBinding)
    }
    for membership in state.memberships:
        if (
            membership.channel_id != command.channel_id
            or membership.endpoint_id == command.sender_endpoint_id
            or membership.endpoint_id in checked
        ):
            continue
        descriptor = state.endpoint(membership.endpoint_id).endpoint.descriptor
        if (
            isinstance(descriptor, ImEndpointDescriptor)
            and descriptor.platform != DASHBOARD_PLATFORM
        ):
            raise PermissionError(
                "A CodeRun's message to an external chat requires its checked account"
            )


def _provider_endpoint_ids(target: ProviderTarget) -> tuple[EndpointId, ...]:
    if isinstance(target, EmailDeliveryTarget):
        return (
            *target.to_endpoint_ids,
            *target.cc_endpoint_ids,
            *target.bcc_endpoint_ids,
            *target.reply_to_endpoint_ids,
        )
    return ()


__all__ = [
    "plan_provider_deliveries",
    "requested_sends",
    "validate_registered_context_resources",
]

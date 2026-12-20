"""Pure default policies for communication authorization and delivery facts."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.kernel.communication.message_commands import (
    DeliveryRequestDraft,
    PostCommunicationMessage,
)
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
from perdura.kernel.resource.errors import ResourceNotRegistered, ResourceScopeMismatch
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import DeliveryId, EndpointId, MessageId, ResourceId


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
) -> tuple[DeliveryRequestDraft, ...]:
    """Plan durable obligations for non-Task members of the target Channel."""

    if command.code_run_id is not None:
        _require_checked_accounts(command, state)
    drafts: list[DeliveryRequestDraft] = []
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
            _draft(
                message_id=command.message_id,
                endpoint_id=target.endpoint_id,
                provider_target=target.provider_target,
            )
            for target in command.delivery_targets
        )
    for membership in state.memberships:
        if (
            membership.channel_id != command.channel_id
            or membership.endpoint_id == command.sender_endpoint_id
        ):
            continue
        endpoint = state.endpoint(membership.endpoint_id).endpoint
        descriptor = endpoint.descriptor
        if not isinstance(descriptor, ImEndpointDescriptor):
            continue
        if descriptor.setup_person and descriptor.session is None:
            continue
        target = descriptor.session or descriptor.connection
        drafts.append(
            _draft(
                message_id=command.message_id,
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
    return tuple(drafts)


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


def _draft(
    *,
    message_id: MessageId,
    endpoint_id: EndpointId,
    provider_target: ProviderTarget,
) -> DeliveryRequestDraft:
    delivery_identity = _digest("delivery", message_id, endpoint_id)
    return DeliveryRequestDraft(
        fact_message_id=MessageId(_digest("delivery-fact", delivery_identity)),
        delivery_id=DeliveryId(delivery_identity),
        endpoint_id=endpoint_id,
        provider_target=provider_target,
    )


def _digest(domain: str, *parts: str) -> str:
    return sha256("\x00".join((domain, *parts)).encode("utf-8")).hexdigest()


def _provider_endpoint_ids(target: ProviderTarget) -> tuple[EndpointId, ...]:
    if isinstance(target, EmailDeliveryTarget):
        return (
            *target.to_endpoint_ids,
            *target.cc_endpoint_ids,
            *target.bcc_endpoint_ids,
            *target.reply_to_endpoint_ids,
        )
    return ()


__all__ = ["plan_provider_deliveries", "validate_registered_context_resources"]

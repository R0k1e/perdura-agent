"""Validate a reply against the Host-retained mailbox capability and canonical route."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import ImEndpointDescriptor, MessageAddressing
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId


def answers_a_person(arguments: JsonObject, communication: CommunicationState) -> bool:
    """Whether a reply's anchor is a message a person sent through an IM session."""

    anchor = arguments.get("reply_to_message_id")
    if not isinstance(anchor, str) or not anchor:
        return False
    posted = message_by_id(communication, MessageId(anchor))
    if posted is None:
        return False
    descriptor = communication.endpoint(posted.sender_endpoint_id).endpoint.descriptor
    return isinstance(descriptor, ImEndpointDescriptor) and bool(descriptor.session)


def require_held_user_reply(
    *,
    owner: ContextId,
    sender_endpoint_id: EndpointId,
    arguments: JsonObject,
    bindings: tuple[StepRuntimeMailboxHandleBinding, ...],
    communication: CommunicationState,
) -> bool:
    channel = arguments.get("channel_id")
    anchor = arguments.get("reply_to_message_id")
    if not isinstance(channel, str) or not isinstance(anchor, str):
        raise PermissionError(
            "A user reply requires its fixed Channel and Message anchor"
        )
    held = any(
        binding.person_present
        and binding.owner_context_id == owner
        and str(binding.channel_id) == channel
        and str(binding.reply_to_message_id) == anchor
        for binding in bindings
    )
    if not held:
        raise PermissionError(
            "The user reply does not match a Host-held mailbox binding"
        )
    posted = communication.posted_message(MessageId(anchor))
    if (
        str(posted.channel_id) != channel
        or posted.addressing is not MessageAddressing.DIRECTED
        or posted.sender_endpoint_id == context_endpoint_id(owner)
        or not communication.is_member(ChannelId(channel), sender_endpoint_id)
        or not communication.is_member(ChannelId(channel), posted.sender_endpoint_id)
    ):
        raise PermissionError("The user reply anchor is not a directed member Message")
    descriptor = communication.endpoint(posted.sender_endpoint_id).endpoint.descriptor
    if not isinstance(descriptor, ImEndpointDescriptor) or not descriptor.session:
        raise PermissionError(
            "The user reply anchor does not have a canonical user route"
        )
    if descriptor.owner_context_id is not None and descriptor.owner_context_id != owner:
        raise PermissionError("The user reply route belongs to another Context")
    return True

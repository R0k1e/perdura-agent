"""The conversations of a Context with people outside: who began one, who asked in one."""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.channel_rows import channel_members, endpoint_row
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    INFERENCE,
    INPUT,
    MEMBERSHIP,
    MESSAGE,
    context_of,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ChannelId, EndpointId


class RequesterConversation(NamedTuple):
    """The conversation in which one person asked for the work of an Inference."""

    channel_id: ChannelId
    person: CommunicationEndpoint
    members: tuple[EndpointId, ...]


def setup_person_for_conversation(
    rows: RowReader, account: MessagingAccountPermissionObject, chat_id: str
) -> str | None:
    """The person whose sign-in opened this conversation of the Context, if any."""

    context_id = context_of(rows).context_id
    for held in rows.all(ENDPOINT):
        descriptor = held.endpoint.descriptor
        if (
            isinstance(descriptor, ImEndpointDescriptor)
            and descriptor.session == chat_id
            and descriptor.setup_account == account
            and descriptor.setup_person
            and descriptor.owner_context_id == context_id
            and descriptor.profile_id
            == gateway_profile_id(account.owner, account.platform, account.profile_name)
        ):
            return descriptor.setup_person
    return None


def requester_conversation(
    rows: RowReader, asker: ContextInferenceOrigin
) -> RequesterConversation | None:
    """The one person's conversation that asked for this work, when it is proven.

    A private approval goes there. So everything the Inference took came from
    that conversation, the person still talks in it and in no other, and the
    Agent that asks still answers in it.
    """

    context_id = context_of(rows).context_id
    admission = rows.get(INFERENCE, str(asker.operation_id))
    if admission is None or admission.origin != asker:
        return None
    origin = admission.communication_origin
    if origin is None or origin.source_context_id != context_id:
        return None
    message = rows.get(MESSAGE, str(origin.message_id))
    if (
        message is None
        or message.channel_id != origin.channel_id
        or message.origin is not None
        or message.code_run_id is not None
    ):
        return None
    chain = _continued(rows, admission)
    if chain is None:
        return None
    taken = tuple(
        entry
        for item in chain
        for entry in rows.where(INPUT, "claimed_by", str(item.origin.operation_id))
    )
    if not any(entry.source_message_id == message.message_id for entry in taken) or {
        (entry.source_context_id, entry.channel_id) for entry in taken
    } != {(context_id, message.channel_id)}:
        return None
    channel = rows.get(CHANNEL, str(message.channel_id))
    if channel is None or not channel.is_open:
        return None
    # A session is routed to exactly one current Channel. Reattachment must
    # not send a private approval back to the old conversation.
    sender_id = message.sender_endpoint_id
    if tuple(
        membership.channel_id
        for membership in rows.where(MEMBERSHIP, "endpoint", str(sender_id))
    ) != (message.channel_id,):
        return None
    person = endpoint_row(rows, sender_id).endpoint
    if not _is_own_im_person(person, context_id):
        return None
    members = tuple(
        member.endpoint_id for member in channel_members(rows, message.channel_id)
    )
    if admission.responsible_endpoint_id not in members:
        return None
    return RequesterConversation(message.channel_id, person, members)


def _continued(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[InferenceAdmission, ...] | None:
    """The Inference and those it goes on with, None when one is another's work."""

    chain = [admission]
    while (previous := chain[-1].continued_from) is not None:
        prior = rows.get(INFERENCE, str(previous))
        if (
            prior is None
            or prior in chain
            or prior.origin.input_message_id != admission.origin.input_message_id
            or prior.communication_origin != admission.communication_origin
        ):
            return None
        chain.append(prior)
    return tuple(chain)


def _is_own_im_person(endpoint: CommunicationEndpoint, context_id: str) -> bool:
    descriptor = endpoint.descriptor
    return (
        isinstance(descriptor, ImEndpointDescriptor)
        and descriptor.platform != DASHBOARD_PLATFORM
        and descriptor.owner_context_id == context_id
        and descriptor.profile_owner is not None
        and bool(descriptor.session)
        and descriptor.profile_id
        == gateway_profile_id(
            descriptor.profile_owner, descriptor.platform, descriptor.connection
        )
    )


__all__ = [
    "RequesterConversation",
    "requester_conversation",
    "setup_person_for_conversation",
]

"""The conversations of a Context with people outside: who began one, who asked in one."""

from __future__ import annotations

from collections import deque
from typing import NamedTuple

from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.channel_rows import channel_members, endpoint_row
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunSettled,
    CodeRunStillRunning,
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.inference_commands import continued_inference
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    INFERENCE,
    INPUT,
    MEMBERSHIP,
    MESSAGE,
    context_of,
)
from perdura.kernel.delivery.send_rows import ended_send
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import ChannelId, EndpointId, OperationId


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


class _Request(NamedTuple):
    """The message some work answers, and the conversations that asked for it."""

    message: PostedCommunicationMessage
    answering: EndpointId
    # None beside the conversations: an input that no conversation sent.
    asked_in: frozenset[ChannelId | None]
    inputs: tuple[InboxEntry, ...]


def requester_conversation(
    rows: RowReader, asker: ContextInferenceOrigin
) -> RequesterConversation | None:
    """The one person's conversation that asked for this work, when it is proven.

    A private approval goes there. So everything that asked for the work came
    from that conversation, the person still talks in it and in no other, and
    the Agent that asks still answers in it.
    """

    request = _request(rows, asker)
    if request is None or len(request.asked_in) != 1:
        return None
    return _conversation(rows, request.message, request.answering)


def chats_sharing_a_request(
    rows: RowReader, asker: ContextInferenceOrigin
) -> tuple[RequesterConversation, ...]:
    """The chats that asked for work which others may have asked for too.

    Its approval belongs to the Dashboard; these chats are told so.
    """

    request = _request(rows, asker)
    if request is None or len(request.asked_in) == 1:
        return ()
    told: dict[ChannelId, RequesterConversation] = {}
    for item in request.inputs:
        message = rows.get(MESSAGE, str(item.source_message_id))
        if message is None or message.channel_id in told:
            continue
        chat = _conversation(rows, message, request.answering)
        if chat is not None:
            told[message.channel_id] = chat
    return tuple(told.values())


def _request(rows: RowReader, asker: ContextInferenceOrigin) -> _Request | None:
    """What asked for the work of this Inference, when its inputs prove it.

    A damaged Inference of that work proves nothing.
    """

    try:
        return _proven_request(rows, asker)
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return None


def _proven_request(rows: RowReader, asker: ContextInferenceOrigin) -> _Request | None:
    context_id = context_of(rows).context_id
    admission = rows.get(INFERENCE, str(asker.operation_id))
    if admission is None or admission.origin != asker:
        return None
    asked = _asking_inputs(rows, admission)
    if asked is None:
        return None
    origin, inputs = asked
    message = rows.get(MESSAGE, str(origin.message_id))
    if (
        origin.source_context_id != context_id
        or message is None
        or message.channel_id != origin.channel_id
        or message.origin is not None
        or message.code_run_id is not None
        or any(item.source_context_id != context_id for item in inputs)
    ):
        return None
    return _Request(
        message=message,
        answering=admission.responsible_endpoint_id,
        asked_in=frozenset((message.channel_id, *(item.channel_id for item in inputs))),
        inputs=inputs,
    )


def _asking_inputs(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[RunCommunicationOrigin, tuple[InboxEntry, ...]] | None:
    """The message this work answers, and every input that asked for the work.

    A report of the Agent's own earlier work may lead to more of that work, so
    whoever asked for the work asks still, also beside a message. The notice
    that an earlier send ended asks for nothing.
    """

    origin: RunCommunicationOrigin | None = None
    asked: list[InboxEntry] = []
    seen: set[OperationId] = set()
    pending = deque((admission,))
    while pending:
        current = pending.popleft()
        if current.origin.operation_id in seen:
            continue
        seen.add(current.origin.operation_id)
        inputs = _inputs_read_by(rows, current)
        if inputs is None:
            return None
        origin = origin or current.communication_origin
        for item in inputs:
            earlier = _inference_carried_on(rows, item)
            if earlier is not None:
                pending.append(earlier)
            elif ended_send(rows, item.name, item.body) is None:
                asked.append(item)
    return None if origin is None else (origin, tuple(asked))


def _inputs_read_by(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[InboxEntry, ...] | None:
    """The inputs an Inference and those it goes on with claimed, when proven."""

    chain = _continued(rows, admission)
    if chain is None:
        return None
    inputs: list[InboxEntry] = []
    for item in chain:
        held = RowPage(lookup=("claimed_by", str(item.origin.operation_id)))
        for _number, entry in rows.readable(INPUT, held):
            if isinstance(entry, StoredRowInvalid):
                # Whoever sent it is unknown.
                return None
            inputs.append(entry)
    origin = admission.communication_origin
    if not inputs or (
        origin is not None
        and not any(
            item.source_message_id == origin.message_id
            and item.source_context_id == origin.source_context_id
            and item.channel_id == origin.channel_id
            for item in inputs
        )
    ):
        return None
    return tuple(inputs)


def _inference_carried_on(
    rows: RowReader, item: InboxEntry
) -> InferenceAdmission | None:
    """The Inference whose own work this input reports, when it reports one."""

    if item.name == CODE_RUN_SETTLED:
        settled = CodeRunSettled.model_validate(item.body)
        return inference_of_code(rows, settled.code_run_id)
    if item.name == CODE_RUN_STILL_RUNNING:
        reminder = CodeRunStillRunning.model_validate(item.body)
        return inference_of_code(rows, reminder.code_run_id)
    full = continued_inference(rows, item.message_id)
    return (
        None
        if full is None
        else rows.get(INFERENCE, str(full.inference_origin.operation_id))
    )


def _conversation(
    rows: RowReader, message: PostedCommunicationMessage, answering: EndpointId
) -> RequesterConversation | None:
    """Where this message was written, when that outside chat can be answered."""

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
    if not _is_own_im_person(person, context_of(rows).context_id):
        return None
    members = tuple(
        member.endpoint_id for member in channel_members(rows, message.channel_id)
    )
    if answering not in members:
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
    "chats_sharing_a_request",
    "requester_conversation",
    "setup_person_for_conversation",
]

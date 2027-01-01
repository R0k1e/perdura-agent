"""A Context's Channels and their Messages as a person or an Agent is shown them.

Each function is part of one question to the rows of the Context that holds the
Channel, so what a page shows of a Message, its answer, its thread and the
Inferences it reached was true at one position.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    AddressableChannelMessageData,
    AddressableChannelMessageMeta,
    AgentChannelInteractionRequestData,
    AgentChannelMessageView,
    ChannelAttachmentView,
    ChannelInteractionDecisionData,
    ChannelInteractionRequestData,
    ChannelLastMessageView,
    ChannelMediaMessageData,
    ChannelMessageData,
    ChannelMessageMeta,
    ChannelMessageOriginView,
    ChannelMessageReplyParentView,
    ChannelMessageReplySummaryView,
    ChannelMessageView,
    ChannelSenderIdentity,
    ChannelTextMessageData,
    UnreadableRecord,
)
from perdura.abi.plugin.ui import plugin_display_name
from perdura.app.card_lifecycle import card_lifecycle
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.interaction_use_cases import agent_interaction_request_lifecycle
from perdura.app.message_deliveries import InferencesAtArrival, message_deliveries
from perdura.contracts.public.channels.views import Channel, ChannelParticipant
from perdura.kernel.communication.channel_reads import (
    replies_to,
    reply_count,
    shown_channels,
    unread_messages,
)
from perdura.kernel.communication.channel_records import ChannelProjection
from perdura.kernel.communication.channel_rows import (
    channel_members,
    channel_row,
    endpoint_row,
    is_member,
    message_row,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    EmailEndpointDescriptor,
    ImEndpointDescriptor,
    ImportedEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.pending_requests import dashboard_endpoints
from perdura.kernel.communication.transform import (
    project_agent_interaction_request,
    projected_attachments,
)
from perdura.kernel.context.code_run_state import code_run_public_execution_id
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN_RECORD,
    ENDPOINT,
    INPUT,
    MESSAGE,
    active_inference,
)
from perdura.kernel.execution.agent_projection import message_preview
from perdura.kernel.inbox.damaged_inputs import lost_inputs_of
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader, RowSet
from perdura.kernel.resource.context_rows import registered_resource
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    InferenceAddress,
    MessageId,
)
from pydantic import TypeAdapter

_ADDRESSABLE_DATA: TypeAdapter[AddressableChannelMessageData] = TypeAdapter(
    AddressableChannelMessageData
)


def channel_reader(rows: RowReader, channel_id: ChannelId) -> EndpointId:
    """The endpoint through which the person who calls reads this Channel."""

    channel_row(rows, channel_id)
    matches = tuple(
        endpoint
        for endpoint in dashboard_endpoints(rows)
        if is_member(rows, channel_id, endpoint)
    )
    if len(matches) != 1:
        raise ContextAccessDenied(
            "Channel requires exactly one registered operator membership"
        )
    return matches[0]


def sender_identity(endpoint: CommunicationEndpoint) -> ChannelSenderIdentity:
    """Who an endpoint is, in the words a reader is shown."""

    descriptor = endpoint.descriptor
    context_id = None
    transport_label = None
    if isinstance(descriptor, ContextEndpointDescriptor):
        display_name = descriptor.display_name
        context_id = descriptor.context_id
    elif isinstance(descriptor, ImEndpointDescriptor):
        display_name = descriptor.name
        context_id = descriptor.owner_context_id
        transport_label = plugin_display_name(descriptor.platform)
    elif isinstance(descriptor, ImportedEndpointDescriptor):
        display_name = descriptor.name
        transport_label = descriptor.source
    elif isinstance(descriptor, EmailEndpointDescriptor):
        display_name = descriptor.mailbox_address
    else:
        raise ValueError("Unsupported native communication endpoint")
    return ChannelSenderIdentity(
        endpoint_id=str(endpoint.endpoint_id),
        endpoint_kind=descriptor.kind.value,
        display_name=display_name,
        transport_label=transport_label,
        avatar_label="".join(word[0] for word in display_name.split()[:2]).upper(),
        is_user=resolve_endpoint_authority(descriptor) is MessageAuthority.USER,
        is_operator=isinstance(descriptor, ImEndpointDescriptor)
        and descriptor.platform == "dashboard",
        context_id=context_id,
    )


def channel_list(rows: ContextRows, pending: frozenset[MessageId]) -> list[Channel]:
    """The Channels the person sees; `pending` are the cards an answer reaches."""

    shown = shown_channels(rows)
    readers = dashboard_endpoints(rows)
    cards = rows.where(MESSAGE, "request", "1")
    return [
        _channel(rows, channel, readers, cards, pending)
        for channel in rows.all(CHANNEL)
        if channel.definition.channel_id in shown
    ]


def _channel(
    rows: ContextRows,
    channel: ChannelProjection,
    readers: frozenset[EndpointId],
    cards: tuple[PostedCommunicationMessage, ...],
    pending: frozenset[MessageId],
) -> Channel:
    channel_id = channel.definition.channel_id
    identities = [
        sender_identity(member) for member in channel_members(rows, channel_id)
    ]
    source_context_ids = [
        identity.context_id
        for identity in identities
        if identity.endpoint_kind == "context" and identity.context_id is not None
    ]
    unread = unread_messages(rows, channel_id, readers)
    newest = rows.page(
        MESSAGE,
        RowPage(lookup=("channel", str(channel_id)), limit=1, newest_first=True),
    )
    last = newest[0][1] if newest else None
    return Channel(
        channel_id=channel_id,
        name=channel.definition.name,
        members=[
            ChannelParticipant(
                endpoint_id=EndpointId(identity.endpoint_id),
                name=identity.display_name,
                endpoint_kind=identity.endpoint_kind,
                transport_label=identity.transport_label,
                context_id=identity.context_id,
                is_user=identity.is_user,
            )
            for identity in identities
        ],
        member_count=len(identities),
        created_at=float(channel.created_at),
        message_count=rows.count(MESSAGE, "channel", str(channel_id)),
        last_at=None if last is None else float(last.occurred_at),
        is_default=rows.context.context_id in source_context_ids,
        source_context_ids=source_context_ids,
        unread_count=unread.count,
        first_unread_message_id=None
        if unread.first is None
        else unread.first[1].message_id,
        pending_request_count=sum(
            card.channel_id == channel_id and card.message_id in pending
            for card in cards
        ),
        last_message=None
        if last is None
        else ChannelLastMessageView(
            message_id=last.message_id,
            sender_display_name=_sender(rows, last).display_name,
            preview=message_preview(rows, last),
        ),
        has_active_run=active_inference(rows) is not None,
    )


def message_views(
    rows: ContextRows, messages: tuple[PostedCommunicationMessage, ...]
) -> list[ChannelMessageView]:
    """These Messages as a Channel shows them."""

    rows.read_ahead(
        RowSet(
            rows=(
                *((ENDPOINT, str(item.sender_endpoint_id)) for item in messages),
                *((INPUT, str(item.message_id)) for item in messages),
                *((MESSAGE, str(item.reply_to)) for item in messages if item.reply_to),
                *(
                    (CODE_RUN_RECORD, item.code_run_id)
                    for item in messages
                    if item.code_run_id is not None
                ),
            ),
        )
    )
    # Only the Message that began a thread counts its replies.
    rows.read_ahead(
        replies_to(item.message_id for item in messages if item.reply_to is None)
    )
    arrivals = InferencesAtArrival(rows, messages)
    lost = lost_inputs_of(rows, tuple(item.message_id for item in messages))
    return [
        _message_view(rows, message, arrivals, lost.get(message.message_id))
        for message in messages
    ]


def _message_view(
    rows: ContextRows,
    message: PostedCommunicationMessage,
    arrivals: InferencesAtArrival,
    lost: StoredRowInvalid | None,
) -> ChannelMessageView:
    return ChannelMessageView(
        message_id=message.message_id,
        observation_position=rows.position,
        channel=message.channel_id,
        meta=_meta(rows, message),
        data=_data(rows, message),
        attachments=[
            ChannelAttachmentView(
                resource_id=attachment.resource_id,
                name=attachment.name,
                media_type=registered_resource(rows, attachment.resource_id).media_type,
            )
            for attachment in message.attachments
        ],
        inference_inbox_deliveries=message_deliveries(rows, message, arrivals),
        unreadable=None
        if lost is None
        else UnreadableRecord(kind=lost.kind, key=lost.key),
        created_at=float(message.occurred_at),
    )


def agent_message_view(
    rows: ContextRows, message: PostedCommunicationMessage, *, private_root: Path
) -> AgentChannelMessageView:
    """One Message as an Agent reads it: no Inference and no private path."""

    content = message.content
    data = _data(rows, message)
    return AgentChannelMessageView(
        message_id=message.message_id,
        channel=message.channel_id,
        meta=AddressableChannelMessageMeta.model_validate(
            _meta(rows, message), from_attributes=True
        ),
        data=AgentChannelInteractionRequestData(
            context_id=content.context_id,
            request=project_agent_interaction_request(content),
            lifecycle=agent_interaction_request_lifecycle(
                content=content, lifecycle=data.lifecycle
            ),
        )
        if isinstance(content, InteractionRequestContent)
        and isinstance(data, ChannelInteractionRequestData)
        else _ADDRESSABLE_DATA.validate_python(data, from_attributes=True),
        attachments=list(
            projected_attachments(message.attachments, private_root=private_root)
        ),
        created_at=float(message.occurred_at),
    )


def _sender(
    rows: RowReader, message: PostedCommunicationMessage
) -> ChannelSenderIdentity:
    return sender_identity(endpoint_row(rows, message.sender_endpoint_id).endpoint)


def _meta(rows: ContextRows, message: PostedCommunicationMessage) -> ChannelMessageMeta:
    sender = _sender(rows, message)
    parent = None if message.reply_to is None else message_row(rows, message.reply_to)
    replies = 0 if parent is not None else reply_count(rows, message.message_id)
    return ChannelMessageMeta(
        name="communication.message_posted",
        sender_endpoint_id=sender.endpoint_id,
        sender_name=sender.display_name,
        sender_is_user=sender.is_user,
        sender_identity=sender,
        origin=_origin(rows, message),
        reply_parent=None
        if parent is None
        else ChannelMessageReplyParentView(
            message_id=parent.message_id,
            sender_identity=_sender(rows, parent),
            preview=message_preview(rows, parent),
        ),
        reply_summary=ChannelMessageReplySummaryView(reply_count=replies)
        if replies
        else None,
    )


def _origin(
    rows: ContextRows, message: PostedCommunicationMessage
) -> ChannelMessageOriginView | None:
    if message.code_run_id is not None:
        record = rows.get(CODE_RUN_RECORD, message.code_run_id)
        return ChannelMessageOriginView(
            context_id=rows.context.context_id,
            inference_id=None
            if record is None
            else code_run_public_execution_id(record),
            code_run_id=message.code_run_id,
        )
    if message.origin is None:
        return None
    return ChannelMessageOriginView(
        context_id=message.origin.context_id,
        inference_id=InferenceAddress(str(message.origin.run_id)),
        code_run_id=str(message.origin.step_id),
    )


def _data(rows: ContextRows, message: PostedCommunicationMessage) -> ChannelMessageData:
    content = message.content
    if isinstance(content, TextMessageContent):
        return ChannelTextMessageData(text=content.text)
    if isinstance(content, MediaMessageContent):
        return ChannelMediaMessageData(
            caption=content.caption, media_type=content.media_type
        )
    if isinstance(content, InteractionResponseContent):
        return ChannelInteractionDecisionData(
            response=content.response, answered_by_policy=content.answered_by_policy
        )
    if isinstance(content, InteractionRequestContent):
        # The one who asked is named even when it is another Context.
        # A request from code names no Run; its Message names the CodeRun, whose
        # inference is what one call's requests have in common.
        asked = _origin(rows, message)
        return ChannelInteractionRequestData(
            context_id=content.context_id,
            inference_id=InferenceAddress(str(content.run_id))
            if content.run_id is not None
            else None
            if asked is None
            else asked.inference_id,
            subscription_id=content.subscription_id,
            request=content.request,
            lifecycle=card_lifecycle(rows, content, message.message_id),
        )
    raise ValueError("Unsupported communication content")


__all__ = [
    "agent_message_view",
    "channel_list",
    "channel_reader",
    "message_views",
    "sender_identity",
]

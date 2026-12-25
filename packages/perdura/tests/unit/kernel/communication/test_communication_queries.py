from __future__ import annotations

import pytest
from helpers.communication_state import context_endpoint, dashboard_endpoint
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.channel_reads import CommunicationQueryError
from perdura.kernel.communication.channel_records import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelClosed,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    channel_by_id,
    channel_summary,
    context_channels,
    context_operator_channel,
    members_for_channel,
    message_by_id,
    messages_for_channel,
    open_channels,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(
    message_id: str,
    name: MessageName,
    payload: BaseModel,
    *,
    at: float,
    reply_to: MessageId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("communication-query-test"),
            ),
            at=OccurredAt(at),
            reply_to=reply_to,
        ),
        data=payload,
    )


def _state() -> tuple[CommunicationState, ChannelId, ChannelId]:
    context_id = ContextId("context-1")
    sender = context_endpoint_id(context_id)
    reader = dashboard_endpoint_id(context_id)
    primary = operator_channel_id(context_id)
    secondary = ChannelId("secondary")
    facts = (
        _message(
            "endpoint-task",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=context_endpoint(str(context_id), at=1.0).endpoint
            ),
            at=1.0,
        ),
        _message(
            "endpoint-reader",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=dashboard_endpoint(str(context_id), at=2.0).endpoint
            ),
            at=2.0,
        ),
        _message(
            "channel-primary",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=primary,
                    name="Primary",
                )
            ),
            at=3.0,
        ),
        _message(
            "channel-secondary",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=secondary,
                    name="System",
                )
            ),
            at=4.0,
        ),
        _message(
            "member-primary-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=primary, endpoint_id=sender),
            at=5.0,
        ),
        _message(
            "member-primary-reader",
            MEMBER_ADDED,
            MemberAdded(channel_id=primary, endpoint_id=reader),
            at=6.0,
        ),
        _message(
            "member-secondary-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=secondary, endpoint_id=sender),
            at=7.0,
        ),
        _message(
            "primary-1",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="first",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "secondary-1",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=secondary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="other",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "primary-2",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="second",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "primary-3",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="third",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
    )
    state = CommunicationState()
    for fact in facts:
        state = reduce_communication(state, fact)
    return state, primary, secondary


def test_lookup_context_channel_open_channels_and_members_are_pure_state_queries() -> (
    None
):
    state, primary, secondary = _state()

    assert channel_by_id(state, primary) == state.channel(primary)
    assert channel_by_id(state, ChannelId("missing")) is None
    assert message_by_id(state, MessageId("primary-2")) is not None
    assert message_by_id(state, MessageId("missing")) is None
    # The Context is in both Channels; only one of them holds its operator, and
    # membership is what tells them apart.
    assert context_operator_channel(state, ContextId("context-1")) == state.channel(
        primary
    )
    assert tuple(
        channel.definition.channel_id
        for channel in context_channels(state, ContextId("context-1"))
    ) == (primary, secondary)
    assert context_operator_channel(state, ContextId("absent-context")) is None
    assert tuple(item.definition.channel_id for item in open_channels(state)) == (
        primary,
        secondary,
    )
    assert tuple(
        member.endpoint.endpoint_id for member in members_for_channel(state, primary)
    ) == (context_endpoint_id("context-1"), dashboard_endpoint_id("context-1"))

    split_operator_membership = state.model_copy(
        update={
            "memberships": tuple(
                membership
                for membership in state.memberships
                if not (
                    membership.channel_id == primary
                    and membership.endpoint_id == context_endpoint_id("context-1")
                )
            )
        }
    )
    assert (
        context_operator_channel(split_operator_membership, ContextId("context-1"))
        is None
    )

    closed = reduce_communication(
        state,
        _message(
            "close-secondary",
            CHANNEL_CLOSED,
            ChannelClosed(channel_id=secondary),
            at=11.0,
        ),
    )
    assert tuple(item.definition.channel_id for item in open_channels(closed)) == (
        primary,
    )


def test_message_pagination_uses_canonical_identity_position_not_timestamp() -> None:
    state, primary, _ = _state()

    first_page = messages_for_channel(state, primary, limit=2)
    second_page = messages_for_channel(
        state,
        primary,
        limit=2,
        before_message_id=first_page.next_before_message_id,
    )

    assert tuple(message.message_id for message in first_page.messages) == (
        MessageId("primary-3"),
        MessageId("primary-2"),
    )
    assert first_page.has_more is True
    assert first_page.next_before_message_id == MessageId("primary-2")
    assert tuple(message.message_id for message in second_page.messages) == (
        MessageId("primary-1"),
    )
    assert second_page.has_more is False
    assert second_page.next_before_message_id is None

    with pytest.raises(CommunicationQueryError, match="another Channel"):
        messages_for_channel(
            state,
            primary,
            limit=2,
            before_message_id=MessageId("secondary-1"),
        )


def test_a_channel_summary_derives_from_the_state() -> None:
    state, primary, _ = _state()

    primary_summary = channel_summary(state, primary)
    assert primary_summary is not None
    assert primary_summary.message_count == 3
    assert primary_summary.last_message_id == MessageId("primary-3")
    assert len(primary_summary.members) == 2

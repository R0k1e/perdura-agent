from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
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
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.kernel.communication.attention_queries import (
    AttentionKind,
    attention_for,
    pending_attention,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    READ_CURSOR_ADVANCED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    interaction_response_for,
    messages_for_channel,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    CommunicationTransitionError,
    reduce_communication,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(
    message_id: str,
    name: MessageName,
    payload: BaseModel,
    at: float,
    *,
    reply_to: str | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-gateway"),
            ),
            at=OccurredAt(at),
            reply_to=None if reply_to is None else MessageId(reply_to),
        ),
        data=payload,
    )


def _topology() -> tuple[CommunicationState, EndpointId, ChannelId]:
    context_id = ContextId("context-1")
    endpoint_id = context_endpoint_id(str(context_id))
    channel_id = ChannelId("context-1:ui")
    endpoint = CommunicationEndpoint(
        endpoint_id=endpoint_id,
        descriptor=responsible_descriptor(context_id),
    )
    channel = ChannelDefinition(
        channel_id=channel_id,
        name="default",
    )
    state = CommunicationState()
    for message in (
        _message(
            "endpoint-1", ENDPOINT_REGISTERED, EndpointRegistered(endpoint=endpoint), 1
        ),
        _message("channel-1", CHANNEL_CREATED, ChannelCreated(channel=channel), 2),
        _message(
            "member-1",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=endpoint_id),
            3,
        ),
    ):
        state = reduce_communication(state, message)
    return state, endpoint_id, channel_id


def _post_text(
    state: CommunicationState,
    endpoint_id: EndpointId,
    channel_id: ChannelId,
    message_id: str,
    text: str,
    at: float,
) -> CommunicationState:
    return reduce_communication(
        state,
        _message(
            message_id,
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=channel_id,
                sender_endpoint_id=endpoint_id,
                content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
                attachments=(),
                origin=None,
            ),
            at,
        ),
    )


def test_im_history_is_queryable_newest_first_with_message_cursor() -> None:
    state, endpoint_id, channel_id = _topology()
    state = _post_text(state, endpoint_id, channel_id, "message-1", "one", 4)
    state = _post_text(state, endpoint_id, channel_id, "message-2", "two", 5)
    state = _post_text(state, endpoint_id, channel_id, "message-3", "three", 6)

    first = messages_for_channel(state, channel_id, limit=2)
    second = messages_for_channel(
        state,
        channel_id,
        limit=2,
        before_message_id=first.next_before_message_id,
    )

    assert tuple(item.message_id for item in first.messages) == (
        MessageId("message-3"),
        MessageId("message-2"),
    )
    assert first.has_more is True
    assert tuple(item.message_id for item in second.messages) == (
        MessageId("message-1"),
    )
    assert second.has_more is False


def test_im_reconnect_reduces_history_without_duplicate_message_identity() -> None:
    state, endpoint_id, channel_id = _topology()
    state = _post_text(state, endpoint_id, channel_id, "message-1", "one", 4)
    state = _post_text(state, endpoint_id, channel_id, "message-2", "two", 5)

    page = messages_for_channel(state, channel_id, limit=20)
    assert tuple(item.message_id for item in page.messages) == (
        MessageId("message-2"),
        MessageId("message-1"),
    )
    assert len({item.message_id for item in page.messages}) == len(page.messages)


def test_im_sender_does_not_receive_attention_for_its_own_message() -> None:
    state, endpoint_id, channel_id = _topology()
    state = _post_text(state, endpoint_id, channel_id, "message-1", "one", 4)

    assert state.all_messages()[0].sender_endpoint_id == endpoint_id
    assert attention_for(state, endpoint_id, unanswerable_runs=frozenset()) is None


def test_im_reader_attention_tracks_another_member_until_seen() -> None:
    state, reader_endpoint_id, channel_id = _topology()
    sender_context_id = ContextId("context-2")
    sender_endpoint_id = context_endpoint_id(str(sender_context_id))
    sender = CommunicationEndpoint(
        endpoint_id=sender_endpoint_id,
        descriptor=responsible_descriptor(sender_context_id),
    )
    state = reduce_communication(
        state,
        _message(
            "endpoint-2",
            ENDPOINT_REGISTERED,
            EndpointRegistered(endpoint=sender),
            4,
        ),
    )
    state = reduce_communication(
        state,
        _message(
            "member-2",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=sender_endpoint_id),
            5,
        ),
    )
    state = _post_text(state, sender_endpoint_id, channel_id, "message-1", "one", 6)

    attention = attention_for(state, reader_endpoint_id, unanswerable_runs=frozenset())
    if attention is None:
        raise AssertionError(
            "test_im_reader_attention_tracks_another_member_until_seen: "
            "another member's unread Message must produce attention; "
            f"reader_endpoint_id={reader_endpoint_id!r} channel_id={channel_id!r}"
        )
    assert attention.message_id == MessageId("message-1")
    assert attention.kind is AttentionKind.UNREAD

    state = reduce_communication(
        state,
        _message(
            "cursor-1",
            READ_CURSOR_ADVANCED,
            ReadCursorAdvanced(
                channel_id=channel_id,
                reader_endpoint_id=reader_endpoint_id,
                through_message_id=MessageId("message-1"),
            ),
            7,
        ),
    )
    assert (
        attention_for(state, reader_endpoint_id, unanswerable_runs=frozenset()) is None
    )


def test_im_interaction_response_correlates_only_to_request_message() -> None:
    state, endpoint_id, channel_id = _topology()
    context_id = ContextId("context-1")
    run_id = RunId("run-1")
    dashboard_id = dashboard_endpoint_id(str(context_id))
    state = reduce_communication(
        state,
        _message(
            "dashboard-endpoint",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=dashboard_id,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        connection="default",
                        session=str(context_id),
                        name="Dashboard",
                        owner_context_id=context_id,
                        profile_id=None,
                        profile_owner=None,
                    ),
                ),
            ),
            3.5,
        ),
    )
    state = reduce_communication(
        state,
        _message(
            "dashboard-member",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=dashboard_id),
            3.6,
        ),
    )
    request = reduce_communication(
        state,
        _message(
            "request-1",
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=channel_id,
                sender_endpoint_id=endpoint_id,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=run_id,
                    request=ApprovalRequest(
                        goal_epoch=0,
                        intent=InteractionIntent.APPROVAL,
                        title="Confirm",
                        permissions=(
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=FilesystemPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            namespace=FilesystemNamespace.HOST,
                                            owner_context_id=None,
                                            path="/fixture/report",
                                        ),
                                        level=PermissionLevel.READ,
                                    ),
                                ),
                                reason="test approval",
                            ),
                        ),
                    ),
                ),
                attachments=(),
                origin=None,
            ),
            4,
        ),
    )
    assert pending_attention(request, endpoint_id) is not None
    response = reduce_communication(
        request,
        _message(
            "response-1",
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=channel_id,
                sender_endpoint_id=dashboard_id,
                content=InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=ApprovalResponse(
                        intent=InteractionIntent.APPROVAL,
                        decision=ApprovalDecision.APPROVE,
                    ),
                ),
                attachments=(),
                origin=None,
            ),
            5,
            reply_to="request-1",
        ),
    )
    assert interaction_response_for(response, MessageId("request-1")) is not None
    assert pending_attention(response, endpoint_id) is None
    attention = attention_for(response, endpoint_id, unanswerable_runs=frozenset())
    assert attention is not None
    assert attention.kind is AttentionKind.UNREAD


def test_im_duplicate_message_identity_is_rejected_during_reconnect() -> None:
    state, endpoint_id, channel_id = _topology()
    message = _message(
        "message-1",
        MESSAGE_POSTED,
        MessagePosted(
            channel_id=channel_id,
            sender_endpoint_id=endpoint_id,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="one"),
            attachments=(),
            origin=None,
        ),
        4,
    )
    state = reduce_communication(state, message)
    with pytest.raises(
        CommunicationTransitionError, match="duplicate Message identity"
    ):
        reduce_communication(state, message)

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
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.attention_queries import (
    AttentionKind,
    attention_for,
    pending_attention,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    interaction_response_for,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(
    message_id: str,
    name: MessageName,
    data: BaseModel,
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
                component_id=RuntimeComponentId("test"),
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=data,
    )


def _ready_state() -> tuple[
    CommunicationState,
    EndpointId,
    EndpointId,
    ChannelId,
]:
    sender = context_endpoint_id("context-1")
    reader = dashboard_endpoint_id("context-1")
    channel_id = ChannelId("channel-1")
    messages = (
        _message(
            "e1",
            ENDPOINT_REGISTERED,
            EndpointRegistered(endpoint=context_endpoint("context-1").endpoint),
        ),
        _message(
            "e2",
            ENDPOINT_REGISTERED,
            EndpointRegistered(endpoint=dashboard_endpoint("context-1").endpoint),
        ),
        _message(
            "c1",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=channel_id,
                    name="default",
                )
            ),
        ),
        _message(
            "m1", MEMBER_ADDED, MemberAdded(channel_id=channel_id, endpoint_id=sender)
        ),
        _message(
            "m2", MEMBER_ADDED, MemberAdded(channel_id=channel_id, endpoint_id=reader)
        ),
    )
    state = CommunicationState()
    for message in messages:
        state = reduce_communication(state, message)
    return state, sender, reader, channel_id


def test_reducer_rebuilds_topology_messages_and_monotonic_cursors() -> None:
    state, sender, reader, channel_id = _ready_state()
    first = _message(
        "p1",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="one"),
            attachments=(),
        ),
    )
    second = _message(
        "p2",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="two"),
            attachments=(
                ResourceAttachment(
                    resource_id=ResourceId("resource-1"),
                    name="report.txt",
                ),
            ),
        ),
    )
    first_state = reduce_communication(state, first)
    second_state = reduce_communication(first_state, second)
    channel_cursor = _message(
        "r1",
        READ_CURSOR_ADVANCED,
        ReadCursorAdvanced(
            channel_id=channel_id,
            reader_endpoint_id=reader,
            through_message_id=MessageId("p2"),
        ),
    )
    rebuilt = CommunicationState()
    for message in (
        *(
            _message(
                "e1",
                ENDPOINT_REGISTERED,
                EndpointRegistered(endpoint=state.endpoints[0].endpoint),
            ),
            _message(
                "e2",
                ENDPOINT_REGISTERED,
                EndpointRegistered(endpoint=state.endpoints[1].endpoint),
            ),
            _message(
                "c1",
                CHANNEL_CREATED,
                ChannelCreated(channel=state.channels[0].definition),
            ),
            _message(
                "m1",
                MEMBER_ADDED,
                MemberAdded(channel_id=channel_id, endpoint_id=sender),
            ),
            _message(
                "m2",
                MEMBER_ADDED,
                MemberAdded(channel_id=channel_id, endpoint_id=reader),
            ),
        ),
        first,
        second,
        channel_cursor,
    ):
        rebuilt = reduce_communication(rebuilt, message)

    assert rebuilt == reduce_communication(second_state, channel_cursor)
    assert rebuilt.endpoints[0].registered_at == OccurredAt(1.0)
    assert rebuilt.channels[0].created_at == OccurredAt(1.0)
    assert rebuilt.all_messages()[0].occurred_at == OccurredAt(1.0)

    after_stale_acknowledgement = reduce_communication(
        rebuilt,
        _message(
            "r3",
            READ_CURSOR_ADVANCED,
            ReadCursorAdvanced(
                channel_id=channel_id,
                reader_endpoint_id=reader,
                through_message_id=MessageId("p1"),
            ),
        ),
    )
    assert after_stale_acknowledgement.channel_read_cursors[0].through_message_id == (
        MessageId("p2")
    )


def test_pending_interaction_precedes_unread_and_reply_resolves_by_identity() -> None:
    state, sender, reader, channel_id = _ready_state()
    request = _message(
        "request-1",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                request=ApprovalRequest(
                    goal_epoch=0,
                    intent=InteractionIntent.APPROVAL,
                    permissions=(
                        PermissionRequest(
                            requirements=(
                                PermissionRequirement(
                                    object=ContextPermissionObject(
                                        instance_id=LOCAL_INSTANCE_ID,
                                        context_id=ContextId("context-1"),
                                    ),
                                    level=PermissionLevel.READ,
                                ),
                            ),
                            reason="Inspect the participating Context",
                        ),
                    ),
                    title="Approve",
                ),
            ),
            attachments=(),
        ),
    )
    requested = reduce_communication(state, request)
    assert pending_attention(requested, reader).message_id == MessageId("request-1")
    attention = attention_for(requested, reader, unanswerable_runs=frozenset())
    assert attention is not None
    assert attention.kind is AttentionKind.PENDING_INTERACTION
    assert attention.message_id == MessageId("request-1")

    response = _message(
        "response-1",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=reader,
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
            attachments=(),
        ),
        reply_to="request-1",
    )
    responded = reduce_communication(requested, response)
    assert pending_attention(responded, reader) is None
    assert interaction_response_for(responded, MessageId("request-1")) is not None

    with pytest.raises(ValueError, match="already resolved"):
        reduce_communication(
            responded,
            _message(
                "response-2",
                MESSAGE_POSTED,
                MessagePosted(
                    origin=None,
                    channel_id=channel_id,
                    sender_endpoint_id=reader,
                    content=InteractionResponseContent(
                        kind=MessageContentKind.INTERACTION_RESPONSE,
                        response=ApprovalResponse(
                            intent=InteractionIntent.APPROVAL,
                            decision=ApprovalDecision.DENY,
                        ),
                    ),
                    attachments=(),
                ),
                reply_to="request-1",
            ),
        )


def test_interaction_identity_rejects_unauthorized_request_and_response_senders() -> (
    None
):
    state, context_sender, dashboard_sender, channel_id = _ready_state()
    unauthorized_request = _message(
        "request-unauthorized",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=dashboard_sender,
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                request=ApprovalRequest(
                    goal_epoch=0,
                    intent=InteractionIntent.APPROVAL,
                    permissions=(
                        PermissionRequest(
                            requirements=(
                                PermissionRequirement(
                                    object=ContextPermissionObject(
                                        instance_id=LOCAL_INSTANCE_ID,
                                        context_id=ContextId("context-1"),
                                    ),
                                    level=PermissionLevel.READ,
                                ),
                            ),
                            reason="Inspect the participating Context",
                        ),
                    ),
                    title="Approve",
                ),
            ),
            attachments=(),
        ),
    )
    with pytest.raises(ValueError, match="owning Context Endpoint"):
        reduce_communication(state, unauthorized_request)

    request = unauthorized_request.model_copy(
        update={
            "meta": unauthorized_request.meta.model_copy(
                update={"id": MessageId("request-authorized")}
            ),
            "data": unauthorized_request.data.model_copy(
                update={"sender_endpoint_id": context_sender}
            ),
        }
    )
    requested = reduce_communication(state, request)
    unauthorized_response = _message(
        "response-unauthorized",
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=context_sender,
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
            attachments=(),
        ),
        reply_to="request-authorized",
    )
    with pytest.raises(ValueError, match="authorized IM Endpoint"):
        reduce_communication(requested, unauthorized_response)


def test_channel_close_is_replay_visible() -> None:
    state, _, _, channel_id = _ready_state()
    closed = reduce_communication(
        state, _message("close", CHANNEL_CLOSED, ChannelClosed(channel_id=channel_id))
    )
    assert closed.channel(channel_id).is_open is False


def test_channel_rename_replaces_only_the_typed_name_and_survives_replay() -> None:
    state, _, _, channel_id = _ready_state()

    renamed = reduce_communication(
        state,
        _message(
            "rename",
            CHANNEL_RENAMED,
            ChannelRenamed(channel_id=channel_id, name="Operations"),
        ),
    )

    projection = renamed.channel(channel_id)
    assert projection.definition.name == "Operations"
    assert projection.definition.channel_id == channel_id
    assert renamed.is_member(channel_id, context_endpoint_id(ContextId("context-1")))

    closed = reduce_communication(
        renamed,
        _message("closed", CHANNEL_CLOSED, ChannelClosed(channel_id=channel_id)),
    )
    with pytest.raises(ValueError, match="open"):
        reduce_communication(
            closed,
            _message(
                "rename-after-close",
                CHANNEL_RENAMED,
                ChannelRenamed(channel_id=channel_id, name="Forbidden"),
            ),
        )

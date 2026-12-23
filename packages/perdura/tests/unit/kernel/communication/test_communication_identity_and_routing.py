"""Context channel identity, read-state, and routing behavior."""

from __future__ import annotations

import pytest
from helpers.communication_state import with_messages
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.app.channel_use_cases import channel_message_view, endpoint_identity
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.read_cursor_commands import (
    AdvanceChannelReadCursor,
    decide_advance_channel_read_cursor,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    CommunicationTransitionError,
    EndpointProjection,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)


def test_native_context_and_external_sender_identity_uses_registered_metadata() -> None:
    base = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=1,
    )
    state = base.state
    channel_id = state.communication.channels[0].definition.channel_id
    external_endpoint_id = im_session_endpoint_id("feishu", "main", "chat-7")
    external_endpoint = CommunicationEndpoint(
        endpoint_id=external_endpoint_id,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="feishu",
            connection="main",
            session="chat-7",
            name="Alice Chen",
            profile_id=None,
            profile_owner=None,
            owner_context_id=LONG_CONTEXT_ID,
        ),
    )
    external_message = PostedCommunicationMessage(
        message_id=MessageId("external-feishu-message"),
        channel_id=channel_id,
        sender_endpoint_id=external_endpoint_id,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(50),
        origin=None,
    )
    communication = with_messages(
        state.communication.model_copy(
            update={
                "endpoints": (
                    *state.communication.endpoints,
                    EndpointProjection(
                        endpoint=external_endpoint, registered_at=OccurredAt(49)
                    ),
                ),
                "memberships": (
                    *state.communication.memberships,
                    ChannelMembership(
                        channel_id=channel_id,
                        endpoint_id=external_endpoint_id,
                    ),
                ),
            }
        ),
        (*state.communication.all_messages(), external_message),
    )
    state = state.model_copy(update={"communication": communication})

    view = channel_message_view(external_message, state=state)
    identity = endpoint_identity(state, external_endpoint_id)
    context_identity = endpoint_identity(state, context_endpoint_id(LONG_CONTEXT_ID))

    assert view.meta.sender_identity == identity
    assert identity.endpoint_kind == "im"
    assert identity.display_name == "Alice Chen"
    assert identity.transport_label == "Feishu"
    assert identity.avatar_label == "AC"
    assert identity.is_user is True
    assert identity.context_id == ContextId(LONG_CONTEXT_ID)
    assert context_identity.display_name == "Researcher"
    assert context_identity.context_id == ContextId(LONG_CONTEXT_ID)
    assert str(external_endpoint_id) not in identity.display_name


def test_native_read_cursor_rejects_foreign_messages_and_nonmember_readers() -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    communication = state.communication
    primary_channel = communication.channels[0].definition.channel_id
    dashboard = dashboard_endpoint_id(str(LONG_CONTEXT_ID))
    source_message = communication.all_messages()[0]
    secondary_channel = ChannelId("secondary-channel")
    foreign_message = source_message.model_copy(
        update={
            "message_id": MessageId("foreign-channel-message"),
            "channel_id": secondary_channel,
            "occurred_at": OccurredAt(60),
        }
    )
    secondary = with_messages(
        communication.model_copy(
            update={
                "channels": (
                    *communication.channels,
                    ChannelProjection(
                        definition=communication.channels[0].definition.model_copy(
                            update={"channel_id": secondary_channel}
                        ),
                        created_at=OccurredAt(59),
                    ),
                ),
                "memberships": (
                    *communication.memberships,
                    ChannelMembership(
                        channel_id=secondary_channel,
                        endpoint_id=source_message.sender_endpoint_id,
                    ),
                ),
            }
        ),
        (*communication.all_messages(), foreign_message),
    )

    with pytest.raises(CommunicationTransitionError, match="another channel"):
        decide_advance_channel_read_cursor(
            AdvanceChannelReadCursor(
                channel_id=primary_channel,
                reader_endpoint_id=dashboard,
                through_message_id=foreign_message.message_id,
                message_id=MessageId("foreign-ack"),
                occurred_at=OccurredAt(61),
            ),
            secondary,
        )
    with pytest.raises(CommunicationTransitionError, match="membership required"):
        decide_advance_channel_read_cursor(
            AdvanceChannelReadCursor(
                channel_id=secondary_channel,
                reader_endpoint_id=context_endpoint_id(ContextId("not-a-member")),
                through_message_id=foreign_message.message_id,
                message_id=MessageId("nonmember-ack"),
                occurred_at=OccurredAt(62),
            ),
            secondary,
        )

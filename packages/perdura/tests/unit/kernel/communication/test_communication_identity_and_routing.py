"""Context channel identity, read-state, and routing behavior."""

from __future__ import annotations

import pytest
from helpers.communication_state import with_messages
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    CommunicationTransitionError,
)
from perdura.kernel.communication.read_cursor_commands import (
    AdvanceChannelReadCursor,
    decide_advance_channel_read_cursor,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)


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

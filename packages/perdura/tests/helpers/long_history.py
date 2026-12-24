"""An aging Context whose long Message history was maintained, and posts to it."""

from __future__ import annotations

from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import ChannelMembership
from perdura.kernel.context.context_sections import (
    ContextSections,
    ContextSectionsHead,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.aging_context import CONTEXT_ID, aging_record
from helpers.communication_state import channel_with_members, dashboard_endpoint
from helpers.context_execution import bind_responsible

HISTORY_CHANNEL = operator_channel_id(CONTEXT_ID)
TEXT = "A message of ordinary length about the work at hand. " * 4


def maintained_history(count: int) -> ContextState:
    """`count` Messages between the person and the Agent, then Maintenance.

    Its sections were seeded, so the tail holds only what comes after.
    """

    person = dashboard_endpoint_id(CONTEXT_ID)
    agent = context_endpoint_id(CONTEXT_ID)
    channel = channel_with_members(
        HISTORY_CHANNEL, "Context UI", (dashboard_endpoint(str(CONTEXT_ID)),)
    )
    communication = channel.model_copy(
        update={
            "memberships": (
                *channel.memberships,
                ChannelMembership(channel_id=HISTORY_CHANNEL, endpoint_id=agent),
            ),
            "messages": tuple(
                PostedCommunicationMessage(
                    message_id=MessageId(f"earlier-{index}"),
                    channel_id=HISTORY_CHANNEL,
                    sender_endpoint_id=person if index % 2 else agent,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=f"{index} {TEXT}"
                    ),
                    attachments=(),
                    reply_to=None,
                    occurred_at=OccurredAt(10 + index),
                    origin=None,
                )
                for index in range(count)
            ),
        }
    )
    return bind_responsible(
        ContextState(
            record=aging_record(),
            communication=communication,
            context_sections=ContextSections(head=ContextSectionsHead(seeded=True)),
        )
    )


def agent_post(message_id: MessageId, at: int) -> PostCommunicationMessage:
    """The Agent's post of one more Message after the history."""

    return PostCommunicationMessage(
        channel_id=HISTORY_CHANNEL,
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=TEXT),
        attachments=(),
        message_id=message_id,
        occurred_at=OccurredAt(1_000_000 + at),
        reply_to=None,
        origin=None,
    )

"""A successful send is carried by its receipt, not by its tool-result row.

GTE-SEND-001/002 and MBX-010 (one message per fact): ``reply()`` and ``send()`` return a
``CommunicationMessageHandle``, the identity of the Message the call just committed.
That Message reaches the calling Task as its own ``communication.message_posted``
receipt, which carries the content the Agent sent, so admitting the generic tool-result
fact for the same call adds only a bare reference to a message the receipt already
shows.

Every Agent send is ``DIRECTED`` and the reducer refuses a sender that is not a
channel member, so a successful send always has a receipt for the sending Task.
A refused or failed send has none, and its tool result stays the sole carrier of
the failure, unchanged. The tool-result fact is still minted and recorded; only
its admission to the Task's Mailbox narrows.

The predicate keys on the successful value's Handle type, not on method names:
three methods across two Plugins return that type through ``send_to_channel``,
and a future one is covered by the same declared fact.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_visibility import (
    MessageVisibilityCondition,
    MessageVisibilityContext,
)
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.communication_message import COMMUNICATION_MESSAGE_HANDLE_TYPE


def admits_only_a_refused_or_failed_send(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    payload = revalidate_closed_frozen_model(
        message.data,
        model_type=PluginToolResultPayload,
        location=(
            "communication_send_result_visibility.admits_only_a_refused_or_failed_send"
        ),
    )
    if payload.result is None:
        return True
    value = payload.result.value
    returns_a_sent_message = (
        isinstance(value, dict)
        and value.get("_is_handle") is True
        and value.get("handle_type") == COMMUNICATION_MESSAGE_HANDLE_TYPE
    )
    return not returns_a_sent_message


COMMUNICATION_SEND_TOOL_RESULT_ADMIT = MessageVisibilityCondition(
    predicate=admits_only_a_refused_or_failed_send,
    rule=(
        "Admits every tool result except a successful send or reply, whose "
        "committed Message the sender's own communication.message_posted "
        "receipt already carries."
    ),
)

__all__ = [
    "COMMUNICATION_SEND_TOOL_RESULT_ADMIT",
    "admits_only_a_refused_or_failed_send",
]

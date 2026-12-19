"""Who a `communication.message_posted` fact admits and wakes."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_visibility import (
    ChannelMemberAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeWhen,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import MessageAddressing


def _is_directed(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """Whether this Channel message asks its recipients to act.

    Ambient Channel traffic is conversation a Task can read when it chooses
    to, not a reason to give it a delivery. Membership alone used to decide
    this, which made every utterance in a group an interrupt.
    """

    del context
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=MessagePosted,
        location="communication.message_posted_visibility.is_directed",
    )
    return payload.addressing is MessageAddressing.DIRECTED


def _wakes_non_sender(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """Directed posts wake the selected receiving Run except its own sender.

    The sender is identified by the exact Context/Run/Step origin, by the
    CodeRun that posted it, or by a threaded reply from a Context executing
    without a Step.
    """

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=MessagePosted,
        location="communication.message_posted_visibility.wakes_non_sender",
    )
    origin = payload.origin
    own = payload.sender_endpoint_id == context_endpoint_id(context.context_id)
    if own and payload.code_run_id is not None:
        # The Agent wrote it; its answer is the input that starts a turn.
        return False
    if origin is None:
        return not (own and message.meta.reply_to is not None)
    return (origin.context_id, origin.run_id) != (
        context.context_id,
        context.run_id,
    )


MESSAGE_POSTED_VISIBILITY = MessageVisibility(
    audience=ChannelMemberAudience(channel_field="channel_id"),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=_wakes_non_sender,
            rule=(
                "A directed Channel post wakes the selected receiving Run "
                "except the originating Run, a post by the Context's own "
                "code or its own threaded reply. Operator ingress still "
                "wakes. The producer receives the echo as mailbox context."
            ),
        )
    ),
    admit=MessageVisibilityCondition(
        predicate=_is_directed,
        rule=(
            "Admits a channel message for its member Tasks only when it is "
            "addressed to them. Ambient traffic in a shared Channel stays "
            "readable history rather than becoming an interrupt."
        ),
    ),
)


__all__ = ["MESSAGE_POSTED_VISIBILITY"]

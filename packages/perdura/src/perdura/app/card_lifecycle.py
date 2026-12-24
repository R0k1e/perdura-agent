"""Where one card stands: whether it is answered, and whether an answer still counts."""

from __future__ import annotations

from perdura.abi.plugin.channel import (
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.card_queries import approval_still_applies
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.rows import addressed_inference, context_of
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId


def card_lifecycle(
    rows: RowReader, content: InteractionRequestContent, message_id: MessageId
) -> InteractionRequestLifecycleView:
    """The state of a card that this Context shows.

    An answer given in time stays an answer, whatever ended since. How a card
    fared at its provider is told by the Operation that sends it.
    """

    return InteractionRequestLifecycleView(state=_state(rows, content, message_id))


def _state(
    rows: RowReader, content: InteractionRequestContent, message_id: MessageId
) -> InteractionRequestLifecycleState:
    if response_to(rows, message_id) is not None:
        return InteractionRequestLifecycleState.ANSWERED
    context = context_of(rows)
    own = content.context_id == context.context_id
    if own and not approval_still_applies(rows, context, content, message_id):
        return InteractionRequestLifecycleState.UNANSWERABLE
    # A card a subscription raised or a CodeRun asked names no Run.
    if content.run_id is not None:
        asker = addressed_inference(rows, content.run_id) if own else None
        if asker is None or asker.lifecycle is None:
            return InteractionRequestLifecycleState.UNANSWERABLE
    request = content.request
    if isinstance(request, ApprovalRequest) and not request.waits_for_decision:
        return InteractionRequestLifecycleState.POLICY_REFUSED
    return InteractionRequestLifecycleState.AWAITING_RESPONSE


__all__ = ["card_lifecycle"]

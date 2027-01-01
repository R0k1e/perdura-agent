"""Where one card stands: whether it arrived, is answered, and can still be answered."""

from __future__ import annotations

from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.plugin.channel import (
    InteractionAskerState,
    InteractionDeliveryErrorView,
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.card_queries import (
    approval_still_applies,
    calls_waiting_on,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.rows import context_of, shown_inference
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.outbound_rows import (
    MessageSend,
    SendState,
    sends_of_messages,
)
from perdura.kernel.syscall.commands import (
    CALL_TAKEN_BACK,
    CODE_ENDED_BEFORE_APPROVAL,
)
from perdura.kernel.syscall.operation_rows import outlived_its_code
from perdura.primitive.identities import MessageId

# What a card sent to several chats shows is the send nearest to an answer: one
# chat that shows the card, or still may, is enough for a person to answer it.
_SENT_CARD = {
    SendState.SENT: InteractionRequestLifecycleState.AWAITING_RESPONSE,
    SendState.PENDING: InteractionRequestLifecycleState.DELIVERY_PENDING,
    # It may have arrived. Nothing sends it again, so its asker must decide.
    SendState.UNKNOWN: InteractionRequestLifecycleState.DELIVERY_FAILED,
    SendState.FAILED: InteractionRequestLifecycleState.DELIVERY_FAILED,
}
_NEAREST_FIRST = tuple(_SENT_CARD)
_NO_LONGER_ASKED = (
    InteractionRequestLifecycleState.ANSWERED,
    InteractionRequestLifecycleState.POLICY_REFUSED,
)


def card_lifecycle(
    rows: RowReader, content: InteractionRequestContent, message_id: MessageId
) -> InteractionRequestLifecycleView:
    """The state of a card that this Context shows.

    An answer given in time stays an answer, whatever ended since. A card that
    nobody sends outside is shown by being stored.
    """

    lifecycle = _shown(rows, content, message_id)
    if (
        lifecycle.state in _NO_LONGER_ASKED
        or not isinstance(content.request, ApprovalRequest)
        or content.context_id != context_of(rows).context_id
    ):
        return lifecycle
    return lifecycle.model_copy(update={"asker": _asker(rows, message_id)})


def _shown(
    rows: RowReader, content: InteractionRequestContent, message_id: MessageId
) -> InteractionRequestLifecycleView:
    sends = sends_of_messages(rows, (message_id,)).get(message_id, ())
    if (settled := _settled(rows, content, message_id)) is not None:
        return InteractionRequestLifecycleView(state=settled)
    if sends:
        return _sent(min(sends, key=lambda send: _NEAREST_FIRST.index(send.state)))
    return InteractionRequestLifecycleView(
        state=InteractionRequestLifecycleState.AWAITING_RESPONSE
    )


def _asker(rows: RowReader, card_id: MessageId) -> InteractionAskerState | None:
    """What became of the code whose calls wait or waited on this card."""

    calls = tuple(
        call
        for call in calls_waiting_on(rows, card_id)
        if isinstance(call.origin, CodeRunOperationOrigin)
    )
    waiting = tuple(
        call for call in calls if call.phase is OperationPhase.REQUEST_COMMITTED
    )
    if waiting:
        return (
            InteractionAskerState.CODE_ENDED
            if all(outlived_its_code(rows, call) for call in waiting)
            else None
        )
    codes = {call.error.code for call in calls if call.error is not None}
    if CODE_ENDED_BEFORE_APPROVAL in codes:
        return InteractionAskerState.CODE_ENDED
    return InteractionAskerState.TAKEN_BACK if CALL_TAKEN_BACK in codes else None


def _settled(
    rows: RowReader, content: InteractionRequestContent, message_id: MessageId
) -> InteractionRequestLifecycleState | None:
    """Why no answer is awaited; None while a person can still answer."""

    if response_to(rows, message_id) is not None:
        return InteractionRequestLifecycleState.ANSWERED
    context = context_of(rows)
    own = content.context_id == context.context_id
    if own and not approval_still_applies(rows, context, content, message_id):
        return InteractionRequestLifecycleState.UNANSWERABLE
    # A card a subscription raised or a CodeRun asked names no Run.
    if content.run_id is not None:
        asker = shown_inference(rows, content.run_id) if own else None
        if asker is None or asker.lifecycle is None:
            return InteractionRequestLifecycleState.UNANSWERABLE
    request = content.request
    if isinstance(request, ApprovalRequest) and not request.waits_for_decision:
        return InteractionRequestLifecycleState.POLICY_REFUSED
    return None


def _sent(send: MessageSend) -> InteractionRequestLifecycleView:
    return InteractionRequestLifecycleView(
        state=_SENT_CARD[send.state],
        delivery_id=str(send.operation_id),
        provider_message_id=send.receipt_id,
        error=None
        if send.error is None
        else InteractionDeliveryErrorView(
            category=send.error.category.value,
            detail=send.error.detail,
            possibly_delivered=send.state is SendState.UNKNOWN,
        ),
    )


__all__ = ["card_lifecycle"]

"""A card that is sent outside shows whether it is on its way, arrived or failed."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import AGENT, post
from helpers.lived_context import open_lived_context
from helpers.message_sends import message_send
from perdura.abi.plugin.channel import (
    InteractionDeliveryErrorView,
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.app.card_lifecycle import card_lifecycle
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId

_CARD = MessageId("card")
_REFUSED = DeliveryError(
    category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="the chat is closed"
)
_CUT_OFF = DeliveryError(
    category=DeliveryErrorCategory.TIMEOUT,
    detail="the provider did not answer",
    possibly_delivered=True,
)


def _failed(error: DeliveryError) -> InteractionRequestLifecycleView:
    return InteractionRequestLifecycleView(
        state=InteractionRequestLifecycleState.DELIVERY_FAILED,
        delivery_id="send-card",
        error=InteractionDeliveryErrorView(
            category=error.category.value, detail=error.detail
        ),
    )


@pytest.mark.parametrize(
    ("sends", "shown"),
    [
        (
            (),
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.AWAITING_RESPONSE
            ),
        ),
        (
            (message_send(_CARD),),
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.DELIVERY_PENDING,
                delivery_id="send-card",
            ),
        ),
        (
            (message_send(_CARD, receipt="42"),),
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.AWAITING_RESPONSE,
                delivery_id="send-card",
                provider_message_id="42",
            ),
        ),
        ((message_send(_CARD, error=_REFUSED),), _failed(_REFUSED)),
        ((message_send(_CARD, error=_CUT_OFF),), _failed(_CUT_OFF)),
        (
            (
                message_send(_CARD, error=_REFUSED),
                message_send(_CARD, recipient="another", receipt="42"),
            ),
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.AWAITING_RESPONSE,
                delivery_id="send-card-another",
                provider_message_id="42",
            ),
        ),
        (
            (
                message_send(_CARD, error=_REFUSED),
                message_send(_CARD, recipient="another"),
            ),
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.DELIVERY_PENDING,
                delivery_id="send-card-another",
            ),
        ),
        (
            (
                message_send(_CARD, error=_REFUSED),
                message_send(_CARD, recipient="another", error=_REFUSED),
            ),
            _failed(_REFUSED),
        ),
    ],
    ids=(
        "shown-here",
        "waiting",
        "arrived",
        "refused",
        "cut-off",
        "one-of-two-arrived",
        "one-of-two-waits",
        "none-of-two-arrived",
    ),
)
async def test_a_card_shows_how_its_send_fared(
    tmp_path: Path,
    sends: tuple[NativeOperationRecord, ...],
    shown: InteractionRequestLifecycleView,
) -> None:
    content = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=None,
        request=ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION, title="Deploy", body="Now?"
        ),
    )
    card = post(_CARD, sender=AGENT, content=content)
    held = PostedCommunicationMessage.model_validate(
        card.model_dump(include=set(PostedCommunicationMessage.model_fields))
    )
    context = await open_lived_context(tmp_path / "context.db")
    try:
        await context.store.step(lambda tx: tx.put(held, *sends))
        view = await context.store.read(
            lambda rows: card_lifecycle(rows, content, held.message_id)
        )
    finally:
        await context.close()

    assert view == shown

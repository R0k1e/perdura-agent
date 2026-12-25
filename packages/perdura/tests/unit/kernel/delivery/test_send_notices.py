"""What the model reads when a send of its code ends."""

from __future__ import annotations

import pytest
from helpers.communication_state import complete_communication
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.outbound_sends import outbound_send, outbound_sends
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.email import EmailDeliveryRoute, EmailExecutionOwner
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    ProviderTarget,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import (
    DeliveryError,
    ProviderReceipt,
    RefusedRecipient,
)
from perdura.kernel.delivery.notices import UNCERTAIN_DELIVERY_NOTE, tells_its_sender
from perdura.kernel.delivery.send_rows import send_notice
from perdura.kernel.delivery.sends import Send, sends
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)

_CONTEXT = ContextId("context-1")
_SENT = MessageId("sent-message")
_TEXT = TextMessageContent(kind=MessageContentKind.TEXT, text="Report")
_CHAT = ImDeliveryTarget(
    kind=DeliveryTargetKind.IM,
    provider="feishu",
    chat_id="chat",
    profile_id=None,
    profile_owner=None,
    binding=HostControlDeliveryBinding(),
)
_MAIL = EmailDeliveryTarget(
    account=email_delivery_account("sender@example.test"),
    credential_selection=email_delivery_credentials(
        email_delivery_account("sender@example.test")
    ),
    kind=DeliveryTargetKind.EMAIL,
    route=EmailDeliveryRoute(
        owner=IMProfileOwner.instance(),
        name="main",
        execution=EmailExecutionOwner(context_id=_CONTEXT, run_id=RunId("run")),
    ),
    subject="Quarterly report",
    to_endpoint_ids=(EndpointId("email:ops@example.test"),),
)


def _ended(
    target: ProviderTarget,
    *,
    receipt: ProviderReceipt | None = None,
    error: DeliveryError | None = None,
    content: MessageContent = _TEXT,
) -> tuple[ContextState, Send]:
    state = ContextState(
        record=ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="A Context that sends",
            instructions="",
        ),
        communication=complete_communication(
            messages=(
                PostedCommunicationMessage(
                    message_id=_SENT,
                    channel_id=ChannelId("channel"),
                    sender_endpoint_id=context_endpoint_id(_CONTEXT),
                    content=content,
                    attachments=(),
                    reply_to=None,
                    occurred_at=OccurredAt(1),
                    origin=None,
                    code_run_id="r_report",
                ),
            )
        ),
        operations=outbound_sends(
            outbound_send(
                context_id=_CONTEXT,
                message_id=_SENT,
                endpoint_id=EndpointId("im:feishu:main:chat"),
                target=target,
                receipt=receipt,
                error=error,
            )
        ),
    )
    (send,) = sends(state.operations).values()
    return state, send


@pytest.mark.parametrize(
    ("target", "subject"), [(_MAIL, "Quarterly report"), (_CHAT, None)]
)
def test_a_refused_send_says_what_was_sent_and_why_it_stopped(
    target: ProviderTarget, subject: str | None
) -> None:
    state, send = _ended(
        target,
        error=DeliveryError(
            category=DeliveryErrorCategory.AUTHENTICATION,
            detail="the connected account rejected the credential",
        ),
    )

    assert tells_its_sender(state, send)
    assert send_notice(state, send) == (
        "communication.delivery_abandoned",
        {
            "message_id": "sent-message",
            "subject": subject,
            "error_detail": "the connected account rejected the credential",
            "outcome_note": None,
        },
    )


def test_a_send_that_may_have_arrived_says_to_check_first() -> None:
    state, send = _ended(
        _CHAT,
        error=DeliveryError(
            category=DeliveryErrorCategory.TIMEOUT,
            detail="the provider attempt timed out",
            possibly_delivered=True,
        ),
    )

    _, body = send_notice(state, send)

    assert isinstance(body, dict)
    assert body["outcome_note"] == UNCERTAIN_DELIVERY_NOTE


def test_an_accepted_send_names_each_recipient_the_server_refused() -> None:
    state, send = _ended(
        _MAIL,
        receipt=ProviderReceipt(
            receipt_id="receipt-1",
            refused_recipients=(
                RefusedRecipient(
                    endpoint_id=EndpointId("email:gone@example.test"),
                    reason="550 no such user",
                ),
            ),
        ),
    )

    assert send_notice(state, send) == (
        "communication.delivery_succeeded",
        {
            "message_id": "sent-message",
            "subject": "Quarterly report",
            "refused_recipients": [
                {"recipient": "gone@example.test", "reason": "550 no such user"}
            ],
        },
    )


def test_the_end_of_a_card_is_no_input_so_its_provider_error_stays_private() -> None:
    state, send = _ended(
        _CHAT,
        error=DeliveryError(
            category=DeliveryErrorCategory.PROVIDER_REJECTION,
            detail="provider echoed a private card",
        ),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=RunId("run"),
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Proceed"
            ),
        ),
    )

    assert not tells_its_sender(state, send)

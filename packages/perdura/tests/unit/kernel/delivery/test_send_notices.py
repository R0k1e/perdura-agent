"""What the model reads when a send of its code ends."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.outbound_sends import (
    SENDING_CONTEXT,
    AnsweringGateway,
    outbound_send,
    requested_send,
    sending_context,
    sending_contexts,
    sending_host,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.email import EmailDeliveryRoute, EmailExecutionOwner
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.provider_request import FailedAttempt
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    ProviderTarget,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.rows import INPUT, SECTION_ENTRY
from perdura.kernel.delivery.models import (
    DeliveryError,
    ProviderReceipt,
    RefusedRecipient,
)
from perdura.kernel.delivery.notices import UNCERTAIN_DELIVERY_NOTE, notice_of
from perdura.kernel.delivery.sends import Send, send_of
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    RunId,
)

_CONTEXT = ContextId("context-1")
_SENT = MessageId("sent-message")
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
) -> Send:
    send = send_of(
        outbound_send(
            context_id=_CONTEXT,
            message_id=_SENT,
            endpoint_id=EndpointId("im:feishu:main:chat"),
            target=target,
            receipt=receipt,
            error=error,
        )
    )
    assert send is not None
    return send


@pytest.mark.parametrize(
    ("target", "subject"), [(_MAIL, "Quarterly report"), (_CHAT, None)]
)
def test_a_refused_send_says_what_was_sent_and_why_it_stopped(
    target: ProviderTarget, subject: str | None
) -> None:
    send = _ended(
        target,
        error=DeliveryError(
            category=DeliveryErrorCategory.AUTHENTICATION,
            detail="the connected account rejected the credential",
        ),
    )

    assert notice_of(send, None) == (
        "communication.delivery_abandoned",
        {
            "message_id": "sent-message",
            "subject": subject,
            "error_detail": "the connected account rejected the credential",
            "outcome_note": None,
        },
    )


def test_a_send_that_may_have_arrived_says_to_check_first() -> None:
    send = _ended(
        _CHAT,
        error=DeliveryError(
            category=DeliveryErrorCategory.TIMEOUT,
            detail="the provider attempt timed out",
            possibly_delivered=True,
        ),
    )

    _, body = notice_of(send, None)

    assert isinstance(body, dict)
    assert body["outcome_note"] == UNCERTAIN_DELIVERY_NOTE


def test_an_accepted_send_names_each_recipient_the_server_refused() -> None:
    send = _ended(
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

    assert notice_of(send, None) == (
        "communication.delivery_succeeded",
        {
            "message_id": "sent-message",
            "subject": "Quarterly report",
            "refused_recipients": [
                {"recipient": "gone@example.test", "reason": "550 no such user"}
            ],
        },
    )


async def test_the_end_of_a_card_is_no_input_so_its_provider_error_stays_private(
    tmp_path: Path,
) -> None:
    card = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=SENDING_CONTEXT,
        run_id=RunId("run"),
        request=ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Proceed"
        ),
    )
    context_id, rows = sending_context(requested_send("1"), code_run_id="run-1")
    rows = tuple(
        row.model_copy(update={"content": card})
        if isinstance(row, PostedCommunicationMessage)
        else row
        for row in rows
    )
    runtime = await sending_contexts(tmp_path, (context_id, rows))
    gateway = AnsweringGateway(
        FailedAttempt(
            error=DeliveryError(
                category=DeliveryErrorCategory.VALIDATION,
                detail="provider echoed a private card",
            )
        )
    )

    await sending_host(runtime, gateway).reconcile(context_id)

    assert (await runtime.send()).operation.outcome is OperationOutcome.FAILED
    store = runtime.stores[context_id]
    assert await store.read(lambda rows: rows.all(INPUT)) == ()
    assert await store.read(lambda rows: rows.all(SECTION_ENTRY)) == ()
    await store.log.close()

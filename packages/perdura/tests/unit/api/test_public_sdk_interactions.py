from __future__ import annotations

import httpx
import pytest
from perdura.sdk import (
    Client,
    CollectInputResponse,
    ConfirmationRequest,
    ContextId,
    IdempotencyKey,
    InputAnswer,
    InteractionIntent,
    InteractionReply,
    InteractionResult,
)
from pydantic import ValidationError
from returns.result import Success


def _reply() -> InteractionReply:
    return InteractionReply(
        channel_id="channel-1",
        reply_to_message_id="message-1",
        response=CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="note", value="continue"),),
        ),
    )


@pytest.mark.asyncio
async def test_connected_interaction_uses_message_native_route_and_contract() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "context_id": "ctx-1",
                "message_id": "response-message-1",
            },
        )

    async with Client.connect(
        "http://sdk.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        result = await client.interactions.respond(
            ContextId("ctx-1"),
            _reply(),
            idempotency_key=IdempotencyKey("interaction-response-1"),
        )

    assert result == Success(
        InteractionResult(
            status="ok",
            context_id="ctx-1",
            message_id="response-message-1",
        )
    )
    assert [request.url.path for request in requests] == [
        "/api/v1/contexts/ctx-1/channels/messages/respond"
    ]
    assert requests[0].method == "POST"
    assert requests[0].headers["Idempotency-Key"] == "interaction-response-1"


@pytest.mark.parametrize("label", [None, "Cancel", "", "Keep working", "  Cancel  "])
def test_sdk_confirmation_reader_preserves_cancel_label(label: str | None) -> None:
    request = ConfirmationRequest.model_validate(
        {
            "intent": "confirmation",
            "title": "Confirm",
            "body": "Continue?",
            "cancel_label": label,
        }
    )
    assert request.cancel_label == label
    assert (
        ConfirmationRequest.model_validate_json(request.model_dump_json()).cancel_label
        == label
    )


@pytest.mark.parametrize("label", [False, 1, [], {}])
def test_sdk_confirmation_reader_rejects_non_string_cancel_label(label: object) -> None:
    with pytest.raises(ValidationError):
        ConfirmationRequest.model_validate(
            {
                "intent": "confirmation",
                "title": "Confirm",
                "body": "Continue?",
                "cancel_label": label,
            }
        )


def test_sdk_omitted_confirmation_label_defaults_to_null() -> None:
    request = ConfirmationRequest.model_validate(
        {"intent": "confirmation", "title": "Confirm", "body": "Continue?"}
    )
    assert request.cancel_label is None
    assert request.model_dump(mode="json")["cancel_label"] is None

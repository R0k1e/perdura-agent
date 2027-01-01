from __future__ import annotations

import json
from contextlib import contextmanager
from hashlib import sha256
from unittest.mock import patch

import httpx
import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormField,
    FormFieldKind,
    FormInteraction,
    FormKind,
)
from perdura.abi.plugin.interaction_protocol import (
    ChoiceOption,
    ChooseManyRequest,
    ChooseOneRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    parse_telegram_callback_query,
)
from perdura.primitive.identities import ContextId

# A canonical MessageId is a 64-character digest; a card must be buildable for
# one, which a short hand-written id never showed.
_REQUEST_MESSAGE_ID = sha256(b"a real request").hexdigest()
_CALLBACK_DATA_LIMIT = 64
_CARD_MESSAGE_ID = 900


def _approval(kind: ApprovalKind) -> ApprovalInteraction:
    return ApprovalInteraction(
        approval_kind=kind,
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=FilesystemPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            namespace=FilesystemNamespace.HOST,
                            owner_context_id=None,
                            path="/fixture/report",
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="test file write",
            ),
        ),
    )


@contextmanager
def _endpoint(updates: list[dict[str, object]] | None = None):
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        result = (
            {"id": 1, "username": "bot"}
            if method == "getMe"
            else updates or []
            if method == "getUpdates"
            else {"message_id": _CARD_MESSAGE_ID}
            if method == "sendMessage"
            else True
        )
        return httpx.Response(200, json={"ok": True, "result": result})

    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        lambda *args, **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ),
    ):
        yield requests


async def _send(interaction, chat_id: str = "chat-1"):
    adapter = TelegramAdapter(egress=host_configured_egress, token="test-token")
    with _endpoint() as requests:
        await adapter.connect()
        try:
            result = await adapter.send_interaction(
                chat_id, _REQUEST_MESSAGE_ID, interaction
            )
        finally:
            await adapter.disconnect()
    [request] = [
        request for request in requests if request.url.path.endswith("sendMessage")
    ]
    return result, json.loads(request.content)


async def _sent_callback_data(interaction) -> list[str]:
    result, payload = await _send(interaction)
    assert result.message_ref.message_id == str(_CARD_MESSAGE_ID)
    return [
        button["callback_data"]
        for row in payload["reply_markup"]["inline_keyboard"]
        for button in row
    ]


async def _choice_callback(value: str) -> str:
    interaction = render_interaction_request(
        ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="Choice",
            body="Choose",
            question="Which?",
            options=(
                ChoiceOption(value=value, label="Option"),
                ChoiceOption(value="alternate", label="Alternate"),
            ),
        )
    )
    callbacks = await _sent_callback_data(interaction)
    return callbacks[0]


def _press(callback_data: str, *, callback_id: str = "callback-1") -> dict[str, object]:
    query: dict[str, object] = {
        "data": callback_data,
        "from": {"id": 42, "first_name": "Alice"},
        "message": {"message_id": _CARD_MESSAGE_ID, "chat": {"id": 777}},
    }
    if callback_id:
        query["id"] = callback_id
    return query


@pytest.mark.asyncio
async def test_callback_data_for_a_real_request_fits_the_provider_limit() -> None:
    """IM-TGCARD-001: the request id takes none of the 64 bytes."""

    assert len(_REQUEST_MESSAGE_ID) == 64
    callback = await _choice_callback("production")
    assert len(callback.encode("utf-8")) <= _CALLBACK_DATA_LIMIT


@pytest.mark.asyncio
async def test_a_value_that_cannot_fit_is_refused_instead_of_truncated() -> None:
    with pytest.raises(ValueError):
        await _choice_callback("v" * 60)


@pytest.mark.asyncio
async def test_a_choice_press_names_its_request_by_the_card_it_was_pressed_on() -> None:
    """IM-TGCARD-002: the pressed message is the reference, the data the answer."""

    adapter = TelegramAdapter(egress=host_configured_egress, token="test-token")
    callback = await _choice_callback("production")
    with _endpoint([{"update_id": 1, "callback_query": _press(callback)}]) as requests:
        await adapter.connect()
        stream = adapter.events()
        try:
            event = await anext(stream)
            await adapter.acknowledge(event)
        finally:
            await stream.aclose()
            await adapter.disconnect()
    assert any(request.url.path.endswith("answerCallbackQuery") for request in requests)

    assert event is not None
    assert event.raw == {
        "interaction_kind": "interaction_response",
        "response": {"intent": "choose_one", "selected_value": "production"},
    }
    assert event.reply_to_message_id == str(_CARD_MESSAGE_ID)


@pytest.mark.asyncio
async def test_a_callback_is_identified_by_its_callback_query_id() -> None:
    """IM-CARD-002: a press's provider key is Telegram's callback query id.

    The pressed message's id is shared by every press of one card, so it is
    not the press's identity.
    """

    data = await _choice_callback("production")
    first = parse_telegram_callback_query(_press(data, callback_id="callback-a"))
    redelivered = parse_telegram_callback_query(_press(data, callback_id="callback-a"))
    other = parse_telegram_callback_query(_press(data, callback_id="callback-b"))

    assert first is not None and redelivered is not None and other is not None
    assert first.provider_key
    assert redelivered.provider_key == first.provider_key
    assert other.provider_key != first.provider_key
    assert first.message_id == ""
    assert other.reply_to_message_id == first.reply_to_message_id


@pytest.mark.asyncio
async def test_a_callback_without_an_id_is_not_an_event() -> None:
    data = await _choice_callback("production")
    assert parse_telegram_callback_query(_press(data, callback_id="")) is None


@pytest.mark.asyncio
async def test_a_callback_without_its_card_message_is_not_an_event() -> None:
    data = await _choice_callback("production")
    query = _press(data)
    query["message"] = {"chat": {"id": 777}}
    assert parse_telegram_callback_query(query) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "responses"),
    [
        (
            ApprovalKind.APPROVAL,
            [
                {"intent": "approval", "decision": "approve"},
                {"intent": "approval", "decision": "always"},
                {"intent": "approval", "decision": "deny"},
            ],
        ),
        (
            ApprovalKind.CONFIRMATION,
            [
                {"intent": "confirmation", "confirmed": True},
                {"intent": "confirmation", "confirmed": False},
            ],
        ),
    ],
)
async def test_an_approval_card_answers_in_the_intent_of_its_request(
    kind: ApprovalKind, responses: list[dict[str, object]]
) -> None:
    """IM-TGCARD-003: what a button is built as is what its press parses to."""

    buttons = await _sent_callback_data(_approval(kind))

    events = [parse_telegram_callback_query(_press(data)) for data in buttons]

    assert all(len(data.encode("utf-8")) <= _CALLBACK_DATA_LIMIT for data in buttons)
    assert [event.raw["response"] for event in events if event is not None] == responses
    assert [event.reply_to_message_id for event in events if event is not None] == [
        str(_CARD_MESSAGE_ID),
    ] * len(responses)


def test_a_value_no_card_of_that_action_carries_is_not_an_event() -> None:
    assert parse_telegram_callback_query(_press("approval|confirm")) is None
    assert parse_telegram_callback_query(_press("confirmation|approve")) is None


@pytest.mark.asyncio
async def test_unsupported_form_fails_closed_without_reference_text() -> None:
    adapter = TelegramAdapter(egress=host_configured_egress, token="test-token")
    interaction = FormInteraction(
        form_kind=FormKind.SECRET,
        fields=(
            FormField(
                key="token",
                label="Token",
                field_kind=FormFieldKind.SECRET,
            ),
        ),
    )

    with pytest.raises(ValueError):
        await adapter.send_interaction("chat-1", _REQUEST_MESSAGE_ID, interaction)


_OPTIONS = (
    ChoiceOption(value="tea", label="Tea"),
    ChoiceOption(value="coffee", label="Coffee"),
)


@pytest.mark.asyncio
async def test_a_choice_is_delivered_as_its_options_and_nothing_else() -> None:
    adapter = TelegramAdapter(egress=host_configured_egress, token="test-token")
    interaction = render_interaction_request(
        ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="Drink",
            body="Choose a drink.",
            question="Which drink?",
            options=_OPTIONS,
        )
    )

    adapter.require_interaction_supported(interaction)
    result, payload = await _send(interaction, "777")

    assert result.message_ref.message_id == str(_CARD_MESSAGE_ID)
    assert set(payload) == {"chat_id", "text", "reply_markup"}
    rows = payload["reply_markup"]["inline_keyboard"]
    buttons = [button for row in rows for button in row]
    assert [button["text"] for button in buttons] == ["Tea", "Coffee"]
    assert all(
        len(button["callback_data"].encode("utf-8")) <= _CALLBACK_DATA_LIMIT
        for button in buttons
    )
    answers = [
        parse_telegram_callback_query(
            _press(button["callback_data"], callback_id=f"callback-{index}")
        )
        for index, button in enumerate(buttons)
    ]
    assert [answer.raw["response"] for answer in answers if answer is not None] == [
        {"intent": "choose_one", "selected_value": "tea"},
        {"intent": "choose_one", "selected_value": "coffee"},
    ]
    assert [answer.reply_to_message_id for answer in answers if answer is not None] == [
        str(_CARD_MESSAGE_ID),
        str(_CARD_MESSAGE_ID),
    ]


def test_a_multiple_choice_is_still_not_rendered_on_telegram() -> None:
    adapter = TelegramAdapter(egress=host_configured_egress, token="test-token")
    interaction = render_interaction_request(
        ChooseManyRequest(
            intent=InteractionIntent.CHOOSE_MANY,
            title="Drinks",
            body="Choose drinks.",
            question="Which drinks?",
            options=_OPTIONS,
        )
    )

    with pytest.raises(ValueError):
        adapter.require_interaction_supported(interaction)


@pytest.mark.asyncio
async def test_blocked_rule_buttons_keep_the_explicit_action_and_original_delivery():
    interaction = _approval(ApprovalKind.APPROVAL)
    target = interaction.permissions[0].requirements[0].object
    block = AuthorizationBlock(
        rule_id="blocked-rule",
        writer_context_id=ContextId("ancestor"),
        writer_revision=4,
        object=target,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        broader=True,
        requesting_context_id=ContextId("requester"),
    )
    interaction = interaction.model_copy(update={"blocks": (block,)})
    callbacks = await _sent_callback_data(interaction)
    assert len(callbacks) == 2
    [change, keep] = [parse_telegram_callback_query(_press(data)) for data in callbacks]
    assert change is not None and keep is not None
    assert change.reply_to_message_id == str(_CARD_MESSAGE_ID)
    assert change.raw["review_shown_rules"] is True
    assert change.raw["response"] == {"intent": "approval", "decision": "always"}
    assert keep.raw["response"] == {
        "intent": "approval",
        "decision": "deny",
        "termination": "keep_blocked",
    }
    assert all(len(data.encode()) <= _CALLBACK_DATA_LIMIT for data in callbacks)
    stopped = interaction.model_copy(update={"waits_for_decision": False})
    assert await _sent_callback_data(stopped) == []

from __future__ import annotations

import asyncio

import anyio
import pytest
import pytest_asyncio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.gateway import IMEvent, IngressQueuesConfig
from perdura.abi.plugin.interaction_protocol import ChooseOneResponse
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr
from perdura.plugins.builtin.feishu.sdk_import import package as _feishu_package

lark = _feishu_package()
P2CardActionTrigger = _feishu_attr(
    "event.callback.model.p2_card_action_trigger.P2CardActionTrigger"
)


def _trigger(
    value: dict[str, object],
    form_value: dict[str, object] | None = None,
    *,
    event_id: str = "event-card-1",
) -> P2CardActionTrigger:
    """One card action as the SDK hands it to the adapter, header included."""

    action: dict[str, object] = {"value": value, "tag": "button"}
    if form_value is not None:
        action["form_value"] = form_value
    header: dict[str, object] = {"event_type": "card.action.trigger"}
    if event_id:
        header["event_id"] = event_id
    return P2CardActionTrigger(
        {"schema": "2.0", "header": header, "event": {"action": action}}
    )


@pytest_asyncio.fixture
async def connected_adapter(monkeypatch: pytest.MonkeyPatch):
    transport = ScriptedFeishuTransport(monkeypatch)
    monkeypatch.setattr(
        "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity",
        transport.bot_identity,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.feishu.adapter.load_websocket_client_module",
        lambda: transport.module,
    )
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret - isolated transport fixture
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    try:
        yield adapter, transport
    finally:
        transport.close()
        await adapter.disconnect()


async def dispatch_feishu_event(transport, trigger: P2CardActionTrigger) -> None:
    transport.acknowledged.clear()
    transport.incoming.put(lark.JSON.marshal(trigger).encode())
    await asyncio.wait_for(
        transport.acknowledged.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    assert transport.errors == []


async def _deliver(connected_adapter, trigger: P2CardActionTrigger) -> IMEvent:
    adapter, transport = connected_adapter
    callback = asyncio.create_task(dispatch_feishu_event(transport, trigger))
    stream = adapter.events()
    try:
        event = await asyncio.wait_for(
            anext(stream), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        await adapter.acknowledge(event)
        await callback
        return event
    finally:
        await stream.aclose()


async def _assert_no_queued_event(adapter: FeiShuAdapter) -> None:
    stream = adapter.events()
    observation = asyncio.create_task(anext(stream))
    try:
        await anyio.wait_all_tasks_blocked()
        assert not observation.done()
    finally:
        observation.cancel()
        await asyncio.gather(observation, return_exceptions=True)
        await stream.aclose()


_APPROVAL_VALUE: dict[str, object] = {
    "action": "approval_response",
    "chat_id": "chat-1",
    "request_message_id": "message-1",
    "response": {"intent": "approval", "decision": "approve"},
}


async def test_card_action_emits_canonical_interaction_postback(
    connected_adapter,
) -> None:
    adapter, transport = connected_adapter
    event = await _deliver(connected_adapter, _trigger(_APPROVAL_VALUE))
    assert event.raw == {
        "interaction_kind": "interaction_response",
        "request_message_id": "message-1",
        "response": {"intent": "approval", "decision": "approve"},
    }


async def test_card_action_is_identified_by_the_event_id_feishu_states(
    connected_adapter,
) -> None:
    """IM-CARD-002: a click's provider key is the callback header's event id."""

    adapter, transport = connected_adapter
    first, redelivered, other = [
        await _deliver(connected_adapter, _trigger(_APPROVAL_VALUE, event_id=identity))
        for identity in ("event-a", "event-a", "event-b")
    ]
    assert first.provider_key
    assert redelivered.provider_key == first.provider_key
    assert other.provider_key != first.provider_key


async def test_card_action_without_an_event_id_is_not_emitted(
    connected_adapter,
) -> None:
    """IM-CARD-002: an action nothing identifies is not handed to ingress."""

    adapter, transport = connected_adapter
    await dispatch_feishu_event(transport, _trigger(_APPROVAL_VALUE, event_id=""))
    event = await _deliver(
        connected_adapter, _trigger(_APPROVAL_VALUE, event_id="event-after")
    )
    assert event.event_id == "event-after"
    await _assert_no_queued_event(adapter)


async def test_card_action_does_not_restore_legacy_request_id(
    connected_adapter,
) -> None:
    adapter, transport = connected_adapter
    event = await _deliver(
        connected_adapter,
        _trigger(
            {
                "action": "form_response",
                "chat_id": "chat-1",
                "request_id": "legacy",
                "response": {"intent": "choose_one", "selected_value": "a"},
            }
        ),
    )

    raw = event.raw
    assert isinstance(raw, dict)
    assert raw["request_message_id"] == ""


def _choice_action(
    response: dict[str, object], *, request_message_id: str
) -> dict[str, object]:
    return {
        "action": "form_response",
        "chat_id": "chat-1",
        "request_message_id": request_message_id,
        "response": response,
    }


async def test_text_typed_into_a_choice_card_is_an_answer_with_no_selection(
    connected_adapter,
) -> None:
    adapter, transport = connected_adapter
    event = await _deliver(
        connected_adapter,
        _trigger(
            _choice_action(
                {"intent": "choose_one"}, request_message_id="message-custom"
            ),
            {"custom_text": "  Coffee substitute "},
            event_id="event-typed",
        ),
    )

    raw = event.raw
    assert isinstance(raw, dict)
    assert raw["interaction_kind"] == "interaction_response"
    assert raw["request_message_id"] == "message-custom"
    assert event.event_id == "event-typed"
    response = ChooseOneResponse.model_validate(raw["response"])
    assert response.selected_value is None
    assert response.custom_text == "Coffee substitute"


async def test_a_choice_card_form_submitted_empty_emits_no_answer(
    connected_adapter,
) -> None:
    adapter, transport = connected_adapter
    await dispatch_feishu_event(
        transport,
        _trigger(
            _choice_action(
                {"intent": "choose_one"}, request_message_id="message-empty"
            ),
            {"custom_text": "   "},
            event_id="event-empty",
        ),
    )
    event = await _deliver(
        connected_adapter,
        _trigger(
            _choice_action(
                {"intent": "choose_one", "selected_value": "tea"},
                request_message_id="message-next",
            ),
            event_id="event-next",
        ),
    )

    raw = event.raw
    assert isinstance(raw, dict)
    assert raw["request_message_id"] == "message-next"
    await _assert_no_queued_event(adapter)

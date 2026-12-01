"""What the Feishu adapter tells a person about the bot and what it heard.

INBOUND-VISIBLE: every inbound event the adapter discards records its reason
and logs it without the message's text. GREET-FIRST: the bot writes first to
the person whose open_id the setup QR returned, and the response names the
direct conversation that send opened. Built on the provider's own SDK models
with the SDK client faked.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from loguru import logger
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from perdura.abi.plugin.gateway import IMDirectConversation, IngressQueuesConfig
from perdura.abi.plugin.im_presence import IMInboundActivityRecorder
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter, FeishuDiscard
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr

from packages.perdura.tests.unit.host.gateway.test_feishu_interaction_postback import (
    dispatch_feishu_event,
)

P2ImMessageReceiveV1 = _feishu_attr("api.im.v1.P2ImMessageReceiveV1")

_PRIVATE_TEXT = "the private words of a message"


class _Response:
    def __init__(self, data: object, *, ok: bool = True) -> None:
        self.data = data
        self.code = 0 if ok else 230013
        self.msg = "" if ok else "Bot has NO availability to this user."
        self._ok = ok

    def success(self) -> bool:
        return self._ok


class _MessageResource:
    def __init__(self, *, ok: bool) -> None:
        self.requests: list[object] = []
        self._ok = ok

    def create(self, request: object) -> _Response:
        self.requests.append(request)
        return _Response(
            SimpleNamespace(chat_id="oc_direct", message_id="om_greeting"), ok=self._ok
        )


def _adapter(*, ok: bool = True) -> tuple[FeiShuAdapter, _MessageResource]:
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="cli_app",
        app_secret="secret",  # pragma: allowlist secret
        connection_name="work",
        queue_config=IngressQueuesConfig().feishu,
    )
    messages = _MessageResource(ok=ok)
    return adapter, messages


@asynccontextmanager
async def _connected_adapter(*, ok: bool = True):
    with pytest.MonkeyPatch.context() as patch:
        transport = ScriptedFeishuTransport(patch)
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity",
            transport.bot_identity,
        )
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.load_websocket_client_module",
            lambda: transport.module,
        )
        adapter, messages = _adapter(ok=ok)
        transport.create_message = messages.create
        await adapter.connect()
        try:
            yield adapter, messages, transport
        finally:
            transport.close()
            await adapter.disconnect()


def _sticker() -> P2ImMessageReceiveV1:
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender"}},
                "message": {
                    "message_id": "om_sticker",
                    "chat_id": "oc_chat",
                    "chat_type": "p2p",
                    "message_type": "sticker",
                    "content": json.dumps({"text": _PRIVATE_TEXT}),
                },
            },
        }
    )


def _empty_text() -> P2ImMessageReceiveV1:
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender"}},
                "message": {
                    "message_id": "om_empty",
                    "chat_id": "oc_chat",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "  "}),
                },
            },
        }
    )


@pytest.mark.anyio
async def test_a_discarded_event_records_its_reason_and_logs_no_text() -> None:
    async with _connected_adapter() as (adapter, messages, transport):
        recorder = IMInboundActivityRecorder(clock=lambda: 42.0)
        adapter.record_inbound_activity(recorder)
        lines: list[str] = []
        sink = logger.add(lines.append, level="INFO", format="{message}")
        try:
            await dispatch_feishu_event(transport, _empty_text())
            await dispatch_feishu_event(transport, _sticker())
        finally:
            logger.remove(sink)

        activity = recorder.snapshot()
        assert activity.last_received_at == 42.0
        assert activity.last_drop_reason == FeishuDiscard.UNSUPPORTED_MESSAGE_TYPE.value
        discards = [line for line in lines if "cli_app" in line]
        assert len(discards) == 2
        assert all(_PRIVATE_TEXT not in line for line in lines)


@pytest.mark.anyio
async def test_an_unsupported_message_type_is_discarded_with_its_reason() -> None:
    async with _connected_adapter() as (adapter, messages, transport):
        recorder = IMInboundActivityRecorder(clock=lambda: 7.0)
        adapter.record_inbound_activity(recorder)

        await dispatch_feishu_event(transport, _sticker())

        assert recorder.snapshot().last_drop_reason == (
            FeishuDiscard.UNSUPPORTED_MESSAGE_TYPE.value
        )


@pytest.mark.anyio
async def test_the_bot_greets_the_setup_person_and_names_the_conversation() -> None:
    async with _connected_adapter() as (adapter, messages, transport):
        opened = await adapter.greet_setup_person("ou_scanner", "hello")

        assert opened == IMDirectConversation(
            chat_id="oc_direct", message_id="om_greeting"
        )
        (request,) = messages.requests
        assert request.receive_id_type == "open_id"
        assert request.request_body.receive_id == "ou_scanner"


@pytest.mark.anyio
async def test_a_refused_greeting_raises() -> None:
    async with _connected_adapter(ok=False) as (refused, _, transport):
        with pytest.raises(ProviderDeliveryError) as rejected:
            await refused.greet_setup_person("ou_scanner", "hello")
        assert (
            rejected.value.failure.category is DeliveryErrorCategory.PROVIDER_REJECTION
        )
        assert rejected.value.failure.possibly_delivered is False


def test_the_bot_identity_opens_its_own_chat() -> None:
    adapter, _ = _adapter()

    identity = adapter.bot_identity()

    assert identity.app_id == "cli_app"
    assert (
        identity.open_url == "https://applink.feishu.cn/client/bot/open?appId=cli_app"
    )

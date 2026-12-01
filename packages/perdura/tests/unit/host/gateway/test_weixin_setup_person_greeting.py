"""The WeChat bot writes first to the person who scanned its setup QR.

WEIXIN-GREETS-SETUP-PERSON: the greeting goes through the adapter's one send
path to the ilink_user_id the QR confirmation recorded, which is also that
person's direct conversation, and names the client_id it gave iLink.
A-REFUSED-GREETING-WAITS: an iLink refusal raises, so activation keeps
waiting. Only the iLink endpoint is faked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from perdura.abi.plugin.gateway import (
    IMDirectConversation,
    IngressQueuesConfig,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    EP_SEND_MESSAGE,
    ITEM_TEXT,
    MSG_STATE_FINISH,
    MSG_TYPE_BOT,
    WeixinAdapter,
)

_SCANNER = "ilink-user-scanner"


def _accepts(request: httpx.Request) -> httpx.Response:
    del request
    return httpx.Response(200, json={})


@asynccontextmanager
async def _adapter(
    answer: Callable[[httpx.Request], httpx.Response] = _accepts,
    *,
    inbound: dict[str, object] | None = None,
) -> AsyncIterator[tuple[WeixinAdapter, list[dict[str, object]]]]:
    adapter = WeixinAdapter(
        egress=host_configured_egress,
        account_id="bot-acct",
        token="tok",
        base_url="https://ilinkai.weixin.qq.com",
        queue_config=IngressQueuesConfig().weixin,
    )
    sent: list[dict[str, object]] = []

    async def _api(request: httpx.Request) -> httpx.Response:
        nonlocal inbound
        if request.url.path.endswith(EP_GET_UPDATES):
            if inbound is None:
                await asyncio.Event().wait()
            message = inbound
            inbound = None
            return httpx.Response(200, json={"msgs": [message]})
        if request.url.path.endswith(EP_SEND_MESSAGE):
            sent.append(json.loads(request.content.decode("utf-8")))
        return answer(request)

    def client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(_api))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "perdura.plugins.gateway.common.tencent_text.host_configured_client", client
        )
        patch.setattr(
            "perdura.plugins.builtin.weixin.adapter.host_configured_client", client
        )
        await adapter.connect()
        try:
            yield adapter, sent
        finally:
            await adapter.disconnect()


@pytest.mark.anyio
async def test_the_greeting_opens_the_scanners_direct_conversation() -> None:
    async with _adapter() as (adapter, sent):
        opened = await adapter.greet_setup_person(_SCANNER, "hello")

        (body,) = sent
        msg = body["msg"]
        assert isinstance(msg, dict)
        assert msg["to_user_id"] == _SCANNER
        assert msg["message_type"] == MSG_TYPE_BOT
        assert msg["message_state"] == MSG_STATE_FINISH
        assert [item["type"] for item in msg["item_list"]] == [ITEM_TEXT]
        assert "context_token" not in msg
        assert opened == IMDirectConversation(
            chat_id=_SCANNER, message_id=str(msg["client_id"])
        )


@pytest.mark.anyio
async def test_the_greeting_carries_a_context_token_the_person_gave() -> None:
    inbound = {
        "message_id": "inbound-1",
        "from_user_id": _SCANNER,
        "to_user_id": "bot-acct",
        "context_token": "ctx-from-inbound",
        "item_list": [{"type": ITEM_TEXT, "text_item": {"text": "hi"}}],
    }
    adapter_scope = _adapter(inbound=inbound)
    async with adapter_scope as (adapter, sent):
        stream = adapter.events()
        event = await asyncio.wait_for(
            anext(stream), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        await adapter.acknowledge(event)
        await stream.aclose()

        await adapter.greet_setup_person(_SCANNER, "hello")

        (body,) = sent
        msg = body["msg"]
        assert isinstance(msg, dict)
        assert msg["context_token"] == "ctx-from-inbound"


@pytest.mark.anyio
async def test_a_refused_greeting_raises_and_opens_nothing() -> None:
    async with _adapter(lambda _request: httpx.Response(200, json={"ret": -2})) as (
        adapter,
        sent,
    ):
        with pytest.raises(ProviderDeliveryError) as refused:
            await adapter.greet_setup_person(_SCANNER, "hello")

        assert len(sent) == 1
        assert (
            refused.value.failure.category is DeliveryErrorCategory.PROVIDER_REJECTION
        )
        assert refused.value.failure.possibly_delivered is False

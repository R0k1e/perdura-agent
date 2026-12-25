"""A person waits at most a minute for an answer once the provider is back."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.telegram.adapter import TelegramAdapter
from perdura.plugins.builtin.weixin.adapter import EP_GET_UPDATES, WeixinAdapter


async def _telegram_waits(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    count: int,
) -> list[float]:
    adapter = TelegramAdapter(token="test-token", egress=host_configured_egress)
    waits: list[float] = []

    def client(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def record(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == count:
            await adapter.disconnect()

    monkeypatch.setattr(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client", client
    )
    monkeypatch.setattr(asyncio, "sleep", record)
    await adapter.connect()
    try:
        assert [event async for event in adapter.events()] == []
    finally:
        await adapter.disconnect()
    return waits


async def _weixin_waits(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    count: int,
) -> list[float]:
    adapter = WeixinAdapter(
        egress=host_configured_egress,
        account_id="bot-acct",
        token="tok",
        base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c",
        queue_config=IngressQueuesConfig().weixin,
    )
    waits: list[float] = []

    def client(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def record(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == count:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        "perdura.plugins.gateway.common.tencent_text.host_configured_client", client
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.weixin.adapter.host_configured_client", client
    )
    monkeypatch.setattr(asyncio, "sleep", record)
    await adapter.connect()
    try:
        assert [event async for event in adapter.events()] == []
    finally:
        await adapter.disconnect()
    return waits


@pytest.mark.anyio
async def test_failed_polls_wait_at_most_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline_telegram(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        raise httpx.ConnectError("offline")

    def offline_weixin(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(EP_GET_UPDATES):
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={})

    expected = [1, 2, 4, 8, 16, 32, 60, 60, 60]
    assert await _telegram_waits(monkeypatch, offline_telegram, 9) == expected
    assert await _weixin_waits(monkeypatch, offline_weixin, 9) == expected


@pytest.mark.anyio
async def test_a_stated_rate_limit_lengthens_only_its_own_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        (
            httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "description": "slow down",
                    "parameters": {"retry_after": 90},
                },
            ),
            httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "description": "slow down",
                },
            ),
        )
    )

    def rate_limited(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        return next(responses)

    assert await _telegram_waits(monkeypatch, rate_limited, 2) == [90, 2]

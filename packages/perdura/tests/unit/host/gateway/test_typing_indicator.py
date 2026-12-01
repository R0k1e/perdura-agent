"""Typing-indicator behaviour: the TypingHeartbeat helper and Telegram wiring.

The bot shows "typing" from when an inbound message is delivered to a task until
its reply is sent; a hard duration cap bounds tasks that never reply.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Coroutine
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import (
    IMSendRequest,
    TypingCapableAdapter,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.telegram.adapter import TelegramAdapter
from perdura.plugins.gateway.common import typing_heartbeat
from perdura.plugins.gateway.common.typing_heartbeat import TypingHeartbeat

# ── TypingHeartbeat ───────────────────────────────────────────────────────────


class _HeartbeatSchedule:
    def __init__(self) -> None:
        self.waits: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
        self.tasks: list[asyncio.Task[None]] = []

    async def sleep(self, delay: float) -> None:
        assert delay == 4.0
        release = asyncio.get_running_loop().create_future()
        self.waits.put_nowait(release)
        await release

    def create_task(
        self, coroutine: Coroutine[object, object, None], *, name: str
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine, name=name)
        self.tasks.append(task)
        return task

    async def next_interval(self) -> asyncio.Future[None]:
        return await asyncio.wait_for(
            self.waits.get(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


@pytest_asyncio.fixture
async def heartbeat_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_HeartbeatSchedule]:
    schedule = _HeartbeatSchedule()
    monkeypatch.setattr(
        typing_heartbeat,
        "asyncio",
        SimpleNamespace(
            create_task=schedule.create_task,
            gather=asyncio.gather,
            sleep=schedule.sleep,
            CancelledError=asyncio.CancelledError,
        ),
    )
    yield schedule
    for task in schedule.tasks:
        task.cancel()
    await asyncio.gather(*schedule.tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_heartbeat_touch_invokes_action_and_repeats(
    heartbeat_schedule: _HeartbeatSchedule,
) -> None:
    calls: list[str] = []

    async def action(chat_id: str) -> None:
        calls.append(chat_id)

    heartbeat = TypingHeartbeat(action, interval_seconds=4)
    heartbeat.touch("chat-1")
    (await heartbeat_schedule.next_interval()).set_result(None)
    await heartbeat_schedule.next_interval()
    await heartbeat.stop("chat-1")
    with pytest.raises(asyncio.CancelledError):
        await heartbeat_schedule.tasks[0]
    assert calls == ["chat-1", "chat-1"]


@pytest.mark.asyncio
async def test_heartbeat_stop_halts_further_actions(
    heartbeat_schedule: _HeartbeatSchedule,
) -> None:
    calls: list[str] = []

    async def action(chat_id: str) -> None:
        calls.append(chat_id)

    heartbeat = TypingHeartbeat(action, interval_seconds=4)
    heartbeat.touch("chat-1")
    pending_interval = await heartbeat_schedule.next_interval()
    await heartbeat.stop("chat-1")
    with pytest.raises(asyncio.CancelledError):
        await heartbeat_schedule.tasks[0]
    assert pending_interval.cancelled()
    assert calls == ["chat-1"]


@pytest.mark.asyncio
async def test_heartbeat_caps_at_max_duration(
    heartbeat_schedule: _HeartbeatSchedule,
) -> None:
    calls: list[str] = []

    async def action(chat_id: str) -> None:
        calls.append(chat_id)

    heartbeat = TypingHeartbeat(action, interval_seconds=4, max_duration_seconds=8)
    heartbeat.touch("chat-1")
    (await heartbeat_schedule.next_interval()).set_result(None)
    (await heartbeat_schedule.next_interval()).set_result(None)
    await asyncio.wait_for(
        heartbeat_schedule.tasks[0], timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    assert calls == ["chat-1", "chat-1"]


@pytest.mark.asyncio
async def test_heartbeat_touch_is_idempotent_per_chat(
    heartbeat_schedule: _HeartbeatSchedule,
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    calls: list[str] = []

    async def action(chat_id: str) -> None:
        calls.append(chat_id)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    heartbeat = TypingHeartbeat(action, interval_seconds=4)
    heartbeat.touch("chat-1")
    await asyncio.wait_for(started.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    heartbeat.touch("chat-1")
    await heartbeat.stop("chat-1")
    with pytest.raises(asyncio.CancelledError):
        await heartbeat_schedule.tasks[0]
    assert cancelled.is_set()
    assert calls == ["chat-1"]


def test_heartbeat_rejects_nonpositive_interval() -> None:
    with pytest.raises(ValueError, match="interval_seconds must be positive"):
        TypingHeartbeat(AsyncMock(), interval_seconds=0)


# ── Telegram wiring ───────────────────────────────────────────────────────────


def _telegram_client(
    requests: list[httpx.Request],
    result: object,
    action_sent: asyncio.Event | None = None,
) -> httpx.AsyncClient:
    """An egress client answering every Bot API call with ``result``."""

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if action_sent is not None and request.url.path.endswith("sendChatAction"):
            action_sent.set()
        return httpx.Response(200, json={"ok": True, "result": result})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handle))


def test_telegram_is_typing_capable() -> None:
    assert isinstance(
        TelegramAdapter(egress=host_configured_egress, token="t"), TypingCapableAdapter
    )


@pytest.mark.asyncio
async def test_telegram_begin_typing_sends_chat_action() -> None:
    adapter = TelegramAdapter(egress=host_configured_egress, token="t")
    requests: list[httpx.Request] = []
    action_sent = asyncio.Event()
    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        lambda _egress, _url, **_kwargs: _telegram_client(
            requests, {"id": 1, "username": "b"}, action_sent
        ),
    ):
        await adapter.connect()
        adapter.begin_typing("777")
        await asyncio.wait_for(
            action_sent.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        await adapter.disconnect()

    action_request = next(
        request for request in requests if request.url.path.endswith("sendChatAction")
    )
    assert json.loads(action_request.content.decode("utf-8")) == {
        "chat_id": "777",
        "action": "typing",
    }


@pytest.mark.asyncio
async def test_telegram_send_stops_typing_heartbeat(
    heartbeat_schedule: _HeartbeatSchedule,
) -> None:
    adapter = TelegramAdapter(egress=host_configured_egress, token="t")
    requests: list[httpx.Request] = []
    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        lambda _egress, _url, **_kwargs: _telegram_client(
            requests,
            {"id": 1, "username": "b", "message_id": 9},
        ),
    ):
        await adapter.connect()
        try:
            adapter.begin_typing("777")
            interval = await heartbeat_schedule.next_interval()
            await adapter.send(IMSendRequest(chat_id="777", text="reply"))
            assert interval.cancelled()
            with pytest.raises(asyncio.CancelledError):
                await heartbeat_schedule.tasks[0]
        finally:
            await adapter.disconnect()
    actions = [
        request for request in requests if request.url.path.endswith("sendChatAction")
    ]
    assert len(actions) == 1
    assert any(request.url.path.endswith("sendMessage") for request in requests)

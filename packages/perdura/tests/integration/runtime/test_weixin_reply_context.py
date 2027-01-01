"""A Weixin chat's reply context survives a Host restart through the auth directory."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import IMSendRequest
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    EP_SEND_MESSAGE,
    WeixinAdapter,
)


class _Origin:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self.messages = messages
        self.sent: list[dict[str, object]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(EP_GET_UPDATES):
            if self.messages:
                messages, self.messages = self.messages, []
                return httpx.Response(
                    200, json={"ret": 0, "get_updates_buf": "c", "msgs": messages}
                )
            await anyio.sleep_forever()
        if request.url.path.endswith(EP_SEND_MESSAGE):
            self.sent.append(json.loads(request.content)["msg"])
            return httpx.Response(200, json={"ret": 0})
        raise AssertionError(f"unexpected provider request: {request.url}")


def _adapter(origin: _Origin, directory: Path | None) -> WeixinAdapter:
    return WeixinAdapter(
        account_id="bot",
        token="token",  # pragma: allowlist secret
        auth_dir=str(directory) if directory else None,
        egress=configured_transport_egress(httpx.MockTransport(origin.handle)),
    )


def _inbound(token: str) -> dict[str, object]:
    return {
        "message_id": f"m-{token}",
        "from_user_id": "user-1",
        "to_user_id": "bot",
        "context_token": token,
        "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
    }


async def _receive(adapter: WeixinAdapter, count: int = 1) -> None:
    stream = adapter.events()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            for _ in range(count):
                await adapter.acknowledge(await anext(stream))
    finally:
        await stream.aclose()


async def _send(adapter: WeixinAdapter, chat_id: str) -> None:
    await adapter.connect()
    try:
        await adapter.send(IMSendRequest(chat_id=chat_id, text="hi"))
    finally:
        await adapter.disconnect()


@pytest.mark.anyio
async def test_reply_context_is_carried_after_restart(tmp_path: Path) -> None:
    first = _adapter(_Origin([_inbound("token-1")]), tmp_path)
    await first.connect()
    try:
        await _receive(first)
    finally:
        await first.disconnect()

    origin = _Origin([])
    await _send(_adapter(origin, tmp_path), "user-1")

    assert [message.get("context_token") for message in origin.sent] == ["token-1"]


@pytest.mark.anyio
async def test_reply_contexts_that_cannot_be_read_are_not_written_over(
    tmp_path: Path,
) -> None:
    first = _adapter(_Origin([_inbound("token-1")]), tmp_path)
    await first.connect()
    try:
        await _receive(first)
    finally:
        await first.disconnect()
    (stored,) = [path for path in tmp_path.iterdir() if "context" in path.name]
    aside = tmp_path.parent / "aside"
    stored.rename(aside)
    stored.symlink_to(stored)

    with pytest.raises(OSError):
        await _adapter(_Origin([]), tmp_path).connect()

    stored.unlink()
    aside.rename(stored)
    origin = _Origin([])
    await _send(_adapter(origin, tmp_path), "user-1")
    assert origin.sent[0]["context_token"] == "token-1"


@pytest.mark.anyio
async def test_latest_reply_context_wins_and_file_is_owner_only(
    tmp_path: Path,
) -> None:
    first = _adapter(_Origin([_inbound("old"), _inbound("new")]), tmp_path)
    await first.connect()
    try:
        await _receive(first, 2)
    finally:
        await first.disconnect()

    origin = _Origin([])
    await _send(_adapter(origin, tmp_path), "user-1")

    assert origin.sent[0]["context_token"] == "new"
    files = [path for path in tmp_path.iterdir() if "context" in path.name]
    assert files
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_reply_context_stays_in_memory_without_auth_dir() -> None:
    first = _adapter(_Origin([_inbound("token-1")]), None)
    await first.connect()
    try:
        await _receive(first)
    finally:
        await first.disconnect()

    origin = _Origin([])
    await _send(_adapter(origin, None), "user-1")
    assert "context_token" not in origin.sent[0]

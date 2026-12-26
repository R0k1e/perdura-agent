"""Weixin polling faults are owned by its public connection/event lifecycle."""

from __future__ import annotations

import asyncio
import base64
import json
import stat
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.weixin.adapter import WeixinAdapter
from perdura.primitive import durable_io

if TYPE_CHECKING:
    from loguru import Message as LogMessage


def _adapter(
    monkeypatch: pytest.MonkeyPatch,
    auth_dir: Path,
    api_client: httpx.AsyncClient,
    cdn_client: httpx.AsyncClient,
) -> WeixinAdapter:
    monkeypatch.setattr(
        "perdura.plugins.builtin.weixin.adapter.host_configured_client",
        lambda _egress, url: cdn_client if "cdn." in url else api_client,
    )
    return WeixinAdapter(
        account_id="bot",
        token="test-token",  # pragma: allowlist secret
        base_url="https://api.example.test",
        cdn_base_url="https://cdn.example.test",
        auth_dir=str(auth_dir),
        egress=host_configured_egress,
    )


def _text_message(text: str) -> dict[str, object]:
    return {
        "from_user_id": "user",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


async def test_weixin_cursor_publication_failure_reaches_events_and_closes_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = tmp_path / "getupdates_buf.txt"
    api_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={"get_updates_buf": "next", "msgs": [_text_message("accepted")]},
            )
        )
    )
    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    # Only the publication fails: a cursor that cannot be read stops the connect.
    cursor.mkdir()
    stream = adapter.events()
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
            assert event.text == "accepted"
            await adapter.acknowledge(event)
            with pytest.raises(OSError):
                await anext(stream)
    finally:
        await stream.aclose()
        try:
            await adapter.disconnect()
        except OSError:
            pass
    assert cursor.is_dir()
    assert api_client.is_closed and cdn_client.is_closed


async def test_weixin_failed_cursor_replacement_preserves_old_resume_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = tmp_path / "getupdates_buf.txt"
    cursor.write_text("old", encoding="utf-8")
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["get_updates_buf"])
        return httpx.Response(
            200,
            json={"get_updates_buf": "next", "msgs": [_text_message("accepted")]},
        )

    def fail_publication(
        _source: Path, _target: Path, *, mode: durable_io.PublicationMode
    ) -> None:
        del mode
        raise PermissionError("Cursor publication denied")

    monkeypatch.setattr(durable_io, "publish_staged", fail_publication)
    api_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    stream = adapter.events()
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
            assert event.text == "accepted"
            await adapter.acknowledge(event)
            with pytest.raises(PermissionError, match="Cursor publication denied"):
                await anext(stream)
    finally:
        await stream.aclose()
        await adapter.disconnect()
    assert requests == ["old"]
    assert cursor.read_text(encoding="utf-8") == "old"
    assert set(tmp_path.iterdir()) == {cursor}
    assert api_client.is_closed and cdn_client.is_closed


async def test_weixin_media_client_failure_keeps_the_old_cursor_and_reaches_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A media client defect is not the item's own fault and fails the poll.

    Media that cannot be decrypted is refused alone instead; that case is
    proven by the undecryptable-media test in test_weixin_ingress_acceptance.
    """

    cursor = tmp_path / "getupdates_buf.txt"
    cursor.write_text("old", encoding="utf-8")
    requests: list[str] = []
    hold_poll = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["get_updates_buf"])
        if len(requests) > 1:
            await hold_poll.wait()
        return httpx.Response(
            200,
            json={
                "get_updates_buf": "next",
                "msgs": [
                    {
                        "from_user_id": "user",
                        "item_list": [
                            {
                                "type": 2,
                                "image_item": {
                                    "media": {
                                        "full_url": "https://cdn.example.test/image",
                                        "aes_key": base64.b64encode(
                                            b"0123456789abcdef"
                                        ).decode(),
                                    }
                                },
                            }
                        ],
                    }
                ],
            },
        )

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))

    def download(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("media client defect")

    cdn_client = httpx.AsyncClient(transport=httpx.MockTransport(download))
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    stream = adapter.events()
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            with pytest.raises(RuntimeError):
                await anext(stream)
    finally:
        await stream.aclose()
        try:
            await adapter.disconnect()
        except RuntimeError:
            pass
    assert requests == ["old"]
    assert cursor.read_text(encoding="utf-8") == "old"
    assert api_client.is_closed and cdn_client.is_closed


@pytest.mark.parametrize(
    ("failure_kind", "error_type"),
    (
        ("http", "HTTPStatusError"),
        ("json", "JSONDecodeError"),
        ("shape", "PollResponseError"),
    ),
)
async def test_weixin_remote_failures_retry_visibly_from_old_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str, error_type: str
) -> None:
    cursor = tmp_path / "getupdates_buf.txt"
    cursor.write_text("old", encoding="utf-8")
    cursor.chmod(0o640)
    requests: list[str] = []
    next_poll = asyncio.Event()
    hold_poll = asyncio.Event()
    records: list[LogMessage] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["get_updates_buf"])
        if len(requests) == 1:
            if failure_kind == "http":
                return httpx.Response(503)
            if failure_kind == "json":
                return httpx.Response(200, content=b"{")
            return httpx.Response(200, json=[])
        if len(requests) == 2:
            return httpx.Response(
                200, json={"get_updates_buf": "next", "msgs": [_text_message("hello")]}
            )
        next_poll.set()
        await hold_poll.wait()
        return httpx.Response(200, json={})

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    sink = logger.add(records.append)
    try:
        await adapter.connect()
        stream = adapter.events()
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
            assert event.text == "hello"
            await adapter.acknowledge(event)
            async with anyio.create_task_group() as receiving:
                receiving.start_soon(anext, stream)
                await next_poll.wait()
                receiving.cancel_scope.cancel()
        await adapter.disconnect()
        with pytest.raises(StopAsyncIteration):
            await anext(adapter.events())
    finally:
        logger.remove(sink)
        await adapter.disconnect()
    assert requests == ["old", "old", "next"]
    assert cursor.read_text(encoding="utf-8") == "next"
    assert stat.S_IMODE(cursor.stat().st_mode) == 0o640
    failure, recovery = [
        record.record for record in records if "poll_event" in record.record["extra"]
    ]
    assert failure["level"].name == recovery["level"].name == "INFO"
    assert failure["extra"]["poll_event"] == "failure"
    assert failure["extra"]["error_type"] == error_type
    assert failure["extra"]["error_message"]
    assert recovery["extra"]["poll_event"] == "recovery"
    assert recovery["extra"]["failure_count"] == 1
    assert recovery["extra"]["failing_since"] == failure["extra"]["failing_since"]
    assert api_client.is_closed and cdn_client.is_closed


async def test_weixin_keeps_its_cursor_until_every_message_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = tmp_path / "getupdates_buf.txt"
    cursor.write_text("old", encoding="utf-8")
    media_started = asyncio.Event()
    release_media = asyncio.Event()
    next_poll = asyncio.Event()
    hold_poll = asyncio.Event()
    requests: list[str] = []
    third_message = {
        "from_user_id": "user",
        "item_list": [
            {
                "type": 2,
                "image_item": {
                    "media": {"full_url": "https://cdn.example.test/image"},
                },
            }
        ],
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["get_updates_buf"])
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "get_updates_buf": "next",
                    "msgs": [
                        _text_message("first"),
                        _text_message("second"),
                        third_message,
                    ],
                },
            )
        next_poll.set()
        await hold_poll.wait()
        return httpx.Response(200, json={})

    async def download(_request: httpx.Request) -> httpx.Response:
        media_started.set()
        await release_media.wait()
        return httpx.Response(200, content=b"image")

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cdn_client = httpx.AsyncClient(transport=httpx.MockTransport(download))
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    stream = adapter.events()
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
            assert first.text == "first"
            assert cursor.read_text(encoding="utf-8") == "old"
            await adapter.acknowledge(first)
            second = await anext(stream)
            assert second.text == "second"
            assert cursor.read_text(encoding="utf-8") == "old"
            await adapter.acknowledge(second)
            receiving_third = asyncio.create_task(anext(stream))
            await media_started.wait()
            assert cursor.read_text(encoding="utf-8") == "old"
            release_media.set()
            third = await receiving_third
            assert len(third.attachments) == 1
            assert cursor.read_text(encoding="utf-8") == "old"
            await adapter.acknowledge(third)
            async with anyio.create_task_group() as receiving:
                receiving.start_soon(anext, stream)
                await next_poll.wait()
                receiving.cancel_scope.cancel()
        assert cursor.read_text(encoding="utf-8") == "next"
    finally:
        await adapter.disconnect()
        await stream.aclose()


class _GatedCloseClient(httpx.AsyncClient):
    def __init__(self, *, closing: anyio.Event, release: anyio.Event) -> None:
        super().__init__(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        self.closing = closing
        self.release = release

    async def aclose(self) -> None:
        self.closing.set()
        await self.release.wait()
        await super().aclose()


async def test_weixin_cancelled_disconnect_still_closes_both_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closing = anyio.Event()
    release = anyio.Event()
    api_client = _GatedCloseClient(closing=closing, release=release)
    cdn_client = httpx.AsyncClient()
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as disconnecting:
            disconnecting.start_soon(adapter.disconnect)
            await closing.wait()
            disconnecting.cancel_scope.cancel()
            release.set()
    assert api_client.is_closed and cdn_client.is_closed
    with pytest.raises(StopAsyncIteration):
        await anext(adapter.events())


async def test_weixin_partial_connection_failure_releases_acquired_api_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    cdn_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)

    def unavailable_cdn(_egress: object, url: str) -> httpx.AsyncClient:
        if "cdn." in url:
            raise OSError("CDN client acquisition failed")
        return api_client

    monkeypatch.setattr(
        "perdura.plugins.builtin.weixin.adapter.host_configured_client", unavailable_cdn
    )
    try:
        with pytest.raises(OSError, match="CDN client acquisition failed"):
            await adapter.connect()
        assert api_client.is_closed
        stream = adapter.events()
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await cdn_client.aclose()


class _FailingCloseClient(httpx.AsyncClient):
    async def aclose(self) -> None:
        await super().aclose()
        raise OSError("client cleanup failed")


async def test_weixin_failed_client_cleanup_still_closes_the_other_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_client = _FailingCloseClient()
    cdn_client = _FailingCloseClient()
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    with pytest.raises(OSError, match="client cleanup failed"):
        await adapter.disconnect()
    assert api_client.is_closed and cdn_client.is_closed

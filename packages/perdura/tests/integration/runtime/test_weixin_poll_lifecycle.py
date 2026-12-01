"""Weixin polling faults are owned by its public connection/event lifecycle."""

from __future__ import annotations

import asyncio
import base64
import json
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.weixin.adapter import WeixinAdapter
from perdura.primitive import durable_io

if TYPE_CHECKING:
    from loguru import Message as LogMessage

pytestmark = pytest.mark.contract_family("runtime.gateway")


def _adapter(
    monkeypatch: pytest.MonkeyPatch,
    auth_dir: Path,
    api_client: httpx.AsyncClient,
    cdn_client: httpx.AsyncClient,
    *,
    maxsize: int = 2,
) -> WeixinAdapter:
    monkeypatch.setattr(
        "perdura.plugins.gateway.common.tencent_text.host_configured_client",
        lambda _egress, _url: api_client,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.weixin.adapter.host_configured_client",
        lambda _egress, _url: cdn_client,
    )
    return WeixinAdapter(
        account_id="bot",
        token="test-token",  # pragma: allowlist secret
        base_url="https://api.example.test",
        cdn_base_url="https://cdn.example.test",
        auth_dir=str(auth_dir),
        queue_config=IngressQueueConfig(
            maxsize=maxsize, backpressure_policy=QueueBackpressurePolicy.BLOCK
        ),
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
    cursor.mkdir()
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
        with pytest.raises(PermissionError, match="Cursor publication denied"):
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
        ("shape", "_WeixinPollResponseError"),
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
            await next_poll.wait()
        await adapter.disconnect()
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        await stream.aclose()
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


async def test_weixin_full_queue_does_not_publish_cursor_before_accepting_messages(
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
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client, maxsize=1)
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
            await media_started.wait()
            release_media.set()
            third = await anext(stream)
            assert len(third.attachments) == 1
            assert cursor.read_text(encoding="utf-8") == "old"
            await adapter.acknowledge(third)
            await next_poll.wait()
        assert cursor.read_text(encoding="utf-8") == "next"
    finally:
        await adapter.disconnect()
        await stream.aclose()


class _GatedCloseClient(httpx.AsyncClient):
    def __init__(
        self,
        *,
        closing: asyncio.Event,
        release: asyncio.Event,
        before_close: Callable[[], None],
    ) -> None:
        super().__init__(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        self.closing = closing
        self.release = release
        self.before_close = before_close

    async def aclose(self) -> None:
        self.before_close()
        self.closing.set()
        await self.release.wait()
        await super().aclose()


async def test_weixin_disconnect_cancellation_joins_poller_and_both_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polling = asyncio.Event()
    poll_finished = asyncio.Event()
    hold_poll = asyncio.Event()
    closing = asyncio.Event()
    release_close = asyncio.Event()

    async def respond(_request: httpx.Request) -> httpx.Response:
        polling.set()
        try:
            await hold_poll.wait()
        finally:
            poll_finished.set()
        return httpx.Response(200, json={})

    def check_poll_joined() -> None:
        assert poll_finished.is_set()

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cdn_client = _GatedCloseClient(
        closing=closing, release=release_close, before_close=check_poll_joined
    )
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await polling.wait()
        disconnect = asyncio.create_task(adapter.disconnect())
        await closing.wait()
        disconnect.cancel()
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await disconnect
        await adapter.disconnect()
    assert api_client.is_closed and cdn_client.is_closed
    stream = adapter.events()
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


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

    def unavailable_cdn(_egress: object, _url: str) -> httpx.AsyncClient:
        raise OSError("CDN client acquisition failed")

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
    def __init__(self, *, cleanup_cancels: bool) -> None:
        super().__init__(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        self.cleanup_cancels = cleanup_cancels

    async def aclose(self) -> None:
        await super().aclose()
        if self.cleanup_cancels:
            raise asyncio.CancelledError("CDN cleanup cancelled")
        raise OSError("CDN cleanup failed")


@pytest.mark.parametrize("cleanup_cancels", (False, True))
async def test_weixin_poll_failure_remains_visible_after_failed_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_cancels: bool
) -> None:
    cursor = tmp_path / "getupdates_buf.txt"
    cursor.mkdir()
    api_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"get_updates_buf": "next"})
        )
    )
    cdn_client = _FailingCloseClient(cleanup_cancels=cleanup_cancels)
    adapter = _adapter(monkeypatch, tmp_path, api_client, cdn_client)
    await adapter.connect()
    stream = adapter.events()
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(OSError) as observed:
            await anext(stream)
        if cleanup_cancels:
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await adapter.disconnect()
            assert cancelled.value.__cause__ is observed.value
        else:
            with pytest.raises(OSError) as disconnected:
                await adapter.disconnect()
            assert disconnected.value is observed.value
            assert len(disconnected.value.__notes__) == 1
        after_disconnect = adapter.events()
        with pytest.raises(OSError) as retained:
            await anext(after_disconnect)
    assert retained.value is observed.value
    assert api_client.is_closed and cdn_client.is_closed

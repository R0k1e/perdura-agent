"""Feishu's SDK replies only after its ordered public stream is accepted."""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from types import SimpleNamespace

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu import adapter as feishu_module
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES

pytestmark = pytest.mark.contract_family("runtime.gateway")


def _payload(
    message_id: str, message_type: str = "text", *, sender_id: str = ""
) -> bytes:
    return json.dumps(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1", "event_id": message_id},
            "event": {
                "sender": {"sender_id": {"open_id": sender_id}},
                "message": {
                    "message_id": message_id,
                    "chat_id": "chat",
                    "chat_type": "p2p",
                    "message_type": message_type,
                    "content": json.dumps(
                        {"text": message_id}
                        if message_type == "text"
                        else {"image_key": "image-key"}
                    ),
                },
            },
        }
    ).encode()


class _SDKConnection:
    def __init__(self, owner: _Provider, *, event_handler: object) -> None:
        self.owner = owner
        self.handler = event_handler

    async def _connect(self) -> None:
        return None

    async def _disconnect(self) -> None:
        return None

    def start(self) -> None:
        self.owner.module.loop.run_until_complete(self._connect())
        while (payload := self.owner.deliveries.get()) is not None:
            try:
                self.handler.do_without_validation(payload)
            except Exception as error:
                self.owner.errors.append(error)
            else:
                self.owner.replies.append(payload)
            self.owner.loop.call_soon_threadsafe(self.owner.replied.set)


class _Provider:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.deliveries: queue.Queue[bytes | None] = queue.Queue()
        self.replies: list[bytes] = []
        self.errors: list[Exception] = []
        self.replied = asyncio.Event()
        self.module = SimpleNamespace(Client=self.client)

    def client(self, *_args: object, event_handler: object) -> _SDKConnection:
        return _SDKConnection(self, event_handler=event_handler)


async def _identity(_config: object) -> None:
    return None


@pytest.mark.anyio
async def test_sdk_reply_waits_for_canonical_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        provider.deliveries.put(_payload("first"))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        # The SDK callback cannot return success while the consumer holds this
        # event before its canonical commit. No elapsed-time ordering is used.
        assert provider.replies == []
        await adapter.acknowledge(event)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await provider.replied.wait()
        assert provider.replies == [_payload("first")]
    finally:
        provider.deliveries.put(None)
        await stream.aclose()
        await adapter.disconnect()


@pytest.mark.anyio
async def test_provider_redelivery_is_not_suppressed_by_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        for _ in range(2):
            provider.deliveries.put(_payload("redelivered"))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                event = await anext(stream)
            await adapter.acknowledge(event)
        assert event.message_id == "redelivered"
    finally:
        provider.deliveries.put(None)
        await stream.aclose()
        await adapter.disconnect()


def _media_auth(_config: object, _request: object, option: object) -> None:
    option.tenant_access_token = "tenant-token"


class _MediaStream(httpx.AsyncByteStream):
    def __init__(self, *, size: int = 3) -> None:
        self.size = size
        self.read_started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        self.read_started.set()
        await self.release.wait()
        yield b"x" * self.size

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_slow_media_and_later_text_keep_provider_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    media = _MediaStream()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, stream=media, headers={"content-type": "image/png"}
            )
        )
    )
    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    monkeypatch.setattr(feishu_module, "verify", _media_auth)
    monkeypatch.setattr(feishu_module, "host_configured_client", lambda *_args: client)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        provider.deliveries.put(_payload("image-first", "image"))
        provider.deliveries.put(_payload("text-second"))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await media.read_started.wait()
        assert provider.replies == []
        media.release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
        assert first.message_id == "image-first"
        assert first.attachments[0].content == b"xxx"
        assert first.attachments[0].content_type == "image/png"
        await adapter.acknowledge(first)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            second = await anext(stream)
        assert second.message_id == "text-second"
        await adapter.acknowledge(second)
    finally:
        media.release.set()
        provider.deliveries.put(None)
        await stream.aclose()
        await adapter.disconnect()
    assert media.closed


@pytest.mark.anyio
async def test_disconnect_joins_an_inflight_identity_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    started = asyncio.Event()
    release = threading.Event()

    def lookup(*_arguments: object):
        provider.loop.call_soon_threadsafe(started.set)
        release.wait()
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(user=SimpleNamespace(name="Alice")),
        )

    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    builder = _LookupClientBuilder(lookup)
    monkeypatch.setattr(feishu_module.lark.Client, "builder", lambda: builder)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    provider.deliveries.put(_payload("blocked-lookup", sender_id="user"))
    provider.deliveries.put(None)
    disconnect = None
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await started.wait()
        disconnect = asyncio.create_task(adapter.disconnect())
        await anyio.wait_all_tasks_blocked()
        assert disconnect.done() is False
    finally:
        release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            if disconnect is None:
                await adapter.disconnect()
            else:
                await disconnect
    assert provider.replies == []
    assert len(provider.errors) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("replacement_profile", ["main", "other"])
async def test_disconnect_releases_an_unaccepted_sdk_callback(
    monkeypatch: pytest.MonkeyPatch,
    replacement_profile: str,
) -> None:
    provider = _Provider()
    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    stream = adapter.events()
    provider.deliveries.put(_payload("unaccepted"))
    provider.deliveries.put(None)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        event = await anext(stream)
        await adapter.disconnect()
    await stream.aclose()
    assert event.message_id == "unaccepted"
    assert provider.replies == []
    assert len(provider.errors) == 1
    replacement_provider = _Provider()
    monkeypatch.setattr(
        feishu_module,
        "load_websocket_client_module",
        lambda: replacement_provider.module,
    )
    replacement = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        connection_name=replacement_profile,
        queue_config=IngressQueuesConfig().feishu,
    )
    await replacement.connect()
    replay = replacement.events()
    try:
        replacement_provider.deliveries.put(_payload("unaccepted"))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            redelivered = await anext(replay)
        assert redelivered.provider_key == event.provider_key
        await replacement.acknowledge(redelivered)
    finally:
        replacement_provider.deliveries.put(None)
        await replay.aclose()
        await replacement.disconnect()


@pytest.mark.anyio
@pytest.mark.parametrize("declared_length", [False, True])
async def test_oversized_media_is_refused_alone_and_the_connection_stays_up(
    monkeypatch: pytest.MonkeyPatch,
    declared_length: bool,
) -> None:
    """An image over the ingress limit arrives refused, not as a failed callback.

    The message still reaches the stream carrying the refused item, the SDK
    callback succeeds only after that event is accepted, and a later message
    on the same connection is delivered.
    """
    provider = _Provider()
    media = _MediaStream(size=MAX_INGRESS_BYTES + 1)
    media.release.set()
    headers = {"content-length": str(media.size)} if declared_length else {}
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, stream=media, headers=headers)
        )
    )
    monkeypatch.setattr(
        feishu_module, "load_websocket_client_module", lambda: provider.module
    )
    monkeypatch.setattr(feishu_module, "fetch_bot_identity", _identity)
    monkeypatch.setattr(feishu_module, "verify", _media_auth)
    monkeypatch.setattr(feishu_module, "host_configured_client", lambda *_args: client)
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        provider.deliveries.put(_payload("oversize", "image"))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            refused = await anext(stream)
        assert refused.message_id == "oversize"
        assert refused.attachments == ()
        assert len(refused.refused_items) == 1
        assert refused.refused_items[0].reason
        assert provider.replies == []
        await adapter.acknowledge(refused)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await provider.replied.wait()
        assert provider.replies == [_payload("oversize", "image")]
        assert provider.errors == []
        assert media.read_started.is_set() is not declared_length
        provider.replied.clear()
        provider.deliveries.put(_payload("later"))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            later = await anext(stream)
        assert later.message_id == "later"
        await adapter.acknowledge(later)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await provider.replied.wait()
        assert provider.replies[-1] == _payload("later")
    finally:
        provider.deliveries.put(None)
        await stream.aclose()
        await adapter.disconnect()
    assert media.closed


class _LookupClientBuilder:
    def __init__(self, lookup):
        self.lookup = lookup

    def app_id(self, value):
        return self

    def app_secret(self, value):
        return self

    def timeout(self, value):
        return self

    def log_level(self, value):
        return self

    def build(self):
        return SimpleNamespace(
            config=SimpleNamespace(domain="https://open.feishu.cn"),
            contact=SimpleNamespace(
                v3=SimpleNamespace(user=SimpleNamespace(get=self.lookup))
            ),
        )

"""Weixin's public stream checkpoints accepted batches and preserves provider errors."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from functools import partial
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryPartialError,
)
from perdura.abi.plugin.gateway import IMSendRequest, IngressQueuesConfig
from perdura.plugins.builtin.weixin import adapter as weixin_module
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    EP_SEND_MESSAGE,
    WeixinAdapter,
    verify_weixin_connectivity,
)
from perdura.plugins.gateway.common.attachments import IngressMediaBudget
from perdura.primitive.backoff import SourceBackoff
from returns.result import Failure

pytestmark = pytest.mark.contract_family("runtime.gateway")


def _message(identity: str = "message-1") -> dict[str, object]:
    return {
        "message_id": identity,
        "from_user_id": "user-1",
        "to_user_id": "bot",
        "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
    }


class _Origin:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self.messages = messages
        self.cursors: list[str] = []
        self.next_poll = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(EP_GET_UPDATES):
            body = json.loads(request.content)
            self.cursors.append(body["get_updates_buf"])
            if len(self.cursors) == 1:
                return httpx.Response(
                    200,
                    json={
                        "ret": 0,
                        "get_updates_buf": "next-cursor",
                        "msgs": self.messages,
                    },
                )
            self.next_poll.set()
            await asyncio.Event().wait()
        raise AssertionError(f"unexpected provider request: {request.url}")


def _adapter(origin: _Origin, directory: Path) -> WeixinAdapter:
    return WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(directory),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(origin.handle)),
    )


@pytest.mark.anyio
async def test_weixin_checkpoints_only_after_every_event_is_accepted(
    tmp_path: Path,
) -> None:
    checkpoint = tmp_path / "getupdates_buf.txt"
    checkpoint.write_text("accepted-cursor", encoding="utf-8")
    origin = _Origin([_message("first"), _message("second")])
    adapter = _adapter(origin, tmp_path)
    await adapter.connect()
    stream = adapter.events()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
            assert checkpoint.read_text(encoding="utf-8") == "accepted-cursor"
            await adapter.acknowledge(first)
            second = await anext(stream)
            assert checkpoint.read_text(encoding="utf-8") == "accepted-cursor"
            await adapter.acknowledge(second)
            await origin.next_poll.wait()
        assert origin.cursors == ["accepted-cursor", "next-cursor"]
        assert checkpoint.read_text(encoding="utf-8") == "next-cursor"
    finally:
        await stream.aclose()
        await adapter.disconnect()


@pytest.mark.anyio
async def test_weixin_disconnect_preserves_unaccepted_batch_for_restart(
    tmp_path: Path,
) -> None:
    checkpoint = tmp_path / "getupdates_buf.txt"
    checkpoint.write_text("accepted-cursor", encoding="utf-8")
    for _ in range(2):
        origin = _Origin([_message()])
        adapter = _adapter(origin, tmp_path)
        await adapter.connect()
        stream = adapter.events()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                event = await anext(stream)
            assert event.message_id == "message-1"
        finally:
            await stream.aclose()
            await adapter.disconnect()
        assert checkpoint.read_text(encoding="utf-8") == "accepted-cursor"
        assert origin.cursors[0] == "accepted-cursor"


@pytest.mark.anyio
async def test_weixin_connectivity_rejects_http_success_with_session_error() -> None:
    egress = configured_transport_egress(
        httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"ret": -14, "errmsg": "expired"})
        )
    )
    result = await verify_weixin_connectivity(
        egress=egress, account_id="bot", token="token"
    )
    assert isinstance(result, Failure)


@pytest.mark.anyio
async def test_weixin_send_rejects_http_success_with_business_error(
    tmp_path: Path,
) -> None:
    origin = _Origin([])

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(EP_SEND_MESSAGE):
            return httpx.Response(200, json={"ret": -14, "errmsg": "expired"})
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    try:
        with pytest.raises(ProviderDeliveryError, match="-14") as raised:
            await adapter.send(IMSendRequest(chat_id="user-1", text="hello"))
        assert raised.value.failure.category is DeliveryErrorCategory.AUTHENTICATION
        assert raised.value.failure.possibly_delivered is False
    finally:
        await adapter.disconnect()


@pytest.mark.anyio
async def test_weixin_partial_send_preserves_uncertain_whole_delivery(
    tmp_path: Path,
) -> None:
    origin = _Origin([])
    sent = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        if request.url.path.endswith(EP_SEND_MESSAGE):
            sent += 1
            if sent == 1:
                return httpx.Response(200, json={})
            raise httpx.ConnectError("second part refused", request=request)
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    try:
        with pytest.raises(ProviderDeliveryPartialError) as raised:
            await adapter.send(IMSendRequest(chat_id="user-1", text="word " * 1000))
        assert isinstance(raised.value.cause, httpx.ConnectError)
        assert sent == 2
    finally:
        await adapter.disconnect()


@pytest.mark.anyio
async def test_weixin_failed_media_preserves_batch_and_later_message_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weixin_module, "SOURCE_RETRY_BACKOFF", SourceBackoff(0, 0))
    media_message = {
        **_message("media"),
        "item_list": [
            {
                "type": 4,
                "file_item": {
                    "file_name": "report.txt",
                    "media": {"full_url": "https://media.example/report"},
                },
            }
        ],
    }
    origin = _Origin([media_message, _message("later")])
    media_attempts = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal media_attempts
        if request.url.host == "media.example":
            media_attempts += 1
            return (
                httpx.Response(503)
                if media_attempts == 1
                else httpx.Response(200, content=b"report")
            )
        if len(origin.cursors) == 1:
            origin.cursors.append(json.loads(request.content)["get_updates_buf"])
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "get_updates_buf": "next-cursor",
                    "msgs": origin.messages,
                },
            )
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
            assert first.message_id == "media"
            assert first.attachments[0].content == b"report"
            assert origin.cursors == ["", ""]
            await adapter.acknowledge(first)
            second = await anext(stream)
            assert second.message_id == "later"
            await adapter.acknowledge(second)
            await origin.next_poll.wait()
    finally:
        await stream.aclose()
        await adapter.disconnect()


@pytest.mark.anyio
async def test_weixin_decryption_leaves_event_loop_available_and_is_joined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = b"0123456789abcdef"
    # AES-128-ECB with PKCS#7 padding, as specified by the media protocol.
    ciphertext = bytes.fromhex("f96535ccae1c8718849c9ea232818b84")
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    observed_release: list[bool] = []
    run_sync = weixin_module.run_sync

    async def gated_decrypt(function, *args, **kwargs):
        def decrypt():
            entered.set()
            observed_release.append(release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS))
            try:
                return function(*args)
            finally:
                exited.set()

        return await run_sync(decrypt, **kwargs)

    monkeypatch.setattr(weixin_module, "run_sync", gated_decrypt)
    media = {
        "full_url": "https://media.example/report",
        "aes_key": base64.b64encode(key).decode("ascii"),
    }
    origin = _Origin(
        [{**_message(), "item_list": [{"type": 4, "file_item": {"media": media}}]}]
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example":
            return httpx.Response(200, content=ciphertext)
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await anyio.to_thread.run_sync(entered.wait)
            disconnect = asyncio.create_task(adapter.disconnect())
            await anyio.lowlevel.checkpoint()
            assert not disconnect.done()
            release.set()
            await disconnect
            assert exited.is_set()
        assert observed_release == [True]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.anyio
async def test_weixin_poll_business_rejection_preserves_cursor_and_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weixin_module, "SOURCE_RETRY_BACKOFF", SourceBackoff(0, 0))
    origin = _Origin([])

    async def handle(request: httpx.Request) -> httpx.Response:
        if not origin.cursors:
            origin.cursors.append(json.loads(request.content)["get_updates_buf"])
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "errcode": -14,
                    "get_updates_buf": "rejected-cursor",
                    "msgs": [_message()],
                },
            )
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    stream = adapter.events()
    pending = asyncio.create_task(anext(stream))
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await origin.next_poll.wait()
        assert origin.cursors == ["", ""]
        assert not pending.done()
        assert list(tmp_path.iterdir()) == []
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await stream.aclose()
        await adapter.disconnect()


@pytest.mark.anyio
@pytest.mark.parametrize("sizes", [(9,), (5, 4), (1, 1, 1)])
async def test_weixin_oversize_media_is_refused_alone_and_the_next_message_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sizes: tuple[int, ...]
) -> None:
    """An attachment over the ingress budget is refused by itself, never retried.

    The event still arrives with every attachment that fit and names each one
    it refused, the cursor advances once it is accepted, and the message after
    it is delivered.
    """

    monkeypatch.setattr(weixin_module, "SOURCE_RETRY_BACKOFF", SourceBackoff(0, 0))
    monkeypatch.setattr(
        weixin_module,
        "IngressMediaBudget",
        partial(IngressMediaBudget, max_bytes=8, max_attachments=2),
    )
    origin = _Origin(
        [
            {
                **_message("media"),
                "item_list": [
                    {
                        "type": 4,
                        "file_item": {
                            "file_name": f"part-{index}.bin",
                            "media": {"full_url": f"https://media.example/{index}"},
                        },
                    }
                    for index in range(len(sizes))
                ],
            },
            _message("later"),
        ]
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example":
            return httpx.Response(200, content=b"x" * sizes[int(request.url.path[1:])])
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
            assert first.message_id == "media"
            assert first.refused_items
            assert len(first.attachments) + len(first.refused_items) == len(sizes)
            assert first.refused_items[-1].name == f"part-{len(sizes) - 1}.bin"
            await adapter.acknowledge(first)
            second = await anext(stream)
            assert second.message_id == "later"
            await adapter.acknowledge(second)
            await origin.next_poll.wait()
        assert origin.cursors == ["", "next-cursor"]
    finally:
        await stream.aclose()
        await adapter.disconnect()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("media", "content"),
    [
        # A key that is neither 16 raw bytes nor 32 hex characters.
        ({"aes_key": base64.b64encode(b"short").decode("ascii")}, b"x" * 16),
        # A valid key over bytes that are no AES block sequence.
        ({"aes_key": base64.b64encode(b"0123456789abcdef").decode("ascii")}, b"x" * 5),
    ],
)
async def test_weixin_undecryptable_media_is_refused_alone_and_the_next_message_arrives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    media: dict[str, str],
    content: bytes,
) -> None:
    """A media item that cannot be decrypted is refused by itself.

    The message still arrives naming the refused item, the cursor advances
    and the next message is delivered; the connection does not fail.
    """

    monkeypatch.setattr(weixin_module, "SOURCE_RETRY_BACKOFF", SourceBackoff(0, 0))
    origin = _Origin(
        [
            {
                **_message("media"),
                "item_list": [
                    {"type": 1, "text_item": {"text": "see attached"}},
                    {
                        "type": 2,
                        "image_item": {
                            "media": {
                                "full_url": "https://media.example/image",
                                **media,
                            }
                        },
                    },
                ],
            },
            _message("later"),
        ]
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example":
            return httpx.Response(200, content=content)
        return await origin.handle(request)

    adapter = WeixinAdapter(
        account_id="bot",
        token="token",
        auth_dir=str(tmp_path),
        queue_config=IngressQueuesConfig().weixin,
        egress=configured_transport_egress(httpx.MockTransport(handle)),
    )
    await adapter.connect()
    stream = adapter.events()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            first = await anext(stream)
            assert first.message_id == "media"
            assert first.attachments == ()
            assert [item.name for item in first.refused_items] == ["image.jpg"]
            assert first.text
            await adapter.acknowledge(first)
            second = await anext(stream)
            assert second.message_id == "later"
            await adapter.acknowledge(second)
            await origin.next_poll.wait()
        assert origin.cursors == ["", "next-cursor"]
    finally:
        await stream.aclose()
        await adapter.disconnect()

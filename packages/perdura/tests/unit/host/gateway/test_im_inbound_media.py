"""Inbound multimodal (image/file) behaviour for the IM adapters.

Locks Phase C: image/file messages are no longer dropped — they are downloaded
and surfaced as MessageAttachment on the IMEvent.
"""

from __future__ import annotations

import asyncio
import base64
from unittest.mock import patch

import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
)
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    ITEM_FILE,
    ITEM_IMAGE,
    WeixinAdapter,
)
from perdura.plugins.gateway.common.attachments import frame_inbound_attachment

from packages.perdura.tests.unit.host.gateway.test_feishu_inbound_message import (
    receive_feishu_event,
)

P2ImMessageReceiveV1 = _feishu_attr("api.im.v1.P2ImMessageReceiveV1")


async def _telegram_event(update: dict[str, object], *, refuse_file: bool = False):
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        if request.url.path.startswith("/file/"):
            return httpx.Response(200, content=b"image-bytes")
        if method == "getMe":
            result = {"id": 1, "username": "bot"}
        elif method == "getUpdates":
            result = [update]
        elif refuse_file:
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: file is too big",
                },
            )
        else:
            result = {"file_path": "photos/" + request.url.params["file_id"] + ".jpg"}
        return httpx.Response(200, json={"ok": True, "result": result})

    adapter = TelegramAdapter(egress=host_configured_egress, token="t")
    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        lambda *args, **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ),
    ):
        await adapter.connect()
        stream = adapter.events()
        try:
            event = await asyncio.wait_for(
                anext(stream), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            await adapter.acknowledge(event)
            return event, requests
        finally:
            await stream.aclose()
            await adapter.disconnect()


async def _weixin_event(payload: dict[str, object], ciphertext: bytes):
    delivered = False

    async def api(request: httpx.Request) -> httpx.Response:
        nonlocal delivered
        if request.url.path.endswith(EP_GET_UPDATES):
            if delivered:
                await asyncio.Event().wait()
            delivered = True
            return httpx.Response(
                200, json={"msgs": [{"message_id": "media-1", **payload}]}
            )
        return httpx.Response(200, json={})

    def client(_egress, url, **kwargs):
        handler = (
            (lambda request: httpx.Response(200, content=ciphertext))
            if "cdn.weixin" in url
            else api
        )
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    adapter = WeixinAdapter(
        egress=host_configured_egress,
        account_id="bot",
        token="tok",
        base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c",
        queue_config=IngressQueuesConfig().weixin,
    )
    with (
        patch(
            "perdura.plugins.gateway.common.tencent_text.host_configured_client", client
        ),
        patch("perdura.plugins.builtin.weixin.adapter.host_configured_client", client),
    ):
        await adapter.connect()
        stream = adapter.events()
        try:
            event = await asyncio.wait_for(
                anext(stream), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            await adapter.acknowledge(event)
            return event
        finally:
            await stream.aclose()
            await adapter.disconnect()


# ── shared volatile framing helper ──────────────────────────────────────────


def test_frame_inbound_attachment_keeps_bytes_volatile() -> None:
    attachment = frame_inbound_attachment(
        b"hello-bytes", name="pic.png", content_type="image/png"
    )
    assert attachment.content_type == "image/png"
    assert attachment.name == "pic.png"
    assert attachment.content == b"hello-bytes"


# ── telegram ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_telegram_media_refs_extracts_photo_and_document() -> None:
    event, requests = await _telegram_event(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": 9},
                "chat": {"id": 100},
                "photo": [{"file_id": "small"}, {"file_id": "large"}],
                "document": {
                    "file_id": "doc-1",
                    "file_name": "r.pdf",
                    "mime_type": "application/pdf",
                },
            },
        }
    )
    assert [
        request.url.params["file_id"]
        for request in requests
        if request.url.path.endswith("getFile")
    ] == ["large", "doc-1"]
    assert [attachment.content_type for attachment in event.attachments] == [
        "image/jpeg",
        "application/pdf",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ignored", [{"voice": {"file_id": "v"}}, {"sticker": {"file_id": "s"}}]
)
async def test_telegram_media_refs_ignores_voice_and_sticker(ignored) -> None:
    event, requests = await _telegram_event(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": 9},
                "chat": {"id": 100},
                "text": "sentinel",
                **ignored,
            },
        }
    )
    assert event.text == "sentinel"
    assert event.attachments == ()
    assert not any(request.url.path.endswith("getFile") for request in requests)


@pytest.mark.asyncio
async def test_telegram_photo_message_yields_image_attachment() -> None:
    event, _ = await _telegram_event(
        {
            "update_id": 1,
            "message": {
                "message_id": 5,
                "from": {"id": 9, "first_name": "Bob"},
                "chat": {"id": 100},
                "photo": [{"file_id": "large"}],
            },
        }
    )
    assert event.text == ""
    assert len(event.attachments) == 1
    assert event.attachments[0].content_type == "image/jpeg"
    assert event.chat_id == "100"


# ── feishu ───────────────────────────────────────────────────────────────────


def _feishu_media_data(message_type: str, content: str) -> P2ImMessageReceiveV1:
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "message": {
                    "message_id": "m-" + message_type,
                    "message_type": message_type,
                    "content": content,
                    "chat_id": "chat-1",
                    "chat_type": "p2p",
                },
                "sender": {"sender_id": {"open_id": "open-1", "user_id": "user-1"}},
            },
        }
    )


@pytest.mark.asyncio
async def test_feishu_parse_media_image_and_file() -> None:
    requests = []
    image = await receive_feishu_event(
        _feishu_media_data("image", '{"image_key": "img-key"}'),
        resource_requests=requests,
    )
    assert requests[-1].url.path.endswith("/resources/img-key")
    assert requests[-1].url.params["type"] == "image"
    assert image.sender_id == "user-1"
    file = await receive_feishu_event(
        _feishu_media_data("file", '{"file_key": "file-key", "file_name": "r.pdf"}'),
        resource_requests=requests,
    )
    assert requests[-1].url.path.endswith("/resources/file-key")
    assert file.attachments[0].name == "r.pdf"


@pytest.mark.asyncio
async def test_feishu_parse_media_returns_none_for_text() -> None:
    requests = []
    event = await receive_feishu_event(
        _feishu_media_data("text", '{"text": "hi"}'), resource_requests=requests
    )
    assert event.text == "hi"
    assert event.attachments == ()
    assert requests == []


# ── weixin ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_weixin_inbound_image_downloads_and_decrypts() -> None:
    aes_key = b"0123456789abcdef"
    ciphertext = bytes.fromhex("82d055bb16c03ee737f9193df43c4359")
    aes_key_b64 = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")

    payload = {
        "from_user_id": "user-1",
        "to_user_id": "bot",
        "msg_type": 1,
        "item_list": [
            {
                "type": ITEM_IMAGE,
                "image_item": {
                    "media": {
                        "encrypt_query_param": "enc-param",
                        "aes_key": aes_key_b64,
                    }
                },
            }
        ],
    }
    event = await _weixin_event(payload, ciphertext)
    assert event is not None
    assert len(event.attachments) == 1
    assert event.attachments[0].content_type == "image/jpeg"
    assert event.attachments[0].content == b"weixin-image"


@pytest.mark.asyncio
async def test_weixin_inbound_file_uses_file_name() -> None:
    aes_key = b"abcdef0123456789"
    ciphertext = bytes.fromhex("6b17d63c27f1a21d3e8063fc1f532fa6")
    aes_key_b64 = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")

    payload = {
        "from_user_id": "user-1",
        "msg_type": 1,
        "item_list": [
            {
                "type": ITEM_FILE,
                "file_item": {
                    "media": {
                        "encrypt_query_param": "enc",
                        "aes_key": aes_key_b64,
                    },
                    "file_name": "report.pdf",
                },
            }
        ],
    }
    event = await _weixin_event(payload, ciphertext)
    assert event is not None
    assert event.attachments[0].name == "report.pdf"


@pytest.mark.asyncio
async def test_weixin_media_without_a_download_location_is_refused_alone() -> None:
    """A media item naming no download location keeps its message, refused alone."""

    payload = {
        "from_user_id": "user-1",
        "msg_type": 1,
        "item_list": [
            {"type": 1, "text_item": {"text": "see attached"}},
            {"type": ITEM_FILE, "file_item": {"media": {}, "file_name": "report.pdf"}},
        ],
    }
    event = await _weixin_event(payload, b"unused")
    assert event is not None
    assert event.text
    assert event.attachments == ()
    assert [item.name for item in event.refused_items] == ["report.pdf"]


@pytest.mark.asyncio
async def test_telegram_file_the_provider_will_not_serve_is_refused_alone() -> None:
    """A getFile rejection (a file over the Bot API download bound) refuses that file."""

    update = {
        "update_id": 1,
        "message": {
            "message_id": 5,
            "from": {"id": 9, "first_name": "Bob"},
            "chat": {"id": 100},
            "document": {"file_id": "big", "file_name": "video.mp4"},
        },
    }
    event, _ = await _telegram_event(update, refuse_file=True)
    assert event is not None
    assert event.attachments == ()
    assert [item.name for item in event.refused_items] == ["video.mp4"]

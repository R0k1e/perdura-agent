"""Outbound attachment behaviour for feishu and weixin adapters.

These lock the contract-truth fix: a provider that declares
``supported_media`` must actually dispatch those attachments through
its platform API instead of raising NotImplementedError.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.delivery import ProviderDeliveryPartialError
from perdura.abi.plugin.gateway import (
    IMSendRequest,
    IMSendStatus,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.resource import MediaType
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    EP_GET_UPLOAD_URL,
    EP_SEND_MESSAGE,
    ITEM_FILE,
    ITEM_IMAGE,
    MEDIA_TYPE_FILE,
    MEDIA_TYPE_IMAGE,
    WeixinAdapter,
)
from perdura.primitive.identities import ResourceId


def _attachment(
    _tmp_path: Path, name: str, content_type: str
) -> ResolvedMessageAttachment:
    return ResolvedMessageAttachment(
        resource_id=ResourceId(f"resource-{name}"),
        name=name,
        content_type=MediaType(content_type),
        content=b"payload-bytes",
    )


# ── Feishu ───────────────────────────────────────────────────────────────────


class _LarkResponse:
    def __init__(self, **data: object) -> None:
        self._data = SimpleNamespace(**data)
        self.code = 0
        self.msg = "ok"

    def success(self) -> bool:
        return True

    @property
    def data(self) -> SimpleNamespace:
        return self._data


@asynccontextmanager
async def _make_feishu():
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
    )
    client = MagicMock()
    client.im.v1.message.create = MagicMock(
        return_value=_LarkResponse(message_id="m-1")
    )
    client.im.v1.image.create = MagicMock(
        return_value=_LarkResponse(image_key="img-key")
    )
    client.im.v1.file.create = MagicMock(
        return_value=_LarkResponse(file_key="file-key")
    )
    client.config.domain = "https://open.feishu.cn"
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
        builder = MagicMock()
        builder.app_id.return_value = builder
        builder.app_secret.return_value = builder
        builder.log_level.return_value = builder
        builder.timeout.return_value = builder
        builder.build.return_value = client
        patch.setattr("lark_oapi.Client.builder", lambda: builder)
        await adapter.connect()
        try:
            yield adapter, client
        finally:
            transport.close()
            await adapter.disconnect()


@pytest.mark.asyncio
async def test_feishu_image_attachment_uploads_image_then_sends(
    tmp_path: Path,
) -> None:
    async with _make_feishu() as (adapter, client):
        result = await adapter.send(
            IMSendRequest(
                chat_id="c-1",
                text="caption",
                attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
            )
        )
        assert client.im.v1.image.create.call_count == 1
        assert client.im.v1.file.create.call_count == 0
        # one text message + one image message
        assert client.im.v1.message.create.call_count == 2
        assert result.status is IMSendStatus.SENT
        assert result.message_ref.message_id == "m-1"


@pytest.mark.asyncio
async def test_feishu_file_attachment_uploads_file_then_sends(
    tmp_path: Path,
) -> None:
    async with _make_feishu() as (adapter, client):
        await adapter.send(
            IMSendRequest(
                chat_id="c-1",
                text="",
                attachments=(_attachment(tmp_path, "report.pdf", "application/pdf"),),
            )
        )
        assert client.im.v1.file.create.call_count == 1
        assert client.im.v1.image.create.call_count == 0
        # no leading text → only the file message
        assert client.im.v1.message.create.call_count == 1


@pytest.mark.asyncio
async def test_a_failed_feishu_upload_is_named_beside_what_arrives(
    tmp_path: Path,
) -> None:
    async with _make_feishu() as (adapter, client):
        client.im.v1.image.create.side_effect = OSError("upload refused")

        with pytest.raises(ProviderDeliveryPartialError) as raised:
            await adapter.send(
                IMSendRequest(
                    chat_id="c-1",
                    text="caption",
                    attachments=(
                        _attachment(tmp_path, "pic.png", "image/png"),
                        _attachment(tmp_path, "report.pdf", "application/pdf"),
                    ),
                )
            )

        assert isinstance(raised.value.cause, OSError)
        text, file = (
            call.args[0].request_body
            for call in client.im.v1.message.create.call_args_list
        )
        assert "caption" in text.content
        assert "pic.png" in text.content
        assert file.msg_type == "file"


@pytest.mark.asyncio
async def test_a_feishu_file_that_fails_after_its_text_states_a_partial_send(
    tmp_path: Path,
) -> None:
    async with _make_feishu() as (adapter, client):
        client.im.v1.message.create.side_effect = [
            _LarkResponse(message_id="m-1"),
            OSError("connection lost"),
        ]

        with pytest.raises(ProviderDeliveryPartialError) as raised:
            await adapter.send(
                IMSendRequest(
                    chat_id="c-1",
                    text="caption",
                    attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
                )
            )

        assert isinstance(raised.value.cause, OSError)


@pytest.mark.asyncio
async def test_feishu_events_end_when_the_connection_stops() -> None:
    async with _make_feishu() as (adapter, _client):
        waiting = asyncio.create_task(anext(adapter.events(), None))
        await asyncio.sleep(0)
        # The SDK thread of this transport ends when the block does.
        stopping = asyncio.create_task(adapter.disconnect())
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await waiting is None
        assert not stopping.done()


# ── Weixin ───────────────────────────────────────────────────────────────────


_CDN_UPLOAD_URL = "https://novac2c.cdn.weixin.qq.com/c2c/upload"


def _cdn_accepts(request: httpx.Request) -> httpx.Response:
    del request
    return httpx.Response(200, headers={"x-encrypted-param": "enc-param"})


@asynccontextmanager
async def _make_weixin(
    cdn: Callable[[httpx.Request], httpx.Response] = _cdn_accepts,
):
    """A Weixin adapter whose two configured endpoints each answer separately.

    The iLink API and the media CDN are distinct endpoints, so each has its own
    egress client; the test can therefore see which endpoint carried what.
    """

    adapter = WeixinAdapter(
        egress=host_configured_egress,
        account_id="bot-acct",
        token="tok",
        base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c",
    )
    api_requests: list[httpx.Request] = []
    cdn_requests: list[httpx.Request] = []

    async def _api(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(EP_GET_UPDATES):
            await asyncio.Event().wait()
        api_requests.append(request)
        if request.url.path.endswith(EP_GET_UPLOAD_URL):
            return httpx.Response(200, json={"upload_full_url": _CDN_UPLOAD_URL})
        return httpx.Response(200, json={})

    def _cdn(request: httpx.Request) -> httpx.Response:
        cdn_requests.append(request)
        return cdn(request)

    def client(_egress, url, **kwargs):
        handler = _cdn if "cdn.weixin" in url else _api
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "perdura.plugins.builtin.weixin.adapter.host_configured_client", client
        )
        await adapter.connect()
        try:
            yield adapter, api_requests, cdn_requests
        finally:
            await adapter.disconnect()


def _bodies(requests: list[httpx.Request], endpoint: str) -> list[dict[str, object]]:
    return [
        json.loads(request.content.decode("utf-8"))
        for request in requests
        if request.url.path.endswith(endpoint)
    ]


@pytest.mark.asyncio
async def test_weixin_image_attachment_uploads_and_sends_image_item(
    tmp_path: Path,
) -> None:
    async with _make_weixin() as (adapter, api_requests, cdn_requests):
        await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="",
                attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
            )
        )
        sent_messages = _bodies(api_requests, EP_SEND_MESSAGE)
        assert len(cdn_requests) == 1
        assert len(sent_messages) == 1
        item = sent_messages[0]["msg"]["item_list"][0]
        assert item["type"] == ITEM_IMAGE
        assert "image_item" in item
        assert item["image_item"]["media"]["encrypt_query_param"] == "enc-param"


@pytest.mark.asyncio
async def test_weixin_text_send_names_the_message_it_gave_the_provider() -> None:
    """The delivery port acknowledges only a send that names its message."""

    async with _make_weixin() as (adapter, api_requests, _cdn_requests):
        result = await adapter.send(IMSendRequest(chat_id="chat-1", text="hello"))

        sent_messages = _bodies(api_requests, EP_SEND_MESSAGE)
        assert result.status is IMSendStatus.SENT
        assert result.message_ref.message_id == sent_messages[-1]["msg"]["client_id"]
        assert result.message_ref.message_id


@pytest.mark.asyncio
async def test_weixin_attachment_send_names_the_message_it_gave_the_provider(
    tmp_path: Path,
) -> None:
    async with _make_weixin() as (adapter, api_requests, _cdn_requests):
        result = await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="see attached",
                attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
            )
        )

        sent_messages = _bodies(api_requests, EP_SEND_MESSAGE)
        assert len(sent_messages) == 2
        assert result.message_ref.message_id == sent_messages[-1]["msg"]["client_id"]
        assert result.message_ref.message_id


@pytest.mark.asyncio
async def test_weixin_file_attachment_uploads_and_sends_file_item(
    tmp_path: Path,
) -> None:
    async with _make_weixin() as (adapter, api_requests, cdn_requests):
        await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="hello",
                attachments=(_attachment(tmp_path, "report.pdf", "application/pdf"),),
            )
        )
        sent_messages = _bodies(api_requests, EP_SEND_MESSAGE)
        assert len(cdn_requests) == 1
        # leading text message + file message
        assert len(sent_messages) == 2
        file_message = sent_messages[-1]
        item = file_message["msg"]["item_list"][0]
        assert item["type"] == ITEM_FILE
        assert item["file_item"]["file_name"] == "report.pdf"


@pytest.mark.asyncio
async def test_weixin_image_requests_image_media_type(tmp_path: Path) -> None:
    async with _make_weixin() as (adapter, api_requests, _cdn_requests):
        await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="",
                attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
            )
        )
        upload_requests = _bodies(api_requests, EP_GET_UPLOAD_URL)
        assert len(upload_requests) == 1
        assert upload_requests[0]["media_type"] == MEDIA_TYPE_IMAGE


@pytest.mark.asyncio
async def test_weixin_file_requests_file_media_type(tmp_path: Path) -> None:
    async with _make_weixin() as (adapter, api_requests, _cdn_requests):
        await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="",
                attachments=(
                    _attachment(tmp_path, "doc.bin", "application/octet-stream"),
                ),
            )
        )
        upload_requests = _bodies(api_requests, EP_GET_UPLOAD_URL)
        assert upload_requests[0]["media_type"] == MEDIA_TYPE_FILE


@pytest.mark.asyncio
async def test_weixin_sends_an_svg_as_a_file(tmp_path: Path) -> None:
    """WeChat renders raster images only, so a vector QR travels as a file."""

    async with _make_weixin() as (adapter, api_requests, _cdn_requests):
        await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="",
                attachments=(_attachment(tmp_path, "qr.svg", "image/svg+xml"),),
            )
        )
        upload_requests = _bodies(api_requests, EP_GET_UPLOAD_URL)
        sent_messages = _bodies(api_requests, EP_SEND_MESSAGE)
        assert upload_requests[0]["media_type"] == MEDIA_TYPE_FILE
        item = sent_messages[-1]["msg"]["item_list"][0]
        assert (item["type"], item["file_item"]["file_name"]) == (ITEM_FILE, "qr.svg")


def _cdn_failing(times: int) -> Callable[[httpx.Request], httpx.Response]:
    remaining = [times]

    def answer(request: httpx.Request) -> httpx.Response:
        if remaining[0] > 0:
            remaining[0] -= 1
            return httpx.Response(500, headers={"x-error-message": "cdn busy"})
        return _cdn_accepts(request)

    return answer


@pytest.mark.asyncio
async def test_weixin_retries_a_cdn_server_error(tmp_path: Path) -> None:
    async with _make_weixin(_cdn_failing(2)) as (adapter, api_requests, cdn_requests):
        result = await adapter.send(
            IMSendRequest(
                chat_id="chat-1",
                text="see attached",
                attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
            )
        )

        assert result.status is IMSendStatus.SENT
        assert len(cdn_requests) == 3
        assert len(_bodies(api_requests, EP_SEND_MESSAGE)) == 2


@pytest.mark.asyncio
async def test_a_failed_weixin_upload_sends_nothing_and_names_its_cause(
    tmp_path: Path,
) -> None:
    async with _make_weixin(_cdn_failing(100)) as (
        adapter,
        api_requests,
        _cdn_requests,
    ):
        with pytest.raises(Exception) as raised:
            await adapter.send(
                IMSendRequest(
                    chat_id="chat-1",
                    text="see attached",
                    attachments=(_attachment(tmp_path, "pic.png", "image/png"),),
                )
            )

        assert not isinstance(raised.value, ProviderDeliveryPartialError)
        assert _bodies(api_requests, EP_SEND_MESSAGE) == []
        stated = str(raised.value)
        assert "500" in stated
        assert "cdn busy" in stated
        assert "encrypted_query_param" not in stated

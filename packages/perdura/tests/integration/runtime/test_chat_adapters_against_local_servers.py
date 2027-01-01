"""End-to-end checks for Feishu, Telegram and Weixin against local loopback servers.

Each platform talks over loopback HTTP (127.0.0.1, ephemeral port) with dummy
credentials only, proving v0.1.4 behaviour stays intact across the refactored
adapters: arrival, order, files, replies, group-chat mention gating, retry,
setup feedback, and deferred Feishu SDK loading on a real Host.
"""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import lark_oapi as lark
import pytest
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from helpers.stored_ingress import open_ingress, routed
from helpers.subprocess_environment import subprocess_environment
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from perdura.abi.plugin.delivery import ProviderDeliveryPartialError
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMChatType,
    IMConnectivityLevel,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendStatus,
    ResolvedMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import MediaType
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageAddressing,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.plugins.builtin.feishu.adapter import (
    FeiShuAdapter,
    verify_feishu_connectivity,
)
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    verify_telegram_connectivity,
)
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    EP_GET_UPLOAD_URL,
    EP_SEND_MESSAGE,
    ITEM_IMAGE,
    ITEM_TEXT,
    WeixinAdapter,
    WeixinQRLoginClient,
    verify_weixin_connectivity,
)
from perdura.primitive.identities import ChannelId, ContextId, ResourceId
from returns.result import Success

_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@dataclass(frozen=True)
class _HttpReply:
    status: int = 200
    body: bytes = b"{}"
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)


def _json_reply(payload: object, *, status: int = 200) -> _HttpReply:
    return _HttpReply(status=status, body=json.dumps(payload).encode("utf-8"))


@contextmanager
def _loopback_http_server(
    responder: Callable[[str, str, dict[str, str], bytes], _HttpReply],
) -> Iterator[str]:
    """Run a local loopback HTTP server on an ephemeral port and stop it on exit."""

    class _Handler(BaseHTTPRequestHandler):
        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            headers = {key.lower(): value for key, value in self.headers.items()}
            reply = responder(self.command, self.path, headers, body)
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(reply.body)
            except BrokenPipeError:
                return

        def do_GET(self) -> None:
            self._dispatch()

        def do_POST(self) -> None:
            self._dispatch()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _LoopbackRedirectTransport(httpx.AsyncBaseTransport):
    """Forward every HTTP request over real loopback TCP to a local server."""

    def __init__(self, target_origin: str) -> None:
        parsed = urlparse(target_origin)
        self._scheme = parsed.scheme
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        redirected = httpx.Request(
            method=request.method,
            url=request.url.copy_with(
                scheme=self._scheme, host=self._host, port=self._port
            ),
            headers=request.headers,
            content=request.read(),
            extensions=request.extensions,
        )
        return await self._inner.handle_async_request(redirected)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _resolved_attachment(
    tmp_path: Path, name: str, media_type: MediaType, content: bytes
) -> ResolvedMessageAttachment:
    del tmp_path
    return ResolvedMessageAttachment(
        resource_id=ResourceId(f"res-{name}"),
        name=name,
        content_type=media_type,
        content=content,
    )


async def _ingress_addressing(
    tmp_path: Path,
    *,
    platform: str,
    chat_id: str,
    events: tuple[IMEvent, ...],
) -> list[MessageAddressing]:
    """Ingest real adapter events into a bound Context and return their addressing."""

    context_id = ContextId(f"ctx-{platform}")
    channel_id = ChannelId(f"ch-{platform}")
    owner = IMProfileOwner.context(context_id)
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, platform, "main"),
        owner=owner,
        platform=platform,
        connection_name="main",
    )
    identity = IMAccountPermissionIdentity(
        principal=f"{platform}-bot",
        service=f"https://{platform}.example.test",
    )
    endpoint = CommunicationEndpoint(
        endpoint_id=im_session_endpoint_id(platform, "main", chat_id),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection="main",
            name="main",
            session=chat_id,
            owner_context_id=context_id,
            profile_id=profile.profile_id,
            profile_owner=owner,
            setup_account=prepared_im_delivery_binding(
                owner=owner,
                platform=platform,
                name="main",
                identity=identity,
            ).account,
        ),
    )
    runtime = await open_ingress(
        tmp_path / f"ingress-{platform}",
        profile,
        {context_id: routed(context_id, channel_id, endpoint)},
    )
    try:
        service = CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        )
        addressing: list[MessageAddressing] = []
        for event in events:
            stamped = event.model_copy(update={"source_account_identity": identity})
            await service.ingest_provider_event(profile, stamped)
            posted = runtime.submitted[-1][1].data
            assert isinstance(posted, PostCommunicationMessage)
            addressing.append(posted.message.addressing)
        return addressing
    finally:
        await runtime.aclose()


def _recorded_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record what the running loop sleeps, without waiting for it.

    The worker's Host may run on a loop of its own, whose sleeps stay real.
    """

    waits: list[float] = []
    own = asyncio.get_running_loop()
    sleep = asyncio.sleep

    async def record(seconds: float) -> None:
        if asyncio.get_running_loop() is not own:
            await sleep(seconds)
            return
        waits.append(seconds)
        if len(waits) > 10:
            raise AssertionError(f"unexpected retry loop: {waits}")

    monkeypatch.setattr(asyncio, "sleep", record)
    return waits


@pytest.mark.anyio
async def test_telegram_v014_behaviours_against_local_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram: connecting, arrival, order, files, replies, group mentions and retry."""

    token = "123456:dummy-telegram-token"  # pragma: allowlist secret
    poll_offsets: list[str] = []
    sent_calls: list[tuple[str, bytes]] = []
    poll_attempt = 0

    updates = [
        # Unsupported sticker is skipped.
        {
            "update_id": 10,
            "message": {
                "message_id": 100,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": 500, "type": "private"},
                "sticker": {"file_id": "stk-1"},
            },
        },
        {
            "update_id": 11,
            "message": {
                "message_id": 101,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": 500, "type": "private"},
                "text": "first",
            },
        },
        {
            "update_id": 12,
            "message": {
                "message_id": 102,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": 500, "type": "private"},
                "text": "second reply",
                "reply_to_message": {"message_id": 101, "text": "first"},
            },
        },
        {
            "update_id": 13,
            "message": {
                "message_id": 103,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": 500, "type": "private"},
                "caption": "look at this",
                "photo": [{"file_id": "photo-ok", "file_size": len(_PNG_BYTES)}],
            },
        },
        {
            "update_id": 14,
            "message": {
                "message_id": 104,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": 500, "type": "private"},
                "caption": "with missing file",
                "document": {"file_id": "doc-404", "file_name": "missing.pdf"},
            },
        },
        {
            "update_id": 15,
            "message": {
                "message_id": 105,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": -900, "type": "group", "title": "Ops"},
                "text": "casual chatter",
            },
        },
        {
            "update_id": 16,
            "message": {
                "message_id": 106,
                "from": {"id": 7, "first_name": "Ada"},
                "chat": {"id": -900, "type": "group", "title": "Ops"},
                "text": "@local_tg_bot deploy now",
                "entities": [{"type": "mention", "offset": 0, "length": 13}],
            },
        },
    ]
    next_message_id = 200

    def respond(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> _HttpReply:
        del method, headers
        nonlocal poll_attempt, next_message_id
        parsed = urlparse(path)
        query = parse_qs(parsed.query)
        route = parsed.path
        if route == f"/bot{token}/getMe":
            return _json_reply(
                {"ok": True, "result": {"id": 42, "username": "local_tg_bot"}}
            )
        if route == f"/bot{token}/getUpdates":
            poll_offsets.append((query.get("offset") or ["0"])[0])
            poll_attempt += 1
            if poll_attempt == 1:
                return _json_reply(
                    {
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests",
                        "parameters": {"retry_after": 90},
                    },
                    status=429,
                )
            if poll_attempt == 2:
                return _json_reply(
                    {"ok": False, "error_code": 503, "description": "unavailable"},
                    status=503,
                )
            if poll_attempt == 3:
                return _json_reply({"ok": True, "result": updates})
            tg_next_poll.set()
            tg_release_poll.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return _json_reply({"ok": True, "result": []})
        if route == f"/bot{token}/getFile":
            file_id = (query.get("file_id") or [""])[0]
            if file_id == "photo-ok":
                return _json_reply(
                    {
                        "ok": True,
                        "result": {
                            "file_path": "photos/ok.png",
                            "file_size": len(_PNG_BYTES),
                        },
                    }
                )
            return _json_reply(
                {"ok": False, "error_code": 400, "description": "file too big"},
                status=400,
            )
        if route == f"/file/bot{token}/photos/ok.png":
            return _HttpReply(status=200, body=_PNG_BYTES, content_type="image/png")
        if route.startswith(f"/bot{token}/send"):
            sent_calls.append((route.rsplit("/", 1)[-1], body))
            next_message_id += 1
            return _json_reply({"ok": True, "result": {"message_id": next_message_id}})
        return _json_reply(
            {"ok": False, "description": f"unexpected {route}"}, status=404
        )

    waits = _recorded_waits(monkeypatch)
    tg_next_poll = threading.Event()
    tg_release_poll = threading.Event()

    with _loopback_http_server(respond) as origin:
        egress = configured_transport_egress(_LoopbackRedirectTransport(origin))
        proof = await verify_telegram_connectivity(egress=egress, token=token)
        assert isinstance(proof, Success)
        assert proof.unwrap().level is IMConnectivityLevel.CREDENTIAL_VALID
        assert "@local_tg_bot" in proof.unwrap().summary

        adapter = TelegramAdapter(token=token, egress=egress, connection_name="main")
        await adapter.connect()
        stream = adapter.events()
        received: list[IMEvent] = []
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for _ in range(6):
                    event = await anext(stream)
                    received.append(event)
                    await adapter.acknowledge(event)
            # Trigger the next poll briefly to observe offset advancing to 17.
            async with anyio.create_task_group() as group:
                group.start_soon(anext, stream)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await anyio.to_thread.run_sync(tg_next_poll.wait)
                group.cancel_scope.cancel()
            tg_release_poll.set()

            # Outbound: long text split, reply target, photo and document.
            reply_result = await adapter.send(
                IMSendRequest(
                    chat_id="500",
                    text="x" * 4100,
                    reply_to=IMMessageRef(
                        platform="telegram", chat_id="500", message_id="101"
                    ),
                )
            )
            assert reply_result.status is IMSendStatus.SENT
            media_result = await adapter.send(
                IMSendRequest(
                    chat_id="500",
                    text="files",
                    attachments=(
                        _resolved_attachment(
                            tmp_path, "shot.png", MediaType("image/png"), _PNG_BYTES
                        ),
                        _resolved_attachment(
                            tmp_path,
                            "notes.pdf",
                            MediaType("application/pdf"),
                            b"%PDF-1.4\n",
                        ),
                    ),
                )
            )
            assert media_result.status is IMSendStatus.SENT
        finally:
            tg_release_poll.set()
            await stream.aclose()
            await adapter.disconnect()

    # Retry waits respected rate-limit 90s once, then 2s backoff, all at offset 0.
    assert waits == [90, 2]
    assert poll_offsets[:3] == ["0", "0", "0"]
    assert poll_offsets[3] == "17"

    # Arrival, order, replies, inbound files and individual refusal.
    assert [event.message_id for event in received] == [
        "101",
        "102",
        "103",
        "104",
        "105",
        "106",
    ]
    assert received[0].text == "first"
    assert received[1].reply_to_message_id == "101"
    assert len(received[2].attachments) == 1
    assert received[2].attachments[0].content == _PNG_BYTES
    assert received[3].text == "with missing file"
    assert received[3].attachments == ()
    assert [item.name for item in received[3].refused_items] == ["missing.pdf"]

    # Group chats wake only when mentioned.
    assert received[4].chat_type is IMChatType.GROUP
    assert received[4].mentions_agent is False
    assert received[5].chat_type is IMChatType.GROUP
    assert received[5].mentions_agent is True
    addressing = await _ingress_addressing(
        tmp_path, platform="telegram", chat_id="-900", events=(received[4], received[5])
    )
    assert addressing == [MessageAddressing.AMBIENT, MessageAddressing.DIRECTED]

    # Outbound order and reply parameters.
    assert [name for name, _ in sent_calls] == [
        "sendMessage",
        "sendMessage",
        "sendPhoto",
        "sendDocument",
    ]
    first_send = json.loads(sent_calls[0][1].decode("utf-8"))
    assert first_send["reply_to_message_id"] == 101
    assert len(first_send["text"]) == 4096
    assert len(json.loads(sent_calls[1][1].decode("utf-8"))["text"]) == 4


@pytest.mark.anyio
async def test_weixin_v014_behaviours_against_local_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Weixin: QR connect, order, encrypted files, refusal, reply context and retry."""

    aes_key = b"0123456789abcdef"
    good_cipher = bytes.fromhex("82d055bb16c03ee737f9193df43c4359")
    key_b64 = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")

    qr_polls = 0
    update_polls = 0
    seen_cursors: list[str] = []
    cdn_upload_attempts = 0
    sent_payloads: list[dict[str, object]] = []
    next_poll_arrived = threading.Event()
    wx_release_poll = threading.Event()
    origin_holder: list[str] = []

    def respond(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> _HttpReply:
        del headers
        nonlocal qr_polls, update_polls, cdn_upload_attempts
        parsed = urlparse(path)
        query = parse_qs(parsed.query)
        route = parsed.path
        if method == "POST" and route == "/ilink/bot/get_bot_qrcode":
            return _json_reply(
                {
                    "qrcode": "qr-local-1",
                    "qrcode_img_content": "https://weixin.example.test/qr/1",
                }
            )
        if method == "GET" and route == "/ilink/bot/get_qrcode_status":
            qr_polls += 1
            if qr_polls == 1:
                return _json_reply({"status": "wait"})
            return _json_reply(
                {
                    "status": "confirmed",
                    "bot_token": "dummy-wx-token",
                    "ilink_bot_id": "dummy-wx-bot",
                    "ilink_user_id": "dummy-wx-user",
                    "baseurl": origin_holder[0],
                }
            )
        if method == "POST" and route == f"/{EP_GET_UPDATES}":
            request_body = json.loads(body.decode("utf-8"))
            cursor = str(request_body.get("get_updates_buf") or "")
            seen_cursors.append(cursor)
            update_polls += 1
            # First call is verify_weixin_connectivity.
            if update_polls == 1:
                return _json_reply({"ret": 0, "msgs": []})
            # Second call simulates transient outage -> retry with same cursor.
            if update_polls == 2:
                return _HttpReply(status=503, body=b"upstream busy")
            if update_polls == 3:
                return _json_reply(
                    {
                        "ret": 0,
                        "get_updates_buf": "cursor-after-batch",
                        "msgs": [
                            # Bot's own message type (2) is skipped.
                            {
                                "message_id": "w0",
                                "message_type": 2,
                                "from_user_id": "dummy-wx-bot",
                                "item_list": [
                                    {"type": ITEM_TEXT, "text_item": {"text": "echo"}}
                                ],
                            },
                            {
                                "message_id": "w1",
                                "message_type": 1,
                                "from_user_id": "wx-user-1",
                                "context_token": "ctx-old",
                                "item_list": [
                                    {"type": ITEM_TEXT, "text_item": {"text": "first"}}
                                ],
                            },
                            {
                                "message_id": "w2",
                                "message_type": 1,
                                "from_user_id": "wx-user-1",
                                "context_token": "ctx-mid",
                                "item_list": [
                                    {
                                        "type": ITEM_IMAGE,
                                        "image_item": {
                                            "media": {
                                                "encrypt_query_param": "good-img",
                                                "aes_key": key_b64,
                                            }
                                        },
                                    }
                                ],
                            },
                            {
                                "message_id": "w3",
                                "message_type": 1,
                                "from_user_id": "wx-user-1",
                                "item_list": [
                                    {
                                        "type": ITEM_TEXT,
                                        "text_item": {"text": "still here"},
                                    },
                                    {
                                        "type": ITEM_IMAGE,
                                        "image_item": {
                                            "media": {
                                                "encrypt_query_param": "bad-img",
                                                "aes_key": key_b64,
                                            }
                                        },
                                    },
                                ],
                            },
                            {
                                "message_id": "w4",
                                "message_type": 1,
                                "from_user_id": "wx-user-1",
                                "context_token": "ctx-latest",
                                "item_list": [
                                    {"type": ITEM_TEXT, "text_item": {"text": "last"}}
                                ],
                            },
                        ],
                    }
                )
            next_poll_arrived.set()
            wx_release_poll.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return _json_reply({"ret": 0, "msgs": []})
        if method == "GET" and route == "/cdn/download":
            param = (query.get("encrypted_query_param") or [""])[0]
            if param == "good-img":
                return _HttpReply(
                    status=200,
                    body=good_cipher,
                    content_type="application/octet-stream",
                )
            return _HttpReply(
                status=200,
                body=b"not-valid-aes-block",
                content_type="application/octet-stream",
            )
        if method == "POST" and route == f"/{EP_GET_UPLOAD_URL}":
            return _json_reply(
                {"ret": 0, "upload_full_url": f"{origin_holder[0]}/cdn/upload?k=1"}
            )
        if method == "POST" and route == "/cdn/upload":
            cdn_upload_attempts += 1
            if cdn_upload_attempts == 1:
                return _HttpReply(
                    status=502,
                    body=b"bad gateway",
                    headers={"x-error-message": "transient cdn error"},
                )
            return _HttpReply(
                status=200,
                body=b"",
                headers={"x-encrypted-param": "uploaded-enc-1"},
            )
        if method == "POST" and route == f"/{EP_SEND_MESSAGE}":
            sent_payloads.append(json.loads(body.decode("utf-8")))
            return _json_reply({"ret": 0})
        return _json_reply({"ret": -1, "errmsg": f"unexpected {route}"}, status=404)

    waits = _recorded_waits(monkeypatch)

    with _loopback_http_server(respond) as origin:
        origin_holder.append(origin)
        auth_dir = tmp_path / "wx-auth"
        egress = configured_transport_egress(httpx.AsyncHTTPTransport())

        # What a person sees while connecting: QR URL + PNG artifact -> scanned -> confirmed.
        qr_client = WeixinQRLoginClient(
            state_dir=auth_dir, egress=egress, base_url=origin
        )
        challenge = await qr_client.start()
        assert challenge.scan_url == "https://weixin.example.test/qr/1"
        assert Path(challenge.qr_artifact).is_file()
        credentials = await qr_client.wait_confirmed(
            challenge,
            timeout_seconds=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        )
        assert credentials is not None
        assert credentials.account_id == "dummy-wx-bot"
        assert credentials.user_id == "dummy-wx-user"
        waits.clear()

        proof = await verify_weixin_connectivity(
            egress=egress,
            account_id=credentials.account_id,
            token=credentials.token,
            base_url=origin,
        )
        assert isinstance(proof, Success)
        assert proof.unwrap().level is IMConnectivityLevel.CREDENTIAL_VALID

        adapter = WeixinAdapter(
            account_id=credentials.account_id,
            token=credentials.token,
            base_url=origin,
            cdn_base_url=f"{origin}/cdn",
            auth_dir=str(auth_dir),
            egress=egress,
        )
        await adapter.connect()
        stream = adapter.events()
        received: list[IMEvent] = []
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for _ in range(4):
                    event = await anext(stream)
                    received.append(event)
                    # Cursor must not persist before the whole batch is accepted.
                    assert not (auth_dir / "getupdates_buf.txt").exists()
                    await adapter.acknowledge(event)
                async with anyio.create_task_group() as group:
                    group.start_soon(anext, stream)
                    await anyio.to_thread.run_sync(next_poll_arrived.wait)
                    group.cancel_scope.cancel()
                wx_release_poll.set()

            # Outbound send carries latest reply context token and retries CDN 502.
            send_result = await adapter.send(
                IMSendRequest(
                    chat_id="wx-user-1",
                    text="reply with photo",
                    attachments=(
                        _resolved_attachment(
                            tmp_path, "pic.png", MediaType("image/png"), _PNG_BYTES
                        ),
                    ),
                )
            )
            assert send_result.status is IMSendStatus.SENT
        finally:
            wx_release_poll.set()
            await stream.aclose()
            await adapter.disconnect()

    assert waits == [1.0]
    assert seen_cursors[:4] == ["", "", "", "cursor-after-batch"]
    assert (auth_dir / "getupdates_buf.txt").read_text("utf-8") == "cursor-after-batch"
    assert [event.message_id for event in received] == ["w1", "w2", "w3", "w4"]
    assert received[1].attachments[0].content == b"weixin-image"
    assert received[2].text == "still here"
    assert received[2].attachments == ()
    assert len(received[2].refused_items) == 1
    assert cdn_upload_attempts == 2
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["msg"]["context_token"] == "ctx-latest"
    assert sent_payloads[1]["msg"]["context_token"] == "ctx-latest"


@pytest.mark.anyio
async def test_feishu_v014_behaviours_against_local_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Feishu: connect feedback, order, files, replies, group mentions and partial send."""

    chat_list_scope_ok = True
    fail_image_upload = False
    sent_messages: list[dict[str, object]] = []
    sent_seq = 0

    def respond(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> _HttpReply:
        del headers
        nonlocal sent_seq
        parsed = urlparse(path)
        route = parsed.path
        if (
            method == "POST"
            and route == "/open-apis/auth/v3/tenant_access_token/internal"
        ):
            return _json_reply(
                {
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": "t-local",
                    "expire": 7200,
                }
            )
        if method == "GET" and route == "/open-apis/im/v1/chats":
            if chat_list_scope_ok:
                return _json_reply(
                    {"code": 0, "msg": "ok", "data": {"items": [{"chat_id": "oc_1"}]}}
                )
            return _json_reply({"code": 99991672, "msg": "no im:chat scope"})
        if method == "GET" and route.startswith("/open-apis/contact/v3/users/"):
            return _json_reply(
                {"code": 0, "msg": "ok", "data": {"user": {"name": "Alice"}}}
            )
        if method == "GET" and route == "/open-apis/im/v1/chats/oc_group":
            return _json_reply(
                {"code": 0, "msg": "ok", "data": {"name": "Deploy Squad"}}
            )
        if (
            method == "GET"
            and route == "/open-apis/im/v1/messages/om_img/resources/img_ok"
        ):
            return _HttpReply(status=200, body=_PNG_BYTES, content_type="image/png")
        if (
            method == "GET"
            and route == "/open-apis/im/v1/messages/om_bad/resources/file_404"
        ):
            return _HttpReply(status=404, body=b"not found", content_type="text/plain")
        if method == "POST" and route == "/open-apis/im/v1/images":
            if fail_image_upload:
                return _json_reply({"code": 234001, "msg": "image rejected"})
            return _json_reply({"code": 0, "msg": "ok", "data": {"image_key": "ik_1"}})
        if method == "POST" and route == "/open-apis/im/v1/files":
            return _json_reply({"code": 0, "msg": "ok", "data": {"file_key": "fk_1"}})
        if method == "POST" and route == "/open-apis/im/v1/messages":
            sent_seq += 1
            sent_messages.append(json.loads(body.decode("utf-8")))
            return _json_reply(
                {"code": 0, "msg": "ok", "data": {"message_id": f"om_sent_{sent_seq}"}}
            )
        return _json_reply({"code": 404, "msg": f"unexpected {route}"}, status=404)

    with _loopback_http_server(respond) as origin:
        real_builder = lark.Client.builder
        monkeypatch.setattr(lark, "FEISHU_DOMAIN", origin)
        monkeypatch.setattr(
            lark.Client, "builder", lambda: real_builder().domain(origin)
        )

        # Connecting feedback: both SCOPE_VERIFIED and CREDENTIAL_VALID explain group scope.
        scoped = await verify_feishu_connectivity("cli_dummy", "dummy_secret")
        assert isinstance(scoped, Success)
        assert scoped.unwrap().level is IMConnectivityLevel.SCOPE_VERIFIED
        assert "1 chat(s)" in scoped.unwrap().summary
        assert "Group scope" in scoped.unwrap().summary

        chat_list_scope_ok = False
        unscoped = await verify_feishu_connectivity("cli_dummy", "dummy_secret")
        assert isinstance(unscoped, Success)
        assert unscoped.unwrap().level is IMConnectivityLevel.CREDENTIAL_VALID
        assert "Group scope" in unscoped.unwrap().summary

        # Drive live inbound websocket frames while all SDK HTTP calls hit the local server.
        transport = ScriptedFeishuTransport(monkeypatch)

        async def bot_identity(_config: object) -> SimpleNamespace:
            return SimpleNamespace(open_id="ou_bot_self", name="PerduraBot")

        transport.bot_identity = bot_identity
        # Keep the real lark.Client pointed at the local HTTP server and keep WS local.
        monkeypatch.setattr(
            lark.Client, "builder", lambda: real_builder().domain(origin)
        )
        monkeypatch.setattr(
            "perdura.plugins.builtin.feishu.adapter.load_websocket_client_module",
            lambda: transport.module,
        )
        monkeypatch.setattr(
            "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity",
            bot_identity,
        )
        monkeypatch.setattr(
            "perdura.plugins.builtin.feishu.adapter.host_configured_client",
            lambda _egress, _url: httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport()
            ),
        )

        adapter = FeiShuAdapter(
            egress=host_configured_egress,
            app_id="cli_dummy",
            app_secret="dummy_secret",  # pragma: allowlist secret
            connection_name="main",
        )
        await adapter.connect()
        stream = adapter.events()

        def _frame(message: dict[str, object]) -> bytes:
            return lark.JSON.marshal(
                P2ImMessageReceiveV1(
                    {
                        "schema": "2.0",
                        "header": {"event_type": "im.message.receive_v1"},
                        "event": {
                            "sender": {
                                "sender_id": {
                                    "open_id": "ou_alice",
                                    "user_id": "u_alice",
                                }
                            },
                            "message": message,
                        },
                    }
                )
            ).encode("utf-8")

        frames = [
            # Unsupported sticker is discarded.
            {
                "message_id": "om_skip",
                "chat_id": "oc_direct",
                "chat_type": "p2p",
                "message_type": "sticker",
                "create_time": "1700000000000",
                "content": json.dumps({"file_key": "stk"}),
            },
            {
                "message_id": "om_1",
                "chat_id": "oc_direct",
                "chat_type": "p2p",
                "message_type": "text",
                "create_time": "1700000000001",
                "content": json.dumps({"text": "fs-first"}),
            },
            {
                "message_id": "om_2",
                "chat_id": "oc_direct",
                "chat_type": "p2p",
                "message_type": "text",
                "create_time": "1700000000002",
                "parent_id": "om_1",
                "content": json.dumps({"text": "fs-reply"}),
            },
            {
                "message_id": "om_img",
                "chat_id": "oc_direct",
                "chat_type": "p2p",
                "message_type": "image",
                "create_time": "1700000000003",
                "content": json.dumps({"image_key": "img_ok"}),
            },
            {
                "message_id": "om_bad",
                "chat_id": "oc_direct",
                "chat_type": "p2p",
                "message_type": "file",
                "create_time": "1700000000004",
                "content": json.dumps(
                    {"file_key": "file_404", "file_name": "absent.pdf"}
                ),
            },
            {
                "message_id": "om_grp_quiet",
                "chat_id": "oc_group",
                "chat_type": "group",
                "message_type": "text",
                "create_time": "1700000000005",
                "content": json.dumps({"text": "hello team"}),
                "mentions": [],
            },
            {
                "message_id": "om_grp_ping",
                "chat_id": "oc_group",
                "chat_type": "group",
                "message_type": "text",
                "create_time": "1700000000006",
                "content": json.dumps({"text": "@_user_1 check build"}),
                "mentions": [
                    {
                        "key": "@_user_1",
                        "id": {"open_id": "ou_bot_self"},
                        "name": "PerduraBot",
                    }
                ],
            },
        ]

        received: list[IMEvent] = []
        try:
            # Sticker is discarded synchronously without enqueueing.
            transport.acknowledged.clear()
            transport.incoming.put(_frame(frames[0]))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await transport.acknowledged.wait()

            for payload in frames[1:]:
                transport.acknowledged.clear()
                transport.incoming.put(_frame(payload))
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    event = await anext(stream)
                    await adapter.acknowledge(event)
                    await transport.acknowledged.wait()
                received.append(event)

            # Outbound normal send: text + image + file.
            ok_result = await adapter.send(
                IMSendRequest(
                    chat_id="oc_direct",
                    text="deliverables",
                    attachments=(
                        _resolved_attachment(
                            tmp_path, "chart.png", MediaType("image/png"), _PNG_BYTES
                        ),
                        _resolved_attachment(
                            tmp_path,
                            "report.pdf",
                            MediaType("application/pdf"),
                            b"%PDF-1.4\n",
                        ),
                    ),
                )
            )
            assert ok_result.status is IMSendStatus.SENT

            # Outbound partial failure: failed upload named in text, rest still arrives.
            fail_image_upload = True
            with pytest.raises(ProviderDeliveryPartialError):
                await adapter.send(
                    IMSendRequest(
                        chat_id="oc_direct",
                        text="second batch",
                        attachments=(
                            _resolved_attachment(
                                tmp_path,
                                "broken.png",
                                MediaType("image/png"),
                                _PNG_BYTES,
                            ),
                            _resolved_attachment(
                                tmp_path,
                                "kept.pdf",
                                MediaType("application/pdf"),
                                b"%PDF-1.4\n",
                            ),
                        ),
                    )
                )
        finally:
            await stream.aclose()
            transport.close()
            await adapter.disconnect()

    assert [event.message_id for event in received] == [
        "om_1",
        "om_2",
        "om_img",
        "om_bad",
        "om_grp_quiet",
        "om_grp_ping",
    ]
    assert received[0].sender_name == "Alice"
    assert received[1].reply_to_message_id == "om_1"
    assert received[2].attachments[0].content == _PNG_BYTES
    assert received[2].timestamp_ms == 1700000000003
    assert received[3].attachments == ()
    assert [item.name for item in received[3].refused_items] == ["absent.pdf"]
    assert received[4].title == "Deploy Squad"
    assert received[4].mentions_agent is False
    assert received[5].text == "@PerduraBot check build"
    assert received[5].mentions_agent is True

    addressing = await _ingress_addressing(
        tmp_path,
        platform="feishu",
        chat_id="oc_group",
        events=(received[4], received[5]),
    )
    assert addressing == [MessageAddressing.AMBIENT, MessageAddressing.DIRECTED]

    assert [msg["msg_type"] for msg in sent_messages[:3]] == ["text", "image", "file"]
    partial_text = json.loads(str(sent_messages[3]["content"]))["text"]
    assert "second batch" in partial_text
    assert "broken.png" in partial_text
    assert sent_messages[4]["msg_type"] == "file"


def test_real_host_starts_without_importing_feishu_sdk(tmp_path: Path) -> None:
    """A real Host boots and serves /health without loading the 10,000-module Feishu SDK."""

    instance_root = tmp_path / "host-without-feishu-sdk"
    tests_root = Path(__file__).resolve().parents[2]
    program = f"""
import sys
from pathlib import Path

sys.path.insert(0, {str(tests_root)!r})
sys.modules["lark_oapi"] = None

from helpers.http_app import create_test_http_app, open_test_http_sync_client

app = create_test_http_app(Path({str(instance_root)!r}))
with open_test_http_sync_client(app) as client:
    response = client.get("/health")
    assert response.status_code == 200, response.text
    assert "lark_oapi" not in sys.modules or sys.modules["lark_oapi"] is None
"""
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", program],
        check=False,
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
    )
    assert completed.returncode == 0, (
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )

"""Unit tests for TelegramAdapter (TGA-01 ~ TGA-14).

Standalone: the egress owner this adapter asks for is answered with an
``httpx.MockTransport`` client scripted to speak the Bot API, so no real
Telegram connection is required and every assertion is made against the
request that was actually built.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from loguru import logger
from perdura.abi.plugin.delivery import ProviderDeliveryError
from perdura.abi.plugin.gateway import (
    IMChatType,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendStatus,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.resource import MediaType
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    parse_telegram_update,
    verify_telegram_connectivity,
)
from perdura.primitive.identities import ResourceId
from returns.result import Failure, Success

if TYPE_CHECKING:
    from loguru import Message as LogMessage

# ── Helpers ────────────────────────────────────────────────────────────────────

JsonObject = dict[str, object]


def _ok(result: object) -> JsonObject:
    return {"ok": True, "result": result}


def _err(code: int, description: str) -> JsonObject:
    return {"ok": False, "error_code": code, "description": description}


def _make_message_update(
    update_id: int = 1,
    *,
    chat_id: int = 100,
    user_id: int = 42,
    first_name: str = "Alice",
    last_name: str = "",
    text: str = "hello",
) -> JsonObject:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "from": {
                "id": user_id,
                "first_name": first_name,
                "last_name": last_name,
                "username": "alice",
            },
            "chat": {"id": chat_id, "type": "group"},
            "text": text,
        },
    }


def _make_adapter(token: str = "test-token") -> TelegramAdapter:
    return TelegramAdapter(egress=host_configured_egress, token=token)


def _attachment(
    resource_id: str,
    name: str,
    content_type: str,
    content: bytes,
) -> ResolvedMessageAttachment:
    return ResolvedMessageAttachment(
        resource_id=ResourceId(resource_id),
        name=name,
        content_type=MediaType(content_type),
        content=content,
    )


class _TelegramEndpoint:
    """Scriptable stand-in for ``api.telegram.org``.

    Bot API calls are answered from ``responses`` in order, saturating on the
    last entry; the file-download path answers with ``download`` bytes.
    """

    def __init__(
        self, responses: list[JsonObject | httpx.HTTPError], *, download: bytes
    ) -> None:
        self._responses = responses
        self._download = download
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.startswith("/file/"):
            return httpx.Response(200, content=self._download)
        index = min(len(self.api_requests) - 1, len(self._responses) - 1)
        response = self._responses[index]
        if isinstance(response, httpx.HTTPError):
            raise response
        return httpx.Response(200, json=response)

    @property
    def api_requests(self) -> list[httpx.Request]:
        return [
            request
            for request in self.requests
            if not request.url.path.startswith("/file/")
        ]

    @property
    def methods(self) -> list[str]:
        return [
            request.url.path.rsplit("/", maxsplit=1)[-1]
            for request in self.api_requests
        ]


@contextlib.contextmanager
def _telegram_endpoint(
    responses: list[JsonObject | httpx.HTTPError],
    *,
    download: bytes = b"",
) -> Iterator[_TelegramEndpoint]:
    endpoint = _TelegramEndpoint(responses, download=download)

    def _factory(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handle))

    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        _factory,
    ):
        yield endpoint


def _json_body(request: httpx.Request) -> JsonObject:
    return json.loads(request.content.decode("utf-8"))


def _multipart_field(request: httpx.Request, field_name: str) -> str | None:
    """Read one text part out of a multipart body, or None when absent."""

    body = request.content.decode("utf-8", errors="replace")
    marker = f'name="{field_name}"'
    marker_at = body.find(marker)
    if marker_at < 0:
        return None
    value_at = body.find("\r\n\r\n", marker_at)
    value_end = body.find("\r\n--", value_at)
    return body[value_at + 4 : value_end]


def test_parse_update_preserves_raw_message_metadata() -> None:
    update = _make_message_update(7, chat_id=-100, user_id=42, text="hello")

    event = parse_telegram_update(update)

    assert event is not None
    assert event.raw["update_id"] == 7
    assert event.raw["message"]["message_id"] == 70
    assert event.raw["message"]["chat"]["type"] == "group"


def test_parse_update_maps_reply_topic_and_caption_metadata() -> None:
    update = {
        "update_id": 3,
        "message": {
            "message_id": 30,
            "message_thread_id": 7,
            "from": {"id": 42, "first_name": "Alice"},
            "chat": {"id": -100, "type": "supergroup"},
            "caption": "caption text",
            "reply_to_message": {"message_id": 29},
            "photo": [{"file_id": "file-1"}],
        },
    }

    event = parse_telegram_update(update)

    assert event is not None
    assert event.text == "caption text"
    assert event.message_id == "30"
    assert event.topic_id == "7"
    assert event.reply_to_message_id == "29"


def _group_update_mentioning(name: str, *, before: str = "") -> dict[str, object]:
    """A group message whose only mention entity names ``name``."""

    text = f"{before}@{name} can you deploy"
    return {
        "update_id": 11,
        "message": {
            "message_id": 110,
            "from": {"id": 42, "first_name": "Alice"},
            "chat": {"id": -100, "type": "supergroup"},
            "text": text,
            "entities": [
                {"type": "mention", "offset": len(before), "length": len(name) + 1}
            ],
        },
    }


def test_parse_update_reports_the_chat_kind_it_came_from() -> None:
    """Which conversation a message came from is the provider's fact, not a guess."""

    private = parse_telegram_update(
        {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": 42, "first_name": "Alice"},
                "chat": {"id": 42, "type": "private"},
                "text": "hello",
            },
        }
    )
    group = parse_telegram_update(_make_message_update(7, chat_id=-100, user_id=42))

    assert private is not None
    assert group is not None
    assert private.chat_type is IMChatType.DIRECT
    assert group.chat_type is IMChatType.GROUP


def test_parse_update_projects_chat_title_and_sender_display_name() -> None:
    update = _make_message_update(8, chat_id=-100, user_id=42)
    update["message"]["chat"]["title"] = "Project Alpha"

    event = parse_telegram_update(update)

    assert event is not None
    assert event.title == "Project Alpha"
    assert event.display_name == "Alice"


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            True,
            "perdura_bot",
            "Perdura_Bot",
            id="parse_update_reports_a_mention_of_this_bot",
        ),
        pytest.param(
            False,
            "someone_else",
            "perdura_bot",
            id="parse_update_does_not_report_a_mention_of_somebody_else",
        ),
    ],
)
def test_parse_update_reports_a_mention_of_this_bot(
    case_value_1: bool, case_value_2: str, case_value_3: str
) -> None:
    event = parse_telegram_update(
        _group_update_mentioning(case_value_2), agent_identity=case_value_3
    )
    assert event is not None
    assert event.mentions_agent is case_value_1


def test_parse_update_reports_a_mention_that_is_not_at_the_start() -> None:
    event = parse_telegram_update(
        _group_update_mentioning("perdura_bot", before="hey "),
        agent_identity="perdura_bot",
    )

    assert event is not None
    assert event.mentions_agent is True


def test_parse_update_cannot_tell_without_the_bots_own_identity() -> None:
    """Undetermined is not the same answer as "not me" and must not be faked."""

    event = parse_telegram_update(_group_update_mentioning("perdura_bot"))

    assert event is not None
    assert event.mentions_agent is None


@pytest.mark.asyncio
async def test_connectivity_and_live_identity_use_authenticated_get_me_id() -> None:
    adapter = _make_adapter("111:test-only")
    with pytest.raises(PermissionError):
        _ = adapter.permission_identity
    with _telegram_endpoint([_ok({"id": 999, "username": "actual_bot"})]) as endpoint:
        result = await verify_telegram_connectivity(
            host_configured_egress, "111:test-only"
        )
        assert isinstance(result, Success)
        assert result.unwrap().account_identity is not None
        assert result.unwrap().account_identity.principal == "999"
        assert result.unwrap().authenticated_credential_fields == ("token",)
        assert result.unwrap().account_identity.service == "https://api.telegram.org"
        await adapter.connect()
        assert adapter.permission_identity == result.unwrap().account_identity
        assert endpoint.methods == ["getMe", "getMe"]
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_connectivity_does_not_guess_identity_from_a_token_when_get_me_has_no_id() -> (
    None
):
    with _telegram_endpoint([_ok({"username": "missing_id"})]):
        result = await verify_telegram_connectivity(
            host_configured_egress, "111:test-only"
        )
    assert isinstance(result, Failure)


# ── TGA-01: Construction ───────────────────────────────────────────────────────


class TestConstruction:
    @pytest.mark.asyncio
    async def test_tga01_token_from_argument(self) -> None:
        adapter = TelegramAdapter(egress=host_configured_egress, token="my-token")
        with _telegram_endpoint([_ok({"id": 1, "username": "bot"})]) as endpoint:
            await adapter.connect()
            await adapter.disconnect()
        assert endpoint.api_requests[0].url.path == "/botmy-token/getMe"

    def test_tga01_missing_token_raises(self) -> None:
        """TGA-01: ValueError when the configured profile supplied no token."""
        with pytest.raises(ValueError, match="token"):
            TelegramAdapter(egress=host_configured_egress)

    @pytest.mark.asyncio
    async def test_tga01_default_allowed_updates(self) -> None:
        adapter = _make_adapter()
        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok([_make_message_update()]),
            ]
        ) as endpoint:
            await adapter.connect()
            stream = adapter.events()
            await anext(stream)
            await stream.aclose()
            await adapter.disconnect()
        assert endpoint.api_requests[-1].url.params.get_list("allowed_updates") == [
            "message",
            "callback_query",
        ]


# ── TGA-02: connect / disconnect ───────────────────────────────────────────────


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_tga02_connect_calls_get_me(self) -> None:
        """TGA-02: connect() calls getMe and logs the bot username."""
        adapter = _make_adapter()
        me_response = _ok({"id": 99, "username": "testbot", "first_name": "Test"})

        with _telegram_endpoint([me_response]) as endpoint:
            await adapter.connect()

        assert endpoint.methods == ["getMe"]
        assert endpoint.api_requests[0].url.host == "api.telegram.org"
        assert adapter.permission_identity.principal == "99"
        await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_tga03_disconnect_releases_the_egress_client(self) -> None:
        """TGA-03: disconnect() releases the client and sets _stopped."""
        adapter = _make_adapter()
        me_response = _ok({"id": 99, "username": "bot"})

        with _telegram_endpoint([me_response]):
            await adapter.connect()
            await adapter.disconnect()

        with pytest.raises(RuntimeError, match="not connected"):
            await adapter.send(IMSendRequest(chat_id="1", text="after disconnect"))

    @pytest.mark.asyncio
    async def test_tga03_context_manager_connects_disconnects(self) -> None:
        """TGA-03: async with adapter: calls connect() / disconnect()."""
        adapter = _make_adapter()
        me_response = _ok({"id": 1, "username": "bot"})

        with _telegram_endpoint([me_response]):
            async with adapter:
                assert adapter.permission_identity.principal == "1"
        with pytest.raises(RuntimeError):
            await adapter.send(IMSendRequest(chat_id="1", text="after disconnect"))


# ── TGA-04: send ───────────────────────────────────────────────────────────────


class TestSend:
    @pytest.mark.asyncio
    async def test_tga04_send_calls_send_message(self) -> None:
        """TGA-04: send() calls sendMessage with correct chat_id and text."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        send_ok = _ok({"message_id": 42})

        with _telegram_endpoint([me, send_ok]) as endpoint:
            await adapter.connect()
            await adapter.send(IMSendRequest(chat_id="12345", text="hello world"))

        assert endpoint.methods == ["getMe", "sendMessage"]
        assert _json_body(endpoint.api_requests[1]) == {
            "chat_id": "12345",
            "text": "hello world",
        }

    @pytest.mark.asyncio
    async def test_tga04_send_image_attachment_uses_send_photo(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        image_path = tmp_path / "preview.png"
        image_path.write_bytes(b"png")

        with _telegram_endpoint(
            [_ok({"id": 1, "username": "bot"}), _ok({"message_id": 43})]
        ) as endpoint:
            await adapter.connect()
            result = await adapter.send(
                IMSendRequest(
                    chat_id="12345",
                    text="",
                    attachments=(
                        _attachment("a1", "preview.png", "image/png", b"png"),
                    ),
                )
            )

        assert endpoint.methods == ["getMe", "sendPhoto"]
        # The Bot API states the sent message's id; the delivery port records
        # an acknowledgement only for a send that names one.
        assert result.message_ref.message_id == "43"
        upload = endpoint.api_requests[1]
        assert upload.headers["content-type"].startswith("multipart/form-data")
        assert _multipart_field(upload, "chat_id") == "12345"
        assert b"preview.png" in upload.content

    @pytest.mark.asyncio
    async def test_tga04_send_file_attachment_uses_send_document(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        document_path = tmp_path / "report.pdf"
        document_path.write_bytes(b"revised contents on disk")

        with _telegram_endpoint(
            [_ok({"id": 1, "username": "bot"}), _ok({"message_id": 44})]
        ) as endpoint:
            await adapter.connect()
            await adapter.send(
                IMSendRequest(
                    chat_id="12345",
                    text="",
                    attachments=(
                        _attachment("a1", "report.pdf", "application/pdf", b"pdf"),
                    ),
                )
            )

        assert endpoint.methods == ["getMe", "sendDocument"]
        assert b'filename="report.pdf"' in endpoint.api_requests[1].content
        assert _multipart_field(endpoint.api_requests[1], "document") == "pdf"

    @pytest.mark.asyncio
    async def test_tga04_send_multiple_images_calls_send_photo_for_each_attachment(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        first_image = tmp_path / "first.png"
        second_image = tmp_path / "second.png"
        first_image.write_bytes(b"png-1")
        second_image.write_bytes(b"png-2")

        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok({"message_id": 50}),
                _ok({"message_id": 51}),
            ]
        ) as endpoint:
            await adapter.connect()
            await adapter.send(
                IMSendRequest(
                    chat_id="12345",
                    text="",
                    attachments=(
                        _attachment("a1", "first.png", "image/png", b"png-1"),
                        _attachment("a2", "second.png", "image/png", b"png-2"),
                    ),
                )
            )

        assert endpoint.methods == ["getMe", "sendPhoto", "sendPhoto"]
        assert b"first.png" in endpoint.api_requests[1].content
        assert b"second.png" in endpoint.api_requests[2].content

    @pytest.mark.asyncio
    async def test_tga04_send_mixed_attachments_use_photo_then_document(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        image_path = tmp_path / "preview.png"
        document_path = tmp_path / "report.pdf"
        image_path.write_bytes(b"png")
        document_path.write_bytes(b"pdf")

        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok({"message_id": 60}),
                _ok({"message_id": 61}),
            ]
        ) as endpoint:
            await adapter.connect()
            await adapter.send(
                IMSendRequest(
                    chat_id="12345",
                    text="",
                    attachments=(
                        _attachment("img-1", "preview.png", "image/png", b"png"),
                        _attachment("doc-1", "report.pdf", "application/pdf", b"pdf"),
                    ),
                )
            )

        assert endpoint.methods == ["getMe", "sendPhoto", "sendDocument"]

    @pytest.mark.asyncio
    async def test_tga04_send_caption_is_only_bound_to_first_attachment(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        first_image = tmp_path / "first.png"
        second_image = tmp_path / "second.png"
        first_image.write_bytes(b"png-1")
        second_image.write_bytes(b"png-2")

        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok({"message_id": 70}),
                _ok({"message_id": 71}),
            ]
        ) as endpoint:
            await adapter.connect()
            await adapter.send(
                IMSendRequest(
                    chat_id="12345",
                    text="caption text",
                    attachments=(
                        _attachment("a1", "first.png", "image/png", b"png-1"),
                        _attachment("a2", "second.png", "image/png", b"png-2"),
                    ),
                )
            )

        assert _multipart_field(endpoint.api_requests[1], "caption") == "caption text"
        assert _multipart_field(endpoint.api_requests[2], "caption") is None

    @pytest.mark.asyncio
    async def test_tga04_send_rejects_voice_attachment_until_supported(
        self,
        tmp_path: Path,
    ) -> None:
        adapter = _make_adapter()
        voice_path = tmp_path / "voice.amr"
        voice_path.write_bytes(b"voice")

        with _telegram_endpoint([_ok({"id": 1, "username": "bot"})]):
            await adapter.connect()
            with pytest.raises(NotImplementedError, match="voice/video uploads"):
                await adapter.send(
                    IMSendRequest(
                        chat_id="12345",
                        text="",
                        attachments=(
                            _attachment("a1", "voice.amr", "audio/amr", b"voice"),
                        ),
                    )
                )

    @pytest.mark.asyncio
    async def test_tga05_send_raises_on_api_error(self) -> None:
        """TGA-05: send() raises ProviderDeliveryError on API failure."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        err = _err(400, "Bad Request: chat not found")

        with _telegram_endpoint([me, err]):
            await adapter.connect()
            with pytest.raises(ProviderDeliveryError):
                await adapter.send(IMSendRequest(chat_id="bad-id", text="text"))

    @pytest.mark.asyncio
    async def test_send_message_preserves_reply_and_topic_metadata(self) -> None:
        adapter = _make_adapter()

        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok({"message_id": 45}),
            ]
        ) as endpoint:
            await adapter.connect()
            result = await adapter.send(
                IMSendRequest(
                    chat_id="-100",
                    text="thread reply",
                    reply_to=IMMessageRef(chat_id="-100", message_id="44"),
                )
            )

        assert endpoint.methods == ["getMe", "sendMessage"]
        assert _json_body(endpoint.api_requests[1]) == {
            "chat_id": "-100",
            "text": "thread reply",
            "reply_to_message_id": 44,
        }
        assert result.status is IMSendStatus.SENT
        assert result.message_ref.message_id == "45"

    @pytest.mark.asyncio
    async def test_send_message_batches_long_text_for_telegram_limit(self) -> None:
        adapter = _make_adapter()
        long_text = "x" * 4100

        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _ok({"message_id": 45}),
                _ok({"message_id": 46}),
            ]
        ) as endpoint:
            await adapter.connect()
            result = await adapter.send(IMSendRequest(chat_id="12345", text=long_text))

        assert endpoint.methods == ["getMe", "sendMessage", "sendMessage"]
        assert [
            len(_json_body(endpoint.api_requests[1])["text"]),
            len(_json_body(endpoint.api_requests[2])["text"]),
        ] == [4096, 4]
        assert result.message_ref.message_id == "46"


@pytest.mark.asyncio
async def test_split_telegram_text_uses_platform_limit() -> None:
    adapter = _make_adapter()
    with _telegram_endpoint(
        [
            _ok({"id": 1, "username": "bot"}),
            _ok({"message_id": 1}),
        ]
    ) as endpoint:
        await adapter.connect()
        await adapter.send(IMSendRequest(chat_id="1", text="x" * 8193))
        await adapter.disconnect()
    assert [
        len(_json_body(request)["text"]) for request in endpoint.api_requests[1:]
    ] == [4096, 4096, 1]


async def _assert_next_poll_offset(adapter: TelegramAdapter, expected: int) -> None:
    with _telegram_endpoint(
        [
            _ok({"id": 1, "username": "bot"}),
            _ok([_make_message_update(1000)]),
        ]
    ) as endpoint:
        await adapter.connect()
        stream = adapter.events()
        try:
            await anext(stream)
            assert endpoint.api_requests[-1].url.params["offset"] == str(expected)
        finally:
            await stream.aclose()
            await adapter.disconnect()


# ── TGA-06: events ─────────────────────────────────────────────────────────────


class TestEvents:
    @pytest.mark.asyncio
    async def test_tga06_events_yields_imevent_for_message(self) -> None:
        """TGA-06: events() yields an IMEvent for each text message update."""
        adapter = _make_adapter()
        update = _make_message_update(1, text="hi there")
        me = _ok({"id": 1, "username": "bot"})
        # First poll returns one update; second poll returns empty (stops iteration)

        received: list[IMEvent] = []
        with _telegram_endpoint([me, _ok([update]), _ok([])]):
            await adapter.connect()
            async for event in adapter.events():
                received.append(event)
                await adapter.acknowledge(event)
                await adapter.disconnect()

        assert len(received) == 1
        assert received[0].text == "hi there"
        assert received[0].chat_id == "100"
        assert received[0].sender_id == "42"
        assert received[0].sender_name == "Alice"

    @pytest.mark.asyncio
    async def test_tga07_events_advances_offset(self) -> None:
        """TGA-07: events() advances _offset past the last processed update_id."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        updates = [_make_message_update(i, text=f"msg{i}") for i in range(1, 4)]

        with _telegram_endpoint([me, _ok(updates)]):
            await adapter.connect()
            count = 0
            async for event in adapter.events():
                await adapter.acknowledge(event)
                count += 1
                if count == 3:
                    await adapter.disconnect()

        await _assert_next_poll_offset(adapter, 4)

    @pytest.mark.asyncio
    async def test_tga08_events_skips_non_message_updates(self) -> None:
        """TGA-08: events() skips updates without a message field."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        non_message = {"update_id": 1, "edited_message": {"text": "edited"}}
        text_msg = _make_message_update(2, text="real")

        received: list[IMEvent] = []
        with _telegram_endpoint([me, _ok([non_message, text_msg])]):
            await adapter.connect()
            async for event in adapter.events():
                received.append(event)
                await adapter.acknowledge(event)
                await adapter.disconnect()

        assert len(received) == 1
        assert received[0].text == "real"

    @pytest.mark.asyncio
    async def test_tga09_events_skips_sticker_and_keeps_following_text_message(
        self,
    ) -> None:
        """Sticker updates are ignored and must not block following text updates."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        sticker_update = {
            "update_id": 7,
            "message": {
                "message_id": 70,
                "from": {"id": 1, "first_name": "Bob"},
                "chat": {"id": 5},
                "sticker": {"file_id": "abc"},
            },
        }
        text_update = _make_message_update(8, text="after sticker")

        received: list[IMEvent] = []
        with _telegram_endpoint([me, _ok([sticker_update, text_update])]):
            await adapter.connect()
            async for event in adapter.events():
                received.append(event)
                await adapter.acknowledge(event)
                await adapter.disconnect()

        assert [event.text for event in received] == ["after sticker"]
        await _assert_next_poll_offset(adapter, 9)

    @pytest.mark.asyncio
    async def test_perdura_events_ignore_callback_query_and_keep_following_text(
        self,
    ) -> None:
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        callback_update = {
            "update_id": 10,
            "callback_query": {"id": "cb-1", "data": "unknown-action"},
        }
        text_update = _make_message_update(11, text="after callback")

        received: list[IMEvent] = []
        with _telegram_endpoint([me, _ok([callback_update, text_update])]):
            await adapter.connect()
            async for event in adapter.events():
                received.append(event)
                await adapter.acknowledge(event)
                await adapter.disconnect()

        assert [event.text for event in received] == ["after callback"]
        await _assert_next_poll_offset(adapter, 12)

    @pytest.mark.asyncio
    async def test_perdura_events_ignore_message_reaction_and_keep_following_text(
        self,
    ) -> None:
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        reaction_update = {
            "update_id": 12,
            "message_reaction": {"chat": {"id": 5}, "message_id": 77},
        }
        text_update = _make_message_update(13, text="after reaction")

        received: list[IMEvent] = []
        with _telegram_endpoint([me, _ok([reaction_update, text_update])]):
            await adapter.connect()
            async for event in adapter.events():
                received.append(event)
                await adapter.acknowledge(event)
                await adapter.disconnect()

        assert [event.text for event in received] == ["after reaction"]
        await _assert_next_poll_offset(adapter, 14)

    @pytest.mark.asyncio
    async def test_tga10_events_backs_off_on_api_error(self) -> None:
        """TGA-10: API errors trigger backoff and retry, not a crash."""
        adapter = _make_adapter()
        me = _ok({"id": 1, "username": "bot"})
        err = _err(429, "Too Many Requests")
        good = _ok([_make_message_update(1, text="recovered")])

        received: list[IMEvent] = []
        with _telegram_endpoint([me, err, good]):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                await adapter.connect()
                async for event in adapter.events():
                    received.append(event)
                    await adapter.acknowledge(event)
                    await adapter.disconnect()

        assert len(received) == 1
        assert received[0].text == "recovered"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_count", (1, 4))
async def test_poll_failure_streak_logs_safe_diagnostics_and_recovery(
    failure_count: int,
) -> None:
    token = "test:private-token"
    adapter = _make_adapter(token)
    failures: list[JsonObject | httpx.HTTPError] = [
        httpx.ReadTimeout(""),
        httpx.ConnectError(
            f"Connection reset at https://api.telegram.org/bot{token}/getUpdates"
        ),
        _err(504, "Gateway Timeout"),
        _err(504, "Gateway Timeout"),
    ]
    records: list[LogMessage] = []
    sink = logger.add(records.append)
    try:
        with (
            _telegram_endpoint(
                [
                    _ok({"id": 1, "username": "bot"}),
                    *failures[:failure_count],
                    _ok([]),
                    _ok([_make_message_update()]),
                ]
            ),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await adapter.connect()
            async with contextlib.aclosing(adapter.events()) as events:
                await adapter.acknowledge(await anext(events))
            await adapter.disconnect()
    finally:
        logger.remove(sink)

    polling = [
        record.record for record in records if "poll_event" in record.record["extra"]
    ]
    first, *remaining, recovery = polling
    assert first["level"].name == "INFO"
    assert first["extra"]["error_type"] == "ReadTimeout"
    assert recovery["level"].name == "INFO"
    assert recovery["extra"]["poll_event"] == "recovery"
    assert recovery["extra"]["failure_count"] == failure_count
    assert recovery["extra"]["failing_since"] == first["extra"]["failing_since"]
    if failure_count == 4:
        (warning,) = remaining
        assert warning["level"].name == "WARNING"
        assert warning["extra"]["failure_count"] == 3
        assert warning["extra"]["error_type"] == "ProviderDeliveryError"
        assert "Gateway Timeout" in warning["extra"]["error_message"]
    else:
        assert remaining == []


@pytest.mark.asyncio
async def test_permanent_poll_error_warns_once_and_redacts_credentials() -> None:
    token = "test:private-token"
    adapter = _make_adapter(token)
    records: list[LogMessage] = []
    sink = logger.add(records.append)
    try:
        with _telegram_endpoint(
            [
                _ok({"id": 1, "username": "bot"}),
                _err(
                    401,
                    f"Unauthorized at https://api.telegram.org/bot{token}/getUpdates",
                ),
            ]
        ):
            await adapter.connect()
            async with contextlib.aclosing(adapter.events()) as events:
                with pytest.raises(ProviderDeliveryError):
                    await anext(events)
            await adapter.disconnect()
    finally:
        logger.remove(sink)

    warnings = [
        record.record for record in records if "poll_event" in record.record["extra"]
    ]
    (warning,) = warnings
    assert warning["level"].name == "WARNING"
    assert warning["extra"]["permanent"] is True
    assert warning["extra"]["failure_count"] == 1
    assert "Unauthorized" in warning["extra"]["error_message"]
    assert token not in str(records)


@pytest.mark.asyncio
async def test_masked_http_status_error_preserves_retry_after_and_drops_sensitive_headers() -> (
    None
):
    token = "778899:PDR_TG_RATE_LIMIT_TOKEN"  # pragma: allowlist secret
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json=_ok({"id": 1, "username": "bot"}))
        return httpx.Response(
            429,
            text="Too Many Requests",
            headers={
                "Retry-After": "7",
                "X-RateLimit-Remaining": "0",
                "Set-Cookie": f"session={token}",
            },
        )

    def _factory(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    adapter = _make_adapter(token)
    with patch(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        _factory,
    ):
        await adapter.connect()
        try:
            with pytest.raises(httpx.HTTPStatusError) as raised:
                await adapter.send(IMSendRequest(chat_id="12345", text="hello"))
        finally:
            await adapter.disconnect()

    exc = raised.value
    assert exc.response.status_code == 429
    assert exc.response.headers["Retry-After"] == "7"
    assert exc.response.headers["X-RateLimit-Remaining"] == "0"
    assert "set-cookie" not in exc.response.headers
    assert token not in str(exc)
    assert token not in str(exc.request.url)

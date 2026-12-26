"""TelegramAdapter — IMAdapter implementation backed by the Telegram Bot API.

The live adapter owns only long-poll transport. Committed webhook deliveries are
parsed by ``TelegramCommittedWebhookIngressPlanner`` outside this I/O object.
Text and image/document messages are surfaced as IMEvent (with attachments);
voice/video/sticker updates are skipped.

Current transport contract:
  - Every HTTP call is opened by the Host egress owner of the endpoint this
    adapter was configured for, through the one shared client adapter. Both
    the Bot API and file downloads live on ``api.telegram.org``, so one client
    carries this whole adapter and no transfer timeout is declared here.
  - Webhook vs long-poll is selected by transport availability, not a subclass,
    so a single adapter serves both deployments behind the same events() API.
  - Offset tracking advances only after canonical ingress acknowledges each update.
  - chat_id is stored as a str in IMEvent.chat_id (Telegram uses int64 IDs;
    str avoids overflow in JSON serialization and is consistent with IMAdapter).
  - sender_id / sender_name are taken from message.from (the sending user).
    In group chats, sender_id is the user, chat_id is the group.
  - raw: the full update dict is preserved for callers that need message_id,
    entities, reply_to, etc.

Type-boundary rationale: Any in raw — Telegram update schema is defined by the external Telegram
Bot API protocol; the full dict is preserved.
"""

from __future__ import annotations

import base64
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from functools import partial
from typing import Any

import httpx
from loguru import logger
from perdura.abi.json import JsonObject
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMEvent,
    IMMediaKind,
    IMSendRequest,
    IMSendResult,
    InboundMessageAttachment,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.interaction import (
    FormInteraction,
    Interaction,
)
from perdura.abi.plugin.security import SecretMask, secret_mask
from perdura.plugins.builtin.telegram.permission_identity import (
    TELEGRAM_SERVICE_ORIGIN,
)
from perdura.plugins.gateway.common.attachments import (
    InboundItemWithoutContent,
    IngressMediaBudget,
    classify_media_kind,
    frame_inbound_attachment,
    read_bounded_media,
    receive_items,
)
from perdura.plugins.gateway.common.outbound import (
    APPROVAL_ANSWERS,
    RULE_REVIEW,
    approval_choices,
    require_button_interaction,
    send_in_parts,
    sent,
)
from perdura.plugins.gateway.common.polling import AcceptedPoll
from perdura.plugins.gateway.common.text_transform import chunk_text
from perdura.plugins.gateway.common.typing_heartbeat import TypingHeartbeat
from perdura.plugins.network_httpx import host_configured_client
from pydantic import BaseModel, ConfigDict
from returns.result import Failure, Result, Success

# Telegram Bot API query-parameter value shapes we actually send: plain
# scalars or a sequence of strings (e.g. `allowed_updates`). Matches the
# value union `httpx.AsyncClient.request`'s `params` accepts.
type _TelegramQueryParam = str | int | Sequence[str]

# One multipart upload part: (filename, bytes, content type).
type _TelegramUploadPart = tuple[str, bytes, str]

# The one endpoint this adapter reaches. The Bot API and the file-download
# path are both served here, so one owner carries every call it makes.
_BASE_URL = TELEGRAM_SERVICE_ORIGIN + "/bot{token}/{method}"
_FILE_URL = TELEGRAM_SERVICE_ORIGIN + "/file/bot{token}/{file_path}"
_POLL_TIMEOUT_SECS = 30
_MAX_TEXT_CHARS = 4096
_MAX_CAPTION_CHARS = 1024
_MAX_CALLBACK_DATA_BYTES = 64


_CHOICE_CALLBACK = "choice"
# A choice by the number of its option in the request the button names.
_OPTION_CALLBACK = "option"


def _telegram_interaction_callback(
    action: str, *, value: str, number: int, request_message_id: str
) -> str:
    """Build one button's callback data: what it answers, and which request.

    A press can arrive before the send that delivered its card is recorded, so
    the button names the request itself. A choice then names its option by its
    number, which always fits. A request with an id of an earlier release, a
    whole digest, leaves no room: its press names the request only by the
    message it was pressed on, as the cards of those releases do.
    """

    choice = action == _CHOICE_CALLBACK
    answer = f"{_OPTION_CALLBACK}|{number}" if choice else f"{action}|{value}"
    callback_data = f"{answer}|{request_message_id}"
    if len(callback_data.encode("utf-8")) <= _MAX_CALLBACK_DATA_BYTES:
        return callback_data
    encoded_value = (
        base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")
        if choice
        else value
    )
    callback_data = f"{action}|{encoded_value}"
    callback_size = len(callback_data.encode("utf-8"))
    if callback_size > _MAX_CALLBACK_DATA_BYTES:
        raise ValueError(
            "telegram._telegram_interaction_callback: callback exceeds provider "
            f"limit; action={action!r} callback_size={callback_size} "
            f"limit={_MAX_CALLBACK_DATA_BYTES}"
        )
    return callback_data


def _decode_callback_value(encoded_value: str) -> str:
    padding = "=" * (-len(encoded_value) % 4)
    try:
        decoded = base64.b64decode(
            f"{encoded_value}{padding}",
            altchars=b"-_",
            validate=True,
        ).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(
            "telegram._decode_callback_value: invalid encoded choice value"
        ) from exc
    if decoded == "":
        raise ValueError(
            "telegram._decode_callback_value: decoded choice value is empty"
        )
    return decoded


def _dict_object(value: object, *, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError(
            f"TelegramAdapter.{context}: expected dict result, got {type(value).__name__}"
        )
    return {str(key): item for key, item in value.items()}


def _sent_message_id(value: object, *, context: str) -> str:
    """The id the Bot API states for the message one send method created."""

    return str(_dict_object(value, context=context).get("message_id") or "")


def _str_dict(value: object) -> dict[str, Any]:
    """Coerce *value* to a str-keyed dict, or {} when it is not a mapping."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _dict_list_object(value: object, *, context: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise RuntimeError(
            f"TelegramAdapter.{context}: expected list result, got {type(value).__name__}"
        )
    return [_dict_object(item, context=context) for item in value]


def _authenticated_account_identity(
    me: Mapping[str, object],
) -> IMAccountPermissionIdentity:
    bot_id = me.get("id")
    if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id <= 0:
        raise ValueError("Telegram getMe did not return a valid authenticated bot id")
    return IMAccountPermissionIdentity(
        principal=str(bot_id), service=TELEGRAM_SERVICE_ORIGIN
    )


async def verify_telegram_connectivity(
    egress: HostConfiguredEgressFactory,
    token: str,
) -> Result[IMConnectivityProof, str]:
    """Server-side credential probe: getMe validates the token, no user needed.

    Telegram exposes no list-chats API, so this reaches CREDENTIAL_VALID only:
    the bot's chat_id is learned from the first inbound update, which is what
    binds a session for replies.
    """
    if not token.strip():
        return Failure(
            "[telegram.verify_connectivity] bot token missing from setup fields"
        )
    mask = secret_mask((token,))
    url = _BASE_URL.format(token=token, method="getMe")
    try:
        async with host_configured_client(egress, TELEGRAM_SERVICE_ORIGIN) as client:
            response = await client.get(url)
            payload = _str_dict(response.json())
    except httpx.HTTPError as exc:
        return Failure(
            f"[telegram.verify_connectivity] getMe transport error: "
            f"{type(exc).__name__}: {mask.text(str(exc))}"
        )
    if not payload.get("ok"):
        return Failure(
            "[telegram.verify_connectivity] getMe rejected the token: "
            f"{mask.text(str(payload.get('description') or payload))}"
        )
    me = _str_dict(payload.get("result"))
    try:
        account_identity = _authenticated_account_identity(me)
    except ValueError:
        return Failure("Telegram getMe did not return a valid authenticated bot id")
    username = str(me.get("username") or "?")
    return Success(
        IMConnectivityProof(
            level=IMConnectivityLevel.CREDENTIAL_VALID,
            account_identity=account_identity,
            authenticated_credential_fields=("token",),
            summary=(
                f"Telegram bot token valid (@{username}); a session binds once "
                f"the user sends the bot a message. {_group_scope_summary(me)}"
            ),
        )
    )


def _group_scope_summary(me: dict[str, Any]) -> str:
    """State which group traffic this bot is actually allowed to receive.

    Without this, an empty group history looks like a defect rather than the
    privacy-mode default it usually is. `getMe` answers it directly, so the
    operator is told the real state rather than a guess.
    """

    reads_all = me.get("can_read_all_group_messages")
    if reads_all is True:
        return "Group scope: every message in groups it joins."
    if reads_all is False:
        return (
            "Group scope: only messages addressing it (privacy mode on). To read "
            "the rest of a group's conversation, disable privacy with /setprivacy "
            "in BotFather and re-add the bot to each existing group."
        )
    return "Group scope: not reported by this Telegram response."


class TelegramAdapter:
    """IMAdapter backed by the Telegram Bot API (long-polling).

    Args:
        token:         Bot token from @BotFather (e.g. "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"),
                       supplied by the configured gateway profile.
        poll_timeout:  Long-poll timeout in seconds (default 30).
                       Set to 0 for short-polling (not recommended in prod).
        allowed_updates: Telegram update types to subscribe to.
                         Defaults to ["message", "callback_query"].

    Usage:
        adapter = TelegramAdapter(token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
        async with adapter:
            async for event in adapter.events():
                await ingress.ingest_provider_event(profile, event)
                await adapter.acknowledge(event)
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        egress: HostConfiguredEgressFactory,
        poll_timeout: int = _POLL_TIMEOUT_SECS,
        allowed_updates: list[str] | None = None,
        connection_name: str = "main",
    ) -> None:
        resolved_token = (token or "").strip()
        if not resolved_token:
            raise ValueError(
                "TelegramAdapter: token must be supplied by the configured gateway "
                f"profile; token={token!r} connection_name={connection_name!r}"
            )
        self._token = resolved_token
        self._egress = egress
        self._poll_timeout = poll_timeout
        self._allowed_updates = allowed_updates or ["message", "callback_query"]
        if not connection_name.strip():
            raise ValueError("TelegramAdapter: connection_name must be non-empty")
        self._client: httpx.AsyncClient | None = None
        self._offset: int = 0
        self._poll = AcceptedPoll("telegram", secret=self._token, raise_permanent=True)
        self._agent_identity = ""
        self._account_identity: IMAccountPermissionIdentity | None = None
        self._typing = TypingHeartbeat(self._send_typing_action)

    def begin_typing(self, chat_id: str) -> None:
        """Start/refresh the typing indicator for *chat_id* (TypingCapableAdapter)."""
        self._typing.touch(chat_id)

    async def _send_typing_action(self, chat_id: str) -> None:
        await self._call(
            "sendChatAction", json={"chat_id": chat_id, "action": "typing"}
        )

    # ── IMAdapter lifecycle ────────────────────────────────────────────────

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        if self._account_identity is None:
            raise PermissionError(
                "Telegram account identity requires successful authentication"
            )
        return self._account_identity

    async def connect(self) -> None:
        """Open the one Telegram egress client and verify the token."""
        self._client = host_configured_client(self._egress, TELEGRAM_SERVICE_ORIGIN)
        self._poll = AcceptedPoll("telegram", secret=self._token, raise_permanent=True)
        self._account_identity = None
        me = _dict_object(await self._call("getMe"), context="connect.getMe")
        # Retained, not only logged: deciding whether a group message names this
        # bot compares against its own username, and that comparison may not
        # perform a lookup while parsing an event.
        self._account_identity = _authenticated_account_identity(me)
        self._agent_identity = str(me.get("username") or "")
        logger.info(
            f"[telegram] connected as @{me.get('username', '?')} id={me.get('id')}"
        )

    async def disconnect(self) -> None:
        """Signal the events() loop to stop and tear down the inbound transport."""
        self._poll.stop()
        await self._typing.stop_all()
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()
        logger.info("[telegram] disconnected")

    def _require_client(self, *, context: str) -> httpx.AsyncClient:
        client = self._client
        if client is None:
            raise RuntimeError(
                f"TelegramAdapter.{context}: not connected; expected an open "
                "Telegram egress client, got none — call connect() first"
            )
        return client

    def require_interaction_supported(self, interaction: Interaction) -> None:
        require_button_interaction(interaction)

    async def send_interaction(
        self,
        chat_id: str,
        request_message_id: str,
        interaction: Interaction,
    ) -> IMSendResult:
        """Render a neutral Interaction as a Telegram message with an inline keyboard.

        A choice is its question and one button per option; an approval is its
        request and the decisions it admits. Any other form is refused, because
        quoted text has no canonical request Message identity.

        callback_data carries what a button answers and the request's id. A
        press also states the message it was pressed on, which the Host compares
        with the recorded send. What cannot fit Telegram's 64-byte callback
        limit fails closed; nothing is truncated and no process-local map is kept.
        """
        self.require_interaction_supported(interaction)
        if isinstance(interaction, FormInteraction):
            text = f"[Form] {interaction.question}"
            action = _CHOICE_CALLBACK
            choices = tuple(
                (option.value, option.label) for option in interaction.options
            )
        else:
            text = (
                f"[Permission request] {interaction.permission_kind_label}\n"
                f"{interaction.body}"
            )
            action, choices = approval_choices(interaction)
        buttons = [
            {
                "text": label,
                "callback_data": _telegram_interaction_callback(
                    action,
                    value=value,
                    number=number,
                    request_message_id=request_message_id,
                ),
            }
            for number, (value, label) in enumerate(choices)
        ]
        message_id = await self._send_message(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": {"inline_keyboard": [buttons] if buttons else []},
            }
        )
        return sent("telegram", chat_id, message_id)

    async def _handle_callback_query(
        self, callback_query: dict[str, Any]
    ) -> IMEvent | None:
        """Acknowledge a button click and route the action.

        Returns an IMEvent postback for interaction callbacks (form / approval) so
        IMRouter can resume the suspended agent step.  Returns None for session-bind
        actions (allow / deny) which write directly to the session registry.
        """
        callback_id = str(callback_query.get("id") or "")
        if callback_id:
            with contextlib.suppress(ProviderDeliveryError, httpx.HTTPError):
                await self._call(
                    "answerCallbackQuery", json={"callback_query_id": callback_id}
                )
        return parse_telegram_callback_query(callback_query)

    async def send(self, request: IMSendRequest) -> IMSendResult:
        """Send through Telegram while preserving reply/topic metadata."""
        await self._typing.stop(request.chat_id)
        return await send_in_parts(
            "telegram", request.chat_id, self._sent_parts(request)
        )

    async def _sent_parts(self, request: IMSendRequest) -> AsyncGenerator[str]:
        """Send the text and each file; a short text is the first file's caption."""
        caption = (
            request.text
            if request.attachments and len(request.text) <= _MAX_CAPTION_CHARS
            else ""
        )
        for chunk in () if caption else chunk_text(request.text, _MAX_TEXT_CHARS):
            payload: dict[str, object] = {"chat_id": request.chat_id, "text": chunk}
            if request.reply_to is not None and request.reply_to.message_id:
                payload["reply_to_message_id"] = int(request.reply_to.message_id)
            yield await self._send_message(payload)
        for index, attachment in enumerate(request.attachments):
            yield await self._send_attachment(
                request.chat_id, attachment, caption=caption if index == 0 else ""
            )

    async def _send_message(self, payload: dict[str, object]) -> str:
        return _sent_message_id(
            await self._call("sendMessage", json=payload), context="sendMessage"
        )

    def events(self) -> AsyncIterator[IMEvent]:
        """Yield IMEvents from Telegram long polling until `disconnect`."""
        return self._poll.events(self._poll_batch)

    async def acknowledge(self, event: IMEvent) -> None:
        self._poll.acknowledge(event)

    async def _poll_batch(self) -> AsyncGenerator[IMEvent]:
        for update in await self._get_updates():
            event = await self._event_from_update(update)
            if event is not None:
                yield event
            self._offset = int(update["update_id"]) + 1

    # ── Context manager ────────────────────────────────────────────────────

    async def __aenter__(self) -> TelegramAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    # ── Internal helpers ───────────────────────────────────────────────────

    async def _get_updates(self) -> list[dict[str, Any]]:
        """Read updates without acknowledging work the consumer has not accepted."""
        params: dict[str, _TelegramQueryParam] = {
            "offset": self._offset,
            "timeout": self._poll_timeout,
            "allowed_updates": self._allowed_updates,
        }
        return _dict_list_object(
            await self._call("getUpdates", params=params),
            context="getUpdates",
        )

    async def _call(
        self,
        method: str,
        *,
        params: Mapping[str, _TelegramQueryParam] | None = None,
        json: dict[str, object] | None = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, _TelegramUploadPart] | None = None,
    ) -> object:  # Type-boundary rationale: Telegram API response result varies by method; no single concrete type. Category (3): cross-network boundary, structure defined by external Telegram Bot API protocol.
        """Low-level Telegram Bot API call. Returns result field on success."""
        return await _telegram_call(
            self._require_client(context=f"_call({method})"),
            self._token,
            method,
            params=params,
            json=json,
            data=data,
            files=files,
        )

    async def _event_from_update(self, update: dict[str, Any]) -> IMEvent | None:
        """Parse an update; route card-button clicks; enrich media attachments."""
        if isinstance(update.get("callback_query"), dict):
            return await self._handle_callback_query(update["callback_query"])
        event = parse_telegram_update(update, agent_identity=self._agent_identity)
        if event is None:
            return None
        return await enrich_telegram_event(
            event,
            client=self._require_client(context="_event_from_update"),
            token=self._token,
        )

    async def _send_attachment(
        self,
        chat_id: str,
        attachment: ResolvedMessageAttachment,
        *,
        caption: str = "",
    ) -> str:
        upload = _build_upload(attachment)
        method = (
            "sendPhoto" if upload.media_kind is IMMediaKind.IMAGE else "sendDocument"
        )
        field_name = "photo" if upload.media_kind is IMMediaKind.IMAGE else "document"
        fields = {"chat_id": chat_id}
        if caption:
            fields["caption"] = caption
        return _sent_message_id(
            await self._call(
                method,
                data=fields,
                files={
                    field_name: (
                        attachment.name,
                        attachment.content,
                        str(attachment.content_type),
                    )
                },
            ),
            context=method,
        )


# ── Helpers ────────────────────────────────────────────────────────────────────


_HARMLESS_RESPONSE_HEADERS = frozenset(
    {"content-length", "content-type", "date", "retry-after"}
)


def _sanitized_response_headers(
    headers: httpx.Headers, mask: SecretMask
) -> list[tuple[str, str]]:
    """Keep harmless rate-limit and content metadata headers, masked against the token."""
    return [
        (name, mask.text(value))
        for name, value in headers.multi_items()
        if (lowered := name.lower()) in _HARMLESS_RESPONSE_HEADERS
        or lowered.startswith("x-ratelimit-")
    ]


def _sanitize_httpx_request(request: httpx.Request, mask: SecretMask) -> httpx.Request:
    return httpx.Request(request.method, mask.text(str(request.url)))


def _masked_cause(exc: BaseException, mask: SecretMask) -> BaseException | None:
    cause = exc.__cause__
    if cause is None:
        return None
    if isinstance(cause, httpx.HTTPError):
        return _mask_httpx_error(cause, mask)
    if mask.text(str(cause)) == str(cause):
        return cause
    return RuntimeError(mask.text(str(cause)))


def _mask_httpx_error(exc: httpx.HTTPError, mask: SecretMask) -> httpx.HTTPError:
    """Return an httpx error of matching category without carrying the bot token."""
    message = mask.text(str(exc))
    try:
        sanitized_request: httpx.Request | None = _sanitize_httpx_request(
            exc.request, mask
        )
    except RuntimeError:
        sanitized_request = None
    if isinstance(exc, httpx.HTTPStatusError):
        req = sanitized_request or httpx.Request("GET", "https://api.telegram.org")
        return httpx.HTTPStatusError(
            message,
            request=req,
            response=httpx.Response(
                status_code=exc.response.status_code,
                headers=_sanitized_response_headers(exc.response.headers, mask),
                request=req,
            ),
        )
    if isinstance(exc, httpx.RequestError):
        return type(exc)(message, request=sanitized_request)
    return httpx.HTTPError(message)


async def _telegram_call(
    client: httpx.AsyncClient,
    token: str,
    method: str,
    *,
    params: Mapping[str, _TelegramQueryParam] | None = None,
    json: dict[str, object] | None = None,
    data: Mapping[str, str] | None = None,
    files: Mapping[str, _TelegramUploadPart] | None = None,
) -> object:
    """Decode the provider acknowledgement once for polling, media and sends."""
    mask = secret_mask((token,))
    writes_a_body = json is not None or data is not None or files is not None
    try:
        response = await client.request(
            "POST" if writes_a_body else "GET",
            _BASE_URL.format(token=token, method=method),
            params=dict(params) if params is not None else None,
            json=json,
            data=dict(data) if data is not None else None,
            files=dict(files) if files is not None else None,
        )
    except httpx.HTTPError as exc:
        raise _mask_httpx_error(exc, mask) from _masked_cause(exc, mask)
    try:
        response_data = _dict_object(response.json(), context=method)
    except ValueError:
        # A proxy/server refusal need not carry a Telegram JSON envelope.
        if response.status_code == 429 or response.status_code >= 500:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _mask_httpx_error(exc, mask) from _masked_cause(exc, mask)
        raise
    if response_data.get("ok") is not True:
        code = response_data.get("error_code", response.status_code)
        parameters = _str_dict(response_data.get("parameters"))
        retry_after = parameters.get("retry_after")
        category = (
            DeliveryErrorCategory.RATE_LIMITED
            if code == 429
            else DeliveryErrorCategory.AUTHENTICATION
            if code in {401, 403}
            else DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
            if isinstance(code, int) and 500 <= code < 600
            else DeliveryErrorCategory.PROVIDER_REJECTION
        )
        raise ProviderDeliveryError(
            ProviderDeliveryFailure(
                category=category,
                possibly_delivered=False,
                detail=mask.text(
                    f"Telegram {method} rejected: code={code} "
                    f"description={response_data.get('description')!r}"
                ),
                retry_after_seconds=(
                    float(retry_after)
                    if isinstance(retry_after, int | float)
                    and not isinstance(retry_after, bool)
                    and retry_after >= 0
                    else None
                ),
            )
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _mask_httpx_error(exc, mask) from _masked_cause(exc, mask)
    return response_data["result"]


async def enrich_telegram_event(
    event: IMEvent,
    *,
    client: httpx.AsyncClient,
    token: str,
) -> IMEvent:
    """Materialize all supported references before admitting any event content.

    A reference refused alone -- over the ingress limit, or a file `getFile`
    rejects, such as one over the Bot API's 20 MB download bound -- is carried
    as a refused item and the rest of the event is delivered, so the poll's
    offset advances past it. Any other failure propagates and is retried.
    """
    raw = _str_dict(event.raw)
    message = _str_dict(raw.get("message"))
    budget = IngressMediaBudget()
    attachments, refused = await receive_items(
        (
            reference.name or "attachment",
            partial(
                _download_telegram_reference,
                reference,
                client=client,
                token=token,
                budget=budget,
            ),
        )
        for reference in _message_media_refs(message)
    )
    return event.model_copy(
        update={
            "attachments": (*event.attachments, *attachments),
            "refused_items": (*event.refused_items, *refused),
        }
    )


async def _download_telegram_reference(
    reference: _TelegramMediaRef,
    *,
    client: httpx.AsyncClient,
    token: str,
    budget: IngressMediaBudget,
) -> InboundMessageAttachment:
    get_file = _dict_object(
        await _telegram_call(
            client, token, "getFile", params={"file_id": reference.file_id}
        ),
        context="getFile",
    )
    file_path = str(get_file.get("file_path") or "")
    if not file_path:
        raise InboundItemWithoutContent(
            f"Telegram getFile omitted file_path for {reference.file_id!r}"
        )
    try:
        payload = await read_bounded_media(
            client,
            _FILE_URL.format(token=token, file_path=file_path),
            budget=budget,
        )
    except httpx.HTTPError as exc:
        mask = secret_mask((token,))
        raise _mask_httpx_error(exc, mask) from _masked_cause(exc, mask)
    return frame_inbound_attachment(
        payload,
        name=reference.name or file_path.rsplit("/", maxsplit=1)[-1],
        content_type=reference.content_type,
    )


async def enrich_telegram_webhook_event(
    event: IMEvent,
    *,
    egress: HostConfiguredEgressFactory,
    token: str,
) -> IMEvent:
    async with host_configured_client(egress, TELEGRAM_SERVICE_ORIGIN) as client:
        return await enrich_telegram_event(event, client=client, token=token)


class _TelegramUpload(BaseModel):
    model_config = ConfigDict(frozen=True)

    media_kind: IMMediaKind


def _build_upload(attachment: ResolvedMessageAttachment) -> _TelegramUpload:
    media_kind = classify_media_kind(str(attachment.content_type))
    if media_kind in {IMMediaKind.VIDEO, IMMediaKind.VOICE}:
        raise NotImplementedError(
            "TelegramAdapter._build_upload: voice/video uploads are not declared "
            f"supported content_type={attachment.content_type!r} "
            f"resource_id={attachment.resource_id!r}"
        )
    return _TelegramUpload(media_kind=media_kind)


def parse_telegram_callback_query(
    callback_query: dict[str, Any],
) -> IMEvent | None:
    """Purely parse one committed Telegram callback payload."""

    pressed_message = _str_dict(callback_query.get("message"))
    chat = _str_dict(pressed_message.get("chat"))
    chat_id = str(chat.get("id", ""))
    action, separator, answered = str(callback_query.get("data") or "").partition("|")
    # The cards of earlier releases name no request.
    value, _, request_message_id = answered.partition("|")
    # Telegram gives each button press its own callback query id and repeats
    # it when it redelivers the update; the pressed message's id is shared by
    # every press of that card and is not the press's identity.
    callback_id = str(callback_query.get("id") or "")
    card_message_id = str(pressed_message.get("message_id") or "")
    if not chat_id or not callback_id or not card_message_id or not separator:
        return None
    sender_id, sender_name = _extract_callback_query_sender(callback_query)
    response: JsonObject
    option: JsonObject = {}
    if action == _OPTION_CALLBACK:
        if not value.isdecimal() or not request_message_id:
            return None
        option = {"selected_option": int(value)}
        response = {"intent": "choose_one", "selected_value": value}
    elif action == _CHOICE_CALLBACK:
        try:
            selected_value = _decode_callback_value(value)
        except ValueError:
            return None
        response = {"intent": "choose_one", "selected_value": selected_value}
    else:
        answer = APPROVAL_ANSWERS.get(action, {}).get(value)
        if answer is None:
            return None
        response = answer
    return IMEvent(
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_name,
        title=str(chat.get("title") or "").strip(),
        display_name=sender_name,
        text="",
        raw={
            "interaction_kind": "interaction_response",
            "response": response,
            **(
                {"request_message_id": request_message_id} if request_message_id else {}
            ),
            **option,
            **(
                {"review_shown_rules": True}
                if action == RULE_REVIEW and value == "change"
                else {}
            ),
        },
        event_id=f"callback_query:{callback_id}",
        reply_to_message_id=card_message_id,
    )


_CHAT_TYPES: dict[str, IMChatType] = {
    "private": IMChatType.DIRECT,
    "group": IMChatType.GROUP,
    "supergroup": IMChatType.GROUP,
}


def _chat_type(message: dict[str, Any]) -> IMChatType:
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return IMChatType.UNKNOWN
    return _CHAT_TYPES.get(str(chat.get("type") or ""), IMChatType.UNKNOWN)


def _mention_spans(message: dict[str, Any], text: str) -> tuple[str, ...]:
    """Return each `@name` Telegram itself marked as a mention, in order."""

    entities = message.get("entities") or message.get("caption_entities")
    if not isinstance(entities, list):
        return ()
    spans: list[str] = []
    for entity in entities:
        if not isinstance(entity, dict) or entity.get("type") != "mention":
            continue
        offset = entity.get("offset")
        length = entity.get("length")
        if not isinstance(offset, int) or not isinstance(length, int):
            continue
        if offset < 0 or length < 0:
            continue
        encoded = text.encode("utf-16-le")
        try:
            spans.append(
                encoded[offset * 2 : (offset + length) * 2].decode("utf-16-le")
            )
        except UnicodeDecodeError:
            continue
    return tuple(spans)


def _mentions_agent(
    message: dict[str, Any],
    text: str,
    agent_identity: str,
) -> bool | None:
    """Whether Telegram marked a mention of this bot's own username.

    Reading the entities rather than the text is what makes the answer about
    *this* bot: a message may open by naming somebody else, and a message that
    names the Agent may do so anywhere in the sentence. Without a resolved
    identity the question is unanswerable, and `None` says so.
    """

    handle = agent_identity.strip().lstrip("@").casefold()
    if not handle:
        return None
    return any(
        span.lstrip("@").casefold() == handle for span in _mention_spans(message, text)
    )


def parse_telegram_update(
    update: dict[str, Any],
    *,
    agent_identity: str = "",
) -> IMEvent | None:
    """Convert a raw Telegram update dict to an IMEvent.

    Returns None for non-message updates (edited_message, channel_post, etc.)
    or for messages without supported text or image/document content.

    ``agent_identity`` is this connection's own bot username. It is supplied by
    the caller — from a live `getMe` or from the committed gateway profile —
    because this function is also the committed webhook path's parser and may
    perform no lookup of its own.
    """
    message: dict[str, Any] | None = update.get("message")
    if message is None:
        return None
    chat = _str_dict(message.get("chat"))
    text: str = message.get("text") or message.get("caption") or ""
    if not text and not _message_media_refs(message):
        return None

    chat_id, sender_id, sender_name = _extract_chat_sender(message)

    reply_to = message.get("reply_to_message")
    reply_to_message_id = (
        str(reply_to.get("message_id") or "") if isinstance(reply_to, dict) else ""
    )

    return IMEvent(
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_name,
        title=str(chat.get("title") or "").strip(),
        display_name=sender_name,
        text=text,
        raw=update,
        topic_id=str(message.get("message_thread_id") or ""),
        message_id=str(message.get("message_id") or ""),
        event_id=str(update.get("update_id", "")),
        reply_to_message_id=reply_to_message_id,
        chat_type=_chat_type(message),
        mentions_agent=_mentions_agent(message, text, agent_identity),
    )


def _extract_callback_query_sender(callback_query: dict[str, Any]) -> tuple[str, str]:
    """Return (sender_id, sender_name) from a Telegram callback_query dict."""
    sender = _str_dict(callback_query.get("from"))
    sender_id = str(sender.get("id") or "")
    first = str(sender.get("first_name") or "")
    last = str(sender.get("last_name") or "")
    sender_name = f"{first} {last}".strip() or str(sender.get("username") or sender_id)
    return sender_id, sender_name


def _extract_chat_sender(message: dict[str, Any]) -> tuple[str, str, str]:
    """Return (chat_id, sender_id, sender_name) from a Telegram message dict."""
    chat: dict[str, Any] = message.get("chat", {})
    sender: dict[str, Any] = message.get("from", {})
    chat_id = str(chat.get("id", ""))
    sender_id = str(sender.get("id", ""))
    first = sender.get("first_name", "")
    last = sender.get("last_name", "")
    sender_name = f"{first} {last}".strip() or sender.get("username", sender_id)
    return chat_id, sender_id, sender_name


class _TelegramMediaRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    file_id: str
    name: str
    content_type: str


def _message_media_refs(message: dict[str, Any]) -> list[_TelegramMediaRef]:
    """Extract downloadable image/document media refs from a Telegram message.

    Voice/video/sticker are intentionally excluded — they are not representable
    as supported inbound attachments (no transcription pipeline).
    """
    refs: list[_TelegramMediaRef] = []
    photo = message.get("photo")
    if isinstance(photo, list) and photo:
        largest = photo[-1]
        if isinstance(largest, dict) and largest.get("file_id"):
            refs.append(
                _TelegramMediaRef(
                    file_id=str(largest["file_id"]),
                    name="photo.jpg",
                    content_type="image/jpeg",
                )
            )
    document = message.get("document")
    if isinstance(document, dict) and document.get("file_id"):
        refs.append(
            _TelegramMediaRef(
                file_id=str(document["file_id"]),
                name=str(document.get("file_name") or ""),
                content_type=str(
                    document.get("mime_type") or "application/octet-stream"
                ),
            )
        )
    return refs

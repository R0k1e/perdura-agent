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
  - backoff on network errors: uses SOURCE_RETRY_BACKOFF, waiting longer only
    when Telegram's rate limit states retry_after.
  - chat_id is stored as a str in IMEvent.chat_id (Telegram uses int64 IDs;
    str avoids overflow in JSON serialization and is consistent with IMAdapter).
  - sender_id / sender_name are taken from message.from (the sending user).
    In group chats, sender_id is the user, chat_id is the group.
  - raw: the full update dict is preserved for callers that need message_id,
    entities, reply_to, etc., plus a normalized ``quoted_text`` key when the
    message is a reply, so the transport layer recovers request refs without
    per-platform parsing.

Type-boundary rationale: Any in raw — Telegram update schema is defined by the external Telegram
Bot API protocol; the full dict is preserved, augmented only with the
normalized ``quoted_text`` reply projection.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx
from loguru import logger
from perdura.abi.json import JsonObject
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
    ProviderDeliveryPartialError,
)
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMEvent,
    IMMediaKind,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    InboundMessageAttachment,
    RefusedInboundItem,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormInteraction,
    FormKind,
    Interaction,
)
from perdura.plugins.builtin.telegram.permission_identity import (
    TELEGRAM_SERVICE_ORIGIN,
)
from perdura.plugins.gateway.common.attachments import (
    InboundItemWithoutContent,
    IngressMediaBudget,
    classify_media_kind,
    frame_inbound_attachment,
    read_bounded_media,
    refused_inbound_item,
)
from perdura.plugins.gateway.common.poll_failures import (
    PollFailureStreak,
    is_permanent_poll_failure,
)
from perdura.plugins.gateway.common.text_transform import chunk_text
from perdura.plugins.gateway.common.typing_heartbeat import TypingHeartbeat
from perdura.plugins.network_httpx import host_configured_client
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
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

# The answer each fixed button states, by callback action and value. The card
# builder and the callback parser both read this table, so a card cannot carry
# a button whose press parses to another answer, or to another intent than the
# request it renders.
_FIXED_CALLBACK_RESPONSES: dict[ApprovalKind, tuple[str, dict[str, JsonObject]]] = {
    ApprovalKind.APPROVAL: (
        "approval",
        {
            "approve": {"intent": "approval", "decision": "approve"},
            "always": {"intent": "approval", "decision": "always"},
            "deny": {"intent": "approval", "decision": "deny"},
        },
    ),
    ApprovalKind.CONFIRMATION: (
        "confirmation",
        {
            "confirm": {"intent": "confirmation", "confirmed": True},
            "cancel": {"intent": "confirmation", "confirmed": False},
        },
    ),
}


_RULE_REVIEW_CALLBACK = "rule_review"
_RULE_REVIEW_RESPONSES: dict[str, JsonObject] = {
    "change": {"intent": "approval", "decision": "always"},
    "keep": {"intent": "approval", "decision": "deny", "termination": "keep_blocked"},
}


def _telegram_interaction_callback(action: str, *, value: str) -> str:
    """Build one button's callback data: the action and the value it answers.

    The request is not named here. A press arrives with the message it was
    pressed on, and the request's delivery record resolves that message to the
    request, so the 64 bytes are spent on the answer alone.
    """

    encoded_value = (
        base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")
        if action == _CHOICE_CALLBACK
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


def _interaction_send_result(
    chat_id: str,
    result: dict[str, Any],
) -> IMSendResult:
    return IMSendResult(
        status=IMSendStatus.SENT,
        message_ref=IMMessageRef(
            platform="telegram",
            chat_id=chat_id,
            message_id=str(result.get("message_id") or ""),
        ),
        raw=result,
    )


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


def _supports_inline_choice(interaction: FormInteraction) -> bool:
    if interaction.form_kind is not FormKind.CHOOSE_ONE:
        return False
    if len(interaction.fields) != 1:
        return False
    first_field = interaction.fields[0]
    return len(first_field.options) > 0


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
    url = _BASE_URL.format(token=token, method="getMe")
    try:
        async with host_configured_client(egress, TELEGRAM_SERVICE_ORIGIN) as client:
            response = await client.get(url)
            payload = _str_dict(response.json())
    except httpx.HTTPError as exc:
        return Failure(
            f"[telegram.verify_connectivity] getMe transport error: "
            f"{type(exc).__name__}: {exc}"
        )
    if not payload.get("ok"):
        return Failure(
            "[telegram.verify_connectivity] getMe rejected the token: "
            f"{payload.get('description') or payload}"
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
        self._pending_event: IMEvent | None = None
        self._pending_offset: int | None = None
        self._stopped = False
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
        self._stopped = False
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
        self._stopped = True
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

    async def _send_attachments(
        self,
        chat_id: str,
        text: str,
        attachments: list[ResolvedMessageAttachment],
    ) -> IMSendResult:
        """Send supported local attachments, binding caption text to the first item."""
        chunks = _split_telegram_text(text)
        pending_caption = ""
        if len(text) <= _MAX_CAPTION_CHARS:
            pending_caption = text
            chunks = []
        message_id = ""
        try:
            for chunk in chunks:
                message_id = _sent_message_id(
                    await self._call(
                        "sendMessage", json={"chat_id": chat_id, "text": chunk}
                    ),
                    context="sendMessage",
                )
            for index, attachment in enumerate(attachments):
                message_id = await self._send_attachment(
                    chat_id,
                    attachment,
                    caption=pending_caption if index == 0 else "",
                )
        except Exception as error:
            if message_id:
                raise ProviderDeliveryPartialError(error) from error
            raise
        logger.debug(
            f"[telegram] sent attachments chat_id={chat_id!r} text_len={len(text)} "
            f"attachment_count={len(attachments)}"
        )
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="telegram", chat_id=chat_id, message_id=message_id
            ),
            raw={},
        )

    def require_interaction_supported(self, interaction: Interaction) -> None:
        if isinstance(interaction, ApprovalInteraction):
            return
        if isinstance(interaction, FormInteraction) and _supports_inline_choice(
            interaction
        ):
            return
        form_kind = (
            interaction.form_kind.value
            if isinstance(interaction, FormInteraction)
            else type(interaction).__name__
        )
        raise ValueError(
            "TelegramAdapter.require_interaction_supported: interaction has no "
            f"semantics-preserving native renderer; form_kind={form_kind!r}"
        )

    async def send_interaction(
        self,
        chat_id: str,
        request_message_id: str,
        interaction: Interaction,
    ) -> IMSendResult:
        """Render a neutral Interaction as a Telegram message with an inline keyboard.

        FORM(choice)  → question text + one button per option (callback_data encodes index).
        APPROVAL      → access-request text + Allow / Deny buttons.
        Unsupported forms fail closed because quoted text has no canonical
        request Message identity.

        callback_data carries the action and the value a button answers with.
        The request is named by the sent message itself: its id is the
        delivery's provider receipt, and a press states the message it was
        pressed on. A value that cannot fit Telegram's 64-byte callback limit
        fails closed; nothing is truncated and no process-local map is kept.
        """
        del request_message_id
        self.require_interaction_supported(interaction)
        if isinstance(interaction, FormInteraction):
            if _supports_inline_choice(interaction):
                first_field = interaction.fields[0] if interaction.fields else None
                question_text = (
                    first_field.description
                    if first_field is not None and first_field.description
                    else first_field.label
                    if first_field is not None
                    else interaction.title
                )
                text = f"[Form] {question_text}"
                row: list[dict[str, str]] = [
                    {
                        "text": option.label,
                        "callback_data": _telegram_interaction_callback(
                            _CHOICE_CALLBACK,
                            value=option.value,
                        ),
                    }
                    for option in (
                        first_field.options if first_field is not None else ()
                    )
                ]
                payload: dict[str, object] = {"chat_id": chat_id, "text": text}
                if row:
                    payload["reply_markup"] = {"inline_keyboard": [row]}
                result = _dict_object(
                    await self._call("sendMessage", json=payload),
                    context="sendMessage",
                )
                return _interaction_send_result(chat_id, result)

        if isinstance(interaction, ApprovalInteraction):
            request_kind = interaction.permission_kind_label
            lines = [
                f"[Permission request] {request_kind}",
                interaction.body,
            ]
            text = "\n".join(lines)
            callback_action, _ = _FIXED_CALLBACK_RESPONSES[interaction.approval_kind]
            if interaction.blocks:
                callback_action = _RULE_REVIEW_CALLBACK
                choices = (
                    (
                        "Change shown rules and their wider scope"
                        if any(block.broader for block in interaction.blocks)
                        else "Change shown rules",
                        "change",
                    ),
                    ("Keep blocked", "keep"),
                )
            elif interaction.approval_kind is ApprovalKind.CONFIRMATION:
                choices = (
                    (interaction.approve_label, "confirm"),
                    (interaction.deny_label, "cancel"),
                )
            else:
                choices = ((interaction.approve_label, "approve"),)
                if interaction.allow_always:
                    choices += ((interaction.always_label, "always"),)
                choices += ((interaction.deny_label, "deny"),)
            rows: list[list[dict[str, str]]] = (
                [
                    [
                        {
                            "text": label,
                            "callback_data": _telegram_interaction_callback(
                                callback_action, value=value
                            ),
                        }
                        for label, value in choices
                    ]
                ]
                if interaction.waits_for_decision
                else []
            )
            result = _dict_object(
                await self._call(
                    "sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "reply_markup": {"inline_keyboard": rows},
                    },
                ),
                context="sendMessage",
            )
            return _interaction_send_result(chat_id, result)

        raise TypeError(
            f"TelegramAdapter.send_interaction: unsupported interaction type={type(interaction).__name__}"
        )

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
        if request.attachments:
            return await self._send_attachments(
                request.chat_id,
                request.text,
                list(request.attachments),
            )
        raw_results: list[dict[str, Any]] = []
        try:
            for chunk in _split_telegram_text(request.text):
                payload: dict[str, object] = {
                    "chat_id": request.chat_id,
                    "text": chunk,
                }
                if request.reply_to is not None and request.reply_to.message_id:
                    payload["reply_to_message_id"] = int(request.reply_to.message_id)
                raw_results.append(
                    _dict_object(
                        await self._call("sendMessage", json=payload),
                        context="sendMessage",
                    )
                )
        except Exception as error:
            if raw_results:
                raise ProviderDeliveryPartialError(error) from error
            raise
        result = raw_results[-1] if raw_results else {}
        message_id = str(result.get("message_id") or "")
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="telegram",
                chat_id=request.chat_id,
                message_id=message_id,
            ),
            raw={"messages": raw_results},
        )

    async def events(self) -> AsyncIterator[IMEvent]:
        """Yield IMEvents from Telegram long polling.

        Runs until disconnect() is called or an unrecoverable error occurs.
        Applies exponential backoff on network/API errors in long-poll mode.
        """
        failures = 0
        streak = PollFailureStreak("telegram", secret=self._token)
        while not self._stopped:
            try:
                updates = await self._get_updates()
                for update in updates:
                    event = await self._event_from_update(update)
                    if event is not None:
                        self._pending_event = event
                        self._pending_offset = int(update["update_id"]) + 1
                        try:
                            yield event
                            if self._pending_event is not None:
                                raise RuntimeError(
                                    "Telegram event resumed before ingress acknowledgement"
                                )
                        finally:
                            self._pending_event = None
                            self._pending_offset = None
                    else:
                        self._offset = int(update["update_id"]) + 1
                streak.recovered()
                failures = 0
            except asyncio.CancelledError:
                break
            except (ProviderDeliveryError, httpx.HTTPError) as exc:
                failures += 1
                permanent = is_permanent_poll_failure(exc)
                delay = SOURCE_RETRY_BACKOFF.delay(failures)
                if isinstance(exc, ProviderDeliveryError):
                    delay = max(delay, exc.failure.retry_after_seconds or 0)
                streak.failed(
                    exc, retry_in=None if permanent else delay, permanent=permanent
                )
                if permanent:
                    raise
                await asyncio.sleep(delay)

    async def acknowledge(self, event: IMEvent) -> None:
        if self._pending_event is not event or self._pending_offset is None:
            raise ValueError("Telegram acknowledgement names no pending event")
        self._offset = self._pending_offset
        self._pending_event = None

    # ── Context manager ────────────────────────────────────────────────────

    async def __aenter__(self) -> TelegramAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    # ── Internal helpers ───────────────────────────────────────────────────

    async def _get_updates(self) -> list[dict[str, Any]]:
        """Read updates without acknowledging work the consumer has not accepted."""
        return await self._get_updates_with(
            offset=self._offset,
            timeout=self._poll_timeout,
        )

    async def _get_updates_with(
        self,
        *,
        offset: int,
        timeout: int,
    ) -> list[dict[str, Any]]:
        params: dict[str, _TelegramQueryParam] = {
            "offset": offset,
            "timeout": timeout,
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
    writes_a_body = json is not None or data is not None or files is not None
    response = await client.request(
        "POST" if writes_a_body else "GET",
        _BASE_URL.format(token=token, method=method),
        params=dict(params) if params is not None else None,
        json=json,
        data=dict(data) if data is not None else None,
        files=dict(files) if files is not None else None,
    )
    try:
        response_data = _dict_object(response.json(), context=method)
    except ValueError:
        # A proxy/server refusal need not carry a Telegram JSON envelope.
        if response.status_code == 429 or response.status_code >= 500:
            response.raise_for_status()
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
                detail=f"Telegram {method} rejected: code={code} description={response_data.get('description')!r}",
                retry_after_seconds=(
                    float(retry_after)
                    if isinstance(retry_after, int | float)
                    and not isinstance(retry_after, bool)
                    and retry_after >= 0
                    else None
                ),
            )
        )
    response.raise_for_status()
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
    references = _message_media_refs(message)
    budget = IngressMediaBudget()
    attachments: list[InboundMessageAttachment] = []
    refused: list[RefusedInboundItem] = []
    for reference in references:
        try:
            attachments.append(
                await _download_telegram_reference(
                    reference, client=client, token=token, budget=budget
                )
            )
        except Exception as error:
            refusal = refused_inbound_item(reference.name or "attachment", error)
            if refusal is None:
                raise
            refused.append(refusal)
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
    payload = await read_bounded_media(
        client,
        _FILE_URL.format(token=token, file_path=file_path),
        budget=budget,
    )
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


def _split_telegram_text(text: str) -> list[str]:
    return chunk_text(text, _MAX_TEXT_CHARS)


def parse_telegram_callback_query(
    callback_query: dict[str, Any],
) -> IMEvent | None:
    """Purely parse one committed Telegram callback payload."""

    pressed_message = _str_dict(callback_query.get("message"))
    chat = _str_dict(pressed_message.get("chat"))
    chat_id = str(chat.get("id", ""))
    action, separator, value = str(callback_query.get("data") or "").partition("|")
    # Telegram gives each button press its own callback query id and repeats
    # it when it redelivers the update; the pressed message's id is shared by
    # every press of that card and is not the press's identity. It is the
    # press's reference to its request: the card was delivered as that message.
    callback_id = str(callback_query.get("id") or "")
    card_message_id = str(pressed_message.get("message_id") or "")
    if not chat_id or not callback_id or not card_message_id or not separator:
        return None
    sender_id, sender_name = _extract_callback_query_sender(callback_query)
    response: JsonObject
    if action == _CHOICE_CALLBACK:
        try:
            selected_value = _decode_callback_value(value)
        except ValueError:
            return None
        response = {"intent": "choose_one", "selected_value": selected_value}
    elif action == _RULE_REVIEW_CALLBACK:
        selected_response = _RULE_REVIEW_RESPONSES.get(value)
        if selected_response is None:
            return None
        response = selected_response
    else:
        fixed_response = next(
            (
                answers.get(value)
                for fixed_action, answers in _FIXED_CALLBACK_RESPONSES.values()
                if fixed_action == action
            ),
            None,
        )
        if fixed_response is None:
            return None
        response = fixed_response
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
                {"review_shown_rules": True}
                if action == _RULE_REVIEW_CALLBACK and value == "change"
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
    reply_to_message_id = ""
    quoted_text = ""
    if isinstance(reply_to, dict):
        reply_to_message_id = str(reply_to.get("message_id") or "")
        reply_body = reply_to.get("text") or reply_to.get("caption")
        if isinstance(reply_body, str):
            quoted_text = reply_body.strip()

    # Normalize the quoted reply text into the raw envelope so the transport
    # layer can recover a request ref without platform-specific parsing.
    raw: dict[str, Any] = (
        {**update, "quoted_text": quoted_text} if quoted_text else update
    )

    return IMEvent(
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_name,
        title=str(chat.get("title") or "").strip(),
        display_name=sender_name,
        text=text,
        raw=raw,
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

"""FeiShuAdapter — IMAdapter implementation backed by the Feishu/Lark Bot API.

Transport:
  - WebSocket only: Feishu WSClient long-connection. No public URL required;
    works in any network environment including localhost. The SDK handles
    reconnect and heartbeat internally.
  - SDK identity, send and WebSocket connections are opened by ``lark_oapi``
    itself: ``lark_oapi.core.http.Transport``
    calls ``requests.request`` / ``httpx.AsyncClient`` as module-level
    statics, and ``lark_oapi.ws.client`` calls ``websockets.connect`` with a
    fixed keyword set. The SDK exposes no transport, socket or client seam to
    inject one, and the egress port yields a byte stream rather than a socket,
    so moving this path means replacing the SDK with a Feishu client written
    against the shared adapter. Inbound resource bodies stream through Host
    egress and the shared ingress byte budget; the SDK supplies authentication
    only. Device-flow app registration uses Host egress independently.

The lark-oapi WSClient owns access-token refresh, reconnect, and heartbeat.
Its dedicated thread waits for canonical acceptance before replying to each
provider callback. Canonical ingress owns duplicate identity.

Type-boundary rationale: Any in send() response and lark-oapi SDK types.
  The lark-oapi SDK returns untyped dict-like response objects.  The actual
  response schema is defined by the external Feishu API protocol — category (3)
  per CLAUDE.md §II (cross-process/network boundary, external protocol).
"""

import asyncio
import concurrent.futures
import importlib.machinery
import importlib.util
import io
import json
import threading
from collections.abc import AsyncIterator, Callable, Coroutine
from contextvars import Context
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from types import CodeType, ModuleType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import anyio
import anyio.to_thread
import httpx
from loguru import logger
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
    IMDirectConversation,
    IMEvent,
    IMMediaKind,
    IMMessageRef,
    IMRole,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    InboundMessageAttachment,
    IngressQueueConfigPort,
    RefusedInboundItem,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_presence import IMBotIdentity, IMInboundActivityRecorder
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormInteraction,
    FormKind,
    Interaction,
)
from perdura.plugins.builtin.feishu.permission_identity import (
    feishu_permission_identity,
)
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr
from perdura.plugins.builtin.feishu.sdk_import import load_feishu_sdk
from perdura.plugins.builtin.feishu.sdk_import import package as _feishu_package
from perdura.plugins.gateway.common.attachments import (
    IngressMediaBudget,
    classify_media_kind,
    frame_inbound_attachment,
    read_bounded_response,
    refused_inbound_item,
)
from perdura.plugins.gateway.common.ingress_acceptance import IngressAcceptance
from perdura.plugins.gateway.common.ingress_queue import enqueue_with_policy
from perdura.plugins.network_httpx import host_configured_client
from pydantic import BaseModel, ConfigDict
from returns.result import Failure, Result, Success

# The SDK stays unloaded until the first call that needs it. The type checker
# sees the SDK types; every runtime name is the same deferred binding, and
# resolving one joins the single in-flight import. Constants used through
# ``resolve()`` stay bindings in both views so construction does not import.
if TYPE_CHECKING:
    import lark_oapi as lark
    from lark_oapi.api.auth.v3 import (
        InternalTenantAccessTokenRequest,
        InternalTenantAccessTokenRequestBody,
    )
    from lark_oapi.api.contact.v3 import GetUserRequest
    from lark_oapi.api.im.v1 import (  # Type-boundary rationale: must import from the internal module path; not re-exported via lark.im.v1 namespace. Category (1): third-party SDK lacks top-level type export.
        CreateFileRequest,
        CreateFileRequestBody,
        CreateImageRequest,
        CreateImageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
        CreateMessageResponse,
        GetChatRequest,
        GetMessageRequest,
        GetMessageResourceRequest,
        ListChatRequest,
        P2ImMessageReceiveV1,
    )
    from lark_oapi.channel.bot_identity import fetch_bot_identity
    from lark_oapi.core.model import RequestOption
    from lark_oapi.core.token import verify
    from lark_oapi.event.callback.model.p2_card_action_trigger import (  # Type-boundary rationale: P2CardActionTrigger/P2CardActionTriggerResponse are not re-exported via the top-level lark namespace; must import from the internal module path. Category (1): third-party SDK lacks top-level type export.
        P2CardActionTrigger,
        P2CardActionTriggerResponse,
    )
else:
    lark = _feishu_package()
    InternalTenantAccessTokenRequest = _feishu_attr(
        "api.auth.v3.InternalTenantAccessTokenRequest"
    )
    InternalTenantAccessTokenRequestBody = _feishu_attr(
        "api.auth.v3.InternalTenantAccessTokenRequestBody"
    )
    GetUserRequest = _feishu_attr("api.contact.v3.GetUserRequest")
    CreateFileRequest = _feishu_attr("api.im.v1.CreateFileRequest")
    CreateFileRequestBody = _feishu_attr("api.im.v1.CreateFileRequestBody")
    CreateImageRequest = _feishu_attr("api.im.v1.CreateImageRequest")
    CreateImageRequestBody = _feishu_attr("api.im.v1.CreateImageRequestBody")
    CreateMessageRequest = _feishu_attr("api.im.v1.CreateMessageRequest")
    CreateMessageRequestBody = _feishu_attr("api.im.v1.CreateMessageRequestBody")
    CreateMessageResponse = _feishu_attr("api.im.v1.CreateMessageResponse")
    GetChatRequest = _feishu_attr("api.im.v1.GetChatRequest")
    GetMessageRequest = _feishu_attr("api.im.v1.GetMessageRequest")
    GetMessageResourceRequest = _feishu_attr("api.im.v1.GetMessageResourceRequest")
    ListChatRequest = _feishu_attr("api.im.v1.ListChatRequest")
    P2ImMessageReceiveV1 = _feishu_attr("api.im.v1.P2ImMessageReceiveV1")
    fetch_bot_identity = _feishu_attr("channel.bot_identity.fetch_bot_identity")
    RequestOption = _feishu_attr("core.model.RequestOption")
    verify = _feishu_attr("core.token.verify")
    P2CardActionTrigger = _feishu_attr(
        "event.callback.model.p2_card_action_trigger.P2CardActionTrigger"
    )
    P2CardActionTriggerResponse = _feishu_attr(
        "event.callback.model.p2_card_action_trigger.P2CardActionTriggerResponse"
    )

# Evaluated as an alias, so an annotation does not load ``lark.Client``.
type _LarkClient = lark.Client

INTERNAL_ERROR = _feishu_attr("ws.const.INTERNAL_ERROR")
SYSTEM_BUSY = _feishu_attr("ws.const.SYSTEM_BUSY")
ServerException = _feishu_attr("ws.exception.ServerException")


def _feishu_exception_type(binding: object) -> type[BaseException]:
    """Return the SDK exception class from its deferred binding."""

    resolve = getattr(binding, "resolve", None)
    resolved = resolve() if callable(resolve) else binding
    if isinstance(resolved, type) and issubclass(resolved, BaseException):
        return resolved
    raise TypeError("Feishu SDK exception binding did not resolve to an exception type")


# ── lark WSClient per-instance event-loop isolation ───────────────────────────
#
# lark_oapi.ws.client binds a single module-global event loop at import time
# (`loop = asyncio.get_event_loop()`) and resolves it by name on every
# loop.create_task / loop.run_until_complete in start/_connect/_receive/_reconnect.
# That global makes lark a one-WSClient-per-process library and, imported under
# the app's running uvloop, captures the *main* loop (so start() would raise "this
# event loop is already running"). Each FeiShuAdapter instead loads its own
# private copy of the module, so its WSClient drives a loop owned solely by this
# connection's internal WS thread — no shared global is ever mutated. Sibling
# modules (protobuf frames, event types, websockets) come from the import cache,
# so event dispatch and isinstance checks stay compatible across copies.

_WS_CLIENT_MODULE_NAME = "lark_oapi.ws.client"
_CONVERSATION_IDENTITY_LOOKUP_TIMEOUT_SECONDS = 3.0


def _load_ws_client_code() -> tuple[CodeType, str]:
    spec = importlib.util.find_spec(_WS_CLIENT_MODULE_NAME)
    if spec is None or not isinstance(
        spec.loader, importlib.machinery.SourceFileLoader
    ):
        raise ImportError(
            "FeiShuAdapter: lark_oapi.ws.client requires a source module loader"
        )
    code = spec.loader.get_code(_WS_CLIENT_MODULE_NAME)
    if code is None:
        raise ImportError("FeiShuAdapter: lark_oapi.ws.client code is unavailable")
    if spec.origin is None:
        raise ImportError("FeiShuAdapter: lark_oapi.ws.client origin is unavailable")
    return code, spec.origin


_WS_CLIENT_CODE: CodeType | None = None
_WS_CLIENT_ORIGIN: str | None = None
_CACHED_WS_CLIENT_SPEC: importlib.machinery.ModuleSpec | None = None
_ws_client_lock = threading.Lock()


class _CachedWSClientLoader(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        if fullname != _WS_CLIENT_MODULE_NAME:
            raise ImportError(
                "FeiShuAdapter: cached WebSocket loader received unexpected "
                f"module={fullname!r}"
            )
        if _WS_CLIENT_CODE is None:
            raise ImportError("FeiShuAdapter: lark_oapi.ws.client code is unavailable")
        return _WS_CLIENT_CODE


_CACHED_WS_CLIENT_LOADER: _CachedWSClientLoader | None = None


def _ensure_ws_client() -> tuple[_CachedWSClientLoader, importlib.machinery.ModuleSpec]:
    """Capture the SDK websocket source on first use, after the shared import.

    The SDK import runs before this lock, so a caller already inside the
    import does not wait on the loader that needs it.
    """

    global _WS_CLIENT_CODE, _WS_CLIENT_ORIGIN
    global _CACHED_WS_CLIENT_LOADER, _CACHED_WS_CLIENT_SPEC
    load_feishu_sdk()
    with _ws_client_lock:
        if _CACHED_WS_CLIENT_LOADER is not None and _CACHED_WS_CLIENT_SPEC is not None:
            return _CACHED_WS_CLIENT_LOADER, _CACHED_WS_CLIENT_SPEC
        code, origin = _load_ws_client_code()
        _WS_CLIENT_CODE, _WS_CLIENT_ORIGIN = code, origin
        loader = _CachedWSClientLoader(_WS_CLIENT_MODULE_NAME, origin)
        spec = importlib.util.spec_from_file_location(
            _WS_CLIENT_MODULE_NAME,
            origin,
            loader=loader,
        )
        if spec is None:
            raise ImportError(
                "FeiShuAdapter: cached lark_oapi.ws.client spec is unavailable"
            )
        _CACHED_WS_CLIENT_LOADER = loader
        _CACHED_WS_CLIENT_SPEC = spec
        return loader, spec


def load_websocket_client_module() -> ModuleType:
    """Load an isolated SDK websocket runtime for one adapter connection."""
    loader, spec = _ensure_ws_client()
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# Cap reconnect-backfill paging so a very long outage cannot spin unbounded REST
# calls; 10 pages x 50 = 500 most-recent-since-high-water messages per chat.
_WEBSOCKET_READINESS_TIMEOUT_SECONDS = 15.0


class FeishuDiscard(StrEnum):
    """Why the adapter discarded one inbound Feishu event before ingress."""

    MISSING_EVENT = "missing_event"
    MISSING_MESSAGE_ID = "missing_message_id"
    UNSUPPORTED_MESSAGE_TYPE = "unsupported_message_type"
    UNREADABLE_CONTENT = "unreadable_content"
    EMPTY_CONTENT = "empty_content"
    CARD_ACTION_INCOMPLETE = "card_action_incomplete"
    CARD_ACTION_UNIDENTIFIED = "card_action_without_event_id"
    CARD_FORM_EMPTY = "card_form_empty"
    CARD_ACTION_UNKNOWN = "card_action_unknown"


# The AppLink that opens a chat with a bot, per brand
# (open.feishu.cn and open.larksuite.com, "Open a bot").
_BOT_APPLINK = {
    "feishu": "https://applink.feishu.cn/client/bot/open?appId=",
    "lark": "https://applink.larksuite.com/client/bot/open?appId=",
}


class FeiShuWebSocketStartupFailure(RuntimeError):
    """Typed startup failure projected to gateway runtime status."""

    def __init__(self, message: str, *, guide: str) -> None:
        super().__init__(message)
        self.guide = guide


@dataclass(eq=False)
class _WebSocketConnection:
    host_loop: asyncio.AbstractEventLoop
    readiness: asyncio.Future[None]
    failure: asyncio.Future[None]
    stopped: threading.Event = field(default_factory=threading.Event)
    shutdown: asyncio.Event = field(default_factory=asyncio.Event)
    sdk_shutdown: asyncio.Event = field(default_factory=asyncio.Event)
    loop_lock: threading.Lock = field(default_factory=threading.Lock)
    startup_task: asyncio.Task[object] | None = None
    loop: asyncio.AbstractEventLoop | None = None
    thread: threading.Thread | None = None
    ready_once: bool = False
    sdk_running: bool = True
    cleanup_error: Exception | None = None

    def stop(self) -> None:
        """Stop from the Host loop and deliver cancellation to the SDK loop."""
        with self.loop_lock:
            if self.stopped.is_set():
                return
            self.stopped.set()
            self.shutdown.set()
            loop = self.loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._cancel_sdk_tasks)

    def _cancel_sdk_tasks(self) -> None:
        self.sdk_shutdown.set()
        if self.sdk_running:
            for task in asyncio.all_tasks():
                task.cancel()

    def create_task[TaskResult](
        self,
        loop: asyncio.AbstractEventLoop,
        coroutine: Coroutine[object, object, TaskResult],
        *,
        name: str | None = None,
        context: Context | None = None,
    ) -> asyncio.Task[TaskResult]:
        task = asyncio.Task(coroutine, loop=loop, name=name, context=context)
        if self.sdk_running and self.stopped.is_set():
            task.cancel()
        return task


# ── Connectivity probe (server-side, no user message) ─────────────────────────


# Which group traffic reaches Perdura is decided by the app's granted message
# scopes, before Perdura sees anything. Without saying so, an empty group history
# reads as a defect rather than as the default scope working as designed. This
# states the rule and the remedy; it does not claim to have read this app's
# actual grant, which the credential probe cannot see.
_GROUP_SCOPE_NOTE = (
    "Group scope: the default message scope forwards only messages that @ the "
    "bot. Grant the broader group-message scope to read the rest of a group's "
    "conversation."
)


def _verify_feishu_blocking(
    app_id: str,
    app_secret: str,
) -> Result[IMConnectivityProof, str]:
    client = (
        lark.Client.builder()
        .app_id(app_id)
        .app_secret(app_secret)
        .log_level(lark.LogLevel.WARNING)
        .build()
    )
    token_request = (
        InternalTenantAccessTokenRequest.builder()
        .request_body(
            InternalTenantAccessTokenRequestBody.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .build()
        )
        .build()
    )
    token_response: Any = client.auth.v3.tenant_access_token.internal(
        token_request
    )  # Type-boundary rationale: lark SDK sync; category 3
    if not token_response.success():
        return Failure(
            "[feishu.verify_connectivity] tenant_access_token exchange failed "
            f"code={token_response.code} msg={token_response.msg}"
        )
    # Scope bonus: listing chats proves the im:chat scope is granted. An empty
    # list still counts as connected — a fresh bot is in no chats yet.
    chat_request = ListChatRequest.builder().page_size(20).build()
    chat_response: Any = client.im.v1.chat.list(
        chat_request
    )  # Type-boundary rationale: lark SDK sync; category 3
    if chat_response.success():
        items = getattr(getattr(chat_response, "data", None), "items", None) or []
        return Success(
            IMConnectivityProof(
                level=IMConnectivityLevel.SCOPE_VERIFIED,
                account_identity=feishu_permission_identity(app_id),
                authenticated_credential_fields=("app_secret",),
                summary=(
                    "Feishu credentials valid; bot is a member of "
                    f"{len(items)} chat(s). New chats bind as users message the "
                    f"bot. {_GROUP_SCOPE_NOTE}"
                ),
            )
        )
    return Success(
        IMConnectivityProof(
            level=IMConnectivityLevel.CREDENTIAL_VALID,
            account_identity=feishu_permission_identity(app_id),
            authenticated_credential_fields=("app_secret",),
            summary=(
                "Feishu credentials valid (tenant_access_token minted); im:chat "
                f"scope not granted (chat.list code={chat_response.code}), so a "
                f"session binds when the user first messages the bot. "
                f"{_GROUP_SCOPE_NOTE}"
            ),
        )
    )


async def verify_feishu_connectivity(
    app_id: str,
    app_secret: str,
) -> Result[IMConnectivityProof, str]:
    """Prove the bot is wired without any user message.

    tenant_access_token exchange validates the credential; im.v1.chat.list adds
    scope-level proof (member chats) when the im:chat scope is present.
    """
    if not app_id.strip() or not app_secret.strip():
        return Failure(
            "[feishu.verify_connectivity] app_id/app_secret missing from setup fields"
        )
    return await anyio.to_thread.run_sync(_verify_feishu_blocking, app_id, app_secret)


# ── FeiShuAdapter ──────────────────────────────────────────────────────────────


class FeiShuAdapter:
    """IMAdapter backed by the Feishu/Lark Bot API over WebSocket.

    Args:
        app_id:       Feishu application ID from the configured gateway profile.
        app_secret:   Feishu application secret from the configured gateway profile.
        encrypt_key:  Feishu encryption key for event payload decryption.
                      Required when the app's event subscription has Encrypt Key set.
        verification_token: Feishu event verification token (optional).

    Usage::

        adapter = FeiShuAdapter(
            egress=egress,
            app_id="app_id_value",
            app_secret="app_secret_value",  # pragma: allowlist secret
            queue_config=runtime_config.ingress_queues.feishu,
        )
        async with adapter:
            async for event in adapter.events():
                await adapter.send(IMSendRequest(chat_id=event.chat_id, text="reply"))
    """

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        *,
        egress: HostConfiguredEgressFactory,
        encrypt_key: str = "",
        verification_token: str = "",
        platform: str = "feishu",
        connection_name: str = "",
        queue_config: IngressQueueConfigPort,
        brand: str = "feishu",
    ) -> None:
        resolved_app_id = (app_id or "").strip()
        resolved_app_secret = (app_secret or "").strip()
        if not resolved_app_id or not resolved_app_secret:
            raise ValueError(
                "FeiShuAdapter: app_id and app_secret must be supplied by the "
                f"configured gateway profile; app_id={app_id!r} "
                f"app_secret_configured={bool(app_secret)!r} "
                f"connection_name={connection_name!r}"
            )
        self._app_id = resolved_app_id
        self._egress = egress
        self._app_secret = resolved_app_secret
        self._encrypt_key = encrypt_key
        self._verification_token = verification_token
        self._platform = platform
        self._connection_name = connection_name
        self._queue_config = queue_config

        self._queue: asyncio.Queue[IMEvent] = asyncio.Queue(
            maxsize=queue_config.maxsize
        )
        self._acceptance = IngressAcceptance[IMEvent]()
        self._bridge_lock = threading.Lock()
        self._bridge_future: concurrent.futures.Future[None] | None = None
        self._ingress_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # The alias is not evaluated here, so construction does not import the SDK.
        self._client: _LarkClient | None = None
        self._connection: _WebSocketConnection | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._ingress_client: _LarkClient | None = None
        self._media_client: httpx.AsyncClient | None = None
        self._send_lock = asyncio.Lock()
        self._stopped = False
        self._agent_identity = ""
        self._bot_name = ""
        self._brand = "lark" if brand.strip().lower() == "lark" else "feishu"
        self._activity: IMInboundActivityRecorder | None = None

    # ── IMAdapter lifecycle ────────────────────────────────────────────────────

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return feishu_permission_identity(self._app_id)

    async def connect(self) -> None:
        """Authenticate and start receiving events."""
        async with self._lifecycle_lock:
            if self._connection is not None:
                return
            try:
                await self._connect()
            except BaseException:
                if self._connection is not None:
                    self._connection.startup_task = None
                with anyio.CancelScope(shield=True):
                    await self._release_connection()
                raise

    async def _connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopped = False
        self._queue = asyncio.Queue(maxsize=self._queue_config.maxsize)
        connection = _WebSocketConnection(
            self._loop, self._loop.create_future(), self._loop.create_future()
        )
        connection.startup_task = asyncio.current_task()
        self._connection = connection

        self._client = (
            lark.Client.builder()
            .app_id(self._app_id)
            .app_secret(self._app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self._ingress_client = (
            lark.Client.builder()
            .app_id(self._app_id)
            .app_secret(self._app_secret)
            .timeout(_CONVERSATION_IDENTITY_LOOKUP_TIMEOUT_SECONDS)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self._media_client = host_configured_client(
            self._egress, self._client.config.domain
        )

        self._agent_identity = await self._resolve_agent_identity()

        await asyncio.wait_for(
            self._start_websocket(),
            timeout=_WEBSOCKET_READINESS_TIMEOUT_SECONDS,
        )
        connection.startup_task = None

        logger.info(f"[feishu] connected app_id={self._app_id!r}")

    async def _resolve_agent_identity(self) -> str:
        """Return this bot's own open_id, or empty when it cannot be resolved.

        Group mention attribution compares against it, so it is resolved once
        here rather than per event. A failure is not fatal: an unresolved
        identity makes every group message read as addressed, which is the
        behaviour that never withholds a message from the Agent.
        """

        client = self._ingress_client
        config = None if client is None else client.config
        if config is None:
            logger.warning("[feishu] bot identity unresolved; client is not configured")
            return ""
        try:
            identity = await fetch_bot_identity(config)
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning(f"[feishu] bot identity unresolved; error={error!r}")
            return ""
        if identity is None:
            logger.warning("[feishu] bot identity unresolved; provider returned none")
            return ""
        self._bot_name = identity.name or ""
        return identity.open_id

    # ── Presence ──────────────────────────────────────────────────────────────

    def record_inbound_activity(self, recorder: IMInboundActivityRecorder) -> None:
        self._activity = recorder

    def bot_identity(self) -> IMBotIdentity:
        return IMBotIdentity(
            name=self._bot_name,
            app_id=self._app_id,
            open_url=f"{_BOT_APPLINK[self._brand]}{self._app_id}",
        )

    def _discard(self, reason: FeishuDiscard) -> None:
        """State one discarded inbound event: never its content."""

        logger.info(
            "[feishu] inbound event discarded platform={!r} profile={!r} "
            "app_id={!r} reason={!r}",
            self._platform,
            self._connection_name,
            self._app_id,
            reason.value,
        )
        if self._activity is not None:
            self._activity.received()
            self._activity.dropped(reason.value)

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation | None:
        """Write first to the person who scanned the setup QR.

        ``person`` is the open_id the QR registration recorded for them.
        Sending to an open_id opens the direct conversation with that person;
        the response names it.
        """

        response = await self._create_message(
            self._require_connected_client(),
            person,
            "text",
            {"text": text},
            receive_id_type="open_id",
            idempotency_key=idempotency_key,
        )
        data = getattr(response, "data", None)
        chat_id = str(getattr(data, "chat_id", "") or "")
        message_id = str(getattr(data, "message_id", "") or "")
        if not chat_id or not message_id:
            raise RuntimeError(
                "[feishu] greeting response names no conversation "
                f"chat_id_present={bool(chat_id)!r} message_id_present={bool(message_id)!r}"
            )
        return IMDirectConversation(chat_id=chat_id, message_id=message_id)

    async def disconnect(self) -> None:
        """Stop admission, release admitted work and join the owned SDK thread."""
        self._stopped = True
        connection = self._connection
        if connection is not None:
            startup_task = connection.startup_task
            connection.startup_task = None
            if startup_task is not None and startup_task is not asyncio.current_task():
                startup_task.cancel()
            connection.stop()
            if not connection.readiness.done():
                connection.readiness.cancel()
        with anyio.CancelScope(shield=True):
            async with self._lifecycle_lock:
                await self._release_connection()
        logger.info("[feishu] disconnected")

    async def _release_connection(self) -> None:
        self._stopped = True
        with self._bridge_lock:
            bridge_future = self._bridge_future
            if bridge_future is not None:
                bridge_future.cancel()
        ingress_task = self._ingress_task
        if ingress_task is not None:
            await asyncio.gather(ingress_task, return_exceptions=True)
        connection = self._connection
        if connection is not None:
            connection.stop()
            if connection.thread is not None:
                await anyio.to_thread.run_sync(connection.thread.join)
            for future in (connection.readiness, connection.failure):
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()
        media_client = self._media_client
        self._media_client = None
        if media_client is not None:
            await media_client.aclose()
        self._ingress_client = None
        self._connection = None
        self._client = None
        self._loop = None
        if connection is not None and connection.cleanup_error is not None:
            raise connection.cleanup_error

    async def send(
        self,
        request: IMSendRequest,
    ) -> IMSendResult:
        """Send *request.text* and any attachments to *request.chat_id*."""
        client = self._require_connected_client()
        if request.attachments:
            return await self._send_with_attachments(client, request)
        response = await self._create_message(
            client, request.chat_id, "text", {"text": request.text}
        )
        logger.debug(
            f"[feishu] sent chat_id={request.chat_id!r} text_len={len(request.text)}"
        )
        return self._text_send_result(request, response)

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
            "FeiShuAdapter.require_interaction_supported: interaction has no "
            f"semantics-preserving native renderer; form_kind={form_kind!r}"
        )

    async def send_interaction(
        self,
        chat_id: str,
        request_message_id: str,
        interaction: Interaction,
    ) -> IMSendResult:
        """Render a neutral ``Interaction`` as a Feishu interactive card and send it.

        Implements ``InteractionRenderingAdapter.send_interaction``.  Each
        ``Interaction`` kind maps to a dedicated Feishu card layout:

        - ``FormInteraction`` choice forms → header "Form" + option buttons (primary).
        - ``ApprovalInteraction`` → header "Permission request" + Allow/Deny buttons.
        - unsupported ``FormInteraction`` shapes fail closed.

        Button ``value`` dicts carry ``action`` + routing fields so that
        ``on_card_action`` can route the postback correctly.
        """
        self.require_interaction_supported(interaction)
        if isinstance(interaction, FormInteraction):
            if _supports_inline_choice(interaction):
                card = build_choice_card(
                    interaction,
                    request_message_id=request_message_id,
                    chat_id=chat_id,
                    platform=self._platform,
                    connection_name=self._connection_name,
                )
                response = await self._create_message(
                    self._require_connected_client(),
                    chat_id,
                    "interactive",
                    card,
                )
                return self._text_send_result(
                    IMSendRequest(chat_id=chat_id, text=interaction.title),
                    response,
                )
        if isinstance(interaction, ApprovalInteraction):
            card = build_approval_card(
                interaction,
                request_message_id=request_message_id,
                chat_id=chat_id,
                platform=self._platform,
                connection_name=self._connection_name,
            )
            response = await self._create_message(
                self._require_connected_client(),
                chat_id,
                "interactive",
                card,
            )
            return self._text_send_result(
                IMSendRequest(chat_id=chat_id, text=interaction.title),
                response,
            )
        raise TypeError(
            f"FeiShuAdapter.send_interaction: unsupported interaction type={type(interaction).__name__}"
        )

    async def _send_with_attachments(
        self,
        client: _LarkClient,
        request: IMSendRequest,
    ) -> IMSendResult:
        """Send leading text (if any) then one message per attachment.

        Feishu image/file messages carry no caption, so text is delivered as its
        own preceding text message — mirroring the platform's native behaviour.
        A file that cannot be uploaded is named in the text, the rest arrives,
        and the delivery then fails with the reason.
        """
        parts: list[tuple[str, dict[str, object]]] = []
        text = [request.text] if request.text or not request.attachments else []
        refused: Exception | None = None
        for attachment in request.attachments:
            try:
                parts.append(await self._upload_attachment(client, attachment))
            except Exception as error:
                refused = refused or error
                text.append(f"[This file could not be sent: {attachment.name}]")
        if text:
            parts.insert(0, ("text", {"text": "\n\n".join(text)}))
        last_response = None
        sent_any = False
        for msg_type, content in parts:
            try:
                last_response = await self._create_message(
                    client, request.chat_id, msg_type, content
                )
                sent_any = True
            except Exception as error:
                if sent_any:
                    raise ProviderDeliveryPartialError(error) from error
                raise
        if refused is not None:
            if sent_any:
                raise ProviderDeliveryPartialError(refused) from refused
            raise refused
        logger.debug(
            f"[feishu] sent attachments chat_id={request.chat_id!r} "
            f"text_len={len(request.text)} attachment_count={len(request.attachments)}"
        )
        if last_response is None:
            raise RuntimeError(
                "[feishu] _send_with_attachments produced no message "
                f"chat_id={request.chat_id!r} attachment_count={len(request.attachments)}"
            )
        return self._text_send_result(request, last_response)

    async def _upload_attachment(
        self,
        client: _LarkClient,
        attachment: ResolvedMessageAttachment,
    ) -> tuple[str, dict[str, object]]:
        """Upload one attachment and return its (msg_type, content) for a message."""
        media_kind = classify_media_kind(str(attachment.content_type))
        payload = attachment.content
        if media_kind is IMMediaKind.IMAGE:
            image_key = await anyio.to_thread.run_sync(
                self._upload_image_sync, client, payload
            )
            return "image", {"image_key": image_key}
        file_name = attachment.name
        file_key = await anyio.to_thread.run_sync(
            self._upload_file_sync, client, payload, file_name
        )
        return "file", {"file_key": file_key}

    @staticmethod
    def _upload_image_sync(client: _LarkClient, payload: bytes) -> str:
        request = (
            CreateImageRequest.builder()
            .request_body(
                CreateImageRequestBody.builder()
                .image_type("message")
                .image(io.BytesIO(payload))
                .build()
            )
            .build()
        )
        response: Any = client.im.v1.image.create(
            request
        )  # Type-boundary rationale: lark SDK sync; category 3
        if not response.success():
            raise RuntimeError(
                f"[feishu] image upload failed code={response.code} msg={response.msg}"
            )
        return str(getattr(getattr(response, "data", None), "image_key", "") or "")

    @staticmethod
    def _upload_file_sync(client: _LarkClient, payload: bytes, file_name: str) -> str:
        file_buffer = io.BytesIO(payload)
        file_buffer.name = file_name  # lark infers the multipart filename from .name
        request = (
            CreateFileRequest.builder()
            .request_body(
                CreateFileRequestBody.builder()
                .file_type("stream")
                .file_name(file_name)
                .file(file_buffer)
                .build()
            )
            .build()
        )
        response: Any = client.im.v1.file.create(
            request
        )  # Type-boundary rationale: lark SDK sync; category 3
        if not response.success():
            raise RuntimeError(
                f"[feishu] file upload failed file_name={file_name!r} "
                f"code={response.code} msg={response.msg}"
            )
        return str(getattr(getattr(response, "data", None), "file_key", "") or "")

    async def _create_message(
        self,
        client: _LarkClient,
        chat_id: str,
        msg_type: str,
        content: dict[str, object],
        *,
        receive_id_type: str = "chat_id",
        idempotency_key: str = "",
    ) -> CreateMessageResponse:
        """Create one Feishu message of *msg_type* with serialised *content*."""
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type(msg_type)
            .content(json.dumps(content))
        )
        if idempotency_key:
            body = body.uuid(sha256(idempotency_key.encode()).hexdigest()[:32])
        message_request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(body.build())
            .build()
        )
        im_service = client.im
        if im_service is None:
            raise RuntimeError(
                "[feishu] lark Client.im service unavailable after build()"
            )
        async with self._send_lock:
            response: Any = await anyio.to_thread.run_sync(  # Type-boundary rationale: lark SDK is synchronous; category 3
                im_service.v1.message.create, message_request
            )
        if not response.success():
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.PROVIDER_REJECTION,
                    detail=f"Feishu rejected send: code={response.code} msg={response.msg}",
                    possibly_delivered=False,
                )
            )
        return response

    def _require_connected_client(self) -> _LarkClient:
        client = self._client
        if client is None:
            raise RuntimeError("[feishu] FeiShuAdapter.send() called before connect()")
        return client

    def _text_send_result(
        self,
        request: IMSendRequest,
        response: CreateMessageResponse,
    ) -> IMSendResult:
        message_id = str(
            getattr(getattr(response, "data", None), "message_id", "") or ""
        )
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="feishu",
                chat_id=request.chat_id,
                message_id=message_id,
            ),
            raw=response,
        )

    async def events(self) -> AsyncIterator[IMEvent]:
        """Yield inbound IMEvents until disconnect() is called."""
        connection = self._connection
        queue = self._queue
        while not self._stopped and self._connection is connection:
            self._raise_runtime_failure_if_present()
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                if not self._stopped and self._connection is connection:
                    yield event
            except TimeoutError:
                continue

    async def _enqueue_event(self, event: IMEvent) -> None:
        await self._acceptance.submit(event, self._put_event)

    async def acknowledge(self, event: IMEvent) -> None:
        await self._acceptance.acknowledge(event)

    async def _put_event(self, event: IMEvent) -> None:
        if self._stopped:
            raise asyncio.CancelledError
        await enqueue_with_policy(
            self._queue,
            event,
            policy=self._queue_config.backpressure_policy,
            adapter="feishu",
        )

    # ── Context manager ────────────────────────────────────────────────────────

    async def __aenter__(self) -> "FeiShuAdapter":
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    # ── WebSocket transport ────────────────────────────────────────────────────

    async def _start_websocket(self) -> None:
        """Build event dispatcher, start WSClient in a daemon thread."""
        connection = self._connection
        if connection is None:
            raise RuntimeError("[feishu] websocket connection is unavailable")

        def on_message(data: P2ImMessageReceiveV1) -> None:
            if self._connection is connection and not connection.stopped.is_set():
                self._on_ws_message(data, connection=connection)

        def on_card_action(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
            if self._connection is connection and not connection.stopped.is_set():
                return self.on_card_action(data, connection=connection)
            return P2CardActionTriggerResponse()

        event_dispatcher = (
            lark.EventDispatcherHandler.builder(
                self._encrypt_key,
                self._verification_token,
            )
            .register_p2_im_message_receive_v1(on_message)
            .register_p2_card_action_trigger(on_card_action)
            .build()
        )
        ws_module = load_websocket_client_module()

        async def wait_for_stop() -> None:
            if not connection.stopped.is_set():
                await connection.sdk_shutdown.wait()

        # SDK start creates this wait after _connect; cancellation may run first.
        ws_module._select = wait_for_stop
        ws_client = ws_module.Client(
            self._app_id,
            self._app_secret,
            event_handler=event_dispatcher,
        )
        self._install_connect_hooks(ws_client, connection)

        def _run() -> None:
            # lark's blocking WSClient.start() owns a loop via run_until_complete.
            # Give this WS thread a fresh loop and point this instance's *private*
            # lark module copy at it, so start() drives an independent loop with no
            # shared global mutation.
            thread_loop = asyncio.new_event_loop()
            thread_loop.set_task_factory(connection.create_task)
            asyncio.set_event_loop(thread_loop)
            ws_module.loop = thread_loop
            with connection.loop_lock:
                connection.loop = thread_loop
            try:
                if not connection.stopped.is_set():
                    ws_client.start()
            except asyncio.CancelledError:
                if not connection.stopped.is_set():
                    self._publish_thread_failure(
                        RuntimeError("[feishu] websocket task cancelled"), connection
                    )
            except Exception as exc:
                logger.opt(exception=exc).critical(
                    "[feishu] websocket thread failed platform={!r} profile={!r} "
                    "thread={!r} readiness={!r} exception_type={!r}",
                    self._platform,
                    self._connection_name,
                    threading.current_thread().name,
                    connection.ready_once,
                    type(exc).__qualname__,
                )
                self._publish_thread_failure(exc, connection)
            finally:
                connection.sdk_running = False
                pending = asyncio.all_tasks(thread_loop)
                for task in pending:
                    task.cancel()
                if pending:
                    thread_loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                try:
                    thread_loop.run_until_complete(ws_client._disconnect())
                except Exception as exc:
                    connection.cleanup_error = exc
                finally:
                    try:
                        thread_loop.run_until_complete(thread_loop.shutdown_asyncgens())
                        thread_loop.run_until_complete(
                            thread_loop.shutdown_default_executor()
                        )
                    finally:
                        with connection.loop_lock:
                            thread_loop.close()

        thread = threading.Thread(
            target=_run, name=f"feishu-ws-{self._app_id}", daemon=True
        )
        connection.thread = thread
        thread.start()
        await connection.readiness

    def _install_connect_hooks(
        self, ws_client: object, connection: _WebSocketConnection
    ) -> None:
        """Project initial readiness and reconnect completion from SDK `_connect`.

        The SDK's `_connect` coroutine is the single authoritative point where
        the initial handshake and all reconnect handshakes complete. Wrapping it
        lets the adapter expose a concrete startup-readiness result to the host
        loop and still keep reconnect backfill event-driven.
        """
        original_connect = getattr(ws_client, "_connect", None)
        if not callable(original_connect):
            logger.debug("[feishu] ws client has no _connect; readiness hook skipped")
            return

        async def _connect_with_hooks() -> (
            None
        ):  # Wraps the SDK-private coroutine at the adapter boundary.
            try:
                await original_connect()
            except Exception as exc:
                self._publish_thread_failure(exc, connection)
                raise
            self._publish_ready(connection)

        ws_client._connect = _connect_with_hooks

    def _publish_ready(self, connection: _WebSocketConnection) -> None:
        def publish() -> None:
            if self._connection is not connection or connection.stopped.is_set():
                return
            connection.ready_once = True
            if not connection.readiness.done():
                connection.readiness.set_result(None)

        connection.host_loop.call_soon_threadsafe(publish)

    def _publish_thread_failure(
        self, exc: Exception, connection: _WebSocketConnection
    ) -> None:
        def publish() -> None:
            if self._connection is not connection or connection.stopped.is_set():
                return
            if not connection.ready_once:
                if not connection.readiness.done():
                    connection.readiness.set_exception(self._startup_failure(exc))
            elif not connection.failure.done():
                connection.failure.set_exception(exc)

        connection.host_loop.call_soon_threadsafe(publish)

    def _raise_runtime_failure_if_present(self) -> None:
        connection = self._connection
        if connection is None or not connection.failure.done():
            return
        connection.failure.result()

    def _startup_failure(self, exc: Exception) -> FeiShuWebSocketStartupFailure:
        message = f"[feishu] websocket startup failed: {type(exc).__name__}: {exc}"
        failure = FeiShuWebSocketStartupFailure(
            message,
            guide=(
                "Check Feishu app credentials, required event permissions, and "
                "network access, then reconnect the profile."
            ),
        )
        failure.__cause__ = (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    possibly_delivered=False,
                    detail=str(exc),
                )
            )
            if isinstance(exc, _feishu_exception_type(ServerException))
            and (
                exc.code in {429, SYSTEM_BUSY.resolve(), INTERNAL_ERROR.resolve()}
                or 500 <= exc.code < 600
            )
            else exc
        )
        return failure

    def _on_ws_message(
        self,
        data: P2ImMessageReceiveV1,
        *,
        connection: _WebSocketConnection | None = None,
    ) -> None:
        """Keep the SDK callback pending until canonical ingress settles."""
        if self._loop is None or self._stopped:
            raise RuntimeError("[feishu] ingress connection is unavailable")
        message_type = _feishu_message_type(data)
        if message_type == "text":
            self._run_ingress(
                lambda: self._enqueue_text_event(data), connection=connection
            )
            return
        if message_type in {"image", "file"}:
            self._run_ingress(lambda: self._enrich_media(data), connection=connection)
            return
        self._discard(FeishuDiscard.UNSUPPORTED_MESSAGE_TYPE)

    def _run_ingress(
        self,
        operation: Callable[[], Coroutine[object, object, None]],
        *,
        connection: _WebSocketConnection | None = None,
    ) -> None:
        loop = self._loop
        if loop is None:
            raise RuntimeError("[feishu] ingress loop is unavailable")
        with self._bridge_lock:
            if self._stopped or (
                connection is not None and self._connection is not connection
            ):
                raise RuntimeError("[feishu] ingress connection is stopping")
            if self._bridge_future is not None:
                raise RuntimeError("[feishu] an ingress callback is already pending")
            future = asyncio.run_coroutine_threadsafe(
                self._own_ingress(operation, connection), loop
            )
            self._bridge_future = future
        try:
            future.result()
        except Exception as error:
            if not self._stopped:
                if connection is not None:
                    self._publish_thread_failure(error, connection)
            raise
        finally:
            with self._bridge_lock:
                self._bridge_future = None

    async def _own_ingress(
        self,
        operation: Callable[[], Coroutine[object, object, None]],
        connection: _WebSocketConnection | None,
    ) -> None:
        if self._stopped or (
            connection is not None and self._connection is not connection
        ):
            raise asyncio.CancelledError
        self._ingress_task = asyncio.current_task()
        try:
            await operation()
        finally:
            self._ingress_task = None

    async def _run_ingress_sdk_call[T](
        self, operation: Callable[..., T], *arguments: object
    ) -> T:
        worker = asyncio.create_task(anyio.to_thread.run_sync(operation, *arguments))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await worker
            raise

    async def _enqueue_text_event(self, data: P2ImMessageReceiveV1) -> None:
        event = _parse_im_message_receive(data, agent_identity=self._agent_identity)
        if isinstance(event, FeishuDiscard):
            self._discard(event)
            return
        event = await self._enrich_conversation_identity(event)
        parent_text = await self._fetch_parent_message_text(data)
        if parent_text != "":
            event = event.model_copy(
                update={
                    "raw": {
                        **(event.raw if isinstance(event.raw, dict) else {}),
                        "quoted_text": parent_text,
                    }
                }
            )
        await self._enqueue_event(event)

    async def _enrich_conversation_identity(self, event: IMEvent) -> IMEvent:
        """Resolve the provider identity Feishu's event payload never carries.

        Feishu's `im.message.receive_v1` payload (`EventSender`/`EventMessage`)
        exposes only opaque ids — chat_id, sender open_id/user_id — never a
        human-readable chat title or sender name, so both require a follow-up
        read call. Group messages resolve the chat title (`chat.get`) for the
        channel name *and* the sender's own name (`contact.user.get`) so
        per-message attribution is never a raw id. Direct messages resolve
        only the sender's name, which doubles as the channel's display_name
        since a 1:1 chat has no separate provider-side title.
        """
        client = self._ingress_client
        if client is None:
            return event
        try:
            sender_name = await self._lookup_sender_name(client, event)
            if event.chat_type is IMChatType.GROUP:
                title = await self._lookup_chat_title(client, event.chat_id)
                updates: dict[str, str] = {}
                if title:
                    updates["title"] = title
                if sender_name:
                    updates["sender_name"] = sender_name
                if not updates:
                    return event
                return event.model_copy(update=updates)
            if not sender_name:
                return event
            return event.model_copy(
                update={
                    "display_name": sender_name,
                    "sender_name": sender_name,
                }
            )
        except Exception as error:
            logger.warning(
                "[feishu] conversation identity lookup failed; "
                f"chat_id={event.chat_id!r} chat_type={event.chat_type.value!r} "
                f"error_type={type(error).__name__!r} error={error!r}"
            )
            return event

    async def _lookup_chat_title(self, client: _LarkClient, chat_id: str) -> str:
        return await self._bounded_identity_lookup(
            self._lookup_chat_title_sync,
            client,
            chat_id,
        )

    async def _lookup_sender_name(self, client: _LarkClient, event: IMEvent) -> str:
        raw = event.raw if isinstance(event.raw, dict) else {}
        user_id = str(raw.get("sender_user_id") or "").strip()
        user_id_type = "user_id"
        if not user_id:
            user_id = str(raw.get("sender_open_id") or "").strip()
            user_id_type = "open_id"
        if not user_id:
            return ""
        return await self._bounded_identity_lookup(
            self._lookup_sender_name_sync,
            client,
            user_id,
            user_id_type,
        )

    async def _bounded_identity_lookup(
        self,
        lookup: Callable[..., str],
        *arguments: object,
    ) -> str:
        return await self._run_ingress_sdk_call(lookup, *arguments)

    @staticmethod
    def _lookup_chat_title_sync(client: _LarkClient, chat_id: object) -> str:
        request = GetChatRequest.builder().chat_id(str(chat_id)).build()
        response: object = client.im.v1.chat.get(request)
        success = getattr(response, "success", None)
        if not callable(success) or not bool(success()):
            return ""
        data = getattr(response, "data", None)
        return str(getattr(data, "name", "") or "").strip()

    @staticmethod
    def _lookup_sender_name_sync(
        client: _LarkClient,
        user_id: object,
        user_id_type: object,
    ) -> str:
        request = (
            GetUserRequest.builder()
            .user_id_type(str(user_id_type))
            .user_id(str(user_id))
            .build()
        )
        response: object = client.contact.v3.user.get(request)
        success = getattr(response, "success", None)
        if not callable(success) or not bool(success()):
            return ""
        data = getattr(response, "data", None)
        user = getattr(data, "user", None)
        return str(getattr(user, "name", "") or "").strip()

    async def _fetch_parent_message_text(self, data: P2ImMessageReceiveV1) -> str:
        event_data = getattr(data, "event", None)
        message = getattr(event_data, "message", None)
        parent_id = str(getattr(message, "parent_id", "") or "")
        if parent_id == "":
            return ""
        client = self._ingress_client
        if client is None:
            logger.warning("[feishu] parent message lookup called before connect()")
            return ""
        try:
            return await self._run_ingress_sdk_call(
                self._fetch_message_text_sync,
                client,
                parent_id,
            )
        except Exception as exc:
            logger.warning(
                f"[feishu] parent message lookup failed parent_id={parent_id!r}: "
                f"{type(exc).__name__}: {exc}"
            )
            return ""

    @staticmethod
    def _fetch_message_text_sync(client: _LarkClient, message_id: str) -> str:
        request = GetMessageRequest.builder().message_id(message_id).build()
        response: Any = client.im.v1.message.get(
            request
        )  # Type-boundary rationale: lark SDK sync; category 3
        if not response.success():
            raise RuntimeError(
                f"[feishu] message.get failed message_id={message_id!r} "
                f"code={response.code} msg={response.msg}"
            )
        items = getattr(getattr(response, "data", None), "items", None) or []
        if not items:
            return ""
        body = getattr(items[0], "body", None)
        raw_content = str(getattr(body, "content", "") or "").strip()
        if raw_content == "":
            return ""
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            return raw_content
        text = parsed.get("text")
        if isinstance(text, str):
            return text.strip()
        return raw_content

    async def _enrich_media(self, data: P2ImMessageReceiveV1) -> None:
        """Download an inbound image/file resource and enqueue a media IMEvent.

        A resource refused alone still enqueues the event, carrying the refusal.
        """
        spec = _parse_feishu_media(data)
        if isinstance(spec, FeishuDiscard):
            self._discard(spec)
            return
        client = self._ingress_client
        if client is None:
            raise RuntimeError("[feishu] media ingress requires a connected client")
        attachments: tuple[InboundMessageAttachment, ...] = ()
        refused_items: tuple[RefusedInboundItem, ...] = ()
        try:
            payload, content_type = await self._download_resource(client, spec)
        except Exception as error:
            # One resource over the limit, or one Feishu will not serve, is
            # refused alone; anything else fails this callback and Feishu
            # delivers the message again.
            refusal = refused_inbound_item(spec.name, error)
            if refusal is None:
                raise
            refused_items = (refusal,)
        else:
            attachments = (
                frame_inbound_attachment(
                    payload, name=spec.name, content_type=content_type
                ),
            )
        event = IMEvent(
            chat_id=spec.chat_id,
            sender_id=spec.sender_id,
            sender_name=spec.sender_id,
            text="",
            attachments=attachments,
            refused_items=refused_items,
            role=IMRole.USER,
            message_id=spec.message_id,
            chat_type=_FEISHU_CHAT_TYPES.get(spec.chat_type, IMChatType.UNKNOWN),
            raw={  # Type-boundary rationale: cross-network boundary; preserves raw Feishu envelope for callers that need message_id, chat_type, etc.
                "message_id": spec.message_id,
                "message_type": spec.resource_type,
                "chat_id": spec.chat_id,
                "sender_open_id": spec.sender_open_id,
                "sender_user_id": spec.sender_user_id,
            },
        )
        event = await self._enrich_conversation_identity(event)
        await self._enqueue_event(event)

    async def _download_resource(
        self, client: _LarkClient, spec: "_FeishuMediaSpec"
    ) -> tuple[bytes, str]:
        media_client = self._media_client
        if media_client is None:
            raise RuntimeError("[feishu] media client is unavailable")
        token = await self._run_ingress_sdk_call(self._resource_token, client, spec)
        path = (
            f"/open-apis/im/v1/messages/{quote(spec.message_id, safe='')}/resources/"
            f"{quote(spec.file_key, safe='')}?type={quote(spec.resource_type, safe='')}"
        )
        url = client.config.domain.rstrip("/") + path
        async with media_client.stream(
            "GET", url, headers={"Authorization": f"Bearer {token}"}
        ) as response:
            payload = await read_bounded_response(response, budget=IngressMediaBudget())
            content_type = (
                response.headers.get("content-type", "").split(";", 1)[0].strip()
            )
        return payload, content_type

    @staticmethod
    def _resource_token(client: _LarkClient, spec: "_FeishuMediaSpec") -> str:
        config = client.config
        if config is None:
            raise RuntimeError(
                "[feishu] resource authentication requires client configuration"
            )
        request = (
            GetMessageResourceRequest.builder()
            .message_id(spec.message_id)
            .file_key(spec.file_key)
            .type(spec.resource_type)
            .build()
        )
        option = RequestOption()
        verify(config, request, option)
        token = str(option.tenant_access_token or "")
        if not token:
            raise RuntimeError(
                "[feishu] resource authentication returned no tenant token"
            )
        return token

    def on_card_action(
        self,
        data: P2CardActionTrigger,
        *,
        connection: _WebSocketConnection | None = None,
    ) -> P2CardActionTriggerResponse:
        """Handle interactive card button click events.

        Routes approval/form postbacks to the interaction decider via a
        synthesised IMEvent (interaction_kind).  Returns an empty response.
        """
        if self._loop is None or self._stopped:
            raise RuntimeError("[feishu] ingress connection is unavailable")
        event_data = data.event
        if event_data is None:
            self._discard(FeishuDiscard.MISSING_EVENT)
            return P2CardActionTriggerResponse()
        action = event_data.action
        if action is None:
            self._discard(FeishuDiscard.CARD_ACTION_INCOMPLETE)
            return P2CardActionTriggerResponse()
        value: dict[str, object] = action.value or {}
        action_type: str = str(value.get("action", ""))
        chat_id: str = str(value.get("chat_id", ""))
        if not action_type or not chat_id:
            self._discard(FeishuDiscard.CARD_ACTION_INCOMPLETE)
            return P2CardActionTriggerResponse()
        # Feishu states one event id per card action in the callback header and
        # repeats it when it redelivers that action; it is the click's identity.
        header = data.header
        event_id = str(header.event_id or "") if header is not None else ""
        if not event_id:
            self._discard(FeishuDiscard.CARD_ACTION_UNIDENTIFIED)
            return P2CardActionTriggerResponse()
        if action_type == "form_response":
            response = value.get("response")
            form_value = getattr(action, "form_value", None)
            if isinstance(response, dict) and isinstance(form_value, dict):
                custom_text = str(form_value.get("custom_text") or "").strip()
                if custom_text:
                    response = {
                        "intent": response.get("intent"),
                        "custom_text": custom_text,
                    }
                elif not response.get("selected_value"):
                    self._discard(FeishuDiscard.CARD_FORM_EMPTY)
                    return P2CardActionTriggerResponse()
            self._run_ingress(
                lambda: self._emit_interaction_postback(
                    chat_id,
                    {
                        "interaction_kind": "interaction_response",
                        "request_message_id": str(value.get("request_message_id", "")),
                        "response": response,
                    },
                    event_id=event_id,
                ),
                connection=connection,
            )
        elif action_type == "approval_response":
            approval_postback: dict[str, object] = {
                "interaction_kind": "interaction_response",
                "request_message_id": str(value.get("request_message_id", "")),
                "response": value.get("response"),
                **(
                    {"review_shown_rules": True}
                    if value.get("review_shown_rules") is True
                    else {}
                ),
            }
            self._run_ingress(
                lambda: self._emit_interaction_postback(
                    chat_id, approval_postback, event_id=event_id
                ),
                connection=connection,
            )
        else:
            self._discard(FeishuDiscard.CARD_ACTION_UNKNOWN)
        return P2CardActionTriggerResponse()

    async def _emit_interaction_postback(
        self, chat_id: str, raw: dict[str, object], *, event_id: str
    ) -> None:
        """Enqueue a synthesised IMEvent for a card-action interaction postback.

        The raw dict carries an ``interaction_kind`` key so that IMRouter can
        detect it as a postback and route it to the interaction_decider rather
        than treating it as an inbound user message.
        """
        event = IMEvent(
            chat_id=chat_id,
            sender_id="",
            sender_name="",
            text="",
            role=IMRole.USER,
            raw=raw,
            event_id=event_id,
        )
        await self._enqueue_event(event)


# ── Feishu card builders (send_interaction) ───────────────────────────────────


def _fs_text_element(content: str) -> dict[str, object]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _fs_action_block(buttons: list[dict[str, object]]) -> dict[str, object]:
    return {"tag": "action", "actions": buttons}


def _fs_button(
    *,
    label: str,
    button_type: str,
    value: dict[str, object],
) -> dict[str, object]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": button_type,
        "value": value,
    }


def _fs_form_submit_button(
    *,
    label: str,
    value: dict[str, object],
) -> dict[str, object]:
    return {
        **_fs_button(label=label, button_type="primary", value=value),
        "action_type": "form_submit",
        "name": "submit_custom",
    }


def _fs_card(*, title: str, elements: list[dict[str, object]]) -> dict[str, object]:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def _fs_routing_value(
    *,
    action: str,
    chat_id: str,
    platform: str,
    connection_name: str,
    extra: dict[str, object],
) -> dict[str, object]:
    return {
        "action": action,
        "chat_id": chat_id,
        "platform": platform,
        "connection_name": connection_name,
        **extra,
    }


def _supports_inline_choice(interaction: FormInteraction) -> bool:
    if interaction.form_kind is not FormKind.CHOOSE_ONE:
        return False
    if len(interaction.fields) != 1:
        return False
    first_field = interaction.fields[0]
    return len(first_field.options) > 0


_CHOICE_FREE_TEXT_LABEL = "Other"


def build_choice_card(
    interaction: FormInteraction,
    *,
    request_message_id: str,
    chat_id: str,
    platform: str,
    connection_name: str,
) -> dict[str, object]:
    """Render a choice interaction with its canonical postback routing values."""
    first_field = interaction.fields[0] if interaction.fields else None
    buttons: list[dict[str, object]] = [
        _fs_button(
            label=option.label or option.value,
            button_type="primary",
            value=_fs_routing_value(
                action="form_response",
                chat_id=chat_id,
                platform=platform,
                connection_name=connection_name,
                extra={
                    "request_message_id": request_message_id,
                    "response": {
                        "intent": "choose_one",
                        "selected_value": option.value,
                    },
                },
            ),
        )
        for option in (first_field.options if first_field is not None else ())
        if option.value
    ]
    elements: list[dict[str, object]] = [
        _fs_text_element(
            first_field.description
            if first_field is not None and first_field.description
            else first_field.label
            if first_field is not None
            else "(no question)"
        )
    ]
    if buttons:
        elements.append(_fs_action_block(buttons))
    if first_field is not None:
        elements.append(
            {
                "tag": "form",
                "name": "custom_choice",
                "elements": [
                    {
                        "tag": "input",
                        "name": "custom_text",
                        "label": {
                            "tag": "plain_text",
                            "content": _CHOICE_FREE_TEXT_LABEL,
                        },
                        "placeholder": {
                            "tag": "plain_text",
                            "content": _CHOICE_FREE_TEXT_LABEL,
                        },
                    },
                    _fs_form_submit_button(
                        label=_CHOICE_FREE_TEXT_LABEL,
                        value=_fs_routing_value(
                            action="form_response",
                            chat_id=chat_id,
                            platform=platform,
                            connection_name=connection_name,
                            extra={
                                "request_message_id": request_message_id,
                                "response": {"intent": "choose_one"},
                            },
                        ),
                    ),
                ],
            }
        )
    return _fs_card(title="Form", elements=elements)


def build_approval_card(
    interaction: ApprovalInteraction,
    *,
    request_message_id: str,
    chat_id: str,
    platform: str,
    connection_name: str,
) -> dict[str, object]:
    """Render approval choices carrying the original request and response intent."""
    request_kind = interaction.permission_kind_label
    # One card renders both kinds; each button answers in the intent of the
    # request it was rendered from, which is the intent the response is
    # validated against.
    approval_response: dict[str, object]
    denial_response: dict[str, object]
    if interaction.approval_kind is ApprovalKind.CONFIRMATION:
        approval_response = {"intent": "confirmation", "confirmed": True}
        denial_response = {"intent": "confirmation", "confirmed": False}
    else:
        approval_response = {
            "intent": "approval",
            "decision": "always" if interaction.blocks else "approve",
        }
        always_response = {"intent": "approval", "decision": "always"}
        denial_response = {
            "intent": "approval",
            "decision": "deny",
            **({"termination": "keep_blocked"} if interaction.blocks else {}),
        }
    elements: list[dict[str, object]] = [
        _fs_text_element(f"**Permission request**\n{request_kind}\n{interaction.body}")
    ]
    if interaction.waits_for_decision:
        elements.append(
            _fs_action_block(
                [
                    _fs_button(
                        label=(
                            "Change shown rules and their wider scope"
                            if any(block.broader for block in interaction.blocks)
                            else "Change shown rules"
                        )
                        if interaction.blocks
                        else interaction.approve_label,
                        button_type="primary",
                        value=_fs_routing_value(
                            action="approval_response",
                            chat_id=chat_id,
                            platform=platform,
                            connection_name=connection_name,
                            extra={
                                "request_message_id": request_message_id,
                                "response": approval_response,
                                **(
                                    {"review_shown_rules": True}
                                    if interaction.blocks
                                    else {}
                                ),
                            },
                        ),
                    ),
                    *(
                        ()
                        if interaction.approval_kind is ApprovalKind.CONFIRMATION
                        or interaction.blocks
                        or not interaction.allow_always
                        else (
                            _fs_button(
                                label=interaction.always_label,
                                button_type="default",
                                value=_fs_routing_value(
                                    action="approval_response",
                                    chat_id=chat_id,
                                    platform=platform,
                                    connection_name=connection_name,
                                    extra={
                                        "request_message_id": request_message_id,
                                        "response": always_response,
                                    },
                                ),
                            ),
                        )
                    ),
                    _fs_button(
                        label="Keep blocked"
                        if interaction.blocks
                        else interaction.deny_label,
                        button_type="danger",
                        value=_fs_routing_value(
                            action="approval_response",
                            chat_id=chat_id,
                            platform=platform,
                            connection_name=connection_name,
                            extra={
                                "request_message_id": request_message_id,
                                "response": denial_response,
                            },
                        ),
                    ),
                ]
            )
        )
    return _fs_card(title="Permission request", elements=elements)


# ── Parsing helpers ────────────────────────────────────────────────────────────


_FEISHU_CHAT_TYPES: dict[str, IMChatType] = {
    "p2p": IMChatType.DIRECT,
    "group": IMChatType.GROUP,
}


def _feishu_mentions(msg: object) -> tuple[tuple[str, str, str], ...]:
    """Return (placeholder key, mentioned open_id, display name) per mention.

    Feishu puts an opaque `@_user_1` placeholder in the message text and the
    identity of who it names in a parallel array, so the text alone can never
    say who was addressed.
    """

    mentions = getattr(msg, "mentions", None) or ()
    resolved: list[tuple[str, str, str]] = []
    for mention in mentions:
        key = str(getattr(mention, "key", "") or "")
        if not key:
            continue
        identity = getattr(mention, "id", None)
        resolved.append(
            (
                key,
                str(getattr(identity, "open_id", "") or ""),
                str(getattr(mention, "name", "") or ""),
            )
        )
    return tuple(resolved)


def _feishu_mentions_agent(
    mentions: tuple[tuple[str, str, str], ...],
    agent_identity: str,
) -> bool | None:
    """Whether one of the mentions names this bot's own open_id."""

    own = agent_identity.strip()
    if not own:
        return None
    return any(open_id == own for _key, open_id, _name in mentions)


def _feishu_readable_text(
    text: str,
    mentions: tuple[tuple[str, str, str], ...],
) -> str:
    """Replace each placeholder with the name it stands for.

    An Agent reading `@_user_1 can you deploy` learns nothing from the
    placeholder; the array beside it already holds the name that makes the
    sentence true. A mention whose name is absent keeps its placeholder rather
    than losing the fact that somebody was addressed.
    """

    readable = text
    for key, _open_id, name in mentions:
        if name:
            readable = readable.replace(key, f"@{name}")
    return readable


def _parse_im_message_receive(
    data: P2ImMessageReceiveV1,
    *,
    agent_identity: str = "",
) -> IMEvent | FeishuDiscard:
    """Convert a P2ImMessageReceiveV1 payload to an IMEvent, or why it is discarded.

    ``agent_identity`` is this connection's own bot open_id, supplied by the
    caller so that deciding "this mention names me" performs no lookup.

    Non-text message types are discarded here: image and file are read by
    _parse_feishu_media, and other types (sticker, post, etc.) are not surfaced.
    """
    try:
        event_data = data.event
        if event_data is None:
            return FeishuDiscard.MISSING_EVENT
        msg = event_data.message
        sender = event_data.sender
    except AttributeError:
        return FeishuDiscard.MISSING_EVENT

    message_id: str = getattr(msg, "message_id", "") or ""
    if not message_id:
        return FeishuDiscard.MISSING_MESSAGE_ID

    message_type: str = getattr(msg, "message_type", "") or ""
    if message_type != "text":
        return FeishuDiscard.UNSUPPORTED_MESSAGE_TYPE

    raw_content: str = getattr(msg, "content", "") or ""
    try:
        text = json.loads(raw_content).get("text", "").strip()
    except (json.JSONDecodeError, AttributeError):
        return FeishuDiscard.UNREADABLE_CONTENT
    if not text:
        return FeishuDiscard.EMPTY_CONTENT

    mentions = _feishu_mentions(msg)
    text = _feishu_readable_text(text, mentions)

    chat_id: str = getattr(msg, "chat_id", "") or ""
    sender_id_obj = getattr(getattr(sender, "sender_id", None), "__dict__", {})
    sender_open_id, sender_user_id = _feishu_sender_open_and_user_id(sender)
    sender_id = sender_user_id or sender_open_id or ""
    create_time_ms = _feishu_create_time_ms(msg)
    parent_id = str(getattr(msg, "parent_id", "") or "")

    return IMEvent(
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_id,
        display_name="",
        text=text,
        role=IMRole.USER,
        message_id=message_id,
        timestamp_ms=create_time_ms,
        reply_to_message_id=parent_id,
        chat_type=_FEISHU_CHAT_TYPES.get(
            str(getattr(msg, "chat_type", "") or ""), IMChatType.UNKNOWN
        ),
        mentions_agent=_feishu_mentions_agent(mentions, agent_identity),
        raw={  # Type-boundary rationale: cross-network boundary; preserves raw Feishu envelope for callers that need message_id, chat_type, etc.
            "message_id": message_id,
            "message_type": message_type,
            "chat_id": chat_id,
            "create_time": str(getattr(msg, "create_time", "") or ""),
            "parent_id": parent_id,
            "root_id": str(getattr(msg, "root_id", "") or ""),
            "sender_open_id": sender_open_id,
            "sender_user_id": sender_user_id,
            "sender_id_obj": sender_id_obj,
        },
    )


def _feishu_create_time_ms(msg: object) -> int:
    """Parse Feishu message create_time (epoch-ms string) to int; 0 when absent."""
    raw_value = getattr(msg, "create_time", "") or ""
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return 0


def _feishu_message_type(data: P2ImMessageReceiveV1) -> str:
    """Safely extract the message_type discriminant from an inbound event."""
    event_data = getattr(data, "event", None)
    message = getattr(event_data, "message", None)
    return str(getattr(message, "message_type", "") or "")


def _feishu_sender_open_and_user_id(sender: object) -> tuple[str, str]:
    """Return (open_id, user_id) from a Feishu `EventSender`; "" when absent.

    Single authority for pulling both id shapes off `EventSender.sender_id` —
    reused by the text and media parse paths, and by identity enrichment's
    `_lookup_sender_name`, which reads the same pair back out of `IMEvent.raw`.
    """
    sender_id = getattr(sender, "sender_id", None)
    open_id = str(getattr(sender_id, "open_id", None) or "")
    user_id = str(getattr(sender_id, "user_id", None) or "")
    return open_id, user_id


class _FeishuMediaSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    message_id: str
    chat_id: str
    chat_type: str
    sender_id: str
    sender_open_id: str
    sender_user_id: str
    file_key: str
    resource_type: str
    name: str


def _parse_feishu_media(
    data: P2ImMessageReceiveV1,
) -> _FeishuMediaSpec | FeishuDiscard:
    """Extract an image/file resource spec, or why the message is discarded."""
    event_data = getattr(data, "event", None)
    if event_data is None:
        return FeishuDiscard.MISSING_EVENT
    msg = getattr(event_data, "message", None)
    sender = getattr(event_data, "sender", None)
    message_id = str(getattr(msg, "message_id", "") or "")
    if not message_id:
        return FeishuDiscard.MISSING_MESSAGE_ID
    message_type = str(getattr(msg, "message_type", "") or "")
    if message_type not in {"image", "file"}:
        return FeishuDiscard.UNSUPPORTED_MESSAGE_TYPE
    raw_content = str(getattr(msg, "content", "") or "")
    try:
        content = json.loads(raw_content)
    except (json.JSONDecodeError, TypeError):
        return FeishuDiscard.UNREADABLE_CONTENT
    if not isinstance(content, dict):
        return FeishuDiscard.UNREADABLE_CONTENT
    if message_type == "image":
        file_key = str(content.get("image_key") or "")
        name = ""
    else:
        file_key = str(content.get("file_key") or "")
        name = str(content.get("file_name") or "")
    if not file_key:
        return FeishuDiscard.UNREADABLE_CONTENT
    sender_open_id, sender_user_id = _feishu_sender_open_and_user_id(sender)
    return _FeishuMediaSpec(
        message_id=message_id,
        chat_id=str(getattr(msg, "chat_id", "") or ""),
        chat_type=str(getattr(msg, "chat_type", "") or ""),
        sender_id=sender_user_id or sender_open_id or "",
        sender_open_id=sender_open_id,
        sender_user_id=sender_user_id,
        file_key=file_key,
        resource_type=message_type,
        name=name,
    )

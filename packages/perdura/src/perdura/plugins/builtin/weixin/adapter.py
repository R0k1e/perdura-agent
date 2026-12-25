import asyncio
import base64
import contextlib
import hashlib
import json
import mimetypes
import secrets
import stat
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from urllib.parse import quote

import httpx
from anyio.to_thread import run_sync
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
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
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    InboundMessageAttachment,
    IngressQueueConfigPort,
    RefusedInboundItem,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    http_destination,
)
from perdura.plugins.builtin.weixin.permission_identity import (
    weixin_permission_identity,
)
from perdura.plugins.gateway.common.attachments import (
    InboundItemUndecodable,
    InboundItemWithoutContent,
    IngressMediaBudget,
    classify_media_kind,
    frame_inbound_attachment,
    read_bounded_bytes,
    refused_inbound_item,
)
from perdura.plugins.gateway.common.ingress_acceptance import IngressAcceptance
from perdura.plugins.gateway.common.poll_failures import (
    PollFailureStreak,
    is_permanent_poll_failure,
)
from perdura.plugins.gateway.common.qr_artifact_render import write_qr_artifact
from perdura.plugins.gateway.common.tencent_text import (
    TencentTextGatewayAdapter,
    normalize_https_base_url,
    parse_tencent_text_message,
)
from perdura.plugins.gateway.common.text_transform import (
    reflow_markdown,
    split_markdown,
)
from perdura.plugins.network_httpx import host_configured_client
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    write_bytes,
)
from returns.result import Failure, Result, Success

WEIXIN_COPY_LINE_WIDTH = 72
WEIXIN_MAX_MESSAGE_LENGTH = 3000
DEFAULT_WEIXIN_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_WEIXIN_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_APP_ID = "bot"
CHANNEL_VERSION = "2.2.0"
ILINK_APP_CLIENT_VERSION = (2 << 16) | (2 << 8) | 0
EP_GET_BOT_QR = "ilink/bot/get_bot_qrcode"
EP_GET_QR_STATUS = "ilink/bot/get_qrcode_status"
EP_GET_UPDATES = "ilink/bot/getupdates"
EP_SEND_MESSAGE = "ilink/bot/sendmessage"
EP_GET_UPLOAD_URL = "ilink/bot/getuploadurl"
MEDIA_TYPE_IMAGE = 1
MEDIA_TYPE_FILE = 3
ITEM_IMAGE = 2
ITEM_FILE = 4
QR_TIMEOUT_SECONDS = 480
QR_POLL_INTERVAL_SECONDS = 1.0
# The attempts iLink's own client makes at one CDN upload before giving up.
CDN_UPLOAD_ATTEMPTS = 3
ITEM_TEXT = 1
MSG_TYPE_BOT = 2
MSG_STATE_FINISH = 2


class _WeixinRequestMethod(Enum):
    GET = "GET"
    POST = "POST"


class _WeixinPollResponseError(ValueError):
    """A remote poll response cannot be decoded as the expected JSON object."""


def _decode_ilink_result(response: httpx.Response) -> dict[str, object]:
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise _WeixinPollResponseError("iLink response must be a JSON object")
    result: dict[str, object] = {str(key): value for key, value in payload.items()}
    for field in ("ret", "errcode"):
        code = result.get(field)
        if code is None:
            continue
        if isinstance(code, bool) or not isinstance(code, int):
            raise _WeixinPollResponseError(f"iLink {field} must be an integer")
        if code != 0:
            category = (
                DeliveryErrorCategory.AUTHENTICATION
                if code == -14
                else DeliveryErrorCategory.PROVIDER_REJECTION
            )
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=category,
                    detail=f"iLink rejected request: {field}={code}",
                    possibly_delivered=False,
                )
            )
    return result


async def verify_weixin_connectivity(
    *,
    egress: HostConfiguredEgressFactory,
    account_id: str,
    token: str,
    base_url: str = "",
) -> Result[IMConnectivityProof, str]:
    """Validate supplied Weixin credentials that have no fresh provider proof.

    One getupdates call checks that iLink accepts the token. It is credential
    validation only: it does not complete QR login, prove a message was
    delivered, or require a first inbound message. A confirmed QR login that
    already carries the matching account and credential identity does not call
    this. The normal transport owns the receiver and its startup failure.
    """
    if not account_id.strip() or not token.strip():
        return Failure(
            "[weixin.verify_connectivity] account_id/token missing; "
            "complete the QR login first"
        )
    base = normalize_https_base_url(base_url or DEFAULT_WEIXIN_BASE_URL)
    try:
        async with host_configured_client(egress, base) as client:
            response = await client.post(
                f"{base}/{EP_GET_UPDATES}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "AuthorizationType": "ilink_bot_token",
                    "iLink-App-Id": ILINK_APP_ID,
                    "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
                },
                json={
                    "base_info": {"channel_version": CHANNEL_VERSION},
                    "get_updates_buf": "",
                },
            )
        _decode_ilink_result(response)
    except (httpx.HTTPError, ProviderDeliveryError, ValueError) as exc:
        return Failure(
            "[weixin.verify_connectivity] getupdates rejected the token: "
            f"{type(exc).__name__}: {exc}"
        )
    return Success(
        IMConnectivityProof(
            level=IMConnectivityLevel.CREDENTIAL_VALID,
            summary=(
                "Weixin iLink token accepted; a session binds when the bot "
                "greets the person who scanned, or when the user first "
                "messages the bot."
            ),
        )
    )


@dataclass(frozen=True)
class WeixinQRChallenge:
    qrcode: str
    scan_url: str
    qr_artifact: str
    expires_at: int


@dataclass(frozen=True)
class WeixinQRCredentials:
    account_id: str
    token: str
    base_url: str
    user_id: str


class WeixinQRLoginClient:
    def __init__(
        self,
        *,
        state_dir: Path,
        egress: HostConfiguredEgressFactory,
        base_url: str = DEFAULT_WEIXIN_BASE_URL,
        bot_type: str = "3",
    ) -> None:
        self._state_dir = state_dir
        self._egress = egress
        self._base_url = normalize_https_base_url(base_url)
        self._bot_type = bot_type

    async def start(self) -> WeixinQRChallenge:
        async with host_configured_client(self._egress, self._base_url) as client:
            payload = await self._request_json(
                client,
                self._base_url,
                f"{EP_GET_BOT_QR}?bot_type={self._bot_type}",
                method=_WeixinRequestMethod.POST,
                json_body={"local_token_list": []},
            )
        qrcode = str(payload.get("qrcode") or "")
        scan_url = str(payload.get("qrcode_img_content") or qrcode)
        if not qrcode:
            raise RuntimeError("WeixinQRLoginClient.start: QR response missing qrcode")
        qr_artifact = write_qr_artifact(scan_url, directory=self._state_dir)
        expires_at = int(
            (datetime.now(UTC) + timedelta(seconds=QR_TIMEOUT_SECONDS)).timestamp()
            * 1000
        )
        return WeixinQRChallenge(
            qrcode=qrcode,
            scan_url=scan_url,
            qr_artifact=qr_artifact,
            expires_at=expires_at,
        )

    async def wait_confirmed(
        self,
        challenge: WeixinQRChallenge,
        *,
        timeout_seconds: int = QR_TIMEOUT_SECONDS,
    ) -> WeixinQRCredentials | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        qrcode = challenge.qrcode
        current_base_url = self._base_url
        while asyncio.get_running_loop().time() < deadline:
            # One client per endpoint: the redirect names a second endpoint,
            # so its owner is built at the moment that endpoint is known and
            # the first owner is closed rather than widened.
            async with host_configured_client(self._egress, current_base_url) as client:
                redirected_base_url = ""
                while asyncio.get_running_loop().time() < deadline:
                    payload = await self._request_json(
                        client,
                        current_base_url,
                        f"{EP_GET_QR_STATUS}?qrcode={qrcode}",
                        method=_WeixinRequestMethod.GET,
                    )
                    status = str(payload.get("status") or "wait")
                    if status == "confirmed":
                        return _confirmed_credentials(
                            payload, fallback_base_url=self._base_url
                        )
                    if status == "expired":
                        return None
                    if status == "scanned_but_redirect":
                        redirect_host = str(payload.get("redirect_host") or "")
                        redirect_base_url = (
                            f"https://{redirect_host}" if redirect_host else ""
                        )
                        if redirect_base_url and redirect_base_url != current_base_url:
                            redirected_base_url = redirect_base_url
                    await asyncio.sleep(QR_POLL_INTERVAL_SECONDS)
                    if redirected_base_url:
                        break
            if not redirected_base_url:
                return None
            current_base_url = redirected_base_url
        return None

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        endpoint: str,
        *,
        method: _WeixinRequestMethod,
        json_body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        if method is _WeixinRequestMethod.GET and json_body is not None:
            raise ValueError(
                "weixin/adapter.py:WeixinQRLoginClient._request_json: GET cannot "
                f"carry a JSON body; endpoint={endpoint!r}"
            )
        if method is _WeixinRequestMethod.POST and json_body is None:
            raise ValueError(
                "weixin/adapter.py:WeixinQRLoginClient._request_json: POST requires "
                f"a JSON body; endpoint={endpoint!r}"
            )
        response = await client.request(
            method.value,
            f"{base_url.rstrip('/')}/{endpoint}",
            headers={
                "iLink-App-Id": ILINK_APP_ID,
                "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
            },
            json=json_body,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(
                "WeixinQRLoginClient._request_json: expected object response; "
                f"method={method.value!r} endpoint={endpoint!r}"
            )
        return {str(key): value for key, value in payload.items()}


def _confirmed_credentials(
    payload: dict[str, object],
    *,
    fallback_base_url: str,
) -> WeixinQRCredentials:
    account_id = str(payload.get("ilink_bot_id") or "")
    token = str(payload.get("bot_token") or "")
    if not account_id or not token:
        raise RuntimeError(
            "weixin/adapter.py:_confirmed_credentials: a confirmed QR payload "
            "must carry ilink_bot_id and bot_token; "
            f"account_id={account_id!r} token_present={bool(token)} "
            f"keys={sorted(payload)}"
        )
    return WeixinQRCredentials(
        account_id=account_id,
        token=token,
        base_url=str(payload.get("baseurl") or fallback_base_url),
        user_id=str(payload.get("ilink_user_id") or ""),
    )


def build_weixin_qr_login_client(
    *,
    egress: HostConfiguredEgressFactory,
    args: dict[str, object],
    checkpoint_dir: Path,
) -> WeixinQRLoginClient:
    name = str(args.get("name") or "main")
    auth_dir_value = str(args.get("auth_dir") or "")
    state_dir = (
        Path(auth_dir_value).expanduser()
        if auth_dir_value
        else checkpoint_dir / "gateway" / "weixin" / name
    )
    return WeixinQRLoginClient(
        state_dir=state_dir,
        egress=egress,
        base_url=str(args.get("base_url") or DEFAULT_WEIXIN_BASE_URL),
    )


def weixin_credentials_to_connect_args(
    args: dict[str, object],
    credentials: WeixinQRCredentials,
) -> dict[str, object]:
    return {
        **dict(args),
        "account_id": credentials.account_id,
        "token": credentials.token,
        "base_url": credentials.base_url,
        "cdn_base_url": str(args.get("cdn_base_url") or DEFAULT_WEIXIN_CDN_BASE_URL),
    }


class WeixinAdapter(TencentTextGatewayAdapter):
    def __init__(
        self,
        *,
        account_id: str | None = None,
        token: str | None = None,
        base_url: str | None = None,
        cdn_base_url: str | None = None,
        auth_dir: str | None = None,
        connection_name: str | None = None,
        split_multiline_messages: bool = False,
        queue_config: IngressQueueConfigPort,
        egress: HostConfiguredEgressFactory,
    ) -> None:
        super().__init__(
            bot_id=account_id,
            secret=token,
            base_url=base_url or DEFAULT_WEIXIN_BASE_URL,
            connection_name=connection_name,
            queue_config=queue_config,
            egress=egress,
        )
        self._account_id = (account_id or "").strip()
        self._token = (token or "").strip()
        self._base_url = normalize_https_base_url(base_url or DEFAULT_WEIXIN_BASE_URL)
        self._cdn_base_url = normalize_https_base_url(
            cdn_base_url or DEFAULT_WEIXIN_CDN_BASE_URL
        )
        self._cdn_endpoint = http_destination(self._cdn_base_url)
        self._cdn_client: httpx.AsyncClient | None = None
        self._auth_dir = (auth_dir or "").strip()
        self._split_multiline_messages = split_multiline_messages
        self._poll_task: asyncio.Task[None] | None = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._context_tokens: dict[str, str] = {}
        self._acceptance = IngressAcceptance[IMEvent]()

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return weixin_permission_identity(
            self._account_id, self._base_url, self._cdn_base_url
        )

    async def connect(self) -> None:
        if not self._account_id:
            raise ValueError(
                "WeixinAdapter.connect: account_id is required; start QR login first"
            )
        if not self._token:
            raise ValueError(
                "WeixinAdapter.connect: token is required; start QR login first"
            )
        self._poll_task = None
        self._disconnect_task = None
        self._context_tokens = self._load_context_tokens()
        try:
            await super().connect()
            # The media CDN is a second operator-configured endpoint, so it has its
            # own owner rather than sharing the iLink API's.
            self._cdn_client = host_configured_client(self._egress, self._cdn_base_url)
            self._poll_task = asyncio.create_task(
                self._poll_updates(), name="weixin-getupdates"
            )
            self._poll_task.add_done_callback(self._observe_poll_completion)
        except BaseException as failure:
            try:
                await self.disconnect()
            except Exception as cleanup_failure:
                failure.add_note(f"Weixin connection cleanup failed: {cleanup_failure}")
            raise

    async def disconnect(self) -> None:
        shutdown = self._disconnect_task
        if shutdown is None:
            shutdown = asyncio.create_task(self._shutdown(), name="weixin-disconnect")
            self._disconnect_task = shutdown
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError as cancellation:
            # Cancellation of the caller must not abandon owned polling or close
            # its clients early. Join shutdown, then preserve that cancellation.
            while not shutdown.done():
                try:
                    await asyncio.shield(shutdown)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if shutdown.cancelled():
                shutdown.result()
            failure = shutdown.exception()
            if failure is not None:
                cancellation.add_note(f"Weixin shutdown failed: {failure}")
            raise

    async def _shutdown(self) -> None:
        failure: BaseException | None = None
        poll_task = self._poll_task
        try:
            if poll_task is not None:
                poll_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poll_task
        except BaseException as poll_failure:
            failure = poll_failure
        cdn_client = self._cdn_client
        self._cdn_client = None
        try:
            if cdn_client is not None:
                await cdn_client.aclose()
        except BaseException as cdn_failure:
            if failure is None:
                failure = cdn_failure
            elif isinstance(cdn_failure, Exception):
                failure.add_note(f"Weixin CDN client cleanup failed: {cdn_failure}")
            else:
                cdn_failure.__cause__ = failure
                failure = cdn_failure
        try:
            await super().disconnect()
        except BaseException as api_failure:
            if failure is None:
                failure = api_failure
            elif isinstance(api_failure, Exception):
                failure.add_note(f"Weixin API client cleanup failed: {api_failure}")
            else:
                api_failure.__cause__ = failure
                failure = api_failure
        if failure is not None:
            raise failure

    @staticmethod
    def _observe_poll_completion(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    async def events(self) -> AsyncIterator[IMEvent]:
        poll_task = self._poll_task
        async for event in super().events():
            yield event
        if poll_task is not None and not poll_task.cancelled():
            await poll_task

    def _require_cdn_client(self) -> httpx.AsyncClient:
        client = self._cdn_client
        if client is None:
            raise RuntimeError(
                "WeixinAdapter._require_cdn_client: adapter not connected; "
                "expected an open CDN egress client, got none; "
                f"cdn_base_url={self._cdn_base_url!r}"
            )
        return client

    @asynccontextmanager
    async def _media_client(self, url: str) -> AsyncIterator[httpx.AsyncClient]:
        """The one owner of *url*, by the endpoint it names.

        The configured CDN keeps its long-lived owner. Any other endpoint was
        named at runtime by the operator-closed API's own response, so its
        owner is built here, for that endpoint only, and closed with it.
        """

        if http_destination(url) == self._cdn_endpoint:
            yield self._require_cdn_client()
            return
        async with host_configured_client(self._egress, url) as client:
            yield client

    def _resume_buf_path(self) -> Path | None:
        """Durable location for the getupdates cursor, or None when not persistable.

        Reuses the connection's auth_dir (already used for QR login state). Without
        an auth_dir the cursor stays in-memory only — a restart then loses the
        window (iLink has no server-side backfill; this is weixin's residual limit).
        """
        if not self._auth_dir:
            return None
        return Path(self._auth_dir).expanduser() / "getupdates_buf.txt"

    def _load_sync_buf(self) -> str:
        path = self._resume_buf_path()
        if path is None or not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()

    def _save_sync_buf(self, sync_buf: str) -> None:
        path = self._resume_buf_path()
        if path is None:
            return
        ensure_directory(path.parent)
        permissions = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
        write_bytes(
            path,
            sync_buf.encode("utf-8"),
            permissions=permissions,
            mode=PublicationMode.REPLACE,
        )

    def _context_tokens_path(self) -> Path | None:
        """Durable location of the per-chat reply context, beside the cursor."""
        if not self._auth_dir:
            return None
        return Path(self._auth_dir).expanduser() / "context_tokens.json"

    def _load_context_tokens(self) -> dict[str, str]:
        path = self._context_tokens_path()
        if path is None or not path.is_file():
            return {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {
            key: value
            for key, value in loaded.items()
            if isinstance(key, str) and isinstance(value, str) and value
        }

    def _remember_context_token(self, chat_id: str, token: str) -> None:
        if self._context_tokens.get(chat_id) == token:
            return
        self._context_tokens[chat_id] = token
        path = self._context_tokens_path()
        if path is None:
            return
        ensure_directory(path.parent)
        permissions = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
        write_bytes(
            path,
            json.dumps(self._context_tokens, sort_keys=True).encode("utf-8"),
            permissions=permissions,
            mode=PublicationMode.REPLACE,
        )

    async def acknowledge(self, event: IMEvent) -> None:
        await self._acceptance.acknowledge(event)

    async def _poll_updates(self) -> None:
        try:
            sync_buf = self._load_sync_buf()
            failures = 0
            streak = PollFailureStreak("weixin", secret=self._token)
            while True:
                try:
                    payload = await self._get_updates(sync_buf)
                    next_sync_buf = str(payload.get("get_updates_buf") or "")
                    raw_messages = payload.get("msgs")
                    if isinstance(raw_messages, list):
                        for raw_message in raw_messages:
                            if isinstance(raw_message, dict):
                                message_payload: dict[str, object] = {
                                    str(key): value
                                    for key, value in raw_message.items()
                                }
                                event = await self._event_from_message(message_payload)
                                if event is not None:
                                    await self._acceptance.submit(
                                        event, self.queue_event
                                    )
                except (
                    httpx.HTTPError,
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                    _WeixinPollResponseError,
                    ProviderDeliveryError,
                ) as failure:
                    failures += 1
                    delay = SOURCE_RETRY_BACKOFF.delay(failures)
                    if isinstance(failure, ProviderDeliveryError):
                        delay = max(delay, failure.failure.retry_after_seconds or 0)
                    permanent = is_permanent_poll_failure(failure)
                    streak.failed(failure, retry_in=delay, permanent=permanent)
                    await asyncio.sleep(delay)
                    continue
                streak.recovered()
                failures = 0
                if next_sync_buf and next_sync_buf != sync_buf:
                    self._save_sync_buf(next_sync_buf)
                    sync_buf = next_sync_buf
        finally:
            await self.close_event_queue()

    async def _get_updates(self, sync_buf: str) -> dict[str, object]:
        client = self._require_client()
        response = await client.post(
            f"{self._base_url}/{EP_GET_UPDATES}",
            headers={
                "Authorization": f"Bearer {self._token}",
                "AuthorizationType": "ilink_bot_token",
                "iLink-App-Id": ILINK_APP_ID,
                "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
            },
            json={
                "base_info": {"channel_version": CHANNEL_VERSION},
                "get_updates_buf": sync_buf,
            },
        )
        return _decode_ilink_result(response)

    async def _event_from_message(self, payload: dict[str, object]) -> IMEvent | None:
        sender_id = str(payload.get("from_user_id") or "").strip()
        if not sender_id or sender_id == self._account_id:
            return None
        chat_id = _weixin_chat_id(payload, self._account_id)
        if not chat_id:
            return None
        text = _extract_weixin_text(payload)
        attachments, refused_items = await self._extract_inbound_media(payload)
        if not text and not attachments and not refused_items:
            return None
        context_token = str(payload.get("context_token") or "").strip()
        if context_token:
            self._remember_context_token(chat_id, context_token)
            self._remember_context_token(sender_id, context_token)
        return IMEvent(
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_id,
            chat_type=IMChatType.DIRECT,
            text=text,
            attachments=attachments,
            refused_items=refused_items,
            message_id=_weixin_source_message_id(payload),
            dedup_key=_weixin_dedup_key(payload),
            raw=json.loads(json.dumps(payload)),
        )

    async def _extract_inbound_media(
        self,
        payload: dict[str, object],
    ) -> tuple[tuple[InboundMessageAttachment, ...], tuple[RefusedInboundItem, ...]]:
        """Download every media item; an item refused alone is returned refused.

        A transient failure propagates, and the poll retries the whole batch
        from the same cursor.
        """

        item_list = payload.get("item_list")
        if not isinstance(item_list, list):
            return (), ()
        attachments: list[InboundMessageAttachment] = []
        refused: list[RefusedInboundItem] = []
        budget = IngressMediaBudget()
        for raw_item in item_list:
            if not isinstance(raw_item, dict):
                continue
            item_map: dict[str, object] = {
                str(key): value for key, value in raw_item.items()
            }
            item_type = item_map.get("type")
            if item_type == ITEM_IMAGE:
                sub_key, default_name, default_type = (
                    "image_item",
                    "image.jpg",
                    "image/jpeg",
                )
            elif item_type == ITEM_FILE:
                sub_key, default_name, default_type = "file_item", "file", ""
            else:
                continue
            try:
                attachment = await self._download_media_item(
                    item_map,
                    sub_key,
                    default_name=default_name,
                    default_type=default_type,
                    budget=budget,
                )
            except Exception as error:
                refusal = refused_inbound_item(
                    _media_item_name(item_map, sub_key, default_name), error
                )
                if refusal is None:
                    raise
                refused.append(refusal)
                continue
            attachments.append(attachment)
        return tuple(attachments), tuple(refused)

    async def _download_media_item(
        self,
        item: dict[str, object],
        sub_key: str,
        *,
        default_name: str,
        default_type: str,
        budget: IngressMediaBudget,
    ) -> InboundMessageAttachment:
        raw_sub_item = item.get(sub_key)
        if not isinstance(raw_sub_item, dict):
            raise InboundItemWithoutContent(
                "Weixin media item is missing its content descriptor"
            )
        sub_item: dict[str, object] = {
            str(key): value for key, value in raw_sub_item.items()
        }
        raw_media = sub_item.get("media")
        media_map: dict[str, object] = (
            {str(key): value for key, value in raw_media.items()}
            if isinstance(raw_media, dict)
            else {}
        )
        encrypt_query_param = str(media_map.get("encrypt_query_param") or "")
        full_url = str(media_map.get("full_url") or "")
        aes_key = _media_aes_key(media_map.get("aes_key"), sub_item.get("aeskey"))
        if encrypt_query_param:
            url = _cdn_download_url(self._cdn_base_url, encrypt_query_param)
        elif full_url:
            url = full_url
        else:
            raise InboundItemWithoutContent(
                "Weixin media item is missing its download location"
            )
        budget.start_attachment()
        async with self._media_client(url) as client:
            raw_bytes = await read_bounded_bytes(
                client,
                url,
                max_bytes=budget.remaining_bytes + (16 if aes_key is not None else 0),
            )
        plaintext = raw_bytes
        if aes_key is not None:
            worker = asyncio.create_task(run_sync(_decrypt_media, raw_bytes, aes_key))
            try:
                plaintext = await asyncio.shield(worker)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await asyncio.shield(worker)
                raise
        budget.consume(len(plaintext))
        name = str(sub_item.get("file_name") or default_name)
        content_type = default_type or (
            mimetypes.guess_type(name)[0] or "application/octet-stream"
        )
        return frame_inbound_attachment(
            plaintext,
            name=name,
            content_type=content_type,
        )

    async def send(
        self,
        request: IMSendRequest,
    ) -> IMSendResult:
        client = self._require_client()
        # Every attachment is on the CDN before any part is posted, so a
        # failed upload leaves nothing half-delivered.
        media_items = [
            await self._upload_attachment(client, request.chat_id, attachment)
            for attachment in request.attachments
        ]
        message_id = ""
        try:
            for index, chunk in enumerate(self._split_text(request.text)):
                message_id = await self._post_message(
                    client,
                    request.chat_id,
                    [_text_item(chunk)],
                    idempotency_key=f"{request.idempotency_key}:text:{index}"
                    if request.idempotency_key
                    else "",
                )
            for media_item in media_items:
                message_id = await self._post_message(
                    client, request.chat_id, [media_item]
                )
        except Exception as error:
            if message_id:
                raise ProviderDeliveryPartialError(error) from error
            raise
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="weixin",
                chat_id=request.chat_id,
                message_id=message_id,
            ),
            raw={},
        )

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation | None:
        """Write first to the person who scanned the setup QR.

        ``person`` is the ilink_user_id the QR confirmation returned, which is
        also the id of that person's direct conversation with the bot. The
        greeting goes through :meth:`send`, so it carries a context_token only
        when an inbound message cached one. iLink answers a send with ret and
        errcode alone: a non-zero code raises, and an accepted send is named by
        the client_id this adapter gave it. That acceptance is not a read or
        delivery receipt.
        """

        sent = await self.send(
            IMSendRequest(chat_id=person, text=text, idempotency_key=idempotency_key)
        )
        return IMDirectConversation(
            chat_id=person, message_id=sent.message_ref.message_id
        )

    async def _post_message(
        self,
        client: httpx.AsyncClient,
        chat_id: str,
        item_list: list[dict[str, object]],
        *,
        idempotency_key: str = "",
    ) -> str:
        """Post one iLink message and return the id it was given.

        iLink acknowledges a send without naming it, so the ``client_id`` this
        adapter assigns is the one identity the provider holds for the message.
        """

        client_id = f"perdura-weixin-{hashlib.sha256(idempotency_key.encode()).hexdigest()[:32] if idempotency_key else uuid.uuid4().hex}"
        msg: dict[str, object] = {
            "from_user_id": "",
            "to_user_id": chat_id,
            "client_id": client_id,
            "message_type": MSG_TYPE_BOT,
            "message_state": MSG_STATE_FINISH,
            "item_list": item_list,
        }
        context_token = self._context_tokens.get(chat_id)
        if context_token:
            msg["context_token"] = context_token
        response = await client.post(
            f"{self._base_url}/{EP_SEND_MESSAGE}",
            headers=_weixin_headers(self._token),
            json={"base_info": {"channel_version": CHANNEL_VERSION}, "msg": msg},
        )
        _decode_ilink_result(response)
        return client_id

    async def _upload_attachment(
        self,
        client: httpx.AsyncClient,
        chat_id: str,
        attachment: ResolvedMessageAttachment,
    ) -> dict[str, object]:
        media_kind = classify_media_kind(str(attachment.content_type))
        if media_kind not in {IMMediaKind.IMAGE, IMMediaKind.FILE}:
            raise NotImplementedError(
                "WeixinAdapter._upload_attachment: only image and file media are "
                f"supported, got kind={media_kind.value!r} "
                f"resource_id={attachment.resource_id!r}"
            )
        plaintext = attachment.content
        media_type = (
            MEDIA_TYPE_IMAGE if media_kind is IMMediaKind.IMAGE else MEDIA_TYPE_FILE
        )
        filekey = secrets.token_hex(16)
        aes_key = secrets.token_bytes(16)
        upload_response = await self._get_upload_url(
            client,
            chat_id=chat_id,
            media_type=media_type,
            filekey=filekey,
            rawsize=len(plaintext),
            rawfilemd5=hashlib.md5(plaintext, usedforsecurity=False).hexdigest(),
            filesize=_aes_padded_size(len(plaintext)),
            aeskey_hex=aes_key.hex(),
        )
        ciphertext = _aes128_ecb_encrypt(plaintext, aes_key)
        upload_full_url = str(upload_response.get("upload_full_url") or "")
        upload_param = str(upload_response.get("upload_param") or "")
        if upload_full_url:
            upload_url = upload_full_url
        elif upload_param:
            upload_url = _cdn_upload_url(self._cdn_base_url, upload_param, filekey)
        else:
            raise RuntimeError(
                "WeixinAdapter._upload_attachment: getuploadurl returned neither "
                f"upload_full_url nor upload_param response={upload_response!r}"
            )
        encrypted_query_param = await self._upload_ciphertext(
            upload_url, ciphertext, media_kind=media_kind
        )
        # iLink expects aes_key as base64(hex_string), not base64(raw_bytes).
        aes_key_for_api = base64.b64encode(aes_key.hex().encode("ascii")).decode(
            "ascii"
        )
        media = {
            "encrypt_query_param": encrypted_query_param,
            "aes_key": aes_key_for_api,
            "encrypt_type": 1,
        }
        if media_kind is IMMediaKind.IMAGE:
            return {
                "type": ITEM_IMAGE,
                "image_item": {"media": media, "mid_size": len(ciphertext)},
            }
        return {
            "type": ITEM_FILE,
            "file_item": {
                "media": media,
                "file_name": attachment.name,
                "len": str(len(plaintext)),
            },
        }

    async def _get_upload_url(
        self,
        client: httpx.AsyncClient,
        *,
        chat_id: str,
        media_type: int,
        filekey: str,
        rawsize: int,
        rawfilemd5: str,
        filesize: int,
        aeskey_hex: str,
    ) -> dict[str, object]:
        response = await client.post(
            f"{self._base_url}/{EP_GET_UPLOAD_URL}",
            headers=_weixin_headers(self._token),
            json={
                "base_info": {"channel_version": CHANNEL_VERSION},
                "filekey": filekey,
                "media_type": media_type,
                "to_user_id": chat_id,
                "rawsize": rawsize,
                "rawfilemd5": rawfilemd5,
                "filesize": filesize,
                "no_need_thumb": True,
                "aeskey": aeskey_hex,
            },
        )
        return _decode_ilink_result(response)

    async def _upload_ciphertext(
        self,
        upload_url: str,
        ciphertext: bytes,
        *,
        media_kind: IMMediaKind,
    ) -> str:
        """POST the ciphertext, retrying a CDN server error as iLink's client does.

        A client error is final at once. The failure names the status, the
        CDN's own ``x-error-message`` and the media kind, never the signed
        query of the upload URL.
        """

        endpoint = upload_url.split("?", maxsplit=1)[0]
        stated = ""
        for attempt in range(1, CDN_UPLOAD_ATTEMPTS + 1):
            async with self._media_client(upload_url) as client:
                response = await client.post(
                    upload_url,
                    content=ciphertext,
                    headers={"Content-Type": "application/octet-stream"},
                )
            cause = response.headers.get("x-error-message", "").strip()
            stated = (
                f"WeChat CDN upload of a {media_kind.value} attachment failed: "
                f"HTTP {response.status_code}"
                + (f" ({cause})" if cause else "")
                + f" endpoint={endpoint!r} attempts={attempt}"
            )
            if 400 <= response.status_code < 500:
                raise RuntimeError(stated)
            if response.status_code != 200:
                logger.warning("[weixin] {}", stated)
                continue
            encrypted_param = response.headers.get("x-encrypted-param")
            if not encrypted_param:
                raise RuntimeError(
                    "WeChat CDN upload answered without its x-encrypted-param "
                    f"header endpoint={endpoint!r}"
                )
            return encrypted_param
        raise RuntimeError(stated)

    def format_message(self, content: str) -> str:
        return reflow_markdown(content, WEIXIN_COPY_LINE_WIDTH)

    def _split_text(self, content: str) -> list[str]:
        formatted_content = self.format_message(content)
        if not formatted_content:
            return []
        if self._split_multiline_messages:
            return [line for line in formatted_content.splitlines() if line.strip()]
        return split_markdown(formatted_content, WEIXIN_MAX_MESSAGE_LENGTH)


# Provider-visible source message id field family, in precedence order. iLink
# does not document a single canonical id, so the adapter probes this family for
# both the source-message-id projection (IMEvent.message_id) and the dedup token.
_WEIXIN_SOURCE_ID_FIELDS = (
    "msg_id",
    "svr_id",
    "new_msg_id",
    "client_msg_id",
    "message_id",
)


def _weixin_source_message_id(payload: dict[str, object]) -> str:
    """Provider source message id projected onto IMEvent.message_id.

    Returns the raw id value from the first present field in the source-id family,
    or "" when the payload carries none. This is the authority for
    IMEvent.message_id; the dedup key (built from the same family) stays a dedup
    token only and must not be mistaken for the source message id.
    """
    for key in _WEIXIN_SOURCE_ID_FIELDS:
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


def _weixin_dedup_key(payload: dict[str, object]) -> str:
    """Stable per-message dedup key for iLink payloads.

    iLink exposes no documented message id in the payloads this adapter sees, so
    we prefer any explicit id field when present and otherwise fall back to a
    content hash of the stable payload fields. A replayed identical payload (the
    sync_buf-resume case) hashes to the same key; two distinct messages differ in
    content/context_token — making delivery idempotent under Layer-0 dedup.
    """
    for key in _WEIXIN_SOURCE_ID_FIELDS:
        value = str(payload.get(key) or "").strip()
        if value:
            return f"weixin:{key}:{value}"
    basis = json.dumps(
        {
            field: payload.get(field)
            for field in (
                "chat_id",
                "room_id",
                "from_user_id",
                "to_user_id",
                "context_token",
                "item_list",
            )
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return "weixin:hash:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _media_item_name(item: dict[str, object], sub_key: str, default_name: str) -> str:
    """The name a media item states for itself, before its bytes are read."""

    sub_item = item.get(sub_key)
    if isinstance(sub_item, dict):
        name = str(sub_item.get("file_name") or "").strip()
        if name:
            return name
    return default_name


def _weixin_chat_id(payload: dict[str, object], account_id: str) -> str:
    room_id = str(payload.get("room_id") or payload.get("chat_room_id") or "").strip()
    if room_id:
        return room_id
    to_user_id = str(payload.get("to_user_id") or "").strip()
    if to_user_id and to_user_id != account_id and payload.get("msg_type") == 1:
        return to_user_id
    return str(payload.get("from_user_id") or "").strip()


def _extract_weixin_text(payload: dict[str, object]) -> str:
    item_list = payload.get("item_list")
    if not isinstance(item_list, list):
        return ""
    for raw_item in item_list:
        if not isinstance(raw_item, dict):
            continue
        item: dict[str, object] = {str(key): value for key, value in raw_item.items()}
        if item.get("type") != 1:
            continue
        text_item = item.get("text_item")
        if not isinstance(text_item, dict):
            continue
        text_item_map: dict[str, object] = {
            str(key): value for key, value in text_item.items()
        }
        text = str(text_item_map.get("text") or "").strip()
        if text:
            return text
    return ""


def _weixin_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "AuthorizationType": "ilink_bot_token",
        "Content-Type": "application/json",
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
    }


def _text_item(text: str) -> dict[str, object]:
    return {"type": ITEM_TEXT, "text_item": {"text": text}}


def _pkcs7_pad(data: bytes) -> bytes:
    pad_len = 16 - (len(data) % 16)
    return data + bytes([pad_len]) * pad_len


def _aes_padded_size(size: int) -> int:
    return ((size + 1 + 15) // 16) * 16


def _aes128_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    return encryptor.update(_pkcs7_pad(plaintext)) + encryptor.finalize()


def _media_aes_key(aes_key_b64: object, hex_aeskey: object) -> bytes | None:
    """The AES key a media item names, or `None` when its content is plain."""

    try:
        if aes_key_b64:
            return _parse_aes_key(str(aes_key_b64))
        if hex_aeskey:
            return _parse_aes_key(
                base64.b64encode(bytes.fromhex(str(hex_aeskey))).decode("ascii")
            )
    except ValueError as error:
        raise InboundItemUndecodable(
            "Weixin media item names a malformed AES key"
        ) from error
    return None


def _decrypt_media(ciphertext: bytes, key: bytes) -> bytes:
    try:
        return _aes128_ecb_decrypt(ciphertext, key)
    except ValueError as error:
        raise InboundItemUndecodable("Weixin media content does not decrypt") from error


def _aes128_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    if not padded:
        return padded
    pad_len = padded[-1]
    if 1 <= pad_len <= 16 and padded.endswith(bytes([pad_len]) * pad_len):
        return padded[:-pad_len]
    return padded


def _parse_aes_key(aes_key_b64: str) -> bytes:
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        text = decoded.decode("ascii", errors="ignore")
        if text and all(ch in "0123456789abcdefABCDEF" for ch in text):
            return bytes.fromhex(text)
    raise ValueError(
        f"_parse_aes_key: unexpected aes_key format ({len(decoded)} decoded bytes)"
    )


def _cdn_upload_url(cdn_base_url: str, upload_param: str, filekey: str) -> str:
    return (
        f"{cdn_base_url.rstrip('/')}/upload"
        f"?encrypted_query_param={quote(upload_param, safe='')}"
        f"&filekey={quote(filekey, safe='')}"
    )


def _cdn_download_url(cdn_base_url: str, encrypted_query_param: str) -> str:
    return (
        f"{cdn_base_url.rstrip('/')}/download"
        f"?encrypted_query_param={quote(encrypted_query_param, safe='')}"
    )


parse_weixin_message = parse_tencent_text_message

__all__ = [
    "WEIXIN_COPY_LINE_WIDTH",
    "WEIXIN_MAX_MESSAGE_LENGTH",
    "WeixinAdapter",
    "parse_weixin_message",
]

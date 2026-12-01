from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from perdura.abi.plugin.gateway import (
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    IngressQueueConfigPort,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES
from perdura.plugins.gateway.common.rest_support import EventQueueAdapterMixin
from perdura.plugins.network_httpx import host_configured_client


class TencentTextGatewayAdapter(EventQueueAdapterMixin):
    """Shared text-gateway mechanics for Tencent-family gateway plugins.

    `queue_config` is required so each concrete adapter is constructed with
    the operator-configured bound + backpressure policy for its ingress kind
    (`RuntimeConfig.ingress_queues`, W5): poll-driven subclasses like
    `WeixinAdapter` use a BLOCK bucket (no HTTP caller to hand a shed error
    back to), webhook-driven ones use a SHED_WITH_ERROR bucket (the HTTP
    handler turns a shed into an explicit error response).
    """

    def __init__(
        self,
        *,
        bot_id: str | None = None,
        secret: str | None = None,
        base_url: str | None = None,
        connection_name: str | None = None,
        queue_config: IngressQueueConfigPort,
        egress: HostConfiguredEgressFactory,
    ) -> None:
        self._bot_id = (bot_id or "").strip()
        self._secret = (secret or "").strip()
        self._base_url = normalize_https_base_url(base_url or "")
        self._connection_name = (connection_name or "").strip()
        self._egress = egress
        self._client: httpx.AsyncClient | None = None
        self.init_event_queue(queue_config=queue_config)

    async def connect(self) -> None:
        if not self._bot_id:
            raise ValueError(f"{self.__class__.__name__}.connect: bot_id is required")
        if not self._secret:
            raise ValueError(f"{self.__class__.__name__}.connect: secret is required")
        if not self._base_url:
            raise ValueError(
                f"{self.__class__.__name__}.connect: base_url is required; "
                "expected the operator-configured gateway origin, got an empty value"
            )
        self.init_event_queue(queue_config=self._queue_config)
        # One owner for the one endpoint an operator configured. The transfer
        # policy comes from that owner, so no timeout is declared here.
        self._client = host_configured_client(self._egress, self._base_url)

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        await self.close_event_queue()
        if client is not None:
            await client.aclose()

    async def send(
        self,
        request: IMSendRequest,
    ) -> IMSendResult:
        if request.attachments:
            raise NotImplementedError(
                f"{self.__class__.__name__} file sending is not implemented"
            )
        client = self._require_client()
        response = await client.post(
            f"{self._base_url}/cgi-bin/webhook/send",
            json={
                "bot_id": self._bot_id,
                "secret": self._secret,
                "chat_id": request.chat_id,
                "msgtype": "markdown",
                "markdown": {"content": request.text},
            },
        )
        response.raise_for_status()
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform=self.__class__.__name__.removesuffix("Adapter").lower(),
                connection_name=self._connection_name,
                chat_id=request.chat_id,
            ),
            raw={},
        )

    async def events(self) -> AsyncIterator[IMEvent]:
        async for event in self.iter_queued_events():
            yield event

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError(f"{self.__class__.__name__}.send: adapter not connected")
        return self._client


def normalize_https_base_url(url: str) -> str:
    stripped_url = url.strip().rstrip("/")
    if not stripped_url:
        return ""
    if stripped_url.startswith(("http://", "https://")):
        return stripped_url
    return f"https://{stripped_url}"


def parse_tencent_text_message(payload: dict[str, Any]) -> IMEvent | None:
    text, _quoted_text = extract_tencent_text(payload)
    chat_id = str(payload.get("chat_id") or payload.get("conversation_id") or "")
    sender_id = str(payload.get("from_user") or payload.get("sender_id") or "")
    sender_name = str(payload.get("sender_name") or sender_id)
    if not text or not chat_id or not sender_id:
        return None
    return IMEvent(
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_name,
        text=text,
        raw=json.loads(json.dumps(payload)),
    )


def extract_tencent_text(payload: dict[str, Any]) -> tuple[str, str | None]:
    plain_text = payload.get("text") or payload.get("content")
    if isinstance(plain_text, str) and plain_text.strip():
        quoted = payload.get("quote") or payload.get("quoted_text")
        quoted_text = str(quoted).strip() if quoted else None
        return plain_text.strip(), quoted_text

    body = payload.get("body")
    if isinstance(body, list):
        text_parts: list[str] = []
        quoted_parts: list[str] = []
        for item in body:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or item.get("kind") or "").lower()
            item_text = str(item.get("text") or item.get("content") or "").strip()
            if not item_text:
                continue
            if item_type == "quote":
                quoted_parts.append(item_text)
                continue
            text_parts.append(item_text)
        text_result = "\n".join(text_parts).strip()
        quoted_result = "\n".join(quoted_parts).strip() or None
        return text_result, quoted_result

    return "", None


def detect_tencent_media_type(content_type: str) -> str:
    normalized_type = content_type.lower().split(";", maxsplit=1)[0].strip()
    if normalized_type.startswith("image/"):
        return "image"
    if normalized_type.startswith("video/"):
        return "video"
    if normalized_type in {"audio/amr", "audio/silk"}:
        return "voice"
    return "file"


def apply_tencent_file_size_limits(
    size_bytes: int,
    media_type: str,
    content_type: str,
) -> dict[str, object]:
    if size_bytes > MAX_INGRESS_BYTES:
        raise ValueError(
            "apply_tencent_file_size_limits: file exceeds 20MB absolute limit, "
            f"got size_bytes={size_bytes}"
        )
    normalized_media_type = media_type
    note = ""
    if (
        media_type == "voice"
        and content_type.lower().split(";", maxsplit=1)[0] != "audio/amr"
    ):
        normalized_media_type = "file"
        note = "Tencent voice upload requires AMR; downgraded to file."
    return {"media_type": normalized_media_type, "note": note}


def decrypt_tencent_file_bytes(encrypted_payload: bytes, aes_key: bytes) -> bytes:
    if len(aes_key) not in {16, 24, 32}:
        raise ValueError(
            "decrypt_tencent_file_bytes: AES key length must be 16, 24, "
            f"or 32 bytes, got {len(aes_key)}"
        )
    if len(encrypted_payload) % 16 != 0:
        raise ValueError(
            "decrypt_tencent_file_bytes: encrypted payload length must be "
            f"block-aligned, got {len(encrypted_payload)}"
        )
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    decryptor = cipher.decryptor()
    padded_payload = decryptor.update(encrypted_payload) + decryptor.finalize()
    if not padded_payload:
        return b""
    padding_size = padded_payload[-1]
    if padding_size < 1 or padding_size > 16:
        return padded_payload
    return padded_payload[:-padding_size]


__all__ = [
    "TencentTextGatewayAdapter",
    "apply_tencent_file_size_limits",
    "decrypt_tencent_file_bytes",
    "detect_tencent_media_type",
    "extract_tencent_text",
    "normalize_https_base_url",
    "parse_tencent_text_message",
]

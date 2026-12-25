"""Single-authority media classification and volatile inbound byte framing."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from io import BytesIO

import httpx
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from perdura.abi.plugin.gateway import (
    IMMediaKind,
    InboundMessageAttachment,
    RefusedInboundItem,
)
from perdura.abi.plugin.resource import MediaType

MAX_INGRESS_BYTES = 20 * 1024 * 1024
MAX_INGRESS_ATTACHMENTS = 10


class IngressMediaLimitExceeded(ValueError):
    """Provider content exceeded the accepted ingress byte/count boundary."""


@dataclass
class IngressMediaBudget:
    max_bytes: int = MAX_INGRESS_BYTES
    max_attachments: int = MAX_INGRESS_ATTACHMENTS
    _bytes: int = 0
    _attachments: int = 0

    @property
    def remaining_bytes(self) -> int:
        return self.max_bytes - self._bytes

    def start_attachment(self) -> None:
        if self._attachments >= self.max_attachments:
            raise IngressMediaLimitExceeded("Ingress attachment count limit exceeded")
        self._attachments += 1

    def consume(self, size: int) -> None:
        if size < 0:
            raise ValueError("Ingress byte count cannot be negative")
        if size > self.remaining_bytes:
            raise IngressMediaLimitExceeded("Ingress aggregate byte limit exceeded")
        self._bytes += size


async def read_bounded_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    headers: Mapping[str, str] | None = None,
) -> bytes:
    if max_bytes < 0:
        raise ValueError("Ingress byte limit cannot be negative")
    async with client.stream("GET", url, headers=headers) as response:
        return await _read_response_bytes(response, max_bytes=max_bytes)


async def _read_response_bytes(response: httpx.Response, *, max_bytes: int) -> bytes:
    response.raise_for_status()
    content_length = response.headers.get("content-length")
    if content_length is not None and int(content_length) > max_bytes:
        raise IngressMediaLimitExceeded("Ingress response byte limit exceeded")
    with BytesIO() as buffer:
        async for block in response.aiter_bytes():
            if len(block) > max_bytes - buffer.tell():
                raise IngressMediaLimitExceeded("Ingress response byte limit exceeded")
            buffer.write(block)
        return buffer.getvalue()


async def read_bounded_response(
    response: httpx.Response, *, budget: IngressMediaBudget
) -> bytes:
    budget.start_attachment()
    content = await _read_response_bytes(response, max_bytes=budget.remaining_bytes)
    budget.consume(len(content))
    return content


async def read_bounded_media(
    client: httpx.AsyncClient,
    url: str,
    *,
    budget: IngressMediaBudget,
    headers: Mapping[str, str] | None = None,
) -> bytes:
    async with client.stream("GET", url, headers=headers) as response:
        return await read_bounded_response(response, budget=budget)


# The raster types every outbound IM provider renders inline as a picture.
# Any other image type, such as an SVG QR code, travels as a file.
_RENDERED_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp"}
)


def classify_media_kind(content_type: str) -> IMMediaKind:
    """Map a MIME content-type to the IMMediaKind a provider sends it as."""
    normalized = content_type.lower().split(";", maxsplit=1)[0].strip()
    if normalized in _RENDERED_IMAGE_TYPES:
        return IMMediaKind.IMAGE
    if normalized.startswith("video/"):
        return IMMediaKind.VIDEO
    if normalized.startswith("audio/"):
        return IMMediaKind.VOICE
    return IMMediaKind.FILE


def frame_inbound_attachment(
    data: bytes,
    *,
    name: str,
    content_type: str,
) -> InboundMessageAttachment:
    """Keep provider bytes volatile until routing resolves the owning Job."""

    safe_name = name.strip() or "attachment"
    resolved_type = content_type.strip() or "application/octet-stream"
    return InboundMessageAttachment(
        name=safe_name,
        content_type=MediaType(resolved_type),
        content=data,
    )


class InboundItemWithoutContent(ValueError):
    """A provider item names no content an adapter could download."""


class InboundItemUndecodable(ValueError):
    """A provider item's content cannot be decoded with what the provider gave.

    A malformed content key, or bytes that do not decrypt with it, say
    nothing about the next item; the item is refused alone.
    """


async def receive_items(
    items: Iterable[tuple[str, Callable[[], Awaitable[InboundMessageAttachment]]]],
) -> tuple[tuple[InboundMessageAttachment, ...], tuple[RefusedInboundItem, ...]]:
    """Fetch the named items of one event; one refused alone is returned refused.

    Any other failure propagates, and the provider delivers the event again.
    """

    received: list[InboundMessageAttachment] = []
    refused: list[RefusedInboundItem] = []
    for name, fetch in items:
        try:
            received.append(await fetch())
        except Exception as error:
            refusal = _refusal_of_the_item(name, error)
            if refusal is None:
                raise
            refused.append(refusal)
    return tuple(received), tuple(refused)


def _refusal_of_the_item(name: str, error: Exception) -> RefusedInboundItem | None:
    """The refusal of one attachment alone, or `None` when the failure is not its own.

    The supervision contract's first handling: an attachment over the ingress
    limit, one the provider answers a client error for, one that names no
    content, or one whose content cannot be decrypted, is refused by itself and
    its event still delivers everything else. Any other failure -- the network, a rate limit, a server error -- is
    transient and the caller retries the whole event. The reason is composed
    here, never taken from an HTTP error, whose text carries the request URL.
    """

    reason: str | None = None
    if isinstance(error, IngressMediaLimitExceeded):
        reason = (
            f"it is over the inbound limit of {MAX_INGRESS_ATTACHMENTS} "
            f"attachments and {MAX_INGRESS_BYTES // (1024 * 1024)} MiB per message"
        )
    elif isinstance(error, InboundItemWithoutContent):
        reason = "the provider named no content to download for it"
    elif isinstance(error, InboundItemUndecodable):
        reason = "its content could not be decrypted with the key the provider gave"
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if 400 <= status < 500 and status not in _TRANSIENT_CLIENT_STATUSES:
            reason = f"the provider refused to serve it (HTTP {status})"
    elif (
        isinstance(error, ProviderDeliveryError)
        and error.failure.category is DeliveryErrorCategory.PROVIDER_REJECTION
    ):
        reason = f"the provider refused to serve it ({error.failure.detail})"
    if reason is None:
        return None
    return RefusedInboundItem(name=name.strip() or "attachment", reason=reason)


# A request timeout and a rate limit say nothing about the item itself.
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 429})


__all__ = [
    "MAX_INGRESS_ATTACHMENTS",
    "MAX_INGRESS_BYTES",
    "InboundItemUndecodable",
    "InboundItemWithoutContent",
    "IngressMediaBudget",
    "IngressMediaLimitExceeded",
    "classify_media_kind",
    "frame_inbound_attachment",
    "read_bounded_bytes",
    "read_bounded_media",
    "read_bounded_response",
    "receive_items",
]

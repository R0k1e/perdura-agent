"""Submit one MIME message through Microsoft Graph over Host egress."""

from base64 import b64encode
from json import loads
from math import isfinite

from perdura.abi.execution.network import NetworkHttpRequestHead, network_body
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.email_credentials import MicrosoftSignInRequired
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory, http_destination
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.abi.plugin.upstream_error import error_body, upstream_error_text
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftMailResource,
    MicrosoftSignInError,
    MicrosoftTokenSource,
)

_SEND_MAIL_URL = "https://graph.microsoft.com/v1.0/me/sendMail"


class MicrosoftGraphMail:
    def __init__(
        self, egress: HostConfiguredEgressFactory, tokens: MicrosoftTokenSource
    ) -> None:
        self._egress = egress(http_destination(_SEND_MAIL_URL))
        self._tokens = tokens

    async def verify_permission(self) -> None:
        try:
            await self._tokens.access(MicrosoftMailResource.GRAPH)
        except MicrosoftSignInError:
            raise OSError(
                "Microsoft Graph Mail.Send token acquisition failed"
            ) from None

    async def send(self, mime: bytes) -> None:
        try:
            access = await self._tokens.access(MicrosoftMailResource.GRAPH)
        except (MicrosoftSignInRequired, MicrosoftSignInError, TimeoutError) as error:
            if isinstance(error, MicrosoftSignInRequired):
                category = DeliveryErrorCategory.AUTHENTICATION
            elif isinstance(error, TimeoutError):
                category = DeliveryErrorCategory.TIMEOUT
            else:
                category = DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=category,
                    detail=f"Microsoft Graph Mail.Send token acquisition failed. {error}",
                    possibly_delivered=False,
                )
            ) from None

        encoded = b64encode(mime)
        head = NetworkHttpRequestHead(
            method="POST",
            url=_SEND_MAIL_URL,
            headers=(
                ("authorization", f"Bearer {access}"),
                ("content-type", "text/plain"),
                ("content-length", str(len(encoded))),
            ),
        )
        body = network_body(encoded, block_bytes=self._egress.policy.block_bytes)
        mask = secret_mask((access,))
        try:
            async with self._egress.open_http(head, body) as exchange:
                status = exchange.head.status_code
                if status == 202:
                    return
                payload = b"".join([chunk async for chunk in exchange.body])
                retry_after = exchange.head.header_values("retry-after")
        except Exception as error:
            raise SecretMaskedError(error, mask) from None

        try:
            parsed = error_body(loads(payload))
        except (ValueError, RecursionError):
            parsed = None
        stated = upstream_error_text(
            body=parsed,
            text="",
            error_type="Microsoft Graph did not return an error message",
            credentials=mask.forms,
            status=status,
        )
        refused = 400 <= status < 500
        retry_after_seconds = None
        if status == 429:
            category = DeliveryErrorCategory.RATE_LIMITED
            retry_after_seconds = _retry_after_seconds(retry_after)
        elif status in (401, 403):
            category = DeliveryErrorCategory.AUTHENTICATION
        elif status >= 500:
            category = DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
        else:
            category = DeliveryErrorCategory.PROVIDER_REJECTION
        raise ProviderDeliveryError(
            ProviderDeliveryFailure(
                category=category,
                detail=f"Microsoft Graph sendMail {stated.as_sentence()}",
                possibly_delivered=not refused,
                retry_after_seconds=retry_after_seconds,
            )
        )


def _retry_after_seconds(values: tuple[str, ...]) -> float | None:
    if not values:
        return None
    try:
        seconds = float(values[0])
    except ValueError:
        return None
    return seconds if isfinite(seconds) and seconds >= 0 else None

"""Production provider ports for durable Communication delivery attempts."""

from __future__ import annotations

import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Protocol

import anyio
import httpx
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryPartialError,
)
from perdura.abi.plugin.email import (
    EmailDeliveryRoute,
    EmailOutboundMessage,
    EmailRecipientsRefusedError,
    EmailSendConfirmation,
)
from perdura.abi.plugin.endpoint import (
    EMAIL_PLATFORM,
    EndpointKind,
    email_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfileId,
    IMDeliveryTransport,
    IMMessageFormat,
    IMProviderSpec,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChooseManyRequest,
    ChooseOneRequest,
    CollectInputRequest,
    CollectSecretRequest,
    ConfirmationRequest,
    InteractionRequest,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretMaskedError
from perdura.app.delivery_executor import (
    DeliveryProviderRequest,
    ProviderDeliveryPort,
    ProviderDeliveryResult,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
    ProviderTarget,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    TextMessageContent,
)
from perdura.kernel.delivery.commands import (
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    ProviderReceipt,
    RefusedRecipient,
)
from perdura.primitive.identities import ContextId


class IMProviderSendPort(Protocol):
    def supports_idempotency(self, provider: str) -> bool: ...

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        endpoint_id: str,
        profile_id: GatewayProfileId,
        profile_owner: IMProfileOwner,
        expected_account: MessagingAccountPermissionObject | None,
        interaction: Interaction | None,
        request_message_id: str,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult: ...


class EmailProviderSendPort(Protocol):
    async def send_delivery(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
        native_delivery: NativeDeliveryReference | None = None,
    ) -> EmailSendConfirmation: ...


@dataclass(frozen=True)
class ProviderDeliveryResolverFactory:
    im: IMProviderSendPort
    email: EmailProviderSendPort
    gateway_specs: tuple[IMProviderSpec, ...]

    def build(self) -> ProductionProviderDeliveryPortResolver:
        return ProductionProviderDeliveryPortResolver(
            im=self.im,
            email=self.email,
            gateway_specs=self.gateway_specs,
        )


class ProductionProviderDeliveryPortResolver:
    """Closed production provider registry with per-attempt outcome memory."""

    def __init__(
        self,
        *,
        im: IMProviderSendPort,
        email: EmailProviderSendPort,
        gateway_specs: tuple[IMProviderSpec, ...],
    ) -> None:
        specs = {spec.platform: spec for spec in gateway_specs}
        if len(specs) != len(gateway_specs):
            raise ValueError(
                "ProductionProviderDeliveryPortResolver requires unique Gateway specs"
            )
        self._ports: dict[str, ProviderDeliveryPort] = {
            EMAIL_PLATFORM: _EmailDeliveryPort(email),
            **{
                platform: (
                    _LocalLedgerDeliveryPort(spec)
                    if spec.delivery_transport is IMDeliveryTransport.LOCAL_LEDGER
                    else _IMDeliveryPort(provider=platform, runtime=im, spec=spec)
                )
                for platform, spec in sorted(specs.items())
                if platform != EMAIL_PLATFORM
            },
        }

    def __call__(self, target: ProviderTarget) -> ProviderDeliveryPort:
        provider = (
            target.provider
            if isinstance(target, ImDeliveryTarget)
            else target.kind.value
        )
        port = self._ports.get(provider)
        if port is not None:
            return port
        return _UnsupportedDeliveryPort(provider)


class _IdempotentProviderPort:
    def __init__(self) -> None:
        self._completed: dict[
            str, tuple[DeliveryProviderRequest, ProviderDeliveryResult]
        ] = {}
        self._lock = anyio.Lock()

    async def send(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        async with self._lock:
            completed = self._completed.get(idempotency_key)
            if completed is not None:
                prior_request, outcome = completed
                if prior_request != request:
                    return _failure(
                        DeliveryErrorCategory.VALIDATION,
                        "idempotency key was reused for a different delivery request",
                    )
                return outcome
            outcome = await self._send_once(request, idempotency_key=idempotency_key)
            self._completed[idempotency_key] = (request, outcome)
            return outcome

    async def _send_once(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        raise NotImplementedError


class _LocalLedgerDeliveryPort(_IdempotentProviderPort):
    def __init__(self, spec: IMProviderSpec) -> None:
        super().__init__()
        self._spec = spec

    @property
    def supports_idempotency(self) -> bool:
        return self._spec.delivery_supports_idempotency

    async def _send_once(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        del idempotency_key
        target = request.provider_target
        if (
            not isinstance(target, ImDeliveryTarget)
            or target.provider != self._spec.platform
        ):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "local ledger delivery requires its registered Gateway target",
            )
        parsed = parse_endpoint_id(request.endpoint_id)
        if (
            parsed is None
            or parsed.kind is not EndpointKind.IM
            or parsed.platform != self._spec.platform
        ):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "local ledger delivery requires its Gateway EndpointId",
            )
        return _ack(str(request.message_id))


class _IMDeliveryPort(_IdempotentProviderPort):
    def __init__(
        self, *, provider: str, runtime: IMProviderSendPort, spec: IMProviderSpec
    ) -> None:
        super().__init__()
        self._provider = provider
        self._runtime = runtime
        self._spec = spec

    @property
    def supports_idempotency(self) -> bool:
        return self._runtime.supports_idempotency(self._provider)

    async def _send_once(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        target = request.provider_target
        if not isinstance(target, ImDeliveryTarget):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                f"{self._provider} delivery requires an IM delivery target",
            )
        parsed = parse_endpoint_id(request.endpoint_id)
        if (
            parsed is None
            or parsed.kind is not EndpointKind.IM
            or parsed.platform != self._provider
        ):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                f"{self._provider} delivery requires a matching IM EndpointId",
            )
        if isinstance(request.content, InteractionResponseContent):
            return _failure(
                DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
                "InteractionResponse cannot be sent proactively",
            )
        interaction = (
            render_interaction_request(request.content.request)
            if isinstance(request.content, InteractionRequestContent)
            else None
        )
        send_request = IMSendRequest(
            chat_id=target.chat_id or parsed.session or "",
            setup_person=target.setup_person,
            text=_render_text(request),
            attachments=_attachments(request),
            format=IMMessageFormat.PLAIN,
            idempotency_key=idempotency_key,
        )
        unsupported_media = tuple(
            dict.fromkeys(
                kind
                for kind in send_request.attachment_media_kinds()
                if kind not in self._spec.supported_media
            )
        )
        if unsupported_media:
            return _failure(
                DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
                f"{self._provider} does not support media kind "
                f"{[kind.value for kind in unsupported_media]!r}; "
                f"supported={sorted(kind.value for kind in self._spec.supported_media)!r}",
            )
        if target.profile_id is None or target.profile_owner is None:
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "External IM delivery requires captured profile identity and owner",
            )
        try:
            result = await self._runtime.send_delivery(
                send_request,
                context_id=request.context_id,
                endpoint_id=request.endpoint_id,
                profile_id=target.profile_id,
                profile_owner=target.profile_owner,
                expected_account=target.binding.account
                if isinstance(target.binding, PreparedAccountDeliveryBinding)
                else None,
                interaction=interaction,
                request_message_id=str(request.message_id),
                native_delivery=request.native_reference,
            )
        except Exception as error:
            return _exception_failure(error, provider=self._provider)
        if result.status is IMSendStatus.UNSUPPORTED:
            return _failure(
                DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
                f"{self._provider} adapter does not support this delivery",
            )
        if result.status is IMSendStatus.FAILED:
            return _failure(
                DeliveryErrorCategory.PROVIDER_REJECTION,
                f"{self._provider} adapter rejected the delivery",
            )
        receipt_id = result.message_ref.message_id.strip()
        if not receipt_id:
            return _failure(
                DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
                f"{self._provider} adapter returned no provider message id",
            )
        return _ack(
            receipt_id,
            im_conversation_id=result.message_ref.chat_id
            if target.setup_person
            else "",
        )


class _EmailDeliveryPort(_IdempotentProviderPort):
    def __init__(self, runtime: EmailProviderSendPort) -> None:
        super().__init__()
        self._runtime = runtime

    @property
    def supports_idempotency(self) -> bool:
        return False

    async def _send_once(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        del idempotency_key
        target = request.provider_target
        if not isinstance(target, EmailDeliveryTarget):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "email delivery requires an Email delivery target",
            )
        parsed = parse_endpoint_id(request.endpoint_id)
        if (
            parsed is None
            or parsed.kind is not EndpointKind.EMAIL
            or not parsed.mailbox_address
        ):
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "email delivery requires a canonical mailbox EndpointId",
            )
        if isinstance(request.content, InteractionResponseContent):
            return _failure(
                DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
                "InteractionResponse cannot be sent proactively",
            )
        text = _render_text(request)
        envelope = request.email_envelope
        if envelope is None:
            return _failure(
                DeliveryErrorCategory.VALIDATION,
                "email delivery requires one executor-resolved envelope",
            )
        try:
            result = await self._runtime.send_delivery(
                native_delivery=request.native_reference,
                route=envelope.route,
                account=envelope.account,
                credential_selection=envelope.credential_selection,
                message=EmailOutboundMessage(
                    subject=envelope.subject,
                    to=envelope.to,
                    text=text,
                    html=envelope.html,
                    cc=envelope.cc,
                    bcc=envelope.bcc,
                    reply_to=envelope.reply_to,
                    in_reply_to=envelope.in_reply_to,
                    references=envelope.references,
                ),
                attachments=_attachments(request),
            )
        except Exception as error:
            return _exception_failure(error, provider=EMAIL_PLATFORM)
        return _ack(
            result.rfc_message_id,
            refused_recipients=tuple(
                RefusedRecipient(
                    endpoint_id=email_endpoint_id(address),
                    reason=result.smtp_response[address],
                )
                for address in result.refused_recipients
            ),
        )


class _UnsupportedDeliveryPort:
    def __init__(self, provider: str) -> None:
        self._provider = provider

    @property
    def supports_idempotency(self) -> bool:
        return True

    async def send(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult:
        del request, idempotency_key
        return _failure(
            DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
            f"provider is not registered: {self._provider}",
        )


def _attachments(
    request: DeliveryProviderRequest,
) -> tuple[ResolvedMessageAttachment, ...]:
    return tuple(
        ResolvedMessageAttachment(
            resource_id=item.resource.resource_id,
            name=item.attachment.name,
            content_type=item.resource.media_type,
            content=item.content,
        )
        for item in request.attachments
    )


def _render_text(request: DeliveryProviderRequest) -> str:
    content = request.content
    if isinstance(content, TextMessageContent):
        return content.text
    if isinstance(content, MediaMessageContent):
        return content.caption or f"[{content.media_type}]"
    if isinstance(content, InteractionRequestContent):
        return _interaction_text(content.request)
    raise ValueError(
        "provider delivery cannot render InteractionResponse proactively; "
        f"message_id={request.message_id!r}"
    )


def _interaction_text(request: InteractionRequest) -> str:
    if isinstance(request, ApprovalRequest):
        return "\n\n".join(
            part
            for part in (
                request.title,
                "\n".join(permission.reason for permission in request.permissions),
            )
            if part
        )
    if isinstance(request, ConfirmationRequest):
        return "\n\n".join(part for part in (request.title, request.body) if part)
    if isinstance(request, ChooseOneRequest | ChooseManyRequest):
        choices = "\n".join(
            f"- {option.label}: {option.description}".rstrip(": ")
            for option in request.options
        )
        return "\n\n".join(
            part
            for part in (
                request.title,
                request.body,
                f"{request.question}\n{choices}",
            )
            if part
        )
    if isinstance(request, CollectInputRequest | CollectSecretRequest):
        fields = "\n".join(f"- {field.label}" for field in request.fields)
        return f"{request.title}\n\n{request.body}\n{fields}".strip()
    raise ValueError(
        "provider delivery received unsupported InteractionRequest; "
        f"request={request!r}"
    )


# Exceptions that prove the request never reached the provider, or that the
# provider answered and refused it. Any other exception may have been raised
# after the request was written.
_NOT_DELIVERED_EXCEPTIONS: tuple[type[Exception], ...] = (
    ConnectionRefusedError,
    socket.gaierror,
    EmailRecipientsRefusedError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.HTTPStatusError,
)


def _exception_failure(error: Exception, *, provider: str) -> FailedDeliveryOutcome:
    if isinstance(error, SecretMaskedError):
        # The mask carrier keeps the provider's exception for classification;
        # only its masked text may leave this boundary.
        underlying = _exception_failure(error.error, provider=provider)
        return underlying.model_copy(
            update={
                "error": underlying.error.model_copy(
                    update={"detail": f"{provider} delivery failed: {error}"}
                )
            }
        )
    if isinstance(error, ProviderDeliveryPartialError):
        underlying = _exception_failure(error.cause, provider=provider)
        return underlying.model_copy(
            update={
                "error": underlying.error.model_copy(
                    update={"possibly_delivered": True}
                )
            }
        )
    if isinstance(error, ProviderDeliveryError):
        failure = error.failure
        return FailedDeliveryOutcome(
            error=DeliveryError(
                category=failure.category,
                detail=failure.detail,
                possibly_delivered=failure.possibly_delivered,
            ),
            retry_after_seconds=failure.retry_after_seconds,
        )
    retry_after = None
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 429:
            category = DeliveryErrorCategory.RATE_LIMITED
            retry_after = _retry_after_seconds(error.response)
        elif status in (401, 403):
            category = DeliveryErrorCategory.AUTHENTICATION
        else:
            category = DeliveryErrorCategory.PROVIDER_REJECTION
    elif isinstance(error, TimeoutError | httpx.TimeoutException):
        category = DeliveryErrorCategory.TIMEOUT
    elif isinstance(error, PermissionError):
        category = DeliveryErrorCategory.AUTHENTICATION
    elif isinstance(error, ConnectionError | OSError | httpx.TransportError):
        category = DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
    elif isinstance(error, ValueError | TypeError):
        category = DeliveryErrorCategory.VALIDATION
    else:
        category = DeliveryErrorCategory.PROVIDER_REJECTION
    return FailedDeliveryOutcome(
        error=DeliveryError(
            category=category,
            detail=f"{provider} delivery failed: {type(error).__qualname__}: {error}",
            possibly_delivered=not isinstance(error, _NOT_DELIVERED_EXCEPTIONS),
        ),
        retry_after_seconds=retry_after,
    )


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            due_at = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
        if due_at.tzinfo is None:
            return None
        seconds = max(0.0, (due_at - datetime.now(UTC)).total_seconds())
    return seconds if isfinite(seconds) and seconds >= 0 else None


def _ack(
    receipt_id: str,
    *,
    refused_recipients: tuple[RefusedRecipient, ...] = (),
    im_conversation_id: str = "",
) -> AcknowledgedDeliveryOutcome:
    return AcknowledgedDeliveryOutcome(
        receipt=ProviderReceipt(
            receipt_id=receipt_id,
            refused_recipients=refused_recipients,
            im_conversation_id=im_conversation_id,
        )
    )


def _failure(
    category: DeliveryErrorCategory,
    detail: str,
) -> FailedDeliveryOutcome:
    return FailedDeliveryOutcome(error=DeliveryError(category=category, detail=detail))


__all__ = [
    "EmailProviderSendPort",
    "IMProviderSendPort",
    "ProductionProviderDeliveryPortResolver",
    "ProviderDeliveryResolverFactory",
]

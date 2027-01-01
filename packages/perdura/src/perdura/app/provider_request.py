"""What a provider is asked to send, resolved from the rows of its Context."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import NamedTuple, Protocol

from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import CHANNEL_SEND_SECRET_INPUTS
from perdura.abi.plugin.email import EmailAddress, EmailDeliveryRoute
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_boundary import (
    declared_secret_leaves,
    fill_secret_leaves,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    SecretResolverPort,
    contains_secret_reference,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.secret_reads import with_secrets
from perdura.kernel.communication.channel_rows import endpoint_row, message_row
from perdura.kernel.communication.messages import EmailDeliveryTarget, ProviderTarget
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    EmailEndpointDescriptor,
    MessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import CODE_RUN_RECORD, context_of
from perdura.kernel.delivery.models import DeliveryError, ProviderReceipt
from perdura.kernel.delivery.sends import Send
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.context_rows import registered_resource
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, NonNegativeFloat

type SecretResolvers = Callable[[ContextNow], Awaitable[SecretResolverPort]]


class DeliveryAttachmentPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    attachment: ResourceAttachment
    resource: ResourceRecord
    content: bytes


class ResolvedEmailDeliveryEnvelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    account: MessagingAccountPermissionObject
    credential_selection: SecretMaterializationRequest
    route: EmailDeliveryRoute
    subject: str
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...]
    bcc: tuple[EmailAddress, ...]
    reply_to: tuple[EmailAddress, ...]
    html: str
    in_reply_to: str
    references: tuple[str, ...]


class SendAttempt(BaseModel):
    """Which attempt of which send a provider call belongs to, never a grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId
    message_id: MessageId
    attempt: int
    endpoint_id: EndpointId
    provider_target: ProviderTarget


class ProviderSendRequest(SendAttempt):
    content: MessageContent
    attachments: tuple[DeliveryAttachmentPayload, ...]
    email_envelope: ResolvedEmailDeliveryEnvelope | None = None

    @property
    def reference(self) -> SendAttempt:
        return SendAttempt(
            **{name: getattr(self, name) for name in SendAttempt.model_fields}
        )


class FailedAttempt(BaseModel):
    """One attempt the provider did not acknowledge, and how long it asks to wait."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error: DeliveryError
    retry_after_seconds: NonNegativeFloat | None = None


type ProviderSendResult = ProviderReceipt | FailedAttempt


class ProviderSendPort(Protocol):
    """One provider call. Whether and when to try again is decided outside it.

    ``supports_idempotency`` promises that a second send under the same key adds
    nothing to the first, also after a restart.
    """

    @property
    def supports_idempotency(self) -> bool: ...

    def defer(self, request: ProviderSendRequest) -> bool:
        """Whether the provider will wake this Context when it can send."""
        ...

    async def send(
        self, request: ProviderSendRequest, *, idempotency_key: str
    ) -> ProviderSendResult: ...


class ProviderSendPortResolver(Protocol):
    def __call__(self, target: ProviderTarget) -> ProviderSendPort: ...


class DeliveryResourceReader(Protocol):
    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes: ...


class ContextResourceRuntime(Protocol):
    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService: ...


class ContextDeliveryResourceReader:
    """Read delivery bytes only through the canonical Job resource authority."""

    def __init__(self, runtime: ContextResourceRuntime) -> None:
        self._runtime = runtime

    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes:
        resources = self._runtime.context_resource_service(context_id)
        canonical = await resources.resolve_record(record.resource_id)
        if canonical != record:
            raise RuntimeError(
                "ContextDeliveryResourceReader.read: delivery references non-canonical "
                f"resource metadata; context_id={context_id!r} "
                f"resource_id={record.resource_id!r}"
            )
        return await resources.read(record.resource_id)


class _Posted(NamedTuple):
    """The Message of a send, with everything the provider needs beside it."""

    message: PostedCommunicationMessage
    attachments: tuple[tuple[ResourceAttachment, ResourceRecord], ...]
    email_envelope: ResolvedEmailDeliveryEnvelope | None


def _posted(rows: RowReader, send: Send) -> _Posted:
    message = message_row(rows, send.message_id)
    if isinstance(message.content, TextMessageContent) and contains_secret_reference(
        message.content.text
    ):
        _require_own_source(rows, message)
    return _Posted(
        message,
        tuple(
            (attachment, registered_resource(rows, attachment.resource_id))
            for attachment in message.attachments
        ),
        _resolve_email_envelope(rows, send.delivery.provider_target),
    )


def _require_own_source(rows: RowReader, posted: PostedCommunicationMessage) -> None:
    """Refuse to fill a secret into a Message this Context did not write."""

    context_id = context_of(rows).context_id
    origin = posted.origin
    if origin is None:
        sender = endpoint_row(rows, posted.sender_endpoint_id).endpoint.descriptor
        if (
            not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != context_id
        ):
            raise RuntimeError(
                "Secret delivery requires its actual owning Context source"
            )
        return
    if origin.context_id != context_id:
        raise RuntimeError("Secret delivery cannot substitute its source Context")
    # The upgrade made the released Step a CodeRun of its Context; the
    # Context's own secrets fill what it sent.
    code = rows.get(CODE_RUN_RECORD, str(origin.step_id))
    if code is None or code.run_id != origin.run_id:
        raise RuntimeError(
            "Secret delivery provenance does not belong to its canonical Run"
        )


async def provider_send_request(
    contexts: ContextReads,
    now: ContextNow,
    send: Send,
    *,
    resources: DeliveryResourceReader,
    secret_resolvers: SecretResolvers,
) -> ProviderSendRequest:
    context_id = now.record.context_id
    posted = await contexts.read(context_id, lambda rows: _posted(rows, send))
    attachments: list[DeliveryAttachmentPayload] = []
    for attachment, resource in posted.attachments:
        attachments.append(
            DeliveryAttachmentPayload(
                attachment=attachment,
                resource=resource,
                content=await resources.read(context_id, resource),
            )
        )
    return ProviderSendRequest(
        context_id=context_id,
        operation_id=send.operation.operation_id,
        message_id=send.message_id,
        attempt=send.delivery.attempts + 1,
        endpoint_id=send.delivery.endpoint_id,
        provider_target=send.delivery.provider_target,
        content=await _filled_content(
            posted.message.content, now=now, secret_resolvers=secret_resolvers
        ),
        attachments=tuple(attachments),
        email_envelope=posted.email_envelope,
    )


async def _filled_content(
    content: MessageContent, *, now: ContextNow, secret_resolvers: SecretResolvers
) -> MessageContent:
    if not isinstance(content, TextMessageContent):
        return content
    if not contains_secret_reference(content.text):
        return content
    resolver = await secret_resolvers(now)
    sent: JsonObject = {"text": content.text}
    leaves = declared_secret_leaves(sent, CHANNEL_SEND_SECRET_INPUTS)
    resolved = await with_secrets(partial(fill_secret_leaves, sent, leaves, resolver))
    filled = resolved.arguments["text"]
    if not isinstance(filled, str) or not filled:
        raise TypeError(
            f"im.send.text must fill to text; got {type(filled).__qualname__!r}"
        )
    return content.model_copy(update={"text": filled})


def _resolve_email_envelope(
    rows: RowReader, target: ProviderTarget
) -> ResolvedEmailDeliveryEnvelope | None:
    if not isinstance(target, EmailDeliveryTarget):
        return None

    def addresses(endpoint_ids: tuple[EndpointId, ...]) -> tuple[EmailAddress, ...]:
        resolved: list[EmailAddress] = []
        for endpoint_id in endpoint_ids:
            descriptor = endpoint_row(rows, endpoint_id).endpoint.descriptor
            if not isinstance(descriptor, EmailEndpointDescriptor):
                raise ValueError(
                    "Email target requires Email endpoint; "
                    f"endpoint_id={endpoint_id!r} descriptor={descriptor!r}"
                )
            resolved.append(EmailAddress(address=descriptor.mailbox_address))
        return tuple(resolved)

    return ResolvedEmailDeliveryEnvelope(
        account=target.account,
        credential_selection=target.credential_selection,
        route=target.route,
        subject=target.subject,
        to=addresses(target.to_endpoint_ids),
        cc=addresses(target.cc_endpoint_ids),
        bcc=addresses(target.bcc_endpoint_ids),
        reply_to=addresses(target.reply_to_endpoint_ids),
        html=target.html,
        in_reply_to=target.in_reply_to,
        references=target.references,
    )


__all__ = [
    "ContextDeliveryResourceReader",
    "DeliveryAttachmentPayload",
    "DeliveryResourceReader",
    "FailedAttempt",
    "ProviderSendPort",
    "ProviderSendPortResolver",
    "ProviderSendRequest",
    "ProviderSendResult",
    "ResolvedEmailDeliveryEnvelope",
    "SecretResolvers",
    "SendAttempt",
    "provider_send_request",
]

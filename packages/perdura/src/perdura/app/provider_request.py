"""What a provider is asked to send, resolved from the state of its Context."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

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
from perdura.kernel.communication.messages import EmailDeliveryTarget, ProviderTarget
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    EmailEndpointDescriptor,
    MessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import DeliveryError, ProviderReceipt
from perdura.kernel.delivery.sends import Send
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OperationId,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, NonNegativeFloat

type SecretResolvers = Callable[[ContextState], Awaitable[SecretResolverPort]]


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
    """One provider call. Whether and when to try again is decided outside it."""

    async def send(
        self, request: ProviderSendRequest, *, idempotency_key: str
    ) -> ProviderSendResult: ...


class ProviderSendPortResolver(Protocol):
    def __call__(self, target: ProviderTarget) -> ProviderSendPort: ...


class DeliveryResourceReader(Protocol):
    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes: ...


class CanonicalContextResources(Protocol):
    def resolve_record(self, resource_id: ResourceId) -> ResourceRecord: ...

    def read(self, resource_id: ResourceId) -> bytes: ...


class ContextResourceRuntime(Protocol):
    def context_resource_service(
        self, context_id: ContextId
    ) -> CanonicalContextResources: ...


class ContextDeliveryResourceReader:
    """Read delivery bytes only through the canonical Job resource authority."""

    def __init__(self, runtime: ContextResourceRuntime) -> None:
        self._runtime = runtime

    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes:
        resources = self._runtime.context_resource_service(context_id)
        canonical = resources.resolve_record(record.resource_id)
        if canonical != record:
            raise RuntimeError(
                "ContextDeliveryResourceReader.read: delivery references non-canonical "
                f"resource metadata; context_id={context_id!r} "
                f"resource_id={record.resource_id!r}"
            )
        return resources.read(record.resource_id)


async def provider_send_request(
    state: ContextState,
    send: Send,
    *,
    resources: DeliveryResourceReader,
    secret_resolvers: SecretResolvers,
) -> ProviderSendRequest:
    context_id = state.record.context_id
    posted = state.communication.posted_message(send.message_id)
    target = send.delivery.provider_target
    attachments: list[DeliveryAttachmentPayload] = []
    for attachment in posted.attachments:
        resource = state.resources.require(attachment.resource_id)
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
        provider_target=target,
        content=await _filled_delivery_content(
            posted,
            state=state,
            context_id=context_id,
            secret_resolvers=secret_resolvers,
        ),
        attachments=tuple(attachments),
        email_envelope=_resolve_email_envelope(state, target),
    )


async def _filled_delivery_content(
    posted: PostedCommunicationMessage,
    *,
    state: ContextState,
    context_id: ContextId,
    secret_resolvers: SecretResolvers,
) -> MessageContent:
    content = posted.content
    if not isinstance(content, TextMessageContent):
        return content
    if not contains_secret_reference(content.text):
        return content
    origin = posted.origin
    if origin is None:
        sender = state.communication.endpoint(
            posted.sender_endpoint_id
        ).endpoint.descriptor
        if (
            not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != context_id
        ):
            raise RuntimeError(
                "Secret delivery requires its actual owning Context source"
            )
    else:
        if origin.context_id != context_id:
            raise RuntimeError("Secret delivery cannot substitute its source Context")
        # The upgrade made the released Step a CodeRun of its Context; the
        # Context's own secrets fill what it sent.
        code = state.code_runs.record(CodeRunId(str(origin.step_id)))
        if code is None or code.run_id != origin.run_id:
            raise RuntimeError(
                "Secret delivery provenance does not belong to its canonical Run"
            )
    resolver = await secret_resolvers(state)
    sent: JsonObject = {"text": content.text}
    filled = fill_secret_leaves(
        sent, declared_secret_leaves(sent, CHANNEL_SEND_SECRET_INPUTS), resolver
    ).arguments["text"]
    if not isinstance(filled, str) or not filled:
        raise TypeError(
            f"im.send.text must fill to text; got {type(filled).__qualname__!r}"
        )
    return content.model_copy(update={"text": filled})


def _resolve_email_envelope(
    state: ContextState,
    target: ProviderTarget,
) -> ResolvedEmailDeliveryEnvelope | None:
    if not isinstance(target, EmailDeliveryTarget):
        return None

    def addresses(endpoint_ids: tuple[EndpointId, ...]) -> tuple[EmailAddress, ...]:
        resolved: list[EmailAddress] = []
        for endpoint_id in endpoint_ids:
            descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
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

"""Production provider delivery mapping and idempotency behavior."""

from __future__ import annotations

import smtplib
import socket
from dataclasses import dataclass

import httpx
import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.im_delivery import prepared_im_delivery_binding, require_fixture_im_account
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailRecipientsRefusedError,
    EmailSendConfirmation,
)
from perdura.abi.plugin.endpoint import (
    dashboard_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfileId,
    IMAccountPermissionIdentity,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.interaction import FormInteraction
from perdura.abi.plugin.interaction_protocol import (
    ChoiceOption,
    ChooseOneRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.delivery_executor import (
    DeliveryAttachmentPayload,
    DeliveryProviderRequest,
    ResolvedEmailDeliveryEnvelope,
)
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.delivery.commands import (
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
)
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import DeliveryAbandonReason
from perdura.kernel.delivery.transform import project_delivery_failure
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.telegram.provider import build_provider_spec
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    RuntimeComponentId,
)
from pydantic import ValidationError

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


_DELIVERY_IDENTITY = IMAccountPermissionIdentity(
    principal="synthetic-sdk-sender", service="https://synthetic-im.example.test"
)


@pytest.mark.parametrize("delay", (-1.0, float("inf"), float("nan")))
def test_provider_failure_refuses_invalid_retry_delay(delay: float) -> None:
    with pytest.raises(ValidationError):
        ProviderDeliveryFailure(
            category=DeliveryErrorCategory.RATE_LIMITED,
            detail="throttled",
            possibly_delivered=False,
            retry_after_seconds=delay,
        )


@dataclass
class _IMCall:
    context_id: ContextId
    request: IMSendRequest
    endpoint_id: str
    profile_id: GatewayProfileId
    profile_owner: IMProfileOwner
    interaction: object
    request_message_id: str
    native_delivery: NativeDeliveryReference


class _IM:
    def __init__(self, *, message_id: str = "provider-message-1") -> None:
        self.message_id = message_id
        self.calls: list[_IMCall] = []
        self.error: Exception | None = None

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return _DELIVERY_IDENTITY

    def supports_idempotency(self, provider: str) -> bool:
        del provider
        return False

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        expected_account: object,
        endpoint_id: str,
        profile_id: GatewayProfileId,
        profile_owner: IMProfileOwner,
        interaction: object,
        request_message_id: str,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult:
        assert native_delivery is not None
        assert native_delivery.context_id == context_id
        assert str(native_delivery.endpoint_id) == endpoint_id
        assert str(native_delivery.message_id) == request_message_id
        assert isinstance(native_delivery.provider_target, ImDeliveryTarget)
        assert native_delivery.provider_target.chat_id == request.chat_id
        assert native_delivery.provider_target.profile_id == profile_id
        assert native_delivery.provider_target.profile_owner == profile_owner
        assert isinstance(
            native_delivery.provider_target.binding, PreparedAccountDeliveryBinding
        )
        assert native_delivery.provider_target.binding.account == expected_account
        require_fixture_im_account(expected_account, self.permission_identity)
        self.calls.append(
            _IMCall(
                context_id,
                request,
                endpoint_id,
                profile_id,
                profile_owner,
                interaction,
                request_message_id,
                native_delivery,
            )
        )
        if self.error is not None:
            raise self.error
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="telegram",
                connection_name="main",
                chat_id=request.chat_id,
                message_id=self.message_id,
            ),
            raw={},
        )


@dataclass
class _EmailCall:
    route: EmailDeliveryRoute
    message: object
    attachments: tuple[ResolvedMessageAttachment, ...]
    native_delivery: NativeDeliveryReference


class _Email:
    def __init__(self) -> None:
        self.calls: list[_EmailCall] = []
        self.error: Exception | None = None

    async def send_delivery(
        self,
        *,
        route: EmailDeliveryRoute,
        account: object,
        credential_selection: object,
        message: object,
        attachments: tuple[ResolvedMessageAttachment, ...],
        native_delivery: NativeDeliveryReference | None = None,
    ) -> EmailSendConfirmation:
        assert native_delivery is not None
        assert isinstance(native_delivery.provider_target, EmailDeliveryTarget)
        assert native_delivery.provider_target.account == account
        assert (
            native_delivery.provider_target.credential_selection == credential_selection
        )
        assert native_delivery.provider_target.route == route
        self.calls.append(_EmailCall(route, message, attachments, native_delivery))
        if self.error is not None:
            raise self.error
        return EmailSendConfirmation.model_validate(
            {
                "rfc_message_id": "<mail-1@example.com>",
                "accepted_recipients": ["user@example.com"],
                "subject": message.subject,
                "to": [item.model_dump() for item in message.to],
            }
        )


def _resolver(
    im: _IM | None = None,
    email: _Email | None = None,
) -> tuple[ProductionProviderDeliveryPortResolver, _IM, _Email]:
    im_runtime = _IM() if im is None else im
    email_runtime = _Email() if email is None else email
    return (
        ProductionProviderDeliveryPortResolver(
            im=im_runtime,
            email=email_runtime,
            gateway_specs=(
                build_dashboard_im_spec(),
                build_provider_spec(host_configured_egress),
            ),
        ),
        im_runtime,
        email_runtime,
    )


def _request(
    *,
    provider: str,
    endpoint_id: str,
    target: str,
    content: object | None = None,
    attachments: tuple[DeliveryAttachmentPayload, ...] = (),
) -> DeliveryProviderRequest:
    if provider == "dashboard":
        provider_target = ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="dashboard",
            chat_id=target,
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        )
    elif provider == "email":
        provider_target = EmailDeliveryTarget(
            account=email_delivery_account("sender@example.test"),
            credential_selection=email_delivery_credentials(
                email_delivery_account("sender@example.test")
            ),
            kind=DeliveryTargetKind.EMAIL,
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=_EMAIL_EXECUTION_OWNER,
            ),
            subject="Status",
            to_endpoint_ids=(email_endpoint_id(target),),
        )
    else:
        provider_target = ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=provider,
            chat_id=target,
            profile_id=GatewayProfileId("main"),
            profile_owner=IMProfileOwner.context(ContextId("delivery-context")),
            binding=prepared_im_delivery_binding(
                owner=IMProfileOwner.context(ContextId("delivery-context")),
                platform=provider,
                name="main",
                identity=_DELIVERY_IDENTITY,
            ),
        )
    return DeliveryProviderRequest.model_validate(
        {
            "context_id": str(_EMAIL_EXECUTION_OWNER.context_id)
            if provider == "email"
            else "delivery-context",
            "delivery_id": "delivery-1",
            "message_id": "message-1",
            "attempt": 1,
            "endpoint_id": endpoint_id,
            "provider_target": provider_target,
            "content": content
            or TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            "attachments": attachments,
            "email_envelope": (
                ResolvedEmailDeliveryEnvelope(
                    account=email_delivery_account("sender@example.test"),
                    credential_selection=email_delivery_credentials(
                        email_delivery_account("sender@example.test")
                    ),
                    route=EmailDeliveryRoute(
                        owner=IMProfileOwner.instance(),
                        name="main",
                        execution=_EMAIL_EXECUTION_OWNER,
                    ),
                    subject="Status",
                    to=(EmailAddress(address=target),),
                    cc=(),
                    bcc=(),
                    reply_to=(),
                    html="",
                    in_reply_to="",
                    references=(),
                )
                if provider == "email"
                else None
            ),
        }
    )


def _attachment() -> DeliveryAttachmentPayload:
    digest = ResourceDigest("a" * 64)
    resource_id = ResourceId("resource-1")
    return DeliveryAttachmentPayload(
        attachment=ResourceAttachment(resource_id=resource_id, name="report.txt"),
        resource=ResourceRecord(
            resource_id=resource_id,
            digest=digest,
            size=ByteCount(4),
            media_type=MediaType("text/plain"),
            locator=canonical_resource_locator(digest),
        ),
        content=b"data",
    )


def _receipt(outcome: object) -> str:
    assert isinstance(outcome, AcknowledgedDeliveryOutcome)
    return outcome.receipt.receipt_id


@pytest.mark.anyio
async def test_dashboard_ack_uses_canonical_message_id_without_external_send() -> None:
    resolver, im, email = _resolver()
    request = _request(
        provider="dashboard",
        endpoint_id=dashboard_endpoint_id("task-1"),
        target="task-1",
    )
    port = resolver(request.provider_target)

    first = await port.send(request, idempotency_key="delivery-1:1")
    second = await port.send(request, idempotency_key="delivery-1:1")

    assert _receipt(first) == "message-1"
    assert second == first


@pytest.mark.anyio
async def test_dashboard_delivery_rejects_non_dashboard_endpoint_without_external_send() -> (
    None
):
    resolver, im, email = _resolver()
    request = _request(
        provider="dashboard",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="unused",
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="dashboard:invalid-endpoint:1",
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.VALIDATION


@pytest.mark.anyio
async def test_dashboard_idempotency_key_cannot_rebind_to_another_message() -> None:
    resolver, im, email = _resolver()
    first = _request(
        provider="dashboard",
        endpoint_id=dashboard_endpoint_id("task-1"),
        target="task-1",
    )
    second = first.model_copy(update={"message_id": "message-2"})
    port = resolver(first.provider_target)

    acknowledged = await port.send(first, idempotency_key="dashboard:delivery:1")
    rejected = await port.send(second, idempotency_key="dashboard:delivery:1")

    assert _receipt(acknowledged) == "message-1"
    assert isinstance(rejected, FailedDeliveryOutcome)
    assert rejected.error.category is DeliveryErrorCategory.VALIDATION


@pytest.mark.anyio
async def test_im_maps_text_attachments_and_reuses_same_provider_receipt() -> None:
    resolver, im, _ = _resolver()
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
        attachments=(_attachment(),),
    )
    port = resolver(request.provider_target)

    first = await port.send(request, idempotency_key="delivery-1:1")
    second = await port.send(request, idempotency_key="delivery-1:1")

    assert _receipt(first) == "provider-message-1"
    assert second == first
    assert len(im.calls) == 1
    assert im.calls[0].native_delivery == request.native_reference
    assert im.calls[0].context_id == request.context_id
    assert im.calls[0].profile_id == GatewayProfileId("main")
    assert im.calls[0].profile_owner == IMProfileOwner.context(
        ContextId("delivery-context")
    )
    assert im.calls[0].request.text == "hello"
    assert im.calls[0].request.attachments[0].content == b"data"
    assert im.calls[0].request.idempotency_key == "delivery-1:1"


@pytest.mark.anyio
async def test_im_maps_interaction_request_to_native_renderer_contract() -> None:
    resolver, im, _ = _resolver()
    content = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=ContextId("delivery-context"),
        run_id=RunId("run-1"),
        request=ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="Choose",
            body="Choose an environment",
            question="Environment?",
            options=(
                ChoiceOption(value="prod", label="Production"),
                ChoiceOption(value="dev", label="Development"),
            ),
        ),
    )
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
        content=content,
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert _receipt(outcome) == "provider-message-1"
    assert isinstance(im.calls[0].interaction, FormInteraction)
    assert im.calls[0].interaction.body == "Choose an environment"
    assert im.calls[0].request_message_id == "message-1"


@pytest.mark.anyio
async def test_email_maps_connection_recipient_content_and_attachments() -> None:
    resolver, _, email = _resolver()
    request = _request(
        provider="email",
        endpoint_id=email_endpoint_id("ops@example.com"),
        target="user@example.com",
        attachments=(_attachment(),),
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert _receipt(outcome) == "<mail-1@example.com>"
    assert len(email.calls) == 1
    assert email.calls[0].native_delivery == request.native_reference
    assert email.calls[0].route == request.provider_target.route
    assert email.calls[0].message.text == "hello"
    assert email.calls[0].attachments[0].content == b"data"


@pytest.mark.anyio
async def test_interaction_response_and_unknown_provider_fail_typed_without_send() -> (
    None
):
    resolver, im, _ = _resolver()
    response = InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION,
            confirmed=True,
        ),
    )
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
        content=response,
    )

    interaction_outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )
    unknown_request = _request(
        provider="unknown",
        endpoint_id=im_session_endpoint_id("unknown", "main", "chat-1"),
        target="chat-1",
    )
    unknown_outcome = await resolver(unknown_request.provider_target).send(
        unknown_request,
        idempotency_key="delivery-1:1",
    )

    assert isinstance(interaction_outcome, FailedDeliveryOutcome)
    assert interaction_outcome.error.category is (
        DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
    )
    assert isinstance(unknown_outcome, FailedDeliveryOutcome)
    assert (
        unknown_outcome.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
    )


@pytest.mark.anyio
async def test_provider_exception_and_missing_receipt_are_typed_failures() -> None:
    timeout_im = _IM()
    timeout_im.error = TimeoutError("slow")
    resolver, _, _ = _resolver(im=timeout_im)
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
    )

    timeout = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )
    missing_resolver, _, _ = _resolver(im=_IM(message_id=""))
    missing = await missing_resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert isinstance(timeout, FailedDeliveryOutcome)
    assert timeout.error.category is DeliveryErrorCategory.TIMEOUT
    assert isinstance(missing, FailedDeliveryOutcome)
    assert missing.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY


_HTTP_REQUEST = httpx.Request("POST", "https://provider.example/send")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "category", "possibly_delivered"),
    (
        (TimeoutError("slow"), DeliveryErrorCategory.TIMEOUT, True),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.AUTHENTICATION,
                    detail="Current authority refused",
                    possibly_delivered=False,
                )
            ),
            DeliveryErrorCategory.AUTHENTICATION,
            False,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="Generation ended before contact",
                    possibly_delivered=False,
                )
            ),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            False,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="Generation ended after contact",
                    possibly_delivered=True,
                )
            ),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            True,
        ),
        (ConnectionResetError(), DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, True),
        (BrokenPipeError(), DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, True),
        (OSError("tls eof"), DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, True),
        (
            smtplib.SMTPServerDisconnected("closed"),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            True,
        ),
        (
            ConnectionRefusedError(),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            False,
        ),
        (
            socket.gaierror(socket.EAI_NONAME, "unknown host"),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            False,
        ),
        (
            EmailRecipientsRefusedError("all recipients refused"),
            DeliveryErrorCategory.PROVIDER_REJECTION,
            False,
        ),
        (
            httpx.ReadTimeout("slow", request=_HTTP_REQUEST),
            DeliveryErrorCategory.TIMEOUT,
            True,
        ),
        (
            httpx.ConnectError("refused", request=_HTTP_REQUEST),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            False,
        ),
        (
            httpx.HTTPStatusError(
                "rate limited",
                request=_HTTP_REQUEST,
                response=httpx.Response(429, request=_HTTP_REQUEST),
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            False,
        ),
        (httpx.ConnectTimeout("slow"), DeliveryErrorCategory.TIMEOUT, False),
        (httpx.PoolTimeout("busy"), DeliveryErrorCategory.TIMEOUT, False),
        (httpx.WriteError("lost"), DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, True),
        (
            httpx.RemoteProtocolError("response interrupted"),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            True,
        ),
    ),
)
async def test_provider_exception_states_whether_the_attempt_may_have_been_delivered(
    error: Exception,
    category: DeliveryErrorCategory,
    possibly_delivered: bool,
) -> None:
    failing_im = _IM()
    failing_im.error = error
    resolver, _, _ = _resolver(im=failing_im)
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is category
    assert outcome.error.possibly_delivered is possibly_delivered


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("retry_after", "delay"),
    (
        ("3", 3.0),
        ("0", 0.0),
        ("-2", None),
        ("NaN", None),
        ("inf", None),
        ("invalid", None),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),
    ),
)
async def test_http_rate_limit_preserves_only_finite_nonnegative_retry_delay(
    retry_after: str, delay: float | None
) -> None:
    failing_im = _IM()
    failing_im.error = httpx.HTTPStatusError(
        "throttled",
        request=_HTTP_REQUEST,
        response=httpx.Response(
            429, headers={"Retry-After": retry_after}, request=_HTTP_REQUEST
        ),
    )
    resolver, _, _ = _resolver(im=failing_im)
    request = _request(
        provider="telegram",
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        target="chat-1",
    )
    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )
    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.RATE_LIMITED
    assert outcome.retry_after_seconds == delay


@pytest.mark.anyio
async def test_masked_email_failure_keeps_its_retry_classification() -> None:
    """A temporary SMTP refusal behind the credential mask is still retried."""

    credential = "mail-password-value"  # pragma: allowlist secret
    deferring_email = _Email()
    deferring_email.error = SecretMaskedError(
        ProviderDeliveryError(
            ProviderDeliveryFailure(
                category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                detail=f"deferred for {credential}",
                possibly_delivered=False,
            )
        ),
        secret_mask((credential,)),
    )
    resolver, _, _ = _resolver(email=deferring_email)
    request = _request(
        provider="email",
        endpoint_id=email_endpoint_id("ops@example.com"),
        target="user@example.com",
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
    assert outcome.error.possibly_delivered is False
    assert outcome.error.retryable
    assert credential not in outcome.error.detail


@pytest.mark.anyio
async def test_wholly_refused_email_is_abandoned_without_an_uncertain_note() -> None:
    refusing_email = _Email()
    refusing_email.error = EmailRecipientsRefusedError("all recipients refused")
    resolver, _, _ = _resolver(email=refusing_email)
    request = _request(
        provider="email",
        endpoint_id=email_endpoint_id("ops@example.com"),
        target="user@example.com",
    )

    outcome = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.possibly_delivered is False
    abandoned = Message(
        meta=MessageMeta(
            id=MessageId("abandoned-1"),
            name=DELIVERY_ABANDONED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("provider-delivery-test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=DeliveryAbandoned(
            delivery_id=DeliveryId("delivery-1"),
            message_id=MessageId("sent-1"),
            reason=DeliveryAbandonReason.TERMINAL_FAILURE,
            error=outcome.error,
            subject="Status",
        ),
    )
    mailbox_item = project_delivery_failure(abandoned, AgentViewContext())
    assert mailbox_item.data["outcome_note"] is None

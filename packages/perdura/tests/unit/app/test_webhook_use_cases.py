from __future__ import annotations

from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ForbiddenBoundaryError,
)
from perdura.app.webhook_use_cases import WebhookUseCases
from perdura.contracts.webhooks import (
    ValidatedWebhookIngress,
    WebhookIngressRequest,
    WebhookResult,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.instance.webhooks import (
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookEventTarget,
    WebhookSecretRef,
    decide_receive_webhook_delivery,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RequestId,
    SecretBindingId,
)
from returns.result import Failure


def _endpoint_state() -> InstanceState:
    command = RegisterWebhookEndpoint(
        config=WebhookEndpointConfig(
            endpoint_id=WebhookEndpointId("github-main"),
            provider="github",
            auth_kind=WebhookAuthKind.GITHUB_SIGNATURE,
            credential_ref=WebhookSecretRef("secret-ref-1"),
            credential_binding=SecretBindingMetadata(
                name="secret-ref-1",
                owner=IMProfileOwner.instance(),
                binding_identity=SecretBindingId("fixture-webhook-use-cases-binding"),
            ),
            targets=(
                WebhookEventTarget(
                    context_id=ContextId("context-1"),
                    subscription_id=SubscriptionId("subscription-1"),
                ),
            ),
            deliver_only=True,
        ),
        message_id=MessageId("endpoint-registered"),
        occurred_at=OccurredAt(1.0),
    )
    webhooks = reduce_webhook_message(
        build_empty_instance_state().webhooks,
        decide_register_webhook_endpoint(
            command,
            build_empty_instance_state().webhooks,
        ),
    )
    return InstanceState(settings=build_empty_instance_settings(), webhooks=webhooks)


class _Runtime:
    def __init__(self) -> None:
        self._state = _endpoint_state()
        self.instance_commands: list[Command] = []

    @property
    def state(self) -> InstanceState:
        return self._state

    def command_time(self) -> OccurredAt:
        return OccurredAt(20.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        assert isinstance(command.data, ReceiveWebhookDelivery)
        message = decide_receive_webhook_delivery(command.data, self._state.webhooks)
        self._state = self._state.model_copy(
            update={
                "webhooks": reduce_webhook_message(self._state.webhooks, message),
            }
        )
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(message.meta.id,),
        )


async def test_ingress_commits_only_instance_delivery_for_recoverable_saga() -> None:
    runtime = _Runtime()
    use_cases = WebhookUseCases()
    request = WebhookIngressRequest(
        body=b'{"ref":"refs/heads/main"}',
        headers={"content-type": "application/json"},
    )

    ingress = ValidatedWebhookIngress(
        payload={
            "ref": "refs/heads/main",
            "value": [{"id": "notification-1", "clientState": "plaintext"}],
        },
        headers={
            "authorization": "Bearer plaintext",
            "content-type": "application/json",
            "x-github-delivery": "delivery-1",
            "x-github-event": "push",
        },
    )
    context = BoundaryCallContext(
        request_id=RequestId("request-1"),
        principal_id="webhook:github-main",
        capabilities=frozenset({"webhook-ingress:github-main"}),
        source_plane=BoundarySourcePlane.INGRESS,
        trace_context=BoundaryTraceContext(),
    )
    result = (
        await use_cases.ingest_authorized(
            context,
            runtime,
            "github-main",
            request,
            ingress,
        )
    ).unwrap()

    assert result == WebhookResult(status="ok")
    assert len(runtime.instance_commands) == 1
    delivery = runtime.instance_commands[0].data
    assert isinstance(delivery, ReceiveWebhookDelivery)
    assert tuple(header.name for header in delivery.headers) == (
        "content-type",
        "x-github-delivery",
        "x-github-event",
    )

    duplicate = (
        await use_cases.ingest_authorized(
            context,
            runtime,
            "github-main",
            request,
            ingress,
        )
    ).unwrap()
    assert duplicate == WebhookResult(status="ok", duplicate_delivery=True)
    assert len(runtime.instance_commands) == 1


async def test_ingress_rejects_context_for_another_endpoint() -> None:
    runtime = _Runtime()
    result = await WebhookUseCases().ingest_authorized(
        BoundaryCallContext(
            request_id=RequestId("request-mismatch"),
            principal_id="webhook:another",
            capabilities=frozenset({"webhook-ingress:another"}),
            source_plane=BoundarySourcePlane.INGRESS,
            trace_context=BoundaryTraceContext(),
        ),
        runtime,
        "github-main",
        WebhookIngressRequest(body=b"{}", headers={}),
        ValidatedWebhookIngress(payload={}, headers={}),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ForbiddenBoundaryError)
    assert runtime.instance_commands == []

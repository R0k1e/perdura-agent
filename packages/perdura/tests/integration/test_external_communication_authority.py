"""Behavior contract for the single external communication authority."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import complete_communication
from helpers.im_delivery import prepared_im_delivery_binding, require_fixture_im_account
from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import Message
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    DeliveryPolicy,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
    ProviderDeliveryPartialError,
)
from perdura.abi.plugin.email import (
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOperationContext,
    EmailOutboundMessage,
    EmailSendConfirmation,
    MaterializedEmailTransport,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import (
    prepare_email_credentials,
    resolve_email_credentials,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    CommittedIMIngressIntent,
    GatewayProfile,
    GatewayProfileId,
    IMAccountPermissionIdentity,
    IMEvent,
    IMIngressMechanism,
    IMSendRequest,
    IMSendResult,
    ResolvedMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata, SecretResolverPort
from perdura.abi.plugin.webhook import WebhookIMSource
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.delivery_executor import (
    DeliveryProviderRequest,
    DurableDeliveryExecutor,
    ProviderDeliveryPort,
)
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.webhook_ingress_saga import (
    CommittedWebhookIngressSaga,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    CreatedEmailAdapter,
    EmailAdapterPort,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    CommunicationState,
    EndpointProjection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    ScheduleFired,
    SchedulePurpose,
    ScheduleRegistered,
)
from perdura.kernel.context.scheduling.reducer import (
    reduce_schedule_fired,
    reduce_schedule_registered,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    FIRE_RETRY,
    RECORD_OUTCOME,
    START_ATTEMPT,
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    decide_fire_retry,
    decide_record_outcome,
    decide_start_attempt,
)
from perdura.kernel.delivery.models import (
    DeliveryAbandonReason,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.delivery.reducer import (
    reduce_delivery_abandoned,
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_succeeded,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.webhooks import (
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
    decide_receive_webhook_delivery,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.telegram.provider import build_provider_spec
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretBindingId,
    SecretName,
)

_DELIVERY_IDENTITY = IMAccountPermissionIdentity(
    principal="synthetic-sdk-sender", service="https://synthetic-im.example.test"
)


async def _unchanged_event(profile: GatewayProfile, event: IMEvent) -> IMEvent:
    del profile
    return event


_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


@dataclass
class _IngressRuntime:
    state: InstanceState
    contexts: dict[ContextId, ContextState]
    instance_commands: list[Command] = field(default_factory=list)
    context_commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    # Quarantined owners are absent from context_ids(), so ingress never asks
    # their unavailable runtime for a snapshot.
    quarantined_contexts: frozenset[ContextId] = field(default_factory=frozenset)

    async def read_instance_command_receipt(self, command_id):
        """This bound routing fixture has no retained discovery receipts."""
        return None

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.contexts)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        if context_id in self.quarantined_contexts:
            raise ContextRuntimeUnavailableError(context_id)
        return self.contexts[context_id]

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        self.context_commands.append((context_id, command))
        return _append_receipt(f"context-{len(self.context_commands)}")

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        return _append_receipt(f"instance-{len(self.instance_commands)}")

    def command_time(self) -> OccurredAt:
        return OccurredAt(2.0)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        raise AssertionError(
            f"text ingress must not register resources; context={context_id}"
        )


def _append_receipt(message_id: str) -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId(message_id),),
    )


def _gateway_profile() -> GatewayProfile:
    owner = IMProfileOwner.instance()
    return GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        platform="telegram",
        connection_name="main",
        owner=owner,
    )


def _ingress_account():
    return prepared_im_delivery_binding(
        owner=_gateway_profile().owner,
        platform="telegram",
        name="main",
        identity=_DELIVERY_IDENTITY,
    ).account


def _ingress_context_state(context_id: ContextId) -> ContextState:
    endpoint_id = im_session_endpoint_id("telegram", "main", "100")
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Ingress owner",
            instructions="",
            opened_message_id=MessageId(f"{context_id}-opened"),
        ),
        communication=CommunicationState(
            endpoints=(
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=endpoint_id,
                        descriptor=ImEndpointDescriptor(
                            kind=EndpointKind.IM,
                            platform="telegram",
                            connection="main",
                            session="100",
                            name="Verified conversation",
                            owner_context_id=context_id,
                            profile_id=_gateway_profile().profile_id,
                            profile_owner=_gateway_profile().owner,
                            setup_account=_ingress_account(),
                        ),
                    ),
                    registered_at=OccurredAt(1.0),
                ),
            ),
            memberships=(
                ChannelMembership(
                    channel_id=ChannelId("channel-1"),
                    endpoint_id=endpoint_id,
                ),
            ),
        ),
    )


def _live_or_polling_runtime() -> _IngressRuntime:
    return _IngressRuntime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_gateway_profile(),)),
        ),
        contexts={
            ContextId("context-1"): _ingress_context_state(ContextId("context-1"))
        },
    )


def _webhook_runtime_and_message() -> tuple[_IngressRuntime, Message]:
    profile = _gateway_profile()
    account = _ingress_account()
    binding = SecretBindingMetadata(
        name=SecretName("ingress-signing"),
        owner=account.owner,
        binding_identity=SecretBindingId("ingress-signing-lifetime"),
    )
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("telegram-main"),
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        credential_ref=WebhookSecretRef(binding.name),
        credential_binding=binding,
        im_account=account,
        provider="telegram",
        public_base_url="https://perdura.example",
        enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        profile_id=_gateway_profile().profile_id,
    )
    registered_message = decide_register_webhook_endpoint(
        RegisterWebhookEndpoint(
            config=endpoint,
            message_id=MessageId("registered"),
            occurred_at=OccurredAt(1.0),
        ),
        build_empty_instance_state().webhooks,
    )
    registered = reduce_webhook_message(
        build_empty_instance_state().webhooks,
        registered_message,
    )
    committed = decide_receive_webhook_delivery(
        ReceiveWebhookDelivery(
            endpoint_id=endpoint.endpoint_id,
            im_source=WebhookIMSource(
                profile=profile, account=account, credential_binding=binding
            ),
            delivery_id=None,
            event_name="telegram.webhook",
            payload={
                "update_id": 1,
                "message": {
                    "message_id": 5,
                    "from": {"id": 9, "first_name": "User"},
                    "chat": {"id": 100},
                    "text": "hello",
                },
            },
            headers=(),
            message_id=MessageId("delivery"),
            occurred_at=OccurredAt(2.0),
        ),
        registered,
    )
    runtime = _IngressRuntime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_gateway_profile(),)),
            webhooks=registered,
        ),
        contexts={
            ContextId("context-1"): _ingress_context_state(ContextId("context-1"))
        },
    )
    return runtime, committed


def _posted_semantics(command: Command) -> tuple[object, ...]:
    posted = PostCommunicationMessage.model_validate(command.data)
    return (
        command.name,
        command.command_id,
        posted.channel_id,
        posted.sender_endpoint_id,
        posted.content,
        posted.attachments,
        posted.reply_to,
        posted.occurred_at,
    )


@pytest.mark.anyio
async def test_live_polling_and_committed_webhook_route_the_same_ingress_semantics() -> (
    None
):
    event = IMEvent(
        chat_id="100",
        sender_id="9",
        sender_name="User",
        text="hello",
        message_id="5",
        source_account_identity=_DELIVERY_IDENTITY,
        raw={},
    )
    live = _live_or_polling_runtime()
    polling = _live_or_polling_runtime()
    webhook, committed = _webhook_runtime_and_message()

    await CommunicationIngressService(
        live, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_gateway_profile(), event)
    await CommunicationIngressService(
        polling, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_gateway_profile(), event)

    class _Planner:
        def plan(
            self,
            endpoint: WebhookEndpointConfig,
            committed_message: Message,
            *,
            connection_name: str,
            agent_identity: str = "",
        ) -> tuple[CommittedIMIngressIntent, ...]:
            del endpoint, committed_message, agent_identity
            return (
                CommittedIMIngressIntent(
                    connection_name="main",
                    event=event,
                ),
            )

    await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(webhook, committed)

    assert len(live.context_commands) == 1
    assert len(polling.context_commands) == 1
    assert len(webhook.context_commands) == 1
    assert _posted_semantics(live.context_commands[0][1]) == _posted_semantics(
        polling.context_commands[0][1]
    )
    assert _posted_semantics(live.context_commands[0][1]) == _posted_semantics(
        webhook.context_commands[0][1]
    )


@pytest.mark.anyio
async def test_gateway_ingress_routes_to_a_healthy_context_while_an_unrelated_context_is_quarantined() -> (
    None
):
    """One quarantined Context must not break routing for the rest.

    A context directory may outlive a resident runtime. The ingress candidate
    set contains only available Contexts, so a quarantined owner cannot prevent
    a healthy owner from receiving its message.
    """

    event = IMEvent(
        chat_id="100",
        sender_id="9",
        sender_name="User",
        text="hello",
        message_id="5",
        source_account_identity=_DELIVERY_IDENTITY,
        raw={},
    )
    runtime = _IngressRuntime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_gateway_profile(),)),
        ),
        contexts={
            ContextId("healthy-context"): _ingress_context_state(
                ContextId("healthy-context")
            )
        },
        quarantined_contexts=frozenset({ContextId("quarantined-context")}),
    )

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_gateway_profile(), event)

    assert len(runtime.context_commands) == 1
    assert runtime.context_commands[0][0] == ContextId("healthy-context")


class _Resources:
    async def read(self, context_id: ContextId, record: object) -> bytes:
        del context_id, record
        raise AssertionError("a delivery without attachments must not read resources")


class _SuccessfulProvider(ProviderDeliveryPort):
    def __init__(self) -> None:
        self.requests: list[tuple[DeliveryProviderRequest, str]] = []

    @property
    def supports_idempotency(self) -> bool:
        return True

    async def send(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> AcknowledgedDeliveryOutcome:
        self.requests.append((request, idempotency_key))
        return AcknowledgedDeliveryOutcome(receipt={"receipt_id": "provider-1"})


class _DeliveryRuntime:
    def __init__(self) -> None:
        self.now = OccurredAt(10.0)
        # product-budget: the delivery policy the stub runtime declares to the product
        self.policy = DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        )
        posted = PostedCommunicationMessage.model_validate(
            {
                "message_id": "message-1",
                "channel_id": "channel-1",
                "sender_endpoint_id": str(
                    context_endpoint_id(ContextId("delivery-context"))
                ),
                "content": {"kind": "text", "text": "hello"},
                "attachments": [],
                "reply_to": None,
                "occurred_at": 1.0,
                "origin": None,
            }
        )
        record = DeliveryRecord(
            delivery_id=DeliveryId("delivery-1"),
            message_id=posted.message_id,
            endpoint_id=EndpointId("im:telegram:main:chat-1"),
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="telegram",
                chat_id="chat-1",
                profile_id=gateway_profile_id(
                    IMProfileOwner.instance(), "telegram", "main"
                ),
                profile_owner=IMProfileOwner.instance(),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.instance(),
                    platform="telegram",
                    name="main",
                    identity=_DELIVERY_IDENTITY,
                ),
            ),
        )
        context_id = ContextId("delivery-context")
        self.state = ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Delivery owner",
                instructions="",
                opened_message_id=MessageId("delivery-context-opened"),
            ),
            communication=complete_communication(messages=(posted,)),
            delivery=DeliveryState(deliveries=(record,)),
        )
        self.commands: list[Command] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state

    def command_time(self) -> OccurredAt:
        return self.now

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        assert context_id == self.state.record.context_id
        self.commands.append(command)
        delivery = self.state.delivery
        schedules = self.state.schedules
        if command.name == START_ATTEMPT:
            start = StartDeliveryAttempt.model_validate(command.data)
            delivery = reduce_delivery_attempted(
                delivery,
                decide_start_attempt(start, delivery, self.policy),
            )
        if command.name == FIRE_RETRY:
            retry = FireDeliveryRetry.model_validate(command.data)
            schedules = reduce_schedule_fired(
                schedules,
                ScheduleFired(schedule_id=retry.schedule_id, fired_at=retry.fired_at),
            )
            delivery = reduce_delivery_attempted(
                delivery, decide_fire_retry(retry, delivery, self.policy).attempted
            )
        if command.name == RECORD_OUTCOME:
            outcome = RecordDeliveryOutcome.model_validate(command.data)
            decision = decide_record_outcome(outcome, delivery, self.policy)
            if decision.succeeded is not None:
                delivery = reduce_delivery_succeeded(delivery, decision.succeeded)
            if decision.failed is not None:
                delivery = reduce_delivery_failed(delivery, decision.failed)
            if decision.abandoned is not None:
                delivery = reduce_delivery_abandoned(
                    delivery, decision.abandoned, at=self.command_time()
                )
            if decision.retry_registration is not None:
                intent = decision.retry_registration
                assert outcome.retry_schedule_id is not None
                schedules = reduce_schedule_registered(
                    schedules,
                    ScheduleRegistered(
                        schedule_id=outcome.retry_schedule_id,
                        purpose=SchedulePurpose.DELIVERY_RETRY,
                        due_at=OccurredAt(outcome.occurred_at + intent.delay_seconds),
                        target=DeliveryRetryTarget(
                            delivery_id=intent.delivery_id,
                            next_attempt=intent.next_attempt,
                        ),
                    ),
                )
        self.state = self.state.model_copy(
            update={"delivery": delivery, "schedules": schedules}
        )
        position = LogPosition(len(self.commands))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(MessageId(f"committed-{position}"),),
        )


async def _no_delivery_preparation(state: ContextState, target: object) -> None:
    del state, target


async def _empty_secret_resolver(
    state: ContextState, run_id: RunId | None
) -> SecretResolverPort:
    del state, run_id
    return SecretResolver(lambda _name: None)


@pytest.mark.anyio
async def test_durable_executor_calls_provider_once_for_one_attempt() -> None:
    runtime = _DeliveryRuntime()
    successful_provider = _SuccessfulProvider()
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda provider: successful_provider,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: runtime.policy,
        prepare_delivery=_no_delivery_preparation,
        secret_resolvers=_empty_secret_resolver,
    )

    await executor.catch_up(ContextId("delivery-context"))

    assert len(successful_provider.requests) == 1
    request, idempotency_key = successful_provider.requests[0]
    assert request.attempt == 1
    assert idempotency_key == "delivery-1:1"
    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.SUCCEEDED
    )


@dataclass
class _FailingIMRuntime:
    calls: list[IMSendRequest] = field(default_factory=list)
    error: Exception = field(default_factory=lambda: TimeoutError("provider timeout"))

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
        interaction: Interaction | None,
        request_message_id: str,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult:
        require_fixture_im_account(expected_account, self.permission_identity)
        del (
            context_id,
            expected_account,
            endpoint_id,
            profile_id,
            profile_owner,
            interaction,
            request_message_id,
            native_delivery,
        )
        self.calls.append(request)
        raise self.error


_SEND_REQUEST = httpx.Request("POST", "https://provider.example/send")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "category", "delay"),
    (
        (
            httpx.ConnectError("refused"),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            2.0,
        ),
        (httpx.ConnectTimeout("slow connect"), DeliveryErrorCategory.TIMEOUT, 2.0),
        (
            httpx.HTTPStatusError(
                "throttled",
                request=_SEND_REQUEST,
                response=httpx.Response(
                    429, headers={"Retry-After": "7"}, request=_SEND_REQUEST
                ),
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            7.0,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.RATE_LIMITED,
                    detail="provider throttled the send",
                    possibly_delivered=False,
                    retry_after_seconds=7,
                )
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            7.0,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.RATE_LIMITED,
                    detail="provider throttled the send briefly",
                    possibly_delivered=False,
                    retry_after_seconds=0.5,
                )
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            2.0,
        ),
    ),
)
async def test_durable_provider_failures_follow_finite_schedule(
    error: Exception, category: DeliveryErrorCategory, delay: float
) -> None:
    runtime = _DeliveryRuntime()
    # product-budget: the delivery policy whose retry schedule is under test
    runtime.policy = DeliveryPolicy(
        timeout_seconds=1, max_attempts=3, backoff_seconds=(2, 5)
    )
    transport = _FailingIMRuntime(error=error)
    providers = ProductionProviderDeliveryPortResolver(
        im=transport,
        email=_UnusedEmailRuntime(),
        gateway_specs=(build_provider_spec(host_configured_egress),),
    )
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=providers,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: runtime.policy,
        prepare_delivery=_no_delivery_preparation,
        secret_resolvers=_empty_secret_resolver,
    )

    await executor.catch_up(runtime.state.record.context_id)

    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert record.phase is DeliveryPhase.RETRY_WAIT
    assert record.last_error is not None
    assert record.last_error.category is category
    assert record.last_error.possibly_delivered is False
    (first_schedule,) = runtime.state.schedules.pending()
    assert first_schedule.due_at == runtime.now + delay
    await executor.catch_up(runtime.state.record.context_id)
    assert len(transport.calls) == 1

    # Recreate both executor and retained state before firing the persisted retry.
    runtime.state = ContextState.model_validate_json(runtime.state.model_dump_json())
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=providers,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: runtime.policy,
        prepare_delivery=_no_delivery_preparation,
        secret_resolvers=_empty_secret_resolver,
    )
    for attempt in (2, 3):
        (pending,) = runtime.state.schedules.pending()
        runtime.now = pending.due_at
        await executor.catch_up(runtime.state.record.context_id)
        assert len(transport.calls) == attempt
    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert record.phase is DeliveryPhase.ABANDONED
    assert record.abandon_reason is DeliveryAbandonReason.EXHAUSTED
    assert record.completed_attempts == 3
    assert runtime.state.schedules.pending() == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "category", "reason"),
    (
        (
            httpx.ReadTimeout("response lost"),
            DeliveryErrorCategory.TIMEOUT,
            DeliveryAbandonReason.OUTCOME_UNKNOWN,
        ),
        (
            httpx.WriteError("write interrupted"),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            DeliveryAbandonReason.OUTCOME_UNKNOWN,
        ),
        (
            ProviderDeliveryPartialError(httpx.ConnectError("later chunk refused")),
            DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            DeliveryAbandonReason.OUTCOME_UNKNOWN,
        ),
        (
            ProviderDeliveryPartialError(
                ProviderDeliveryError(
                    ProviderDeliveryFailure(
                        category=DeliveryErrorCategory.RATE_LIMITED,
                        detail="later chunk throttled",
                        possibly_delivered=False,
                        retry_after_seconds=7,
                    )
                )
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            DeliveryAbandonReason.OUTCOME_UNKNOWN,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.RATE_LIMITED,
                    detail="an earlier part may have been sent",
                    possibly_delivered=True,
                    retry_after_seconds=7,
                )
            ),
            DeliveryErrorCategory.RATE_LIMITED,
            DeliveryAbandonReason.OUTCOME_UNKNOWN,
        ),
        (
            ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.AUTHENTICATION,
                    detail="credential refused",
                    possibly_delivered=False,
                )
            ),
            DeliveryErrorCategory.AUTHENTICATION,
            DeliveryAbandonReason.TERMINAL_FAILURE,
        ),
    ),
)
async def test_non_idempotent_delivery_preserves_uncertain_and_terminal_failures(
    error: Exception, category: DeliveryErrorCategory, reason: DeliveryAbandonReason
) -> None:
    runtime = _DeliveryRuntime()
    # product-budget: the delivery policy whose retry schedule is under test
    runtime.policy = DeliveryPolicy(
        timeout_seconds=1, max_attempts=3, backoff_seconds=(2, 5)
    )
    transport = _FailingIMRuntime(error=error)
    providers = ProductionProviderDeliveryPortResolver(
        im=transport,
        email=_UnusedEmailRuntime(),
        gateway_specs=(build_provider_spec(host_configured_egress),),
    )
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=providers,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: runtime.policy,
        prepare_delivery=_no_delivery_preparation,
        secret_resolvers=_empty_secret_resolver,
    )
    await executor.catch_up(runtime.state.record.context_id)
    await executor.catch_up(runtime.state.record.context_id)
    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert record.phase is DeliveryPhase.ABANDONED
    assert record.abandon_reason is reason
    assert record.last_error is not None
    assert record.last_error.category is category
    assert len(transport.calls) == 1
    assert runtime.state.schedules.pending() == ()


class _UnusedEmailRuntime:
    async def send_delivery(
        self,
        *,
        connection_name: str,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
    ) -> EmailSendConfirmation:
        del connection_name, message, attachments
        raise AssertionError("the IM provider contract must not invoke Email")


@pytest.mark.anyio
async def test_provider_adapter_reports_failure_without_internal_retry() -> None:
    runtime = _FailingIMRuntime()
    resolver = ProductionProviderDeliveryPortResolver(
        im=runtime,
        email=_UnusedEmailRuntime(),
        gateway_specs=(build_provider_spec(host_configured_egress),),
    )
    request = DeliveryProviderRequest(
        context_id=ContextId("delivery-owner"),
        delivery_id=DeliveryId("delivery-1"),
        message_id=MessageId("message-1"),
        attempt=1,
        endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="telegram",
            chat_id="chat-1",
            profile_id=gateway_profile_id(
                IMProfileOwner.instance(), "telegram", "main"
            ),
            profile_owner=IMProfileOwner.instance(),
            binding=prepared_im_delivery_binding(
                owner=IMProfileOwner.instance(),
                platform="telegram",
                name="main",
                identity=_DELIVERY_IDENTITY,
            ),
        ),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(),
    )

    result = await resolver(request.provider_target).send(
        request,
        idempotency_key="delivery-1:1",
    )

    assert len(runtime.calls) == 1
    assert isinstance(result, FailedDeliveryOutcome)


class _EmailConfig:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "email"
        return {
            "profiles": [
                {
                    "name": "main",
                    "fields": {
                        "email_address": "ops@example.com",
                        "smtp_host": "smtp.example.test",
                        "smtp_port": "587",
                        "smtp_security": "starttls",
                        "imap_host": "imap.example.test",
                        "imap_port": "993",
                        "imap_security": "tls",
                    },
                    "secret_refs": {
                        "username": {"name": "email-user"},
                        "password": {"name": "email-password"},
                    },
                }
            ]
        }

    def read_secret_values(self) -> dict[str, str]:
        return {
            "email-user": "ops",
            "email-password": "secret",  # pragma: allowlist secret
        }


@dataclass
class _EmailAdapter:
    send_count: int = 0

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def list_folders(self) -> list[str]:
        return ["INBOX"]

    async def list_messages(
        self, *, folder: str, limit: int, unread_only: bool
    ) -> tuple[list[EmailMessageSummary], int]:
        del folder, limit, unread_only
        return [], 0

    async def get_message(self, *, folder: str, imap_uid: str) -> EmailMessageDetail:
        del folder, imap_uid
        raise AssertionError("not used by this contract")

    async def mark_read(self, *, folder: str, imap_uid: str) -> None:
        del folder, imap_uid

    async def move(self, *, folder: str, imap_uid: str, target_folder: str) -> None:
        del folder, imap_uid, target_folder

    async def send(
        self,
        message: EmailOutboundMessage,
        *,
        attachments: list[ResolvedMessageAttachment] | None = None,
    ) -> EmailSendConfirmation:
        del attachments
        self.send_count += 1
        return EmailSendConfirmation(
            rfc_message_id="<mail-1@example.com>",
            accepted_recipients=tuple(item.address for item in message.to),
            subject=message.subject,
            to=message.to,
        )


@dataclass(frozen=True)
class _EmailFactory:
    adapter: EmailAdapterPort

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        assert transport.selection.email_address == "ops@example.com"
        resolved = resolve_email_credentials(
            transport.selection.credentials, transport.resolver
        )
        assert resolved.password == "secret"  # pragma: allowlist secret
        return CreatedEmailAdapter(self.adapter, resolved.mask)


def _email_transport(context: EmailOperationContext) -> MaterializedEmailTransport:
    profile = resolve_im_profile(
        context.config.read_plugin_config_payload("email"),
        "main",
        platform="email",
        context="external-communication-authority",
    )
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=context.owner,
        name="main",
        profile=profile,
    )
    bindings = {
        name: SecretBindingMetadata(
            name=SecretName(name),
            owner=context.owner,
            binding_identity=SecretBindingId(f"external-authority-{name}"),
        )
        for name in ("email-user", "email-password")
    }
    values = _EmailConfig().read_secret_values()
    return MaterializedEmailTransport(
        PreparedEmailTransport(
            account=account,
            email_address=account.account_identity,
            service=EmailServiceIdentity.model_validate_json(account.service_identity),
            credentials=prepare_email_credentials(profile, bindings),
        ),
        SecretResolver(values.get, binding_metadata=bindings.get),
    )


@pytest.mark.anyio
async def test_email_tool_send_cannot_bypass_durable_delivery() -> None:
    adapter = _EmailAdapter()
    operations = StandardEmailOperationPort(_EmailFactory(adapter))
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_EmailConfig(),
        owner=IMProfileOwner.instance(),
    )
    connected = await operations.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport(context),
    )

    with pytest.raises(ValueError, match="unknown operation"):
        await operations.invoke(
            "email.send",
            {
                "name": "main",
                "subject": "Status",
                "to": ["user@example.com"],
                "text": "Ready",
            },
            context,
            connection=connected.connection,
        )

    assert adapter.send_count == 0


pytestmark = pytest.mark.contract_family("runtime.messaging")

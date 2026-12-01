from __future__ import annotations

from helpers.actor_deadline import actor_test_deadline
from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.events import RECORD_EXTERNAL_EVENT_FIRE
from perdura.abi.plugin.gateway import (
    CommittedIMIngressIntent,
    GatewayProfile,
    IMEvent,
    IMIngressMechanism,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookDeliveryReceived, WebhookIMSource
from perdura.abi.tool.availability import AgentRole
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.webhook_ingress_saga import (
    CommittedWebhookIngressSaga,
    WebhookIngressFailureKind,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    CommunicationState,
    EndpointProjection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import RECORD_REPLY_REFUSAL
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.reply_refusal import (
    InboundReplyRefusalReason,
    RecordInboundReplyRefusal,
)
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.delivery.models import (
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.webhooks import (
    ReceiveWebhookDelivery,
    RecordWebhookTargetOutcome,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookEventTarget,
    WebhookSecretRef,
    decide_receive_webhook_delivery,
    decide_record_webhook_target_outcome,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    SecretBindingId,
    WorkItemId,
)


async def _unchanged_event(profile: GatewayProfile, event: IMEvent) -> IMEvent:
    del profile
    return event


_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")


def _account():
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="chat_vendor",
        profile_name="main",
        account_identity="fixture-authenticated-principal",
        service_identity="fixture-configured-service",
    )


def _committed(
    targets: tuple[WebhookEventTarget, ...] = (),
    *,
    deliver_only: bool = False,
):
    profile_id = gateway_profile_id(IMProfileOwner.instance(), "chat_vendor", "main")
    profile = GatewayProfile(
        profile_id=profile_id,
        owner=IMProfileOwner.instance(),
        platform="chat_vendor",
        connection_name="main",
    )
    config = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("chat_vendor-main"),
        provider="chat_vendor",
        targets=targets,
        public_base_url="https://perdura.example",
        enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        profile_id=None if deliver_only else profile_id,
        **(
            {
                "deliver_only": True,
                "auth_kind": WebhookAuthKind.HMAC_SHA256,
                "credential_ref": WebhookSecretRef("secret-ref"),
                "credential_binding": SecretBindingMetadata(
                    name="secret-ref",
                    owner=IMProfileOwner.context(_CONTEXT_ID),
                    binding_identity=SecretBindingId("fixture-webhook-saga-binding"),
                ),
                "owner_context_id": _CONTEXT_ID,
                "name": "orders",
            }
            if deliver_only
            else {
                "auth_kind": WebhookAuthKind.HMAC_SHA256,
                "credential_ref": WebhookSecretRef("im-signing"),
                "credential_binding": SecretBindingMetadata(
                    name="im-signing",
                    owner=IMProfileOwner.instance(),
                    binding_identity=SecretBindingId("im-signing-lifetime"),
                ),
                "im_account": _account(),
            }
        ),
    )
    initial = build_empty_instance_state().model_copy(
        update={"gateways": InstanceGatewayState(profiles=(profile,))}
    )
    registered_message = decide_register_webhook_endpoint(
        RegisterWebhookEndpoint(
            config=config,
            message_id=MessageId("registered"),
            occurred_at=OccurredAt(1.0),
        ),
        initial.webhooks,
    )
    registered = reduce_webhook_message(initial.webhooks, registered_message)
    binding = config.credential_binding
    assert binding is not None
    delivery_message = decide_receive_webhook_delivery(
        ReceiveWebhookDelivery(
            endpoint_id=config.endpoint_id,
            im_source=None
            if deliver_only
            else WebhookIMSource(
                profile=profile,
                account=_account(),
                credential_binding=binding,
            ),
            delivery_id=None,
            event_name="chat_vendor.webhook",
            payload={
                "update_id": 1,
                "message": {
                    "message_id": 5,
                    "from": {"id": 9, "first_name": "Bob"},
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
    delivered = reduce_webhook_message(registered, delivery_message)
    return (
        InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(profile,)),
            webhooks=delivered,
        ),
        delivery_message,
    )


class _Runtime:
    def __init__(
        self,
        *,
        bound: bool,
        targets: tuple[WebhookEventTarget, ...] = (),
        failing_contexts: frozenset[ContextId] = frozenset(),
        deliver_only: bool = False,
        drop_endpoint: bool = False,
    ) -> None:
        self._state, self.committed = _committed(targets, deliver_only=deliver_only)
        if drop_endpoint:
            self._state = self._state.model_copy(
                update={
                    "webhooks": self._state.webhooks.model_copy(
                        update={"endpoints": ()}
                    )
                }
            )
        self.failing_contexts = failing_contexts
        self.commands: list[tuple[ContextId, Command]] = []
        self.instance_commands: list[Command] = []
        self.resources = _ResourceService()
        endpoint_id = im_session_endpoint_id("chat_vendor", "main", "100")
        channel_id = ChannelId("channel-1")
        communication = CommunicationState()
        if bound:
            communication = CommunicationState(
                endpoints=(
                    EndpointProjection(
                        endpoint=CommunicationEndpoint(
                            endpoint_id=endpoint_id,
                            descriptor=ImEndpointDescriptor(
                                kind=EndpointKind.IM,
                                platform="chat_vendor",
                                connection="main",
                                session="100",
                                name="Bob",
                                owner_context_id=_CONTEXT_ID,
                                profile_id=gateway_profile_id(
                                    IMProfileOwner.instance(), "chat_vendor", "main"
                                ),
                                profile_owner=IMProfileOwner.instance(),
                                setup_account=_account(),
                            ),
                        ),
                        registered_at=OccurredAt(1.0),
                    ),
                ),
                channels=(
                    ChannelProjection(
                        definition=ChannelDefinition(
                            channel_id=channel_id,
                            name=ChannelName("Chat"),
                        ),
                        created_at=OccurredAt(1.0),
                    ),
                ),
                memberships=(
                    ChannelMembership(channel_id=channel_id, endpoint_id=endpoint_id),
                ),
            )
        self.context = ContextState(
            record=ContextRecord(
                context_id=_CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Webhook ingress",
                goal="Route committed provider webhook events",
            ),
            communication=communication,
        )

    def with_waited_outbound(self, outbound: MessageId) -> _Runtime:
        endpoint_id = im_session_endpoint_id("chat_vendor", "main", "100")
        lineage = ContextLineage(nodes=(self.context.record,))
        run = RunRecord(
            permission_goal_epoch=0,
            invocation=RunInvocation(
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                operation_id=OperationId("operation-1"),
            ),
            responsible_endpoint_id=context_endpoint_id(_CONTEXT_ID),
            driver=LlmDriverSpec(description="Webhook ingress fixture"),
            configuration=resolve_context(lineage),
            phase=RunPhase.WAITING,
            wait_reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
            system_recovery_ceiling=3,
        )
        self.context = self.context.model_copy(
            update={
                "delivery": DeliveryState(
                    deliveries=(
                        DeliveryRecord(
                            delivery_id=DeliveryId("delivery-1"),
                            message_id=outbound,
                            endpoint_id=endpoint_id,
                            provider_target=ImDeliveryTarget(
                                kind=DeliveryTargetKind.IM,
                                provider="chat_vendor",
                                chat_id="100",
                                profile_id=gateway_profile_id(
                                    IMProfileOwner.instance(), "chat_vendor", "main"
                                ),
                                profile_owner=IMProfileOwner.instance(),
                                binding=PreparedAccountDeliveryBinding(
                                    account=MessagingAccountPermissionObject(
                                        instance_id=LOCAL_INSTANCE_ID,
                                        owner=IMProfileOwner.instance(),
                                        platform="chat_vendor",
                                        profile_name="main",
                                        account_identity="fixture-authenticated-principal",
                                        service_identity="fixture-configured-service",
                                    )
                                ),
                            ),
                            phase=DeliveryPhase.SUCCEEDED,
                            completed_attempts=1,
                            provider_receipt=ProviderReceipt(
                                receipt_id="provider-parent-99"
                            ),
                        ),
                    )
                ),
                "work": WorkState(
                    items=(
                        WorkItemRecord(
                            work_item_id=WorkItemId("work-1"),
                            context_id=_CONTEXT_ID,
                            goal="await the operator's reply",
                            phase=WorkPhase.ACTIVE,
                            origin=WorkItemOrigin.AGENT,
                            active_wait=WorkWaitRegistration(
                                run_id=_RUN_ID,
                                registration_id=MessageId("wait-1"),
                                registration_position=LogPosition(1),
                                wait=MessageWorkWait(
                                    matches=(MessageMatch(reply_to=outbound),),
                                ),
                            ),
                        ),
                    )
                ),
                "runs": (run,),
            }
        )
        return self

    @property
    def state(self) -> InstanceState:
        return self._state

    def context_ids(self) -> tuple[ContextId, ...]:
        return (_CONTEXT_ID,)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT_ID
        return self.context

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if context_id in self.failing_contexts:
            raise RuntimeError("sentinel provider payload must not be persisted")
        self.commands.append((context_id, command))
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("effect"),),
        )

    async def read_instance_command_receipt(self, command_id):
        """This routing fixture has no retained discovery source receipts."""
        return None

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        if isinstance(command.data, RecordWebhookTargetOutcome):
            outcome_message = decide_record_webhook_target_outcome(
                command.data,
                self._state.webhooks,
            )
            self._state = self._state.model_copy(
                update={
                    "webhooks": reduce_webhook_message(
                        self._state.webhooks, outcome_message
                    )
                }
            )
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("instance-effect"),),
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(2.0)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        assert context_id == _CONTEXT_ID
        return self.resources


class _ResourceService(ResourceApplicationService):
    def __init__(self) -> None:
        self.registered: list[tuple[IdempotencyKey, bytes, MediaType, OccurredAt]] = []

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        self.registered.append((idempotency_key, data, media_type, occurred_at))
        return ResourceId(f"resource-{len(self.registered)}")


class _Planner:
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        del agent_identity
        return (
            CommittedIMIngressIntent(
                connection_name="main",
                event=IMEvent(
                    chat_id="100",
                    sender_id="9",
                    sender_name="Bob",
                    text="hello",
                    message_id="5",
                    raw={},
                ),
            ),
        )


async def test_committed_provider_webhook_submits_one_communication_command() -> None:
    runtime = _Runtime(bound=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 1
    assert result.failures == ()
    assert len(runtime.commands) == 1
    assert runtime.commands[0][0] == _CONTEXT_ID


async def test_historical_unverified_webhook_fails_closed_without_submit() -> None:
    runtime = _Runtime(bound=False)
    historical = WebhookDeliveryReceived.model_validate(
        runtime.committed.data.model_dump(exclude={"im_source"})
    )
    committed = runtime.committed.model_copy(update={"data": historical})

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    ).execute(runtime, committed)

    assert runtime.commands == []
    assert result.failures[0].kind is WebhookIngressFailureKind.IM_SOURCE_UNVERIFIED


async def test_one_target_failure_does_not_block_sibling_and_is_terminal() -> None:
    targets = (
        WebhookEventTarget(
            context_id=ContextId("context-failed"),
            subscription_id=SubscriptionId("subscription-failed"),
        ),
        WebhookEventTarget(
            context_id=ContextId("context-healthy"),
            subscription_id=SubscriptionId("subscription-healthy"),
        ),
    )
    runtime = _Runtime(
        bound=True,
        targets=targets,
        failing_contexts=frozenset({ContextId("context-failed")}),
    )
    saga = CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    )

    first = await saga.execute(runtime, runtime.committed)
    commands_after_first = tuple(runtime.commands)
    second = await saga.execute(runtime, runtime.committed)

    assert first.failures[0].kind is WebhookIngressFailureKind.TARGET_EFFECT_FAILED
    assert first.failures[0].error_message == (
        "Downstream webhook target submission failed."
    )
    assert [context_id for context_id, _command in commands_after_first] == [
        ContextId("context-healthy"),
        _CONTEXT_ID,
    ]
    assert second.submitted_effect_count == 1
    assert len(runtime.commands) == len(commands_after_first) + 1
    assert runtime.commands[-1][0] == _CONTEXT_ID


class _ControlCommandReplyPlanner:
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        del agent_identity
        return (
            CommittedIMIngressIntent(
                connection_name="main",
                event=IMEvent(
                    chat_id="100",
                    sender_id="9",
                    sender_name="Bob",
                    text="/ignore",
                    message_id="5",
                    reply_to_message_id="provider-parent-99",
                    raw={},
                ),
            ),
        )


async def test_a_refused_webhook_reply_mints_the_waiter_fact() -> None:
    outbound = MessageId("canonical-parent-1")
    runtime = _Runtime(bound=True).with_waited_outbound(outbound)

    result = await CommittedWebhookIngressSaga(
        _ControlCommandReplyPlanner(),
        enrich=_unchanged_event,
        goal_grants=GoalApprovalGrants(),
    ).execute(runtime, runtime.committed)

    assert result.failures[0].kind is WebhookIngressFailureKind.INGRESS_POLICY_REJECTED
    assert result.submitted_effect_count == 1
    assert len(runtime.commands) == 1
    assert runtime.commands[0][1].name == RECORD_REPLY_REFUSAL
    payload = RecordInboundReplyRefusal.model_validate(runtime.commands[0][1].data)
    assert payload.outbound_message_id == outbound
    assert payload.reason is InboundReplyRefusalReason.CONTROL_COMMAND


async def test_an_unrelated_webhook_control_command_mints_no_waiter_fact() -> None:
    runtime = _Runtime(bound=True)

    result = await CommittedWebhookIngressSaga(
        _ControlCommandReplyPlanner(),
        enrich=_unchanged_event,
        goal_grants=GoalApprovalGrants(),
    ).execute(runtime, runtime.committed)

    assert result.failures[0].kind is WebhookIngressFailureKind.INGRESS_POLICY_REJECTED
    assert result.submitted_effect_count == 0
    assert runtime.commands == []


async def test_deliver_only_endpoint_skips_im_planning() -> None:
    runtime = _Runtime(bound=True, deliver_only=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 0
    assert result.failures == ()
    assert runtime.commands == []


async def test_deliver_only_endpoint_fires_attached_targets() -> None:
    targets = (
        WebhookEventTarget(
            context_id=_CONTEXT_ID,
            subscription_id=SubscriptionId("subscription-1"),
        ),
    )
    runtime = _Runtime(bound=True, deliver_only=True, targets=targets)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 1
    assert result.failures == ()
    assert len(runtime.commands) == 1
    assert runtime.commands[0][0] == _CONTEXT_ID
    assert runtime.commands[0][1].name == RECORD_EXTERNAL_EVENT_FIRE


async def test_removed_endpoint_is_routed_with_no_effect() -> None:
    runtime = _Runtime(bound=True, drop_endpoint=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, goal_grants=GoalApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 0
    assert result.failures == ()
    assert runtime.commands == []

"""Recovered profile, connection, setup, start/stop, and runtime-fact withdrawal.

Profiles and setup sessions are driven through the real ``SetupService`` and the
real ``GatewaySetupSessionRegistry``; connection lifecycle runs through the real
``IMAdapterRuntime``. Disconnecting a connected profile stops reporting ready,
and removing a Profile takes its SQLite runtime facts with it. Only the
provider SDK edge is replaced by a boundary double.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import complete_communication
from helpers.config_service import (
    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
    build_test_config_service,
)
from helpers.gateway_plugins import register_builtin_gateway_plugins_for_tests
from helpers.instance_state import build_empty_instance_state
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_registries import probe_builtin_plugin_registry
from helpers.setup_service import (
    DeterministicSetupCommandFactory,
    FakeInstanceActorRef,
)
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.workdir import PRIVATE_SETUP_ROOT_RELATIVE
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
    IMCapability,
    IMChatType,
    IMEvent,
    IMIngressMechanism,
    IMMediaKind,
    IMMessageRef,
    IMProfileStatus,
    IMRole,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
    IngressQueueConfig,
    QueueBackpressurePolicy,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    RuntimeGenerationId,
)
from perdura.abi.plugin.gateway_setup_state import im_setup_state_output
from perdura.abi.plugin.im_profile import IMPluginConfig, IMProfileUpsertRequest
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputResponse,
    InputAnswer,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.security import SecretResolverPort
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.plugin.webhook import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookDeliveryReceived,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.delivery_executor import DurableDeliveryExecutor
from perdura.app.gateway_ingress_use_cases import normalize_im_event
from perdura.app.gateway_session_use_cases import (
    GatewaySessionUseCases,
    StandardGatewayProfileFailureReporter,
)
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    require_verified_profile_source,
)
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.contracts.dashboard.plugins import DashboardIMRuntimeProfileView
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.delivery_observer import DeliveryAdvanceSignal
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.infra.setup.service import SetupService
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    DeliveryTargetKind,
    EndpointRegistered,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.communication.reducer import (
    CommunicationState,
    CommunicationTransitionError,
    EndpointProjection,
    reduce_communication,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    RECORD_OUTCOME,
    START_ATTEMPT,
    AcknowledgedDeliveryOutcome,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    decide_record_outcome,
    decide_start_attempt,
)
from perdura.kernel.delivery.models import (
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.delivery.reducer import (
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_succeeded,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.instance.gateways import (
    InstanceGatewayState,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    decide_register_gateway_profile,
    decide_register_gateway_session,
    reduce_gateway_message,
)
from perdura.kernel.instance.webhooks import (
    InstanceWebhookState,
    RegisterWebhookEndpoint,
    WebhookEndpointConfig,
    WebhookEndpointId,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.resource.models import ResourceRecord
from perdura.plugins.builtin.feishu.adapter import (
    FeiShuAdapter,
    FeiShuWebSocketStartupFailure,
)
from perdura.plugins.builtin.telegram.adapter import parse_telegram_update
from perdura.plugins.builtin.telegram.committed_webhook import (
    TelegramCommittedWebhookIngressPlanner,
)
from perdura.plugins.gateway.common.rest_support import EventQueueAdapterMixin
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel
from returns.result import Result, Success

_PLATFORM = "telegram"
_CONNECTION = "main"
_CHAT = "chat-1"


def _instance_setup_request(
    *,
    platform: str,
    name: str,
    fields: dict[str, object] | None = None,
) -> IMSetupSessionStartRequest:
    return IMSetupSessionStartRequest(
        platform=platform,
        name=name,
        owner=IMProfileOwner.instance(),
        fields={} if fields is None else fields,
    )


def _instance_upsert_request(
    *,
    platform: str,
    name: str,
    fields: dict[str, str],
    enabled: bool = True,
) -> IMProfileUpsertRequest:
    return IMProfileUpsertRequest(
        platform=platform,
        name=name,
        enabled=enabled,
        owner=IMProfileOwner.instance(),
        fields=fields,
    )


async def _instance_profile_snapshot(
    service: SetupService,
    platform: str,
    name: str,
) -> IMProfileSnapshot | None:
    return await service.im_profile_snapshot(
        platform,
        name,
        owner=IMProfileOwner.instance(),
    )


def _queue_config() -> IngressQueueConfig:
    return IngressQueueConfig(
        maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
    )


def _profile(connection: str = _CONNECTION) -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId(f"{_PLATFORM}:{connection}"),
        platform=_PLATFORM,
        connection_name=connection,
        owner=IMProfileOwner.instance(),
    )


def _receipt(message_id: str) -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId(message_id),),
    )


@dataclass
class _InstanceRuntime:
    instance_state: InstanceState = field(default_factory=build_empty_instance_state)
    committed: list[object] = field(default_factory=list)

    @property
    def state(self) -> InstanceState:
        return self.instance_state

    def command_time(self) -> OccurredAt:
        return OccurredAt(9.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        gateways = self.instance_state.gateways
        if isinstance(data, RegisterGatewayProfile):
            message = decide_register_gateway_profile(data, gateways)
        elif isinstance(data, RegisterGatewaySession):
            message = decide_register_gateway_session(data, gateways)
        else:
            raise AssertionError(f"unexpected instance command; name={command.name!r}")
        self.committed.append(message)
        self.instance_state = self.instance_state.model_copy(
            update={"gateways": reduce_gateway_message(gateways, message)}
        )
        return _receipt(str(message.meta.id))


class _FakeTransport(EventQueueAdapterMixin):
    """IMAdapter boundary double built on the production ingress queue mixin."""

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self.init_event_queue(queue_config=_queue_config())
        self._connect_error = connect_error
        self.connect_count = 0
        self.disconnect_count = 0

    async def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error
        self.connect_count += 1

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        await self.close_event_queue()

    def events(self) -> AsyncIterator[IMEvent]:
        return self.iter_queued_events()

    async def offer(self, event: IMEvent) -> None:
        await self.queue_event(event)

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(chat_id=request.chat_id, message_id="sent-1"),
            raw={},
        )


@dataclass
class _TransportBuilder:
    adapters: list[_FakeTransport] = field(default_factory=list)
    connect_error: Exception | None = None
    disabled_connections: frozenset[str] = frozenset()

    def build(self, profile: GatewayProfile) -> _FakeTransport:
        del profile
        adapter = _FakeTransport(connect_error=self.connect_error)
        self.adapters.append(adapter)
        return adapter

    def is_enabled(self, profile: GatewayProfile) -> bool:
        return profile.connection_name not in self.disabled_connections


class _SilentIngress:
    def __init__(self) -> None:
        self.events: list[tuple[GatewayProfileId, IMEvent]] = []
        self.arrived = anyio.Event()

    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        self.events.append((profile.profile_id, event))
        self.arrived.set()


class _MemoryPluginConfigs:
    """Lane-private in-memory SetupPluginConfigPort with real write-then-read."""

    def __init__(self) -> None:
        self._values: dict[tuple[OwnerScopeKind, str, str], dict[str, object]] = {}
        self.writes: list[tuple[str, IdempotencyKey]] = []

    def read(
        self,
        plugin_name: str,
        *,
        owner: IMProfileOwner,
    ) -> dict[str, object]:
        return dict(self._values.get((*owner.contribution_owner, plugin_name), {}))

    async def read_owner(
        self,
        plugin_name: str,
        *,
        owner: IMProfileOwner,
    ) -> dict[str, object]:
        return self.read(plugin_name, owner=owner)

    async def write(
        self,
        plugin_name: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
        *,
        owner: IMProfileOwner,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
        operator_admission: OperatorIMSetupAdmission | None = None,
    ) -> None:
        if authenticated_profile is not None:
            require_verified_profile_source(
                authenticated_profile,
                platform=plugin_name,
                owner=owner,
                configuration=IMPluginConfig.model_validate(values),
            )
        if operator_admission is not None:
            raise AssertionError(
                "This setup-only peer does not admit operator continuations"
            )
        del lifecycle_operation_id, session_id, continuation_deadline_at
        self.writes.append((plugin_name, idempotency_key))
        self._values[(*owner.contribution_owner, plugin_name)] = dict(values)


@dataclass(frozen=True)
class _SetupHarness:
    service: SetupService
    actor: FakeInstanceActorRef
    registry: PluginRegistry
    plugin_configs: _MemoryPluginConfigs
    session_registry: GatewaySetupSessionRegistry


def _setup_harness(tmp_path: Path) -> _SetupHarness:
    registry = register_builtin_gateway_plugins_for_tests()
    config_service = build_test_config_service(tmp_path)
    actor = FakeInstanceActorRef(phase=SetupPhase.COMPLETE)
    plugin_configs = _MemoryPluginConfigs()
    session_registry = GatewaySetupSessionRegistry()
    backend = SecretOperationBackend(
        config_service.instance_dir / "setup-secret-operations.json",
        LocalSecretBackend(config_service.instance_dir / "setup-secrets.json"),
    )
    service = SetupService(
        plugin_registry=registry,
        config_service=config_service,
        inference_config_reader=ExperimentConfig,
        session_registry=session_registry,
        instance_state=actor.read_state,
        instance_commands=actor,
        settings=SettingsUseCases(backend, config_service),
        settings_runtime=actor,
        plugin_configs=plugin_configs,
        change_setup_phase_command=DeterministicSetupCommandFactory(),
        runtime_operation_timeout_seconds=TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
    )
    return _SetupHarness(
        service=service,
        actor=actor,
        registry=registry,
        plugin_configs=plugin_configs,
        session_registry=session_registry,
    )


# --- GATEWAY-SALVAGE-004: profile, connection, and webhook lifecycle ------


@pytest.mark.anyio
async def test_profiles_and_sessions_are_frozen_facts_that_survive_restart() -> None:
    runtime = _InstanceRuntime()
    sessions = GatewaySessionUseCases(runtime)
    session = GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT))
        ),
        profile_id=_profile().profile_id,
        platform=_PLATFORM,
        connection_name=_CONNECTION,
    )

    await sessions.register_profile(_profile(), operation_id=OperationId("op-profile"))
    await sessions.register(session, operation_id=OperationId("op-session"))

    replayed = InstanceGatewayState()
    for message in runtime.committed:
        replayed = reduce_gateway_message(replayed, message)

    assert replayed.profiles == (_profile(),)
    assert replayed.sessions == (session,)
    with pytest.raises(ValueError):
        # Deliberately invalid: `GatewayProfile` is a frozen pydantic model, so
        # this assignment is the test subject, not a mistake. Pydantic raises
        # `ValidationError` (a `ValueError` subclass) for it at runtime; ty
        # sees only that the field has no setter and reports it as a
        # read-only-property assignment.
        _profile().connection_name = "changed"  # ty: ignore[invalid-assignment]
    with pytest.raises(ValueError):
        # Same deliberate-immutability shape as above for `GatewaySession`.
        session.session_id = GatewaySessionId("other")  # ty: ignore[invalid-assignment]


@pytest.mark.anyio
async def test_plugin_configuration_is_profile_truth_without_owner_identity(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)
    await harness.service.upsert_im_profile(
        _instance_upsert_request(
            platform=_PLATFORM, name=_CONNECTION, fields={"token": "abc"}
        )
    )
    snapshots = harness.service.im_profiles()

    owner_fields = {"owner_task_id", "owner_job_id", "task_id", "job_id", "channel_id"}
    assert set(IMProfileSnapshot.model_fields) & owner_fields == set()
    assert set(DashboardIMRuntimeProfileView.model_fields) & owner_fields == set()
    assert set(GatewayProfile.model_fields) & owner_fields == set()
    assert tuple((snapshot.platform, snapshot.name) for snapshot in snapshots) == (
        (_PLATFORM, _CONNECTION),
    )
    saved = await harness.plugin_configs.read_owner(
        _PLATFORM, owner=IMProfileOwner.instance()
    )
    assert saved["profiles"]


@pytest.mark.anyio
async def test_start_is_idempotent_stop_disconnects_and_failure_is_owner_visible() -> (
    None
):
    builder = _TransportBuilder()
    ingress = _SilentIngress()

    async with IMAdapterRuntime(builder=builder, ingress=ingress) as transport:
        await transport.connect(_profile())
        await transport.connect(_profile())
        assert len(builder.adapters) == 1
        assert builder.adapters[0].connect_count == 1

        await transport.disconnect(platform=_PLATFORM, name=_CONNECTION)
        assert builder.adapters[0].disconnect_count == 1

        await transport.connect(_profile())
        assert len(builder.adapters) == 2

        failing = _TransportBuilder(connect_error=ConnectionError("provider refused"))
        async with IMAdapterRuntime(builder=failing, ingress=ingress) as broken:
            with pytest.raises(ConnectionError, match="provider refused"):
                await broken.connect(_profile("backup"))


@pytest.mark.anyio
async def test_start_failure_never_leaves_a_live_connection_behind() -> None:
    failing = _TransportBuilder(connect_error=ConnectionError("provider refused"))

    async with IMAdapterRuntime(builder=failing, ingress=_SilentIngress()) as transport:
        with pytest.raises(ConnectionError):
            await transport.connect(_profile())
        with pytest.raises(ValueError, match="exactly one live adapter"):
            await transport.disconnect(platform=_PLATFORM, name=_CONNECTION)


def test_webhook_lifecycle_requires_public_url_and_persists_dynamic_routes() -> None:
    endpoint_id = WebhookEndpointId(f"im-{_PLATFORM}-{_CONNECTION}")
    command = RegisterWebhookEndpoint(
        config=WebhookEndpointConfig(endpoint_id=endpoint_id, provider=_PLATFORM),
        message_id=MessageId("webhook-registered"),
        occurred_at=OccurredAt(1.0),
    )
    with pytest.raises(ValueError, match="public"):
        decide_register_webhook_endpoint(command, InstanceWebhookState())


def test_registered_webhook_routes_are_durable_instance_facts() -> None:
    endpoint_id = WebhookEndpointId(f"im-{_PLATFORM}-{_CONNECTION}")
    command = RegisterWebhookEndpoint(
        config=WebhookEndpointConfig(
            endpoint_id=endpoint_id,
            provider=_PLATFORM,
            public_base_url="https://perdura.example",
            enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        ),
        message_id=MessageId("webhook-registered"),
        occurred_at=OccurredAt(1.0),
    )

    message = decide_register_webhook_endpoint(command, InstanceWebhookState())
    persisted = reduce_webhook_message(InstanceWebhookState(), message)
    replayed = reduce_webhook_message(InstanceWebhookState(), message)

    record = persisted.endpoint(endpoint_id)
    assert record is not None
    assert record.config.provider == _PLATFORM
    assert replayed == persisted


def test_hidden_legacy_im_connect_is_absent_from_the_agent_tool_surface() -> None:
    registry = probe_builtin_plugin_registry(
        frozenset({PluginSurface.TOOL, PluginSurface.IM})
    )

    visible = {f"{spec.module}.{spec.name}" for spec in registry.visible_tool_specs()}

    assert not any(name.endswith(".comms.connect") for name in visible)
    assert "comms.list_configured" in visible


# --- GATEWAY-SALVAGE-005: setup, activation, and retry matrix -------------


def test_frozen_contracts_validate_media_metadata_capability_and_scope() -> None:
    request = IMSendRequest(
        chat_id=_CHAT,
        text="hello",
        attachments=(
            ResolvedMessageAttachment(
                resource_id="resource-1",
                name="photo.jpg",
                content_type=MediaType("image/jpeg"),
                content=b"x",
            ),
            ResolvedMessageAttachment(
                resource_id="resource-2",
                name="clip.mp4",
                content_type=MediaType("video/mp4"),
                content=b"y",
            ),
            ResolvedMessageAttachment(
                resource_id="resource-3",
                name="note.txt",
                content_type=MediaType("text/plain"),
                content=b"z",
            ),
        ),
    )
    registry = probe_builtin_plugin_registry(
        frozenset({PluginSurface.TOOL, PluginSurface.IM})
    )
    spec = registry.require_gateway_spec(_PLATFORM)

    assert request.attachment_media_kinds() == (
        IMMediaKind.IMAGE,
        IMMediaKind.VIDEO,
        IMMediaKind.FILE,
    )
    assert IMCapability.OUTBOUND_SEND in spec.capabilities
    assert spec.supported_media
    with pytest.raises(ValueError):
        # Deliberately invalid: `IMSendRequest` is a frozen pydantic model, so
        # this assignment is the test subject, not a mistake -- see the same
        # shape above on `GatewayProfile`/`GatewaySession`.
        request.chat_id = "other"  # ty: ignore[invalid-assignment]
    with pytest.raises(ValueError, match="colon"):
        im_session_endpoint_id("tele:gram", _CONNECTION, _CHAT)
    assert (
        IMEvent(
            chat_id=_CHAT, sender_id="u", sender_name="U", text="hi", raw={}
        ).dedup_key
        == ""
    )
    assert IMMessageRef(chat_id=_CHAT).message_id == ""


def test_ingress_admits_group_traffic_and_marks_who_it_addresses() -> None:
    """Existence and interruption are answered separately.

    A group message the Agent was not named in is admitted and recorded as
    ambient, so the conversation is readable without waking anyone. Only the
    Agent's own traffic is refused outright.
    """

    mention = IMEvent(
        chat_id=_CHAT,
        sender_id="user-1",
        sender_name="User",
        text="@perdura please deploy",
        message_id="m-1",
        chat_type=IMChatType.GROUP,
        mentions_agent=True,
        raw={},
    )
    envelope = normalize_im_event(_profile(), mention, occurred_at=OccurredAt(1.0))
    assert isinstance(envelope.content, TextMessageContent)
    assert envelope.content.text == "@perdura please deploy"
    assert envelope.provider_addressing is MessageAddressing.DIRECTED

    unaddressed = mention.model_copy(
        update={"text": "anyone know the window", "mentions_agent": False}
    )
    ambient = normalize_im_event(_profile(), unaddressed, occurred_at=OccurredAt(1.0))
    assert ambient.provider_addressing is MessageAddressing.AMBIENT

    self_authored = mention.model_copy(
        update={"role": IMRole.AGENT, "message_id": "m-2"}
    )
    with pytest.raises(ValueError):
        normalize_im_event(_profile(), self_authored, occurred_at=OccurredAt(1.0))


@pytest.mark.anyio
async def test_egress_uses_bounded_timeout_backoff_retry_and_one_final_outcome() -> (
    None
):
    # product-budget: the delivery policy whose retry schedule is under test
    policy = DeliveryPolicy(
        timeout_seconds=0.05, max_attempts=3, backoff_seconds=(2.0, 5.0)
    )
    assert policy.bulkhead_max_concurrency >= 1
    assert policy.breaker_failure_threshold >= 1
    assert policy.retry_delay_after(1) == 2.0
    assert policy.retry_delay_after(2) == 5.0
    assert policy.retry_delay_after(3) is None

    runtime = _InteractionDeliveryRuntime(
        state=_text_delivery_state(), policy=policy, record_failures=True
    )
    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: _StallingProvider(),
        resources=_NoResources(),
        delivery_policies=lambda name, *, state, target: policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    ).catch_up(_CONTEXT_ID)

    record = runtime.state.delivery.require(DeliveryId("delivery-interaction-1"))
    assert record.provider_receipt is None
    assert record.last_error is not None
    assert record.last_error.category is DeliveryErrorCategory.TIMEOUT
    assert record.phase is DeliveryPhase.RETRY_WAIT
    assert [command.name for command in runtime.commands] == [
        START_ATTEMPT,
        RECORD_OUTCOME,
    ]


class _StallingProvider:
    """Provider whose attempt outlives the delivery policy timeout budget."""

    @property
    def supports_idempotency(self) -> bool:
        return True

    async def send(self, request: object, *, idempotency_key: str) -> object:
        del request, idempotency_key
        await anyio.sleep(30)
        raise AssertionError("a bounded delivery attempt must not run to completion")


_CONTEXT_ID = ContextId("gateway-context")
_RUN_ID = RunId("gateway-run")


def _agent_endpoint() -> CommunicationEndpoint:
    return CommunicationEndpoint(
        endpoint_id=context_endpoint_id(_CONTEXT_ID),
        descriptor=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=_CONTEXT_ID,
            display_name="Agent",
            role="assistant",
            driver=LlmDriverSpec(description="delivery test"),
        ),
    )


def _context_delivery_state(
    posted: PostedCommunicationMessage,
    *,
    delivery_id: DeliveryId,
) -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT_ID,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Gateway delivery",
            instructions="",
            opened_message_id=MessageId("context-opened"),
        ),
        communication=complete_communication(
            endpoints=(
                EndpointProjection(
                    endpoint=_agent_endpoint(), registered_at=OccurredAt(0.0)
                ),
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=im_session_endpoint_id(
                            _PLATFORM, _CONNECTION, _CHAT
                        ),
                        descriptor=ImEndpointDescriptor(
                            kind=EndpointKind.IM,
                            platform=_PLATFORM,
                            connection=_CONNECTION,
                            session=_CHAT,
                            name="Session",
                            owner_context_id=_CONTEXT_ID,
                            profile_id=None,
                            profile_owner=None,
                        ),
                    ),
                    registered_at=OccurredAt(0.0),
                ),
            ),
            messages=(posted,),
        ),
        delivery=DeliveryState(
            deliveries=(
                DeliveryRecord(
                    delivery_id=delivery_id,
                    message_id=posted.message_id,
                    endpoint_id=im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT),
                    provider_target=ImDeliveryTarget(
                        binding=HostControlDeliveryBinding(),
                        kind=DeliveryTargetKind.IM,
                        provider=_PLATFORM,
                        chat_id=_CHAT,
                        profile_id=None,
                        profile_owner=None,
                    ),
                ),
            )
        ),
    )


def _text_delivery_state() -> ContextState:
    posted = PostedCommunicationMessage(
        message_id=MessageId("request-1"),
        channel_id=ChannelId("channel-1"),
        sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="ping"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=None,
    )
    return _context_delivery_state(
        posted,
        delivery_id=DeliveryId("delivery-interaction-1"),
    )


def test_setup_state_refresh_and_cancel_share_one_instance_scoped_session(
    tmp_path: Path,
) -> None:
    registry = GatewaySetupSessionRegistry(platform_order=(_PLATFORM, "feishu"))
    status = IMSetupSessionStatus(
        session_id=f"{_PLATFORM}:{_CONNECTION}:token",
        platform=_PLATFORM,
        name=_CONNECTION,
        state=IMSetupSessionState.WAITING_FOR_USER_INPUT,
    )
    request = _instance_setup_request(platform=_PLATFORM, name=_CONNECTION)

    registry.put(status)
    registry.put_request(status.session_id, request)
    registry.put_owner_private_root(status.session_id, tmp_path)

    assert registry.get(status.session_id) == status
    assert registry.get_request(status.session_id) == request
    assert registry.get_owner_private_root(status.session_id) == tmp_path
    assert registry.platform_order(_PLATFORM) < registry.platform_order("feishu")
    registry.cancel(status.session_id)
    assert registry.get(status.session_id) == status


@pytest.mark.anyio
async def test_email_agent_setup_validates_and_commits_a_complete_descriptor(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)

    status = await harness.service.start_gateway_session(
        _instance_setup_request(
            platform="email",
            name="default",
            fields={
                "email_address": "agent@example.test",
                "imap_host": "imap.example.test",
                "imap_port": "993",
                "imap_security": "tls",
                "smtp_host": "smtp.example.test",
                "smtp_port": "587",
                "smtp_security": "starttls",
                "ca_cert_path": "/run/private_ca.pem",
                "username": "agent@example.test",
                "pass" + "word": "agent-passphrase",
            },
        )
    )

    assert status.state is IMSetupSessionState.COMPLETED
    assert "comms.email.connect(name='default')" in status.message
    snapshot = await _instance_profile_snapshot(harness.service, "email", "default")
    assert snapshot is not None
    assert snapshot.configured
    expected_plain_fields = {
        "email_address": "agent@example.test",
        "imap_host": "imap.example.test",
        "imap_port": "993",
        "imap_security": "tls",
        "smtp_host": "smtp.example.test",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "ca_cert_path": "/run/private_ca.pem",
    }
    assert snapshot.fields.items() >= expected_plain_fields.items()


@pytest.mark.anyio
async def test_email_agent_setup_rejects_unknown_fields_before_persistence(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)

    status = await harness.service.start_gateway_session(
        _instance_setup_request(
            platform="email",
            name="default",
            fields={
                "email_address": "agent@example.test",
                "imap_host": "imap.example.test",
                "imap_port": "993",
                "smtp_host": "smtp.example.test",
                "smtp_port": "587",
                "username": "agent@example.test",
                "pass" + "word": "agent-passphrase",
                "unexpected": "value",
            },
        )
    )

    assert status.state is IMSetupSessionState.FAILED
    assert status.guide == "retry_provider_login"
    assert not status.missing_fields
    assert not status.secret_refs
    assert await _instance_profile_snapshot(harness.service, "email", "default") is None


@pytest.mark.anyio
async def test_email_agent_setup_rejects_incomplete_fields_before_secret_write(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)

    status = await harness.service.start_gateway_session(
        _instance_setup_request(
            platform="email",
            name="default",
            fields={
                "username": "agent@example.test",
                "pass" + "word": "agent-passphrase",
            },
        )
    )

    assert status.state is IMSetupSessionState.FAILED
    assert await _instance_profile_snapshot(harness.service, "email", "default") is None
    assert (
        await harness.plugin_configs.read_owner(
            "email",
            owner=IMProfileOwner.instance(),
        )
        == {}
    )
    assert harness.actor.read_state().settings.secret_bindings == ()


@pytest.mark.anyio
async def test_pending_interaction_delivers_once_and_rejects_duplicate_postbacks() -> (
    None
):
    request_message = MessageId("request-1")
    delivery_id = DeliveryId("delivery-interaction-1")
    posted = PostedCommunicationMessage(
        message_id=request_message,
        channel_id=ChannelId("channel-1"),
        sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            request=ApprovalRequest(
                goal_epoch=0,
                intent=InteractionIntent.APPROVAL,
                title="Update Context",
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=ContextPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    context_id=_CONTEXT_ID,
                                ),
                                level=PermissionLevel.READ_WRITE,
                            ),
                        ),
                        reason="Update the selected Context",
                    ),
                ),
            ),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=None,
    )
    state = _context_delivery_state(posted, delivery_id=delivery_id)
    runtime = _InteractionDeliveryRuntime(state=state)
    provider = _InteractionProvider()
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=_NoResources(),
        delivery_policies=lambda name, *, state, target: runtime.policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    )

    await executor.catch_up(_CONTEXT_ID)
    await executor.catch_up(_CONTEXT_ID)

    assert len(provider.requests) == 1
    assert runtime.state.delivery.require(delivery_id).phase is DeliveryPhase.SUCCEEDED

    responded = reduce_communication(
        _interaction_channel_state(posted),
        _interaction_response_message("response-1", request_message, 2.0),
    )
    assert interaction_response_for(responded, request_message) is not None
    with pytest.raises(CommunicationTransitionError, match="already resolved"):
        reduce_communication(
            responded,
            _interaction_response_message("response-2", request_message, 3.0),
        )
    with pytest.raises(CommunicationTransitionError, match="intent mismatch"):
        reduce_communication(
            _interaction_channel_state(posted),
            _interaction_response_message(
                "response-3", request_message, 4.0, mismatched=True
            ),
        )


@dataclass
class _InteractionDeliveryRuntime:
    state: ContextState
    policy: DeliveryPolicy = field(
        # product-budget: the delivery policy the stub runtime declares to the product
        default_factory=lambda: DeliveryPolicy(
            timeout_seconds=5.0, max_attempts=1, backoff_seconds=()
        )
    )
    record_failures: bool = False
    commands: list[Command] = field(default_factory=list)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT_ID
        return self.state

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        assert context_id == _CONTEXT_ID
        del deadline
        self.commands.append(command)
        delivery = self.state.delivery
        if command.name == START_ATTEMPT:
            delivery = reduce_delivery_attempted(
                delivery,
                decide_start_attempt(
                    StartDeliveryAttempt.model_validate(command.data),
                    delivery,
                    self.policy,
                ),
            )
        elif command.name == RECORD_OUTCOME:
            decision = decide_record_outcome(
                RecordDeliveryOutcome.model_validate(command.data),
                delivery,
                self.policy,
            )
            if decision.succeeded is not None:
                delivery = reduce_delivery_succeeded(delivery, decision.succeeded)
            if decision.failed is not None:
                delivery = reduce_delivery_failed(delivery, decision.failed)
        else:
            raise AssertionError(f"unexpected command; name={command.name!r}")
        self.state = self.state.model_copy(update={"delivery": delivery})
        return _receipt(f"committed-{len(self.commands)}")


class _NoResources:
    async def read(self, context_id: ContextId, record: object) -> bytes:
        del context_id, record
        raise AssertionError("an interaction request carries no attachments")


async def _prepare_delivery(state: ContextState, target: object) -> None:
    del state, target


async def _unexpected_secret_resolver(
    state: ContextState,
    run_id: RunId | None,
) -> SecretResolverPort:
    del state, run_id
    raise AssertionError("These delivery cases carry no secret references")


class _InteractionProvider:
    def __init__(self) -> None:
        self.requests: list[object] = []

    @property
    def supports_idempotency(self) -> bool:
        return True

    async def send(
        self, request: object, *, idempotency_key: str
    ) -> AcknowledgedDeliveryOutcome:
        del idempotency_key
        self.requests.append(request)
        return AcknowledgedDeliveryOutcome(receipt={"receipt_id": "provider-card-1"})


def _interaction_channel_state(
    posted: PostedCommunicationMessage,
) -> CommunicationState:
    endpoint_id = im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT)
    channel_id = ChannelId("channel-1")
    state = CommunicationState()
    for message in (
        _instance_message(
            "endpoint-context",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=context_endpoint_id(_CONTEXT_ID),
                    descriptor=ContextEndpointDescriptor(
                        kind=EndpointKind.CONTEXT,
                        context_id=_CONTEXT_ID,
                        display_name="Agent",
                        role="assistant",
                        driver=LlmDriverSpec(description="delivery test"),
                    ),
                )
            ),
            0.1,
        ),
        _instance_message(
            "endpoint-im",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform=_PLATFORM,
                        connection=_CONNECTION,
                        session=_CHAT,
                        name="Session",
                        owner_context_id=_CONTEXT_ID,
                        profile_id=None,
                        profile_owner=None,
                    ),
                )
            ),
            0.2,
        ),
        _instance_message(
            "channel",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=channel_id,
                    name=ChannelName("Task UI"),
                )
            ),
            0.3,
        ),
        _instance_message(
            "member-context",
            MEMBER_ADDED,
            MemberAdded(
                channel_id=channel_id, endpoint_id=context_endpoint_id(_CONTEXT_ID)
            ),
            0.4,
        ),
        _instance_message(
            "member-im",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=endpoint_id),
            0.5,
        ),
        _instance_message(
            str(posted.message_id),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=channel_id,
                sender_endpoint_id=posted.sender_endpoint_id,
                content=posted.content,
                attachments=(),
                origin=None,
            ),
            1.0,
        ),
    ):
        state = reduce_communication(state, message)
    return state


def _interaction_response_message(
    message_id: str,
    request_message: MessageId,
    at: float,
    *,
    mismatched: bool = False,
) -> Message:
    response = (
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="ticket", value="OPS-1"),),
        )
        if mismatched
        else ApprovalResponse(
            intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
        )
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-gateway-setup"),
            ),
            at=OccurredAt(at),
            reply_to=request_message,
        ),
        data=MessagePosted(
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE, response=response
            ),
            attachments=(),
            origin=None,
        ),
    )


def _instance_message(
    message_id: str, name: MessageName, payload: BaseModel, at: float
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-gateway-setup"),
            ),
            at=OccurredAt(at),
        ),
        data=payload,
    )


@pytest.mark.anyio
async def test_disabled_profiles_do_not_restore_while_config_stays_truth(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)
    await harness.service.upsert_im_profile(
        _instance_upsert_request(
            platform=_PLATFORM,
            name="off",
            enabled=False,
            fields={"token": "disabled-token"},
        )
    )
    snapshot = await _instance_profile_snapshot(harness.service, _PLATFORM, "off")
    assert snapshot is not None
    assert snapshot.enabled is False

    builder = _TransportBuilder(disabled_connections=frozenset({"off"}))
    async with IMAdapterRuntime(builder=builder, ingress=_SilentIngress()) as transport:
        await transport.connect(_profile("off"))
        assert builder.adapters == []


@pytest.mark.anyio
async def test_connections_survive_restart_without_task_ownership_in_profiles() -> None:
    runtime = _InstanceRuntime()
    sessions = GatewaySessionUseCases(runtime)
    session = GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT))
        ),
        profile_id=_profile().profile_id,
        platform=_PLATFORM,
        connection_name=_CONNECTION,
    )
    await sessions.register_profile(_profile(), operation_id=OperationId("op-profile"))
    await sessions.register(session, operation_id=OperationId("op-session"))

    replayed = InstanceGatewayState()
    for message in runtime.committed:
        replayed = reduce_gateway_message(replayed, message)

    owner_fields = {"owner_task_id", "owner_job_id", "task_id", "job_id", "channel_id"}
    assert replayed.profiles == (_profile(),)
    assert replayed.sessions == (session,)
    assert set(GatewayProfile.model_fields) & owner_fields == set()
    assert set(GatewaySession.model_fields) & owner_fields == set()


# --- GATEWAY-SALVAGE-007: provider transport connection modes -------------


@pytest.mark.anyio
async def test_feishu_startup_failure_is_actionable_and_cleans_resources() -> None:
    failure = FeiShuWebSocketStartupFailure(
        "feishu websocket startup failed",
        guide="verify app_id and app_secret in the Feishu console",
    )
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-1",
        app_secret="secret-1",  # pragma: allowlist secret
        connection_name=_CONNECTION,
        queue_config=_queue_config(),
    )

    assert isinstance(failure, RuntimeError)
    assert failure.guide
    assert "app_id" in failure.guide
    await adapter.disconnect()
    await adapter.disconnect()


def test_quoted_parent_text_and_provider_metadata_enter_typed_ingress() -> None:
    event = parse_telegram_update(
        {
            "update_id": 11,
            "message": {
                "message_id": 42,
                "message_thread_id": 7,
                "date": 1700,
                "from": {"id": 9, "first_name": "User"},
                "chat": {"id": 100, "type": "supergroup"},
                "text": "please retry",
                "reply_to_message": {"message_id": 41, "text": "original question"},
            },
        }
    )

    assert event is not None
    assert event.chat_id == "100"
    assert event.message_id == "42"
    assert event.reply_to_message_id == "41"
    assert event.topic_id == "7"
    assert isinstance(event.raw, dict)
    assert event.raw["quoted_text"] == "original question"


def test_committed_webhook_ingress_preserves_provider_queue_order() -> None:
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("im-telegram-main"), provider=_PLATFORM
    )
    planner = TelegramCommittedWebhookIngressPlanner()
    events = []
    for ordinal, text in enumerate(("first", "second"), start=1):
        committed = Message(
            meta=MessageMeta(
                id=MessageId(f"delivery-{ordinal}"),
                name=WEBHOOK_DELIVERY_RECEIVED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("recovered-gateway-setup"),
                ),
                at=OccurredAt(float(ordinal)),
            ),
            data=WebhookDeliveryReceived(
                endpoint_id=str(endpoint.endpoint_id),
                delivery_id=None,
                event_name="telegram.webhook",
                payload={
                    "update_id": ordinal,
                    "message": {
                        "message_id": ordinal,
                        "from": {"id": 9, "first_name": "User"},
                        "chat": {"id": 100},
                        "text": text,
                    },
                },
                headers=(),
            ),
        )
        events.extend(planner.plan(endpoint, committed, connection_name="main"))

    assert tuple(intent.event.text for intent in events) == ("first", "second")
    assert {intent.connection_name for intent in events} == {"main"}


@pytest.mark.anyio
async def test_connection_local_provider_state_never_mutates_another_connection() -> (
    None
):
    module_name = "lark_oapi.ws.client"
    before = sys.modules.get(module_name)
    FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-1",
        app_secret="secret-1",  # pragma: allowlist secret
        connection_name="first",
        queue_config=_queue_config(),
    )
    FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-2",
        app_secret="secret-2",  # pragma: allowlist secret
        connection_name="second",
        queue_config=_queue_config(),
    )
    assert sys.modules.get(module_name) is before

    builder = _TransportBuilder()
    ingress = _SilentIngress()
    async with IMAdapterRuntime(builder=builder, ingress=ingress) as transport:
        await transport.connect(_profile("main"))
        await transport.connect(_profile("backup"))
        main_adapter, backup_adapter = builder.adapters

        await main_adapter.offer(
            IMEvent(
                chat_id=_CHAT,
                sender_id="user-1",
                sender_name="User",
                text="only main",
                message_id="m-1",
                raw={},
            )
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ingress.arrived.wait()

        await transport.disconnect(platform=_PLATFORM, name="main")
        assert main_adapter.disconnect_count == 1
        assert backup_adapter.disconnect_count == 0
        await transport.disconnect(platform=_PLATFORM, name="backup")

    assert [profile_id for profile_id, _ in ingress.events] == [
        GatewayProfileId(f"{_PLATFORM}:main")
    ]
    assert ingress.events[0][1].text == "only main"


# --- GATEWAY-SALVAGE-013: integration setup and discoverability -----------


@pytest.mark.anyio
async def test_unrelated_configuration_saves_preserve_the_provider_profile(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)
    service = harness.service

    saved = await service.upsert_im_profile(
        _instance_upsert_request(
            platform=_PLATFORM, name=_CONNECTION, fields={"token": "keep-me"}
        )
    )
    await service.upsert_im_profile(
        _instance_upsert_request(
            platform="feishu", name="main", fields={"app_id": "other"}
        )
    )

    preserved = await _instance_profile_snapshot(service, _PLATFORM, _CONNECTION)
    assert preserved is not None
    assert preserved.name == saved.name
    assert preserved.enabled is saved.enabled
    assert preserved.secret_refs == saved.secret_refs
    assert await _instance_profile_snapshot(service, "feishu", "main") is not None


@pytest.mark.anyio
async def test_provider_setup_exceptions_become_user_visible_failures(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)

    status = await harness.service.start_gateway_session(
        _instance_setup_request(platform="not-a-provider", name="main")
    )

    assert status.state is IMSetupSessionState.FAILED
    assert status.message
    assert "not-a-provider" in status.message
    assert harness.service.get_gateway_session(status.session_id) == status


@pytest.mark.anyio
async def test_completed_profile_is_discoverable_without_restart_and_receives_ingress(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)
    service = harness.service

    await service.upsert_im_profile(
        _instance_upsert_request(
            platform=_PLATFORM, name=_CONNECTION, fields={"token": "live-token"}
        )
    )

    snapshot = await _instance_profile_snapshot(service, _PLATFORM, _CONNECTION)
    assert snapshot is not None
    assert snapshot.configured is True
    assert any(
        item.platform == _PLATFORM and item.name == _CONNECTION
        for item in service.im_profiles()
    )

    runtime = _InstanceRuntime()
    sessions = GatewaySessionUseCases(runtime)
    await sessions.register_profile(_profile(), operation_id=OperationId("op-profile"))
    await sessions.register(
        GatewaySession(
            session_id=GatewaySessionId(
                str(im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT))
            ),
            profile_id=_profile().profile_id,
            platform=_PLATFORM,
            connection_name=_CONNECTION,
        ),
        operation_id=OperationId("op-session"),
    )
    assert tuple(item.session_id for item in sessions.sessions(platform=_PLATFORM)) == (
        str(im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT)),
    )


@pytest.mark.anyio
async def test_guided_observation_is_event_driven_rather_than_gateway_polling() -> None:
    signal = DeliveryAdvanceSignal()

    published = signal.publish(LogPosition(7))
    received = await signal.receive()
    assert received == LogPosition(7)
    # Body-free redesign: the signal retains no queryable cursor state; each
    # notification carries only its own position, so a fresh publish is
    # received as that position rather than an accumulated cursor.
    signal.publish(LogPosition(9))
    assert await signal.receive() == LogPosition(9)

    await signal.aclose()
    after_close = signal.publish(LogPosition(8))

    assert published.value_or("unset") is None
    assert after_close.failure() is not None


@pytest.mark.anyio
async def test_qr_artifacts_and_instructions_stay_visible_in_responses_and_mailbox(
    tmp_path: Path,
) -> None:
    harness = _setup_harness(tmp_path)
    status = IMSetupSessionStatus(
        session_id="feishu:main:token",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
        qr_content="https://example.com/qr",
        qr_artifact=str(tmp_path / "qr.svg"),
        guide="scan_qr",
        message="Scan the QR code with Feishu",
    )
    harness.session_registry.put(status)

    public_response = harness.service.get_gateway_session(status.session_id)
    assert public_response.qr_artifact == status.qr_artifact
    assert public_response.qr_content == status.qr_content
    assert public_response.message

    projected = im_setup_state_output(status)
    assert projected["artifacts"] == {
        "qr_artifact": status.qr_artifact,
        "qr_content": status.qr_content,
    }
    assert projected["guide"] == "scan_qr"


def _waiting_for_scan(
    *,
    qr_content: str | None,
    qr_artifact: str | None,
) -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="feishu:main:token",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
        qr_content=qr_content,
        qr_artifact=qr_artifact,
        message="Scan the QR code with Feishu",
    )


@pytest.mark.anyio
async def test_first_actionable_qr_state_needs_content_or_a_task_local_artifact(
    tmp_path: Path,
) -> None:
    task_local_artifact = tmp_path / ".perdura" / PRIVATE_SETUP_ROOT_RELATIVE / "qr.svg"
    task_local_artifact.parent.mkdir(parents=True, exist_ok=True)
    task_local_artifact.write_text("<svg/>", encoding="utf-8")
    artifact_only = im_setup_state_output(
        _waiting_for_scan(qr_content=None, qr_artifact=str(task_local_artifact))
    )
    content_only = im_setup_state_output(
        _waiting_for_scan(qr_content="https://example.com/qr", qr_artifact=None)
    )
    assert artifact_only["artifacts"] == {"qr_artifact": str(task_local_artifact)}
    assert content_only["artifacts"] == {"qr_content": "https://example.com/qr"}
    with pytest.raises(ValueError, match="waiting_for_scan requires QR"):
        im_setup_state_output(_waiting_for_scan(qr_content=None, qr_artifact=None))
    completed = im_setup_state_output(
        IMSetupSessionStatus(
            session_id="feishu:main:token",
            platform="feishu",
            name="main",
            state=IMSetupSessionState.COMPLETED,
        )
    )
    assert completed["status"] == "completed"


# --- folded from test_gateway_runtime_stop_fact.py ---

_gatrunstofac_PLATFORM = "telegram"
_gatrunstofac_CONNECTION = "main"
_PROFILE_ID = GatewayProfileId(f"{_gatrunstofac_PLATFORM}:{_gatrunstofac_CONNECTION}")


def _gatrunstofac_profile(connection: str = _gatrunstofac_CONNECTION) -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId(f"{_gatrunstofac_PLATFORM}:{connection}"),
        platform=_gatrunstofac_PLATFORM,
        connection_name=connection,
        owner=IMProfileOwner.instance(),
    )


def _resource_invalid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


class _NoPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "test_im_runtime_stop_fact:_NoPublications.load: unexpected "
            f"publication message_id={message.meta.id!r}"
        )


class _Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


@dataclass
class _BackendAccess:
    """BackendGatewayCommandAccess over one live InstanceActor."""

    actor: InstanceActor
    clock: float = 100.0

    @property
    def state(self) -> InstanceState:
        return self.actor.state

    def command_time(self) -> OccurredAt:
        self.clock += 1.0
        return OccurredAt(self.clock)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self.actor.ref.ask(command, deadline=actor_test_deadline())


@dataclass
class _SilentAdapter:
    """A connected transport that never emits, so only lifecycle is observed."""

    calls: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        self.calls.append("connect")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def events(self) -> AsyncIterator[IMEvent]:
        await anyio.sleep_forever()
        yield IMEvent(
            chat_id="chat-never",
            sender_id="sender-never",
            sender_name="Never",
            text="",
            raw={},
        )

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform=_gatrunstofac_PLATFORM,
                connection_name=_gatrunstofac_CONNECTION,
                chat_id=request.chat_id,
            ),
            raw={},
        )


@dataclass(frozen=True)
class _FixedBuilder:
    adapters: dict[GatewayProfileId, _SilentAdapter]

    def build(self, profile: GatewayProfile) -> _SilentAdapter:
        return self.adapters[profile.profile_id]


@dataclass
class _RefusingIngress:
    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        raise AssertionError(
            "test_im_runtime_stop_fact: no provider event is part of this "
            f"scenario; profile_id={profile.profile_id!r} chat_id={event.chat_id!r}"
        )


def _status(access: _BackendAccess, profile_id: GatewayProfileId) -> str:
    return str(GatewaySessionUseCases(access).profile_runtime(profile_id)["status"])


async def _running_backend(path: Path):
    bootstrap = build_instance_message_definitions()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    return InstanceActor.running(
        message_log=message_log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=_resource_invalid,
        ),
        message_definitions=definitions,
        publication_loader=_NoPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_Observer(),
        mailbox_capacity=8,
    )


@pytest.mark.anyio
async def test_disconnecting_a_connected_profile_stops_reporting_ready(
    tmp_path: Path,
) -> None:
    """One connection, asked twice, cannot answer ready after it was stopped."""

    async with await _running_backend(tmp_path / "domain.db") as actor:
        access = _BackendAccess(actor)
        await GatewaySessionUseCases(access).register_profile(
            _gatrunstofac_profile(), operation_id=OperationId("op-register")
        )
        adapter = _SilentAdapter()

        async with IMAdapterRuntime(
            builder=_FixedBuilder({_PROFILE_ID: adapter}),
            ingress=_RefusingIngress(),
            failure_reporter=StandardGatewayProfileFailureReporter(access),
        ) as transport:
            await transport.connect(_gatrunstofac_profile())
            assert _status(access, _PROFILE_ID) == IMProfileStatus.READY.value

            await transport.disconnect(
                platform=_gatrunstofac_PLATFORM, name=_gatrunstofac_CONNECTION
            )

            assert _status(access, _PROFILE_ID) == (IMProfileStatus.CONFIGURED.value)
            assert access.state.gateways.ready_runtime(_PROFILE_ID) is None


@pytest.mark.anyio
async def test_removing_a_profile_takes_its_runtime_facts_with_it(
    tmp_path: Path,
) -> None:
    """A runtime fact describes a Profile, so it cannot outlive that Profile."""

    ready_profile = _gatrunstofac_profile("ready-one")
    failed_profile = _gatrunstofac_profile("failed-one")
    async with await _running_backend(tmp_path / "domain.db") as actor:
        access = _BackendAccess(actor)
        sessions = GatewaySessionUseCases(access)
        for profile in (ready_profile, failed_profile):
            await sessions.register_profile(
                profile, operation_id=OperationId(f"op-{profile.connection_name}")
            )
        reporter = StandardGatewayProfileFailureReporter(access)
        await reporter.ready(
            GatewayProfileRuntimeReady(
                profile_id=ready_profile.profile_id,
                platform=ready_profile.platform,
                connection_name=ready_profile.connection_name,
                generation_id=RuntimeGenerationId("generation-ready"),
            )
        )
        await reporter.report(
            GatewayProfileRuntimeFailure(
                profile_id=failed_profile.profile_id,
                platform=failed_profile.platform,
                connection_name=failed_profile.connection_name,
                generation_id=RuntimeGenerationId("generation-failed"),
                stage=GatewayProfileFailureStage.CONNECT,
                error_type="ImportError",
                error_message="transport code is unavailable",
            )
        )
        assert access.state.gateways.ready_runtime(ready_profile.profile_id) is not None
        assert (
            access.state.gateways.runtime_failure(failed_profile.profile_id) is not None
        )

        for profile in (ready_profile, failed_profile):
            await sessions.remove_profile(
                profile.profile_id,
                operation_id=OperationId(f"op-drop-{profile.connection_name}"),
            )

        assert len(access.state.gateways.profiles) == 2
        assert all(profile.retired for profile in access.state.gateways.profiles)
        assert access.state.gateways.runtime_ready == ()
        assert access.state.gateways.runtime_failures == ()


pytestmark = pytest.mark.contract_family("runtime.provider")

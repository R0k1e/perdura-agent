"""Behavior contract for observer-driven durable provider delivery."""

from __future__ import annotations

import gc
from collections import deque
from collections.abc import Callable

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import complete_communication
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.work_counters import async_executed_lines, executed_lines
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.email import EmailOutboundMessage, EmailSendConfirmation
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMSendRequest,
    IMSendResult,
    ResolvedMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.abi.plugin.security import SecretResolverPort
from perdura.abi.tool.availability import AgentRole
from perdura.app.delivery_executor import (
    DeliveryProviderRequest,
    DurableDeliveryExecutor,
    ProviderDeliveryPort,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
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
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED
from perdura.kernel.delivery.models import (
    DeliveryAbandonReason,
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.delivery.reducer import (
    reduce_delivery_abandoned,
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_succeeded,
)
from perdura.kernel.delivery.transform import (
    UNCERTAIN_DELIVERY_NOTE,
    project_delivery_failure,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    EmailConnectionId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    RuntimeComponentId,
)

_DELIVERY_IDENTITY = IMAccountPermissionIdentity(
    principal="synthetic-sdk-sender", service="https://synthetic-im.example.test"
)


class _Provider(ProviderDeliveryPort):
    def __init__(
        self,
        outcomes: tuple[AcknowledgedDeliveryOutcome | FailedDeliveryOutcome, ...],
        *,
        recorded: dict[str, AcknowledgedDeliveryOutcome | FailedDeliveryOutcome]
        | None = None,
        after_send: Callable[[], None] | None = None,
        supports_idempotency: bool = True,
    ) -> None:
        self._outcomes = deque(outcomes)
        self._recorded = {} if recorded is None else dict(recorded)
        self.requests: list[tuple[DeliveryProviderRequest, str]] = []
        self.external_effect_keys: list[str] = []
        self._after_send = after_send
        self._supports_idempotency = supports_idempotency

    @property
    def supports_idempotency(self) -> bool:
        return self._supports_idempotency

    async def send(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> AcknowledgedDeliveryOutcome | FailedDeliveryOutcome:
        self.requests.append((request, idempotency_key))
        recorded = self._recorded.get(idempotency_key)
        if recorded is not None:
            return recorded
        outcome = self._outcomes.popleft()
        self._recorded[idempotency_key] = outcome
        self.external_effect_keys.append(idempotency_key)
        if self._after_send is not None:
            self._after_send()
        return outcome


class _Resources:
    def __init__(self, contents: dict[ResourceId, bytes] | None = None) -> None:
        self._contents = {} if contents is None else dict(contents)

    async def read(
        self,
        context_id: ContextId,
        record: ResourceRecord,
    ) -> bytes:
        del context_id
        return self._contents[record.resource_id]


class _Runtime:
    def __init__(self, state: ContextState, policy: DeliveryPolicy) -> None:
        self.state = state
        self.policy = policy
        self.now = OccurredAt(10.0)
        self.commands: list[Command] = []
        self.abandoned: list[Message] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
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
        del context_id
        self.commands.append(command)
        delivery = self.state.delivery
        schedules = self.state.schedules
        if command.name == START_ATTEMPT:
            data = StartDeliveryAttempt.model_validate(command.data)
            delivery = reduce_delivery_attempted(
                delivery,
                decide_start_attempt(data, delivery, self.policy),
            )
        elif command.name == FIRE_RETRY:
            data = FireDeliveryRetry.model_validate(command.data)
            schedule = schedules.require(data.schedule_id)
            schedules = ScheduleState(
                schedules=tuple(
                    item.model_copy(
                        update={
                            "phase": SchedulePhase.FIRED,
                            "fired_at": data.fired_at,
                        }
                    )
                    if item.schedule_id == schedule.schedule_id
                    else item
                    for item in schedules.schedules
                )
            )
            delivery = reduce_delivery_attempted(
                delivery,
                decide_fire_retry(data, delivery, self.policy).attempted,
            )
        elif command.name == RECORD_OUTCOME:
            data = RecordDeliveryOutcome.model_validate(command.data)
            decision = decide_record_outcome(data, delivery, self.policy)
            if decision.succeeded is not None:
                delivery = reduce_delivery_succeeded(delivery, decision.succeeded)
            if decision.failed is not None:
                delivery = reduce_delivery_failed(delivery, decision.failed)
            if decision.retry_registration is not None:
                intent = decision.retry_registration
                if data.retry_schedule_id is None:
                    raise AssertionError("retry outcome must carry ScheduleId")
                schedules = ScheduleState(
                    schedules=(
                        *schedules.schedules,
                        ScheduleRecord(
                            schedule_id=data.retry_schedule_id,
                            purpose=SchedulePurpose.DELIVERY_RETRY,
                            due_at=OccurredAt(data.occurred_at + intent.delay_seconds),
                            target=DeliveryRetryTarget(
                                delivery_id=data.delivery_id,
                                next_attempt=intent.next_attempt,
                            ),
                        ),
                    )
                )
            if decision.abandoned is not None:
                delivery = reduce_delivery_abandoned(
                    delivery, decision.abandoned, at=data.occurred_at
                )
                if data.companion_message_id is None:
                    raise AssertionError("abandonment must carry a MessageId")
                self.abandoned.append(
                    Message(
                        meta=MessageMeta(
                            id=data.companion_message_id,
                            name=DELIVERY_ABANDONED,
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("delivery-test"),
                            ),
                            at=data.occurred_at,
                        ),
                        data=decision.abandoned,
                    )
                )
        else:
            raise AssertionError(f"unexpected command {command.name}")
        self.state = self.state.model_copy(
            update={"delivery": delivery, "schedules": schedules}
        )
        return AppendReceipt(
            first_position=LogPosition(len(self.commands)),
            last_position=LogPosition(len(self.commands)),
            message_ids=(MessageId(f"committed-{len(self.commands)}"),),
        )


class _ResponseLossRuntime(_Runtime):
    def __init__(self, state: ContextState, policy: DeliveryPolicy) -> None:
        super().__init__(state, policy)
        self.lose_next_outcome_response = True

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == RECORD_OUTCOME and self.lose_next_outcome_response:
            self.lose_next_outcome_response = False
            raise ConnectionError("outcome response lost before Message commit")
        return await super().submit(context_id, command, deadline=deadline)


class _MultiContextRuntime:
    def __init__(
        self,
        states: dict[ContextId, ContextState],
        policy: DeliveryPolicy,
    ) -> None:
        self.states = dict(states)
        self.policy = policy
        self.now = OccurredAt(10.0)
        self.commands: list[Command] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.states[context_id]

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
        delegate = _Runtime(self.states[context_id], self.policy)
        delegate.now = self.now
        receipt = await delegate.submit(context_id, command, deadline=deadline)
        self.states[context_id] = delegate.state
        self.commands.extend(delegate.commands)
        return receipt


def _state(
    *,
    phase: DeliveryPhase = DeliveryPhase.PENDING,
    with_attachment: bool = False,
    identity: str = "1",
    provider: str = "slack",
    endpoint_id: EndpointId | None = None,
) -> ContextState:
    context_id = ContextId(f"context-{identity}")
    attempt = AttemptOrdinal(1) if phase is DeliveryPhase.ATTEMPTING else None
    resource_id = ResourceId("resource-1")
    attachments = (
        [{"resource_id": resource_id, "name": "report.txt"}] if with_attachment else []
    )
    posted = PostedCommunicationMessage.model_validate(
        {
            "message_id": f"message-{identity}",
            "channel_id": "channel-1",
            "sender_endpoint_id": str(context_endpoint_id(str(context_id))),
            "content": {"kind": "text", "text": "hello"},
            "attachments": attachments,
            "reply_to": None,
            "occurred_at": 1.0,
            "origin": None,
        }
    )
    resolved_endpoint_id = (
        EndpointId("im:slack:work:thread") if endpoint_id is None else endpoint_id
    )
    record = DeliveryRecord(
        delivery_id=DeliveryId(f"delivery-{identity}"),
        message_id=posted.message_id,
        endpoint_id=resolved_endpoint_id,
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=provider,
            chat_id="thread",
            profile_id=None
            if provider == "dashboard"
            else gateway_profile_id(
                IMProfileOwner.context(context_id), provider, "work"
            ),
            profile_owner=None
            if provider == "dashboard"
            else IMProfileOwner.context(context_id),
            binding=HostControlDeliveryBinding()
            if provider == "dashboard"
            else prepared_im_delivery_binding(
                owner=IMProfileOwner.context(context_id),
                platform=provider,
                name="work",
                identity=_DELIVERY_IDENTITY,
            ),
        ),
        phase=phase,
        active_attempt=attempt,
    )
    digest = ResourceDigest("a" * 64)
    resources = (
        ResourceState(
            scope=ResourceScope.CONTEXT,
            records=(
                ResourceRecord(
                    resource_id=resource_id,
                    digest=digest,
                    size=ByteCount(4),
                    media_type=MediaType("text/plain"),
                    locator=canonical_resource_locator(digest),
                ),
            ),
        )
        if with_attachment
        else ResourceState(scope=ResourceScope.CONTEXT)
    )
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Delivery context",
            instructions="Deliver committed messages",
        ),
        communication=complete_communication(messages=(posted,)),
        delivery=DeliveryState(deliveries=(record,)),
        resources=resources,
    )


def _success(receipt: str = "receipt-1") -> AcknowledgedDeliveryOutcome:
    return AcknowledgedDeliveryOutcome(receipt=ProviderReceipt(receipt_id=receipt))


def _failure(
    category: DeliveryErrorCategory,
) -> FailedDeliveryOutcome:
    return FailedDeliveryOutcome(
        error=DeliveryError(category=category, detail="provider failure")
    )


async def _prepare_delivery(state: ContextState, target: object) -> None:
    del state, target


async def _unexpected_secret_resolver(
    state: ContextState,
    run_id: RunId | None,
) -> SecretResolverPort:
    del state, run_id
    raise AssertionError("These delivery cases carry no secret references")


def _executor(
    runtime: _Runtime,
    provider: ProviderDeliveryPort,
    resources: _Resources | None = None,
) -> DurableDeliveryExecutor:
    return DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=_Resources() if resources is None else resources,
        delivery_policies=lambda provider, *, state, target: runtime.policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    )


class _UnusedIMRuntime:
    def supports_idempotency(self, provider: str) -> bool:
        del provider
        raise AssertionError("local Dashboard delivery must not query IM runtime")

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        expected_account: object,
        profile_id: object,
        profile_owner: object,
        endpoint_id: str,
        interaction: Interaction | None,
        request_message_id: str,
    ) -> IMSendResult:
        del request, endpoint_id, interaction, request_message_id
        raise AssertionError("local Dashboard delivery must not call IM runtime")


class _UnusedEmailRuntime:
    async def send_delivery(
        self,
        *,
        connection_id: EmailConnectionId,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
    ) -> EmailSendConfirmation:
        del connection_id, message, attachments
        raise AssertionError("Dashboard delivery must not call Email runtime")


@pytest.mark.anyio
async def test_dashboard_im_policy_and_provider_advance_one_pending_delivery() -> None:
    registry = PluginRegistry()
    dashboard_spec = build_dashboard_im_spec()
    registry.register_gateway(dashboard_spec, owner="builtin:im", declared_by="im")
    runtime = _Runtime(
        _state(
            provider="dashboard",
            endpoint_id=EndpointId(dashboard_endpoint_id("context-1")),
        ),
        dashboard_spec.delivery_policy,
    )
    providers = ProductionProviderDeliveryPortResolver(
        im=_UnusedIMRuntime(),
        email=_UnusedEmailRuntime(),
        gateway_specs=registry.list_gateway_specs(),
    )
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=providers,
        resources=_Resources(),
        delivery_policies=lambda provider,
        *,
        state,
        target: dashboard_spec.delivery_policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    )

    await executor.catch_up(ContextId("context-1"))

    delivery = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert delivery.phase is DeliveryPhase.SUCCEEDED
    assert tuple(command.name for command in runtime.commands) == (
        START_ATTEMPT,
        RECORD_OUTCOME,
    )


@pytest.mark.anyio
async def test_lost_observer_notification_is_recovered_by_startup_catch_up() -> None:
    runtime = _Runtime(
        _state(),
        DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )
    provider = _Provider((_success(),))

    await _executor(runtime, provider).catch_up(ContextId("context-1"))

    assert tuple(command.name for command in runtime.commands) == (
        START_ATTEMPT,
        RECORD_OUTCOME,
    )
    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.SUCCEEDED
    )


@pytest.mark.anyio
async def test_restart_continues_recorded_attempt_with_same_provider_key() -> None:
    runtime = _Runtime(
        _state(phase=DeliveryPhase.ATTEMPTING),
        DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )
    provider = _Provider(
        (),
        recorded={"delivery-1:1": _success()},
    )

    await _executor(runtime, provider).catch_up(ContextId("context-1"))

    assert tuple(command.name for command in runtime.commands) == (RECORD_OUTCOME,)
    assert provider.requests[0][1] == "delivery-1:1"
    assert provider.external_effect_keys == []


@pytest.mark.anyio
async def test_orphan_attempt_without_provider_idempotency_never_resends() -> None:
    runtime = _Runtime(
        _state(phase=DeliveryPhase.ATTEMPTING),
        DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )
    provider = _Provider((_success(),), supports_idempotency=False)

    await _executor(runtime, provider).catch_up(ContextId("context-1"))

    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert record.phase is DeliveryPhase.ABANDONED
    assert record.last_error is not None
    assert record.abandon_reason is DeliveryAbandonReason.OUTCOME_UNKNOWN


@pytest.mark.anyio
async def test_rebuilt_runtime_never_repeats_non_idempotent_response_loss_send() -> (
    None
):
    policy = DeliveryPolicy(
        timeout_seconds=1.0,
        max_attempts=1,
        backoff_seconds=(),
    )
    runtime = _ResponseLossRuntime(_state(), policy)
    first_process_provider = _Provider(
        (_success(),),
        supports_idempotency=False,
    )

    with pytest.raises(ConnectionError, match="response lost"):
        await _executor(runtime, first_process_provider).catch_up(
            ContextId("context-1")
        )
    assert first_process_provider.external_effect_keys == ["delivery-1:1"]
    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.ATTEMPTING
    )

    restarted_provider = _Provider((_success(),), supports_idempotency=False)
    await _executor(runtime, restarted_provider).catch_up(ContextId("context-1"))

    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.ABANDONED
    )


@pytest.mark.anyio
async def test_provider_request_resolves_canonical_message_and_resource() -> None:
    policy = DeliveryPolicy(
        timeout_seconds=1.0,
        max_attempts=1,
        backoff_seconds=(),
    )
    runtime = _Runtime(_state(with_attachment=True), policy)
    provider = _Provider((_success(),))
    resources = _Resources({ResourceId("resource-1"): b"data"})

    await _executor(runtime, provider, resources).catch_up(ContextId("context-1"))

    request = provider.requests[0][0]
    assert request.content.model_dump() == {"kind": "text", "text": "hello"}
    assert len(request.attachments) == 1
    assert request.attachments[0].attachment.name == "report.txt"
    assert request.attachments[0].resource.resource_id == ResourceId("resource-1")
    assert request.attachments[0].content == b"data"


@pytest.mark.anyio
async def test_retry_waits_for_due_schedule_then_executes_one_next_attempt() -> None:
    policy = DeliveryPolicy(
        timeout_seconds=1.0,
        max_attempts=2,
        backoff_seconds=(5.0,),
    )
    runtime = _Runtime(_state(), policy)

    def advance_clock_after_send() -> None:
        runtime.now = OccurredAt(20.0)

    provider = _Provider(
        (
            _failure(DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
            _success("receipt-2"),
        ),
        after_send=advance_clock_after_send,
    )
    executor = _executor(runtime, provider)

    await executor.catch_up(ContextId("context-1"))
    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.RETRY_WAIT
    )
    retry_schedule = runtime.state.schedules.schedules[0]
    assert retry_schedule.due_at == OccurredAt(25.0)
    runtime.now = OccurredAt(25.0)
    await executor.catch_up(ContextId("context-1"))

    assert tuple(command.name for command in runtime.commands) == (
        START_ATTEMPT,
        RECORD_OUTCOME,
        FIRE_RETRY,
        RECORD_OUTCOME,
    )
    assert len(provider.requests) == 2


@pytest.mark.anyio
async def test_attempt_timeout_is_owned_by_durable_delivery_policy() -> None:
    class _HangingProvider(ProviderDeliveryPort):
        call_count = 0

        @property
        def supports_idempotency(self) -> bool:
            return True

        async def send(
            self,
            request: DeliveryProviderRequest,
            *,
            idempotency_key: str,
        ) -> AcknowledgedDeliveryOutcome:
            del request, idempotency_key
            self.call_count += 1
            await anyio.sleep_forever()
            raise RuntimeError("unreachable")

    policy = DeliveryPolicy(
        timeout_seconds=0.01,
        max_attempts=2,
        backoff_seconds=(1.0,),
    )
    runtime = _Runtime(_state(), policy)
    provider = _HangingProvider()

    await _executor(runtime, provider).catch_up(ContextId("context-1"))

    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert provider.call_count == 1
    assert record.phase is DeliveryPhase.RETRY_WAIT
    assert record.last_error is not None
    assert record.last_error.category is DeliveryErrorCategory.TIMEOUT


@pytest.mark.anyio
async def test_timed_out_attempt_on_a_non_idempotent_port_is_sent_once() -> None:
    policy = DeliveryPolicy(
        timeout_seconds=0.01,
        max_attempts=3,
        backoff_seconds=(1.0, 1.0),
    )
    runtime = _Runtime(_state(), policy)

    class _HangingProvider(ProviderDeliveryPort):
        call_count = 0

        @property
        def supports_idempotency(self) -> bool:
            return False

        async def send(
            self,
            request: DeliveryProviderRequest,
            *,
            idempotency_key: str,
        ) -> AcknowledgedDeliveryOutcome:
            del request, idempotency_key
            self.call_count += 1
            await anyio.sleep_forever()
            raise RuntimeError("unreachable")

    provider = _HangingProvider()
    executor = _executor(runtime, provider)

    for _ in range(policy.max_attempts):
        await executor.catch_up(ContextId("context-1"))
        runtime.now = OccurredAt(runtime.now + 100.0)

    record = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert provider.call_count == 1
    assert record.phase is DeliveryPhase.ABANDONED
    assert record.abandon_reason is DeliveryAbandonReason.OUTCOME_UNKNOWN
    assert record.last_error is not None
    assert record.last_error.category is DeliveryErrorCategory.TIMEOUT
    assert record.last_error.possibly_delivered is True
    (abandoned,) = runtime.abandoned
    mailbox_item = project_delivery_failure(abandoned, AgentViewContext())
    assert mailbox_item.data["outcome_note"] == UNCERTAIN_DELIVERY_NOTE


@pytest.mark.anyio
async def test_terminal_failure_is_abandoned_without_retry() -> None:
    runtime = _Runtime(
        _state(),
        DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=3,
            backoff_seconds=(1.0, 2.0),
        ),
    )
    provider = _Provider((_failure(DeliveryErrorCategory.AUTHENTICATION),))

    await _executor(runtime, provider).catch_up(ContextId("context-1"))

    assert runtime.state.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.ABANDONED
    )


@pytest.mark.anyio
async def test_duplicate_notification_never_repeats_terminal_side_effect() -> None:
    runtime = _Runtime(
        _state(),
        DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )
    provider = _Provider((_success(),))
    executor = _executor(runtime, provider)

    await executor.catch_up(ContextId("context-1"))
    await executor.catch_up(ContextId("context-1"))

    assert len(provider.requests) == 1


@pytest.mark.anyio
async def test_provider_bulkhead_bounds_concurrent_contexts() -> None:
    class _ConcurrentProvider(ProviderDeliveryPort):
        def __init__(self) -> None:
            self.active = 0
            self.maximum_active = 0

        @property
        def supports_idempotency(self) -> bool:
            return True

        async def send(
            self,
            request: DeliveryProviderRequest,
            *,
            idempotency_key: str,
        ) -> AcknowledgedDeliveryOutcome:
            del idempotency_key
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            await anyio.sleep(0.02)
            self.active -= 1
            return _success(f"receipt-{request.delivery_id}")

    policy = DeliveryPolicy(
        timeout_seconds=1.0,
        max_attempts=1,
        backoff_seconds=(),
        bulkhead_max_concurrency=1,
        breaker_failure_threshold=2,
        breaker_open_seconds=1.0,
    )
    contexts = (ContextId("context-1"), ContextId("context-2"))
    runtime = _MultiContextRuntime(
        {
            contexts[0]: _state(identity="1"),
            contexts[1]: _state(identity="2"),
        },
        policy,
    )
    provider = _ConcurrentProvider()
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    )

    async with anyio.create_task_group() as task_group:
        for context_id in contexts:
            task_group.start_soon(executor.catch_up, context_id)

    assert provider.maximum_active == 1
    assert all(
        runtime.states[context_id]
        .delivery.require(DeliveryId(f"delivery-{index}"))
        .phase
        is DeliveryPhase.SUCCEEDED
        for index, context_id in enumerate(contexts, start=1)
    )


@pytest.mark.anyio
async def test_sigterm_cancellation_preserves_attempt_for_safe_restart() -> None:
    class _CancelledProvider(ProviderDeliveryPort):
        def __init__(self) -> None:
            self.started = anyio.Event()

        @property
        def supports_idempotency(self) -> bool:
            return True

        async def send(
            self,
            request: DeliveryProviderRequest,
            *,
            idempotency_key: str,
        ) -> AcknowledgedDeliveryOutcome:
            del request, idempotency_key
            self.started.set()
            await anyio.sleep_forever()
            raise RuntimeError("unreachable")

    policy = DeliveryPolicy(
        timeout_seconds=30.0,
        max_attempts=1,
        backoff_seconds=(),
        bulkhead_max_concurrency=1,
        breaker_failure_threshold=1,
        breaker_open_seconds=1.0,
    )
    runtime = _Runtime(_state(), policy)
    interrupted_provider = _CancelledProvider()
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: interrupted_provider,
        resources=_Resources(),
        delivery_policies=lambda provider, *, state, target: policy,
        prepare_delivery=_prepare_delivery,
        secret_resolvers=_unexpected_secret_resolver,
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(executor.catch_up, ContextId("context-1"))
        await interrupted_provider.started.wait()
        task_group.cancel_scope.cancel()

    interrupted = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert interrupted.phase is DeliveryPhase.ATTEMPTING
    assert tuple(command.name for command in runtime.commands) == (START_ATTEMPT,)

    restarted_provider = _Provider(
        (),
        recorded={"delivery-1:1": _success("restart-receipt")},
    )
    await _executor(runtime, restarted_provider).catch_up(ContextId("context-1"))

    recovered = runtime.state.delivery.require(DeliveryId("delivery-1"))
    assert recovered.phase is DeliveryPhase.SUCCEEDED
    assert restarted_provider.external_effect_keys == []


def _settled_history(size: int) -> ContextState:
    """A Context whose every delivery already settled, as long histories mostly are."""

    records = tuple(
        DeliveryRecord(
            delivery_id=DeliveryId(f"delivery-{index:06d}"),
            message_id=MessageId(f"message-{index:06d}"),
            endpoint_id=EndpointId("im:slack:work:thread"),
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id="thread",
                profile_id=gateway_profile_id(
                    IMProfileOwner.context(ContextId("context-1")), "slack", "work"
                ),
                profile_owner=IMProfileOwner.context(ContextId("context-1")),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(ContextId("context-1")),
                    platform="slack",
                    name="work",
                    identity=_DELIVERY_IDENTITY,
                ),
            ),
            phase=DeliveryPhase.SUCCEEDED,
            completed_attempts=1,
            provider_receipt=ProviderReceipt(receipt_id=f"receipt-{index}"),
        )
        for index in range(size)
    )
    context_id = ContextId("context-1")
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Delivery context",
            instructions="Deliver committed messages",
        ),
        delivery=DeliveryState(deliveries=records),
    )


async def _catch_up_work(size: int) -> int:
    runtime = _Runtime(
        _settled_history(size),
        DeliveryPolicy(timeout_seconds=1.0, max_attempts=1, backoff_seconds=()),
    )
    executor = _executor(runtime, _Provider(()))
    await executor.catch_up(ContextId("context-1"))
    # Finalizers from earlier tests are not work performed by this delivery.
    gc.collect()
    collection_enabled = gc.isenabled()
    gc.disable()
    try:
        work = await async_executed_lines(
            lambda: executor.catch_up(ContextId("context-1"))
        )
    finally:
        if collection_enabled:
            gc.enable()
    assert runtime.commands == []
    return work


@pytest.mark.anyio
async def test_catch_up_over_settled_deliveries_costs_the_same_at_any_history() -> None:
    assert await _catch_up_work(2000) == await _catch_up_work(20)


def test_a_delivery_is_found_by_its_identity_at_the_same_cost_at_any_history() -> None:
    small, large = _settled_history(20).delivery, _settled_history(2000).delivery
    for state in (small, large):
        state.get(DeliveryId("delivery-000000"))
    work = [
        executed_lines(
            lambda state=state: state.get(
                DeliveryId(f"delivery-{len(state.deliveries) - 1:06d}")
            )
        )
        for state in (small, large)
    ]
    assert work[0] == work[1]
    assert large.require(DeliveryId("delivery-001999")).delivery_id == DeliveryId(
        "delivery-001999"
    )
    assert large.get(DeliveryId("delivery-missing")) is None

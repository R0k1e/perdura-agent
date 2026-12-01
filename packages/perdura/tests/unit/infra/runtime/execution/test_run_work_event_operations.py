"""Native family boundaries preserve Context ownership and exact producer evidence."""

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness, _Runtime
from helpers.declared_waker_fixtures import project_context_batch
from helpers.file_watch_authority import file_watch_authority
from helpers.long_context_history import long_context
from perdura.abi.execution.done_when import evaluate_condition
from perdura.abi.execution.event_operations import (
    WebhookRegisterRequest,
    WebhookRemoveRequest,
)
from perdura.abi.execution.run_owned_operations import EventOperation, WorkOperation
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FireOrdinal,
    MsgActionSpec,
    RegisterEventSubscription,
    SubscriptionId,
    TimerEventValue,
    TimerEverySource,
    WebhookEndpointNotRegistered,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBinding,
    MaterializedSecretBindings,
)
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretLocalDecision,
)
from perdura.abi.plugin.webhook import (
    WebhookEndpointNotFound,
    WebhookNameTaken,
    WebhookNoPublicAddress,
    WebhookSecretUnresolved,
    WebhookSecretWeak,
    WebhookVerifyUnknown,
    build_webhook_ingress_url,
)
from perdura.abi.tool.handle_ready import WebRequestIdentity
from perdura.app.secret_materialization import materialized_secret_resolver
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import PreparedSecretBinding, SettingsUseCases
from perdura.infra.runtime.execution.run_event_operations import (
    ContextWebhookSecrets,
    RunEventOperations,
    RunWebhookOperations,
)
from perdura.infra.runtime.execution.run_work_operations import RunWorkOperations
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.events.commands import (
    decide_register_event_subscription,
    derive_event_schedule_id,
    first_event_timer_due,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionNotOwned,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
    RuntimeSubscriptionNotCancellable,
)
from perdura.kernel.context.events.visibility import EventFiredNoticePresentation
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
)
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import decide_create
from perdura.kernel.context.work.identity import derive_work_wait_withdrawal_command_id
from perdura.kernel.context.work.messages import WORK_CREATED, reduce_work_message
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    DeadlineWorkWait,
    RegisterWorkWait,
    WithdrawWorkWait,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.state import WorkRefusal
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.instance.webhooks import (
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SecretBindingId,
    SecretName,
    SecretRevision,
    WorkItemId,
)


@dataclass
class Context:
    state: ContextState
    commands: list[Command] = field(default_factory=list)
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("native-call")
    )
    user_timezone: str = "UTC"

    @property
    def context_id(self):
        return self.state.record.context_id

    @property
    def run_id(self):
        return self.state.runs[-1].invocation.run_id

    @property
    def step_id(self):
        return self.state.runs[-1].step_ids[-1]

    def snapshot(self):
        return self.state

    def clock(self):
        return OccurredAt(100)

    def command_id(self, operation):
        return CommandId(f"syscall:{self.operation_id}:{operation}")

    async def submit(self, command):
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("committed"),),
        )


def fixture():
    return Context(long_context(runs=2, steps_per_run=1, messages_per_run=0).state)


def test_work_authorization_preflights_dependencies_without_submitting():
    context = fixture()
    family = RunWorkOperations(context)
    item = context.state.work.items[0]
    family.authorize_owned_effect(
        WorkOperation.START, {"work_item_id": str(item.work_item_id)}
    )
    assert context.commands == []
    foreign = item.model_copy(update={"context_id": ContextId("foreign")})
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (foreign,)})}
    )
    with pytest.raises(PermissionError):
        family.authorize_owned_effect(
            WorkOperation.START, {"work_item_id": str(item.work_item_id)}
        )


@pytest.mark.anyio
async def test_work_query_reads_context_items_across_runs_and_refuses_foreign_context():
    context = fixture()
    family = RunWorkOperations(context)
    own = context.state.work.items[0]
    assert (
        await family.execute(
            WorkOperation.VIEW, {"work_item_id": str(own.work_item_id)}
        )
    )["context_id"] == context.context_id
    foreign = own.model_copy(update={"context_id": ContextId("foreign")})
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (foreign,)})}
    )
    with pytest.raises(PermissionError):
        (
            await family.execute(
                WorkOperation.VIEW, {"work_item_id": str(own.work_item_id)}
            )
        )


@pytest.mark.anyio
async def test_work_create_command_states_exact_run_step_and_requires_explicit_refs():
    context = ApplyingWorkContext(fixture().state)
    family = RunWorkOperations(context)
    await family.execute(WorkOperation.CREATE, {"goal": "ship", "initial_refs": []})
    command = context.commands[-1]
    assert isinstance(command.data, CreateWorkItem)
    assert (command.data.context_id, command.data.run_id, command.data.step_id) == (
        context.context_id,
        context.run_id,
        context.step_id,
    )
    with pytest.raises(ValueError):
        await family.execute(WorkOperation.CREATE, {"goal": "ship"})


@pytest.mark.anyio
async def test_work_wait_command_names_registering_run_and_registration_clock():
    context = fixture()
    item = context.state.work.items[0]
    await RunWorkOperations(context).execute(
        WorkOperation.REGISTER_WAIT,
        {"work_item_id": str(item.work_item_id), "timeout_seconds": 8},
    )
    command = context.commands[-1]
    assert isinstance(command.data, RegisterWorkWait)
    assert command.data.run_id == context.run_id
    assert command.data.wait.due_at == OccurredAt(108)


@pytest.mark.anyio
async def test_event_registration_states_context_and_current_run(tmp_path: Path):
    context = fixture()
    family = RunEventOperations(
        context,
        webhooks=unused_webhooks(context),
        file_sources=unused_file_sources(context, tmp_path),
    )
    result = await family.execute(
        EventOperation.REGISTER,
        {
            "source": {
                "kind": "timer",
                "schedule": "every",
                "seconds": 2,
                "max_fires": 1,
            },
            "action": {"kind": "msg", "text": "ready"},
        },
    )
    subscription = context.commands[-1].data.subscription
    assert (subscription.owner_context_id, subscription.registered_by_run_id) == (
        context.context_id,
        context.run_id,
    )
    assert result["subscription_id"] == subscription.subscription_id
    assert subscription.name is None


@pytest.mark.anyio
async def test_a_named_subscription_is_retained_apart_from_its_source_and_action(
    tmp_path: Path,
):
    context = fixture()
    family = RunEventOperations(
        context,
        webhooks=unused_webhooks(context),
        file_sources=unused_file_sources(context, tmp_path),
    )
    action_text = "Check the supplier export and write the comparison."
    source = {
        "kind": "timer",
        "schedule": "every",
        "seconds": 86400,
        "max_fires": 4,
    }
    await family.execute(
        EventOperation.REGISTER,
        {
            "source": source,
            "action": {"kind": "msg", "text": action_text},
            "name": "  Morning export  ",
        },
    )
    command = context.commands[-1]
    assert isinstance(command.data, RegisterEventSubscription)
    subscription = command.data.subscription
    assert subscription.name == "Morning export"
    assert subscription.subscription_id == SubscriptionId(
        f"event:{context.operation_id}"
    )
    assert isinstance(subscription.action, MsgActionSpec)
    assert subscription.action.text == action_text
    assert isinstance(subscription.source, TimerEverySource)
    assert subscription.source.seconds == 86400
    messages = decide_register_event_subscription(
        command.data,
        context.state.events,
        context.state.schedules,
        owner_ended=False,
    )
    (registered,) = messages
    assert registered.meta.name == EVENT_SUBSCRIPTION_REGISTERED
    assert isinstance(registered.data, EventSubscriptionRegistered)
    assert registered.data.subscription.name == "Morning export"
    assert registered.data.subscription.action.text == action_text
    context.state = project_context_batch(context.state, messages)
    scheduled = context.state.schedules.require(
        derive_event_schedule_id(subscription.subscription_id, FireOrdinal(1))
    )
    assert "name" not in scheduled.model_dump()
    assert scheduled.due_at == first_event_timer_due(
        subscription.source, command.data.occurred_at
    )
    assert isinstance(scheduled.target, EventTimerTarget)
    assert scheduled.target.subscription_id == subscription.subscription_id
    listed = await family.execute(EventOperation.LIST, {})
    assert isinstance(listed, list)
    row = listed[0]
    assert isinstance(row, dict)
    assert row["name"] == "Morning export"
    assert row["action"]["text"] == action_text
    assert row["source"]["seconds"] == 86400
    before = len(context.commands)
    for refused in (" ", "two\nlines", "x" * 81, 1, True, ["Morning"]):
        with pytest.raises(ValueError):
            await family.execute(
                EventOperation.REGISTER,
                {
                    "source": source,
                    "action": {"kind": "msg", "text": action_text},
                    "name": refused,
                },
            )
        assert len(context.commands) == before


class UnusedWebhookPorts:
    def resolve(self, name):
        raise AssertionError(f"unexpected secret read: {name}")

    async def prepare(self, name):
        raise AssertionError(f"unexpected secret write: {name}")

    async def bind(self, prepared):
        raise AssertionError("unexpected secret bind")

    async def finish(self, prepared):
        raise AssertionError("unexpected secret finalization")

    async def remove(self, name):
        raise AssertionError(f"unexpected secret removal: {name}")

    async def submit_instance(self, command):
        raise AssertionError(f"unexpected instance command: {command.name}")

    async def admit_held(self, public_base_url, *, reason):
        raise AssertionError(f"unexpected network admission: {public_base_url}")


def unused_file_sources(context, root: Path):
    class TimerSources:
        async def current(self, context_id):
            return (await self.snapshot(context_id)).current_view()

        async def snapshot(self, context_id):
            assert context_id == context.context_id
            return context.state

        def filesystem_roots(self, context_id, run_id):
            raise AssertionError("Timer lifecycle does not acquire a file source")

    return file_watch_authority(TimerSources(), root)


def unused_webhooks(context):
    ports = UnusedWebhookPorts()

    def instance_state():
        raise AssertionError("ordinary events do not read Instance state")

    return RunWebhookOperations(
        context,
        instance_state=instance_state,
        plugin_agent=ports,
        secrets=ports,
        network=ports,
        public_base_url="https://example.test",
        endpoint_limit=4,
        deliveries_per_minute=30,
    )


@pytest.mark.anyio
async def test_terminal_cancel_and_empty_withdrawal_commit_nothing():
    context = fixture()
    item = context.state.work.items[0].model_copy(
        update={"phase": WorkPhase.COMPLETED, "active_wait": None}
    )
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (item,)})}
    )
    family = RunWorkOperations(context)
    result = await family.execute(
        WorkOperation.CANCEL, {"work_item_id": str(item.work_item_id)}
    )
    assert result["phase"] == "completed"
    with pytest.raises(WorkRefusal):
        await family.execute(
            WorkOperation.WITHDRAW_WAIT, {"work_item_id": str(item.work_item_id)}
        )
    assert context.commands == []


@pytest.mark.anyio
async def test_withdrawal_uses_the_held_registration_identity():
    context = fixture()
    item = context.state.work.items[0].model_copy(
        update={
            "active_wait": WorkWaitRegistration(
                run_id=context.state.runs[0].invocation.run_id,
                registration_id=MessageId("original-registration"),
                wait=DeadlineWorkWait(due_at=OccurredAt(300)),
            )
        }
    )
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (item,)})}
    )
    await RunWorkOperations(context).execute(
        WorkOperation.WITHDRAW_WAIT, {"work_item_id": str(item.work_item_id)}
    )
    command = context.commands[0]
    assert command.command_id == derive_work_wait_withdrawal_command_id(
        item.active_wait.registration_id
    )
    assert isinstance(command.data, WithdrawWorkWait)
    assert command.data.registration_id == item.active_wait.registration_id


@pytest.mark.anyio
async def test_work_revision_keeps_required_path_tokens_and_foreign_mutation_refused():
    context = fixture()
    item = context.state.work.items[0].model_copy(
        update={"goal": "write report.csv", "done_when": ("write report.csv",)}
    )
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (item,)})}
    )
    family = RunWorkOperations(context)
    with pytest.raises(ValueError):
        await family.execute(
            WorkOperation.UPDATE,
            {"work_item_id": str(item.work_item_id), "done_when": ["write report"]},
        )
    foreign = item.model_copy(update={"context_id": ContextId("other-context")})
    context.state = context.state.model_copy(
        update={"work": context.state.work.model_copy(update={"items": (foreign,)})}
    )
    with pytest.raises(PermissionError):
        await family.execute(
            WorkOperation.COMPLETE, {"work_item_id": str(item.work_item_id)}
        )


@pytest.mark.anyio
async def test_event_cancel_is_context_owned_and_preserves_runtime_origin(
    tmp_path: Path,
):
    context = fixture()
    subscription = EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("shared-subscription"),
        owner_context_id=context.context_id,
        registered_by_run_id=context.state.runs[0].invocation.run_id,
        source=TimerEverySource(seconds=10, max_fires=3),
        action=MsgActionSpec(text="ready"),
    )
    record = EventSubscriptionRecord(
        subscription=subscription, registered_message_id=MessageId("registered")
    )
    context.state = context.state.model_copy(
        update={"events": EventState(subscriptions=(record,))}
    )
    family = RunEventOperations(
        context,
        webhooks=unused_webhooks(context),
        file_sources=unused_file_sources(context, tmp_path),
    )
    listed = await family.execute(EventOperation.LIST, {})
    assert listed[0]["subscription_id"] == subscription.subscription_id
    await family.execute(
        EventOperation.CANCEL, {"subscription_id": str(subscription.subscription_id)}
    )
    assert context.commands[-1].data.subscription_id == subscription.subscription_id
    runtime_record = record.model_copy(
        update={
            "subscription": subscription.model_copy(
                update={"origin": EventSubscriptionOrigin.RUNTIME}
            )
        }
    )
    context.state = context.state.model_copy(
        update={"events": EventState(subscriptions=(runtime_record,))}
    )
    with pytest.raises(RuntimeSubscriptionNotCancellable):
        await family.execute(
            EventOperation.CANCEL,
            {"subscription_id": str(subscription.subscription_id)},
        )
    foreign_record = record.model_copy(
        update={
            "subscription": subscription.model_copy(
                update={"owner_context_id": ContextId("foreign")}
            )
        }
    )
    context.state = context.state.model_copy(
        update={"events": EventState(subscriptions=(foreign_record,))}
    )
    with pytest.raises(EventSubscriptionNotOwned):
        await family.execute(
            EventOperation.CANCEL,
            {"subscription_id": str(subscription.subscription_id)},
        )


@pytest.mark.anyio
async def test_wait_rejects_mixed_or_duplicate_handles_and_uses_native_event_completion():
    context = fixture()
    for args in (
        {"awaited_operation_ids": [], "awaited_subscription_ids": []},
        {"awaited_operation_ids": ["same", "same"]},
        {"awaited_subscription_ids": ["same", "same"]},
    ):
        with pytest.raises(ValueError):
            await _register_wait(context, args)
    subscription = EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("event-ready"),
        owner_context_id=context.context_id,
        registered_by_run_id=context.state.runs[0].invocation.run_id,
        source=TimerEverySource(seconds=1, max_fires=3),
        action=MsgActionSpec(text="ready"),
    )
    messages = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            occurred_at=OccurredAt(1),
            event_message_id=MessageId("registered"),
            schedule_message_id=MessageId("reserved-schedule"),
        ),
        context.state.events,
        context.state.schedules,
        owner_ended=False,
    )
    context.state = project_context_batch(context.state, messages)
    wait = await _register_wait(
        context, {"awaited_subscription_ids": [str(subscription.subscription_id)]}
    )
    condition = wait.matches[0].cel_condition
    assert condition is not None
    for subscription_id, expected in (
        (subscription.subscription_id, True),
        (SubscriptionId("another-subscription"), False),
    ):
        fired = Message(
            meta=MessageMeta(
                id=MessageId(f"fired:{subscription_id}"),
                name=EVENT_FIRED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:context:event"),
                ),
                at=OccurredAt(2),
            ),
            data=EventFired(
                subscription_id=subscription_id,
                source=TimerEventValue(
                    schedule_id=derive_event_schedule_id(
                        subscription_id, FireOrdinal(1)
                    ),
                    fired_at=OccurredAt(2),
                    fire_ordinal=FireOrdinal(1),
                ),
                action=subscription.action,
            ),
        )
        if expected:
            retained = project_context_batch(context.state, (fired,))
            assert any(
                item.message_id == fired.meta.id
                for item in retained.conversation_inputs
            )
        projection = EventFiredNoticePresentation()(fired, AgentViewContext())
        matched = evaluate_condition(
            condition,
            {
                "message": {
                    "meta": {"name": str(fired.meta.name)},
                    "gist": projection.data,
                }
            },
        )
        assert matched.unwrap() is expected


@dataclass
class WebhookPorts:
    instance: InstanceState = field(
        default_factory=lambda: InstanceState(settings=InstanceSettingsState())
    )
    commands: list[Command] = field(default_factory=list)
    values: dict[str, str] = field(default_factory=dict)
    network_checks: list[str] = field(default_factory=list)
    bound: tuple[PreparedSecretBinding, ...] = ()
    finalized: tuple[PreparedSecretBinding, ...] = ()
    removed: list[str] = field(default_factory=list)
    revoked: bool = False
    owner: ContextId = field(default_factory=lambda: ContextId("fixture-webhook-owner"))
    bindings: dict[str, SecretBindingMetadata] = field(default_factory=dict)

    def snapshot(self):
        return self.instance

    def binding_metadata(self, name):
        if name not in self.values:
            raise WebhookSecretUnresolved(name)
        if name not in self.bindings:
            self.bindings[name] = SecretBindingMetadata(
                name=SecretName(name),
                owner=IMProfileOwner.context(self.owner),
                binding_identity=SecretBindingId("fixture-supplied-webhook-binding"),
            )
        return self.bindings[name]

    async def creation_binding(self, name, command_id, intent_digest):
        return (
            SecretBindingMetadata(
                name=SecretName(name),
                owner=IMProfileOwner.context(self.owner),
                binding_identity=SecretBindingId("fixture-generated-webhook-binding"),
            ),
            None,
            None,
        )

    def require_current(self, binding):
        if self.binding_metadata(str(binding.name)) != binding:
            raise PermissionError("Recorded binding lifetime changed")

    async def prepare_generated(self, binding, expected, command_id, replay):
        self.values[str(binding.name)] = "generated-test-credential"
        self.bindings[str(binding.name)] = binding
        return (
            PreparedSecretBinding(
                binding_identity=binding.binding_identity,
                command_id=command_id,
                name=str(binding.name),
                revision=SecretRevision("opaque-revision"),
            ),
        )

    async def read_instance_command_receipt(self, command_id):
        return None

    async def read_instance_message(self, message_id):
        return None

    async def materialize_secrets(self, request):
        values = []
        for binding in request.bindings:
            self.require_current(binding)
            values.append(
                MaterializedSecretBinding(
                    binding=binding, value=self.values[str(binding.name)]
                )
            )
        return materialized_secret_resolver(MaterializedSecretBindings(tuple(values)))

    async def bind(self, prepared):
        self.bound = prepared

    async def finish(self, prepared):
        self.finalized = prepared

    async def remove(self, binding):
        self.removed.append(str(binding.name))

    async def submit_instance(self, command):
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(command.data.message_id,),
        )

    async def admit_held(self, public_base_url, *, reason):
        if self.revoked:
            raise PermissionError("Network authority was revoked during preflight")
        self.network_checks.append(public_base_url)


def webhook_family(context, ports):
    ports.owner = context.context_id
    return RunWebhookOperations(
        context,
        instance_state=ports.snapshot,
        plugin_agent=ports,
        secrets=ports,
        network=ports,
        public_base_url="https://example.test",
        endpoint_limit=2,
        deliveries_per_minute=23,
    )


def webhook_execution(ports):
    return SimpleNamespace(instance_id=LOCAL_INSTANCE_ID, run_owned_operations=ports)


def webhook_context_write(context):
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=context.context_id
        ),
        level=PermissionLevel.READ_WRITE,
    )


@pytest.mark.anyio
async def test_webhook_preflight_and_commit_use_real_instance_command_and_context_credential():
    context = fixture()
    ports = WebhookPorts()
    webhooks = webhook_family(context, ports)
    execution = webhook_execution(ports)
    prepared = await webhooks.prepare_registration(
        WebhookRegisterRequest(name="notify"), execution, webhook_context_write(context)
    )
    assert ports.commands == []
    assert ports.bound == ()
    assert ports.values == {}
    result = await prepared.invoke(execution)
    command = ports.commands[0]
    assert isinstance(command.data, RegisterWebhookEndpoint)
    config = command.data.config
    assert (
        config.owner_context_id,
        config.endpoint_id,
        config.rate_limit,
        config.deliver_only,
    ) == (context.context_id, "wh-native-call", 23, True)
    assert config.credential_ref == "webhook.wh-native-call"
    assert len(ports.bound) == 1
    assert (
        ports.bound[0].binding_identity
        == prepared.provider_input.binding.binding_identity
    )
    assert result["url"] == build_webhook_ingress_url(
        "https://example.test", config.endpoint_id
    )
    assert result["secret"] == OpaqueSecretRef(
        name=str(config.credential_ref)
    ).model_dump(mode="json")
    assert ports.finalized == ports.bound


@pytest.mark.anyio
async def test_webhook_commit_rechecks_network_and_exact_supplied_reference():
    context = fixture()
    ports = WebhookPorts(values={"admitted": "strong-test-credential"})
    webhooks = webhook_family(context, ports)
    execution = webhook_execution(ports)
    prepared = await webhooks.prepare_registration(
        WebhookRegisterRequest(name="notify", secret=OpaqueSecretRef(name="admitted")),
        execution,
        webhook_context_write(context),
    )
    ports.revoked = True
    with pytest.raises(PermissionError):
        await prepared.invoke(execution)
    assert ports.commands == []
    ports.revoked = False
    ports.bindings["admitted"] = ports.binding_metadata("admitted").model_copy(
        update={"binding_identity": SecretBindingId("replacement-webhook-binding")}
    )
    with pytest.raises(PermissionError):
        await prepared.invoke(execution)
    assert ports.commands == []


@pytest.mark.anyio
@pytest.mark.parametrize("secret", [None, "changeme"])
async def test_webhook_supplied_credential_must_resolve_and_be_strong(secret):
    context = fixture()
    ports = WebhookPorts(values={} if secret is None else {"selected": secret})
    webhooks = webhook_family(context, ports)
    expected = WebhookSecretUnresolved if secret is None else WebhookSecretWeak
    execution = webhook_execution(ports)
    with pytest.raises(expected):
        prepared = await webhooks.prepare_registration(
            WebhookRegisterRequest(
                name="notify", secret=OpaqueSecretRef(name="selected")
            ),
            execution,
            webhook_context_write(context),
        )
        await prepared.invoke(execution)
    assert ports.commands == []


@dataclass
class ApplyingWorkContext(Context):
    async def submit(self, command):
        messages = decide_create(command.data, self.state.work, self.state.schedules)
        work = self.state.work
        for message in messages:
            if message.meta.name == WORK_CREATED:
                work = reduce_work_message(work, message)
        self.state = self.state.model_copy(update={"work": work})
        return await super().submit(command)


@pytest.mark.anyio
async def test_work_create_returns_the_committed_native_projection_and_other_run_can_read_it():
    context = ApplyingWorkContext(fixture().state)
    family = RunWorkOperations(context)
    created = await family.execute(
        WorkOperation.CREATE,
        {
            "goal": "Create a report",
            "initial_refs": [],
            "done_when": ["report is saved"],
        },
    )
    item = context.state.work.require(WorkItemId(created["work_item_id"]))
    assert (item.created_by_run_id, item.created_from_step_id) == (
        context.run_id,
        context.step_id,
    )
    assert created["done_when"] == ["report is saved"]
    assert (await family.execute(WorkOperation.LIST, {"include_terminal": True}))[
        "items"
    ][-1] == created


@pytest.mark.anyio
async def test_work_wait_checks_exact_recorded_handle_owner_and_public_identity():
    context = fixture()
    native_step = context.state.steps[-1]
    identity = WebRequestIdentity(
        request_id="request", method="GET", url="https://example.test"
    )
    operation = OperationRecord(
        context_id=context.context_id,
        run_id=context.run_id,
        operation_id=OperationId("handle-operation"),
        origin=StepOperationOrigin(step_id=native_step.step_id),
        request=SyscallRequest(
            name=SyscallName("web.request"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"identity": identity.model_dump(mode="json")},
        ),
        request_message_id=MessageId("requested"),
        requested_at=OccurredAt(1),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
    )
    context.state = context.state.model_copy(
        update={"operations": OperationState(operations=(operation,))}
    )
    wait = await _register_wait(
        context,
        {"awaited_operation_ids": [str(operation.operation_id)], "timeout_seconds": 9},
    )
    assert wait.operation_ids == (operation.operation_id,)
    assert wait.deadline_at == OccurredAt(109)
    for rejected in (
        operation.model_copy(update={"context_id": ContextId("foreign")}),
        operation.model_copy(
            update={
                "request": SyscallRequest(
                    name=SyscallName("other.call"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                )
            }
        ),
    ):
        context.state = context.state.model_copy(
            update={"operations": OperationState(operations=(rejected,))}
        )
        with pytest.raises((PermissionError, ValueError)):
            await _register_wait(
                context, {"awaited_operation_ids": [str(operation.operation_id)]}
            )


@dataclass
class WebhookNativeContext:
    runtime: _Runtime
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("webhook-adapter")
    )
    user_timezone: str = "UTC"

    @property
    def context_id(self):
        return ContextId("leaf")

    @property
    def run_id(self):
        return self.state.runs[-1].invocation.run_id

    @property
    def step_id(self):
        raise AssertionError("Secret adapter does not read Step identity")

    @property
    def state(self):
        return self.runtime.resident_state(self.context_id)

    @property
    def commands(self):
        return self.runtime.commands

    def snapshot(self):
        return self.state

    def clock(self):
        return self.runtime.command_time()

    def command_id(self, operation):
        return CommandId(f"fixture-webhook:{operation}")

    async def submit(self, command):
        async with self.runtime.coordinator.hold():
            return await self.runtime.commit(self.context_id, command)

    async def get_message(self, context_id, message_id):
        return await self.runtime.get_message(context_id, message_id)

    async def read_command_receipt(self, context_id, command_id):
        return await self.runtime.read_command_receipt(
            _call("webhook-receipt").call, context_id, command_id
        )


@pytest.mark.anyio
async def test_webhook_secret_adapter_uses_real_prepared_context_backend(
    tmp_path: Path,
):
    _, runtime, backend, _ = _harness(tmp_path, agent=True)
    context = WebhookNativeContext(runtime)
    config = build_test_config_service(tmp_path)
    settings = SettingsUseCases(backend, config)
    adapter = ContextWebhookSecrets(
        context,
        settings=settings,
        bindings=NamedSecretBindings({}),
        messages=context,
    )
    name = f"webhook.wh-{context.operation_id}"
    command_id = CommandId("fixture-webhook-credential-creation")
    intent = derive_intent_digest("fixture.webhook.intent", "initial creation")
    binding, expected, replay = await adapter.creation_binding(name, command_id, intent)
    prepared = await adapter.prepare_generated(binding, expected, command_id, replay)
    assert context.commands == []
    revision = context.state.record.revision
    await adapter.bind(prepared)
    command = context.commands[0]
    assert isinstance(command.data, ChangeContextSecret)
    assert (
        command.data.context_id,
        command.data.expected_revision,
        command.data.decision,
    ) == (context.context_id, revision, SecretLocalDecision.BIND)
    assert command.data.binding.revision == prepared[0].revision
    await adapter.finish(prepared)
    address = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id=str(context.context_id),
        name=name,
    )
    value = backend.resolve(address, prepared[0].revision)
    assert isinstance(value, str) and len(value) >= 32
    same_binding, current_identity, replay = await adapter.creation_binding(
        name, command_id, intent
    )
    assert same_binding == binding
    assert (
        await adapter.prepare_generated(
            same_binding, current_identity, command_id, replay
        )
        == prepared
    )
    with pytest.raises(WebhookSecretUnresolved):
        adapter.binding_metadata(name)
    await adapter.remove(binding)
    assert context.commands[-1].data.decision is SecretLocalDecision.INHERIT
    assert context.commands[-1].data.binding is None


@pytest.mark.anyio
async def test_webhook_secret_finish_without_a_context_commit_keeps_preparation_pending(
    tmp_path,
):
    _, runtime, backend, _ = _harness(tmp_path, agent=True)
    context = WebhookNativeContext(runtime)
    adapter = ContextWebhookSecrets(
        context,
        settings=SettingsUseCases(backend, build_test_config_service(tmp_path)),
        bindings=NamedSecretBindings({}),
        messages=context,
    )
    command_id = CommandId("fixture-webhook-credential-creation")
    intent = derive_intent_digest("fixture.webhook.intent", "initial creation")
    binding, expected, replay = await adapter.creation_binding(
        f"webhook.wh-{context.operation_id}", command_id, intent
    )
    prepared = await adapter.prepare_generated(binding, expected, command_id, replay)
    before = backend.pending_receipts()
    assert len(before) == 1
    await adapter.finish(prepared)
    assert backend.pending_receipts() == before
    backend.recover(
        committed=frozenset(),
        uncommitted=frozenset({prepared[0].command_id}),
    )
    assert backend.pending_receipts() == ()
    address = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id=str(context.context_id),
        name=prepared[0].name,
    )
    assert backend.resolve(address, prepared[0].revision) is None


@pytest.mark.anyio
async def test_webhook_secret_bind_retry_keeps_the_original_domain_fact(tmp_path):
    _, runtime, backend, _ = _harness(tmp_path, agent=True)
    context = WebhookNativeContext(runtime)
    adapter = ContextWebhookSecrets(
        context,
        settings=SettingsUseCases(backend, build_test_config_service(tmp_path)),
        bindings=NamedSecretBindings({}),
        messages=context,
    )
    command_id = CommandId("fixture-webhook-credential-creation")
    intent = derive_intent_digest("fixture.webhook.intent", "initial creation")
    binding, expected, replay = await adapter.creation_binding(
        f"webhook.wh-{context.operation_id}", command_id, intent
    )
    prepared = await adapter.prepare_generated(binding, expected, command_id, replay)
    await adapter.bind(prepared)
    first_state = context.state
    adapter = ContextWebhookSecrets(
        context,
        settings=SettingsUseCases(backend, build_test_config_service(tmp_path)),
        bindings=NamedSecretBindings({}),
        messages=context,
    )
    await adapter.bind(prepared)
    assert context.state == first_state
    assert len(context.commands) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["bind", "finish"])
async def test_webhook_secret_retry_cannot_replace_the_committed_revision(
    tmp_path, action
):
    _, runtime, backend, _ = _harness(tmp_path, agent=True)
    context = WebhookNativeContext(runtime)
    adapter = ContextWebhookSecrets(
        context,
        settings=SettingsUseCases(backend, build_test_config_service(tmp_path)),
        bindings=NamedSecretBindings({}),
        messages=context,
    )
    command_id = CommandId("fixture-webhook-credential-creation")
    intent = derive_intent_digest("fixture.webhook.intent", "initial creation")
    binding, expected, replay = await adapter.creation_binding(
        f"webhook.wh-{context.operation_id}", command_id, intent
    )
    prepared = await adapter.prepare_generated(binding, expected, command_id, replay)
    await adapter.bind(prepared)
    committed = context.state
    changed = (
        prepared[0].model_copy(update={"revision": SecretRevision("foreign-revision")}),
    )
    with pytest.raises(ValueError):
        if action == "bind":
            await adapter.bind(changed)
        else:
            await adapter.finish(changed)
    assert context.state == committed
    assert len(backend.pending_receipts()) == 1


_FOREIGN_OWNER = ContextId("context-someone-else")


def _instance_with_endpoints(*configs: WebhookEndpointConfig) -> InstanceState:
    state = InstanceState(settings=InstanceSettingsState())
    webhooks = state.webhooks
    for index, config in enumerate(configs):
        webhooks = reduce_webhook_message(
            webhooks,
            decide_register_webhook_endpoint(
                RegisterWebhookEndpoint(
                    config=config,
                    message_id=MessageId(f"endpoint-registered-{index}"),
                    occurred_at=OccurredAt(1),
                ),
                webhooks,
            ),
        )
    return state.model_copy(update={"webhooks": webhooks})


def _endpoint(
    endpoint_id: str, *, owner: ContextId | None, name: str = ""
) -> WebhookEndpointConfig:
    if owner is None:
        return WebhookEndpointConfig(
            endpoint_id=WebhookEndpointId(endpoint_id),
            provider="test",
            deliver_only=True,
        )
    return WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId(endpoint_id),
        provider="hmac",
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        credential_ref=WebhookSecretRef(f"webhook.{endpoint_id}"),
        credential_binding=SecretBindingMetadata(
            name=SecretName(f"webhook.{endpoint_id}"),
            owner=IMProfileOwner.context(owner),
            binding_identity=SecretBindingId("fixture-owned-webhook-binding"),
        ),
        deliver_only=True,
        owner_context_id=owner,
        name=name,
    )


@pytest.mark.anyio
async def test_webhook_registration_refusals_commit_nothing():
    context = fixture()
    ports = WebhookPorts(
        instance=_instance_with_endpoints(
            _endpoint("wh-orders", owner=context.context_id, name="orders")
        )
    )
    webhooks = webhook_family(context, ports)

    with pytest.raises(WebhookNameTaken):
        await webhooks.prepare_registration(
            WebhookRegisterRequest(name="orders"),
            webhook_execution(ports),
            webhook_context_write(context),
        )
    with pytest.raises(WebhookVerifyUnknown):
        await webhooks.prepare_registration(
            WebhookRegisterRequest(name="other", verify="stripe"),
            webhook_execution(ports),
            webhook_context_write(context),
        )
    addressless = RunWebhookOperations(
        context,
        instance_state=ports.snapshot,
        plugin_agent=ports,
        secrets=ports,
        network=ports,
        public_base_url="",
        endpoint_limit=2,
        deliveries_per_minute=23,
    )
    with pytest.raises(WebhookNoPublicAddress):
        await addressless.prepare_registration(
            WebhookRegisterRequest(name="other"),
            webhook_execution(ports),
            webhook_context_write(context),
        )

    assert ports.commands == []
    assert ports.bound == ()


@pytest.mark.anyio
async def test_webhook_list_and_remove_reach_only_this_contexts_endpoints():
    context = fixture()
    ports = WebhookPorts(
        instance=_instance_with_endpoints(
            _endpoint("wh-own", owner=context.context_id, name="own"),
            _endpoint("wh-foreign", owner=_FOREIGN_OWNER, name="orders"),
        )
    )
    webhooks = webhook_family(context, ports)

    listed = webhooks.list()

    assert [row["endpoint_id"] for row in listed] == ["wh-own"]
    with pytest.raises(WebhookEndpointNotFound) as unknown:
        webhooks.prepare_remove(
            WebhookRemoveRequest(endpoint_id=WebhookEndpointId("wh-nobody")),
            webhook_execution(ports),
            webhook_context_write(context),
        )
    with pytest.raises(WebhookEndpointNotFound) as foreign:
        webhooks.prepare_remove(
            WebhookRemoveRequest(endpoint_id=WebhookEndpointId("wh-foreign")),
            webhook_execution(ports),
            webhook_context_write(context),
        )
    assert set(unknown.value.details) == set(foreign.value.details)
    assert unknown.value.details["endpoint_id"] == "wh-nobody"
    assert foreign.value.details["endpoint_id"] == "wh-foreign"
    assert ports.commands == []


def test_a_webhook_subscription_needs_an_endpoint_this_context_may_use():
    context = fixture()
    ports = WebhookPorts(
        instance=_instance_with_endpoints(
            _endpoint("wh-own", owner=context.context_id, name="own"),
            _endpoint("wh-foreign", owner=_FOREIGN_OWNER, name="orders"),
            _endpoint("wh-instance", owner=None),
        )
    )
    webhooks = webhook_family(context, ports)

    webhooks.require_registered("wh-own")
    webhooks.require_registered("wh-instance")
    for refused in ("wh-nobody", "wh-foreign"):
        with pytest.raises(WebhookEndpointNotRegistered) as raised:
            webhooks.require_registered(refused)
        assert raised.value.endpoint_id == refused


async def _register_wait(context: Context, arguments):
    item = context.state.work.items[0]
    await RunWorkOperations(context).execute(
        WorkOperation.REGISTER_WAIT,
        {
            "work_item_id": str(item.work_item_id),
            **arguments,
        },
    )
    command = context.commands[-1]
    assert isinstance(command.data, RegisterWorkWait)
    return command.data.wait


@pytest.mark.parametrize("ended", ("exhausted", "cancelled"))
async def test_wait_refuses_a_subscription_that_cannot_fire_again(ended: str):
    context = fixture()
    subscription = EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("ended-timer"),
        owner_context_id=context.context_id,
        registered_by_run_id=context.run_id,
        source=TimerEverySource(seconds=1, max_fires=1),
        action=MsgActionSpec(text="ready"),
    )
    context.state = context.state.model_copy(
        update={
            "events": EventState(
                subscriptions=(
                    EventSubscriptionRecord(
                        subscription=subscription,
                        registered_message_id=MessageId("registered-ended-timer"),
                        cancelled=ended == "cancelled",
                        fire_count=1 if ended == "exhausted" else 0,
                    ),
                )
            )
        }
    )
    item = context.state.work.items[0]
    with pytest.raises(ValueError):
        await RunWorkOperations(context).execute(
            WorkOperation.REGISTER_WAIT,
            {
                "work_item_id": str(item.work_item_id),
                "awaited_subscription_ids": [str(subscription.subscription_id)],
            },
        )
    assert context.commands == []

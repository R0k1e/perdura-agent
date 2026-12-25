"""Native family boundaries preserve Context ownership and exact producer evidence."""

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness, _Runtime
from helpers.file_watch_authority import file_watch_authority
from helpers.instance_rows import after_commands, instance_rows
from helpers.lived_context import LivedContext, open_lived_context
from helpers.stored_context import StoredContext
from perdura.abi.execution.event_operations import (
    WebhookRegisterRequest,
    WebhookRemoveRequest,
    parse_event_request,
)
from perdura.abi.execution.run_owned_operations import EventOperation, WorkOperation
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.work_operations import parse_work_request
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    FireOrdinal,
    RegisterEventSubscription,
    SubscriptionId,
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
from perdura.abi.tool.availability import AgentRole
from perdura.app.secret_materialization import materialized_secret_resolver
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import PreparedSecretBinding, SettingsUseCases
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.runtime.execution.run_event_operations import (
    ContextWebhookSecrets,
    RunEventOperations,
    RunWebhookOperations,
)
from perdura.infra.runtime.execution.run_work_operations import RunWorkOperations
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    derive_event_schedule_id,
    first_event_timer_due,
)
from perdura.kernel.context.events.messages import (
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionNotOwned,
    EventSubscriptionRegistered,
    RuntimeSubscriptionNotCancellable,
)
from perdura.kernel.context.rows import SCHEDULE, SUBSCRIPTION, WORK_ITEM
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
)
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.context.work.models import (
    CreateWorkItem,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.instance.webhooks import (
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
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
    SecretBindingId,
    SecretName,
    SecretRevision,
    WorkItemId,
)


class Context:
    """One recorded call of running code, on the rows of its Context."""

    user_timezone = "UTC"
    source_versions: tuple[SourceRead, ...] = ()

    def __init__(self, held: LivedContext, claim: CodeRunClaim) -> None:
        self.held, self.code_claim_id = held, claim.claim_id
        self.operation_id = OperationId("native-call")
        self.commands: list[Command] = []
        self.receipts: list[AppendReceipt] = []

    @property
    def context_id(self) -> ContextId:
        return self.held.store.context_id

    async def read(self, question):
        return await self.held.store.read(question)

    def read_at_once(self, question):
        return read_context_rows(self.held.store.log.path, self.context_id, question)

    def clock(self):
        return OccurredAt(100)

    def command_id(self, operation):
        return CommandId(f"syscall:{self.operation_id}:{operation}")

    async def submit(self, command):
        receipt = await StoredContext.submit(self.held, self.context_id, command)
        self.commands.append(command)
        self.receipts.append(receipt)
        return receipt

    async def work_result_files(self, paths, command_id):
        assert paths == ()
        return ()


_OPENED: list[LivedContext] = []


@pytest.fixture(autouse=True)
async def _closes_contexts():
    yield
    while _OPENED:
        await _OPENED.pop().close()


async def fixture(folder: Path) -> Context:
    held = await open_lived_context(folder / "domain.db", layer=AgentRole.WORKSPACE)
    _OPENED.append(held)
    return Context(held, await held.runs("code"))


def step_call(context) -> SimpleNamespace:
    """What a prepared operation is handed; these calls hold every permission."""

    async def require_permissions(requirements, **stated):
        del requirements, stated

    return SimpleNamespace(
        instance_id=LOCAL_INSTANCE_ID,
        run_owned_operations=SimpleNamespace(require_permissions=require_permissions),
    )


async def work(context: Context, operation: WorkOperation, arguments):
    family = RunWorkOperations(context)
    execution = step_call(context)
    prepared = await family.prepare(
        operation, parse_work_request(operation, arguments), execution
    )
    return await prepared.invoke(execution)


async def event(family: RunEventOperations, operation: EventOperation, arguments):
    execution = step_call(family.context)
    prepared = await family.prepare(
        operation, parse_event_request(operation, arguments), execution
    )
    return await prepared.invoke(execution)


async def created_item(context: Context, goal="ship", done_when=("shipped",)):
    """An item this Context holds, created by the product's own operation."""

    context.operation_id = OperationId(f"creates-{len(context.commands)}")
    created = await work(
        context,
        WorkOperation.CREATE,
        {"goal": goal, "initial_refs": [], "done_when": list(done_when)},
    )
    context.operation_id = OperationId("native-call")
    return WorkItemId(created["work_item_id"])


@pytest.mark.anyio
async def test_work_authorization_preflights_dependencies_without_submitting(tmp_path):
    context = await fixture(tmp_path / "own")
    item = await created_item(context)
    before = len(context.commands)
    execution = step_call(context)
    request = parse_work_request(WorkOperation.START, {"work_item_id": str(item)})
    await RunWorkOperations(context).prepare(WorkOperation.START, request, execution)
    assert len(context.commands) == before
    other = await fixture(tmp_path / "other")
    foreign = request.model_copy(update={"context_id": ContextId("foreign")})
    with pytest.raises(PermissionError):
        await RunWorkOperations(context).prepare(
            WorkOperation.START, foreign, execution
        )
    assert len(context.commands) == before
    with pytest.raises(KeyError):
        await work(other, WorkOperation.START, {"work_item_id": str(item)})
    assert other.commands == []


@pytest.mark.anyio
async def test_work_query_reads_context_items_across_runs_and_refuses_foreign_context(
    tmp_path,
):
    context = await fixture(tmp_path / "own")
    own = await created_item(context)
    viewed = await work(context, WorkOperation.VIEW, {"work_item_id": str(own)})
    assert viewed["context_id"] == context.context_id
    other = await fixture(tmp_path / "other")
    with pytest.raises(PermissionError):
        await work(
            context,
            WorkOperation.VIEW,
            {"work_item_id": str(own), "context_id": "foreign"},
        )
    with pytest.raises(KeyError):
        await work(other, WorkOperation.VIEW, {"work_item_id": str(own)})


@pytest.mark.anyio
async def test_work_create_command_states_its_context_and_requires_explicit_refs(
    tmp_path,
):
    context = await fixture(tmp_path)
    await work(context, WorkOperation.CREATE, {"goal": "ship", "initial_refs": []})
    command = context.commands[-1]
    assert isinstance(command.data, CreateWorkItem)
    assert command.data.context_id == context.context_id
    with pytest.raises(ValueError):
        await work(context, WorkOperation.CREATE, {"goal": "ship"})
    assert len(context.commands) == 1
    with pytest.raises(ContextCommandRefused):
        await context.submit(
            Command(
                command_id=CommandId("foreign-create"),
                name=command.name,
                data=command.data.model_copy(
                    update={
                        "work_item_id": WorkItemId("foreign-item"),
                        "context_id": ContextId("foreign"),
                        "message_id": MessageId("foreign-created"),
                    }
                ),
            )
        )


def events_of(context: Context, root: Path) -> RunEventOperations:
    return RunEventOperations(
        context,
        webhooks=unused_webhooks(context),
        file_sources=unused_file_sources(root),
    )


@pytest.mark.anyio
async def test_event_registration_states_its_context(tmp_path: Path):
    context = await fixture(tmp_path)
    result = await event(
        events_of(context, tmp_path),
        EventOperation.REGISTER,
        {
            "source": {
                "kind": "timer",
                "schedule": "every",
                "seconds": 2,
                "max_fires": 1,
            },
        },
    )
    subscription = context.commands[-1].data.subscription
    assert subscription.owner_context_id == context.context_id
    assert result["subscription_id"] == subscription.subscription_id
    assert subscription.name is None


@pytest.mark.anyio
async def test_a_named_subscription_is_retained_apart_from_its_source_and_action(
    tmp_path: Path,
):
    context = await fixture(tmp_path)
    family = events_of(context, tmp_path)
    source = {
        "kind": "timer",
        "schedule": "every",
        "seconds": 86400,
        "max_fires": 4,
    }
    await event(
        family,
        EventOperation.REGISTER,
        {
            "source": source,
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
    assert subscription.action is None
    assert isinstance(subscription.source, TimerEverySource)
    assert subscription.source.seconds == 86400
    messages = [
        await context.held.message(context.context_id, message_id)
        for message_id in context.receipts[-1].message_ids
    ]
    (registered,) = [
        message
        for message in messages
        if message.meta.name == EVENT_SUBSCRIPTION_REGISTERED
    ]
    assert isinstance(registered.data, EventSubscriptionRegistered)
    assert registered.data.subscription.name == "Morning export"
    assert registered.data.subscription.action is None
    scheduled = await context.read(
        lambda rows: rows.get(
            SCHEDULE,
            str(derive_event_schedule_id(subscription.subscription_id, FireOrdinal(1))),
        )
    )
    assert "name" not in scheduled.model_dump()
    assert scheduled.due_at == first_event_timer_due(
        subscription.source, command.data.occurred_at
    )
    assert isinstance(scheduled.target, EventTimerTarget)
    assert scheduled.target.subscription_id == subscription.subscription_id
    listed = await event(family, EventOperation.LIST, {})
    assert isinstance(listed, list)
    row = listed[0]
    assert isinstance(row, dict)
    assert row["name"] == "Morning export"
    assert row["action"] is None
    assert row["source"]["seconds"] == 86400
    before = len(context.commands)
    for refused in (" ", "two\nlines", "x" * 81, 1, True, ["Morning"]):
        with pytest.raises(ValueError):
            await event(
                family,
                EventOperation.REGISTER,
                {
                    "source": source,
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


class _UnwatchedContexts:
    """Timer lifecycle does not acquire a file source."""


def unused_file_sources(root: Path):
    return file_watch_authority(_UnwatchedContexts(), root)


def unused_webhooks(context):
    ports = UnusedWebhookPorts()

    def instance_state():
        raise AssertionError("ordinary events do not read Instance state")

    return RunWebhookOperations(
        context,
        instance_state=instance_state,
        plugin_agent=ports,
        secrets=ports,
        public_base_url="https://example.test",
        endpoint_limit=4,
        deliveries_per_minute=30,
    )


@pytest.mark.anyio
async def test_terminal_cancel_commits_nothing(tmp_path):
    context = await fixture(tmp_path)
    item = str(await created_item(context))
    await work(context, WorkOperation.COMPLETE, {"work_item_id": item})
    before = len(context.commands)
    result = await work(context, WorkOperation.CANCEL, {"work_item_id": item})
    assert result["phase"] == "completed"
    assert len(context.commands) == before


@pytest.mark.anyio
async def test_work_revision_may_drop_a_path_and_foreign_mutation_is_refused(tmp_path):
    context = await fixture(tmp_path / "own")
    item = str(
        await created_item(
            context, goal="write report.csv", done_when=("write report.csv",)
        )
    )
    await work(
        context,
        WorkOperation.UPDATE,
        {"work_item_id": item, "done_when": ["write report"]},
    )
    assert context.commands[-1].data.done_when == ("write report",)
    before = len(context.commands)
    with pytest.raises(PermissionError):
        await work(
            context,
            WorkOperation.COMPLETE,
            {"work_item_id": item, "context_id": "other-context"},
        )
    assert len(context.commands) == before
    other = await fixture(tmp_path / "other")
    with pytest.raises(KeyError):
        await work(other, WorkOperation.COMPLETE, {"work_item_id": item})
    assert other.commands == []


@pytest.mark.anyio
async def test_event_cancel_is_context_owned_and_preserves_runtime_origin(
    tmp_path: Path,
):
    context = await fixture(tmp_path)
    family = events_of(context, tmp_path)
    await event(
        family,
        EventOperation.REGISTER,
        {
            "source": {
                "kind": "timer",
                "schedule": "every",
                "seconds": 10,
                "max_fires": 3,
            }
        },
    )
    record = context.read_at_once(lambda rows: rows.all(SUBSCRIPTION))[0]
    subscription_id = str(record.subscription.subscription_id)

    async def declared(**update):
        changed = record.model_copy(
            update={"subscription": record.subscription.model_copy(update=update)}
        )
        await context.held.store.step(lambda tx: tx.put(changed))

    listed = await event(family, EventOperation.LIST, {})
    assert listed[0]["subscription_id"] == subscription_id
    await event(family, EventOperation.CANCEL, {"subscription_id": subscription_id})
    assert context.commands[-1].data.subscription_id == subscription_id
    before = len(context.commands)
    await declared(origin=EventSubscriptionOrigin.RUNTIME)
    with pytest.raises(RuntimeSubscriptionNotCancellable):
        await event(family, EventOperation.CANCEL, {"subscription_id": subscription_id})
    await declared(owner_context_id=ContextId("foreign"))
    with pytest.raises(EventSubscriptionNotOwned):
        await event(family, EventOperation.CANCEL, {"subscription_id": subscription_id})
    assert len(context.commands) == before


@dataclass
class WebhookPorts:
    instance: InstanceRows = field(
        default_factory=lambda: instance_rows(settings=InstanceSettingsState())
    )
    commands: list[Command] = field(default_factory=list)
    values: dict[str, str] = field(default_factory=dict)
    bound: tuple[PreparedSecretBinding, ...] = ()
    finalized: tuple[PreparedSecretBinding, ...] = ()
    removed: list[str] = field(default_factory=list)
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


def webhook_family(context, ports):
    ports.owner = context.context_id
    return RunWebhookOperations(
        context,
        instance_state=ports.snapshot,
        plugin_agent=ports,
        secrets=ports,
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
async def test_webhook_preflight_and_commit_use_real_instance_command_and_context_credential(
    tmp_path,
):
    context = await fixture(tmp_path)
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
async def test_webhook_commit_rechecks_the_exact_supplied_reference(tmp_path):
    context = await fixture(tmp_path)
    ports = WebhookPorts(values={"admitted": "strong-test-credential"})
    webhooks = webhook_family(context, ports)
    execution = webhook_execution(ports)
    prepared = await webhooks.prepare_registration(
        WebhookRegisterRequest(name="notify", secret=OpaqueSecretRef(name="admitted")),
        execution,
        webhook_context_write(context),
    )
    ports.bindings["admitted"] = ports.binding_metadata("admitted").model_copy(
        update={"binding_identity": SecretBindingId("replacement-webhook-binding")}
    )
    with pytest.raises(PermissionError):
        await prepared.invoke(execution)
    assert ports.commands == []


@pytest.mark.anyio
@pytest.mark.parametrize("secret", [None, "changeme"])
async def test_webhook_supplied_credential_must_resolve_and_be_strong(secret, tmp_path):
    context = await fixture(tmp_path)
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


@pytest.mark.anyio
async def test_work_create_returns_the_committed_native_projection_and_it_is_read_later(
    tmp_path,
):
    context = await fixture(tmp_path)
    created = await work(
        context,
        WorkOperation.CREATE,
        {
            "goal": "Create a report",
            "initial_refs": [],
            "done_when": ["report is saved"],
        },
    )
    item = await context.read(lambda rows: rows.get(WORK_ITEM, created["work_item_id"]))
    assert item.context_id == context.context_id
    assert created["done_when"] == ["report is saved"]
    context.operation_id = OperationId("later-call")
    listed = await work(context, WorkOperation.LIST, {"include_terminal": True})
    assert listed["items"][-1] == created


@dataclass
class WebhookNativeContext:
    runtime: _Runtime
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("webhook-adapter")
    )
    user_timezone: str = "UTC"
    # A Step's call: no code, so no claim and no source it names.
    code_claim_id: MessageId | None = None
    source_versions: tuple[SourceRead, ...] = ()

    @property
    def context_id(self):
        return ContextId("leaf")

    @property
    def state(self):
        return self.runtime.contexts.now_at_once(self.context_id)

    @property
    def commands(self):
        return self.runtime.commands

    async def read(self, question):
        return await self.runtime.contexts.read(self.context_id, question)

    def read_at_once(self, question):
        return self.runtime.contexts.at(self.context_id).ask(question)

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
async def test_webhook_secret_finish_without_a_context_commit_keeps_the_prepared_value(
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
    await adapter.finish(prepared)
    address = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id=str(context.context_id),
        name=prepared[0].name,
    )
    assert backend.resolve(address, prepared[0].revision)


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


_FOREIGN_OWNER = ContextId("context-someone-else")


def _instance_with_endpoints(*configs: WebhookEndpointConfig) -> InstanceRows:
    return after_commands(
        instance_rows(settings=InstanceSettingsState()),
        *(
            RegisterWebhookEndpoint(
                config=config,
                message_id=MessageId(f"endpoint-registered-{index}"),
                occurred_at=OccurredAt(1),
            )
            for index, config in enumerate(configs)
        ),
    )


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
async def test_webhook_registration_refusals_commit_nothing(tmp_path):
    context = await fixture(tmp_path)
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
async def test_webhook_list_and_remove_reach_only_this_contexts_endpoints(tmp_path):
    context = await fixture(tmp_path)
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


@pytest.mark.anyio
async def test_a_webhook_subscription_needs_an_endpoint_this_context_may_use(tmp_path):
    context = await fixture(tmp_path)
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

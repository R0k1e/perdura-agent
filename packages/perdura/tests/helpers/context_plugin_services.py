"""Context Plugin application contracts over canonical commands and secret backend."""

from hashlib import sha256
from unittest.mock import MagicMock

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import Message
from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import (
    PluginConfigCredential,
    PluginConfigInheritanceUnit,
    PluginConfigNormalization,
    PluginConfigOperatorOwnedField,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
)

from helpers.config_service import build_test_config_service
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from helpers.work_rows import queued_inference

_COMMANDS = context_commands(
    skill_is_effective=lambda *_: False, bytes_match=lambda *_: False
)


class _Provider(PluginConfigProvider):
    def inheritance_units(self):
        return (PluginConfigInheritanceUnit(field_name="entries", identity_key="name"),)

    def operator_owned_fields(self):
        return (PluginConfigOperatorOwnedField(field_name="launch"),)

    def normalize(self, *, manifest, values):
        payload: JsonObject = {
            key: value for key, value in values.items() if key != "token"
        }
        token = values.get("token")
        credentials = (
            ()
            if not isinstance(token, str)
            else (PluginConfigCredential(field_name="token", plaintext=token),)
        )
        if token is not None and not isinstance(token, str):
            payload["token"] = token
        return PluginConfigNormalization(payload=payload, credentials=credentials)


class _Now:
    """What each Context declares when a test asks."""

    def __init__(self, contexts: HeldContexts) -> None:
        self._contexts = contexts

    def __getitem__(self, context_id: ContextId) -> ContextNow:
        return self._contexts.now_at_once(context_id)


class _Runtime:
    def __init__(self, registry: PluginRegistry, *, declarations=None):
        self.state = build_empty_instance_state()
        package = registry.list_plugin_packages()[0]
        self.binding = PluginBinding(
            name=package.manifest.name,
            version=package.manifest.version,
            content_digest=package.content_digest,
            binding_message_id=MessageId("bound"),
        )
        parent = ContextRecord(
            context_id=ContextId("parent"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Parent",
            instructions="",
            opened_message_id=MessageId("parent-opened"),
            revision=3,
            declarations=declarations
            if declarations is not None
            else ContextDeclarations(
                plugin_bindings=(self.binding,),
                plugin_configurations=(
                    ContextPluginConfiguration(
                        name=self.binding.name,
                        config=ValidatedPluginConfig(
                            content_digest=self.binding.content_digest,
                            values={
                                "entries": [
                                    {
                                        "name": "inherited",
                                        "url": "https://parent.invalid",
                                    }
                                ],
                                "region": "parent-region",
                            },
                        ),
                        configuration_message_id=MessageId("parent-config"),
                    ),
                ),
            ),
        )
        leaf = ContextRecord(
            context_id=ContextId("leaf"),
            parent_context_id=parent.context_id,
            layer=AgentRole.WORKSPACE,
            title="Leaf",
            instructions="",
            opened_message_id=MessageId("leaf-opened"),
        )
        self.contexts = HeldContexts(HeldContext(record) for record in (parent, leaf))
        self.states = _Now(self.contexts)
        self.coordinator = ContextAdmissionCoordinator()
        self.commands: list[Command] = []
        # Contexts whose rows read and whose owner cannot serve.
        self.failed: set[ContextId] = set()
        self.receipts: dict[CommandId, CommandCommitReceipt] = {}
        self.committed_messages = {}
        self.message_owners = {}
        self.queries: ContextRuntimeQueries | None = None

    def rewrite(self, context_id: ContextId, **fields: object) -> None:
        """Another state of the Context itself, written by nobody."""

        self.contexts.at(context_id).write(
            lambda tx: tx.put(tx.context.model_copy(update=fields))
        )

    def admit(self, context_id: ContextId, name: str) -> InferenceAddress:
        """An Inference that runs under what is declared now."""

        lineage = ContextLineage(
            nodes=(
                self.states[ContextId("parent")].record,
                self.states[ContextId("leaf")].record,
            )
        )
        self.contexts.at(context_id).write(
            lambda tx: tx.put(
                queued_inference(
                    name,
                    configuration_ref=keep_configuration(tx, resolve_context(lineage)),
                )
            )
        )
        return InferenceAddress(name)

    def hold(self):
        return self.coordinator.hold()

    def command_time(self):
        return OccurredAt(1)

    def resident_state(self, context_id):
        return self.states[context_id]

    async def snapshot(self, call, context_id):
        if call.principal_id != PrincipalId("operator"):
            raise ContextAccessDenied("A real operator is required")
        return self.states[context_id]

    async def read_command_receipt(self, call, context_id, command_id):
        await self.snapshot(call, context_id)
        return self.receipts.get(command_id)

    async def read(self, call, context_id, question):
        await self.snapshot(call, context_id)
        return await self.contexts.read(context_id, question)

    async def require_owner(self, context_id):
        if context_id in self.failed:
            raise ContextRuntimeUnavailableError(context_id)

    async def require_context_access_held(self, context_id):
        self.coordinator.require_held()
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        await self.queries.require_context_access_held(context_id)

    async def submit(self, call, context_id, command):
        self.coordinator.require_held()
        await self.snapshot(call.call, context_id)
        return await self.commit(context_id, command)

    async def commit(self, context_id, command):
        self.coordinator.require_held()
        definition = _COMMANDS[command.name]
        fingerprint = definition.fingerprint(command)
        prior = self.receipts.get(command.command_id)
        if prior is not None:
            if prior.command_fingerprint != fingerprint:
                raise ValueError("Command identity was reused for a different input")
            return prior.receipt
        facts: list[Message] = []

        def write(tx: ContextTransaction) -> None:
            definition.write(tx, command.data)
            facts.extend(tx.facts)

        self.contexts.at(context_id).write(write)
        for fact in facts:
            self.message_owners[fact.meta.id] = context_id
            self.committed_messages[fact.meta.id] = (
                LogPosition(len(self.committed_messages) + 1),
                1,
                fact,
            )
        self.commands.append(command)
        receipt = AppendReceipt(
            first_position=LogPosition(len(self.committed_messages) - len(facts) + 1),
            last_position=LogPosition(len(self.committed_messages)),
            message_ids=tuple(fact.meta.id for fact in facts),
        )
        self.receipts[command.command_id] = CommandCommitReceipt(
            command_fingerprint=fingerprint, receipt=receipt
        )
        return receipt

    async def get_message(self, context_id, message_id):
        positioned = self.committed_messages.get(message_id)
        if positioned is not None and self.message_owners[message_id] != context_id:
            raise ValueError("Message belongs to another Context")
        return positioned

    def instance_resource_service(self):
        raise AssertionError("This Built-in package has no Instance CAS resource")

    async def submit_instance(self, command):
        raise AssertionError("Context edits must not write Instance settings")

    async def configuration_for(self, state, run_id=None):
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        return await self.queries.configuration_for(state, run_id)

    async def read_configuration(self, state, run_id=None):
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        return await self.queries.read_configuration(state, run_id)

    async def read_configuration_held(self, state, run_id=None):
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        return await self.queries.read_configuration_held(state, run_id)

    async def configuration_for_held(self, state, run_id=None):
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        return await self.queries.configuration_for_held(state, run_id)

    async def lineage_for_held(self, state):
        if self.queries is None:
            raise AssertionError("Queries were not composed")
        return await self.queries.lineage_for_held(state)


class _Materializer:
    def __init__(self, registry, *, providers=None):
        self.registry = registry
        self.providers = providers
        self.prepared: list[ResolvedContext] = []
        dispatcher = VFSDispatcher()
        self.view = ContextPluginRuntimeView(
            registry,
            RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher,
            (),
        )

    async def ensure(self, configuration):
        self.prepared.append(configuration)
        for selected in configuration.plugins:
            if selected.binding is not None:
                owner = PluginInstanceKey(
                    owner_kind=OwnerScopeKind.CONTEXT,
                    owner_id=selected.origin.context_id,
                    name=selected.name,
                    plugin_version=selected.binding.version,
                ).registry_key
                if not self.registry.has_owner(owner):
                    provider = (
                        _Provider()
                        if self.providers is None
                        else self.providers.get(selected.name)
                    )
                    if provider is not None:
                        self.registry.register_plugin_config_provider(
                            provider, owner=owner, plugin_name=selected.name
                        )
                    self.registry.mark_owner_loaded(owner)

    def runtime_for(self, configuration):
        return self.view

    def materialized_runtime(self, configuration):
        return self.view


def _call(key="request"):
    return MutationCallContext(
        call=BoundaryCallContext(
            principal_id=PrincipalId("operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            request_id=RequestId("request"),
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(key),
    )


class _Agent:
    def __init__(self, runtime: _Runtime) -> None:
        self.runtime = runtime

    async def snapshot(self, caller):
        self.runtime.coordinator.require_held()
        if caller != ContextCaller(
            context_id=ContextId("leaf"),
            run_id=None,
            operation_id=OperationId("configure"),
        ):
            raise PermissionError("The admitted fixture caller is required")
        return self.runtime.states[caller.context_id]

    async def target(self, caller, context_id, access):
        source = await self.snapshot(caller)
        if context_id != source.record.context_id:
            raise PermissionError("This fixture grants only its own Context")
        return source

    async def submit_target(self, caller, context_id, command):
        await self.target(caller, context_id, FileAccess.READ_WRITE)
        return await self.runtime.commit(context_id, command)

    async def read_target_command_receipt(self, caller, context_id, command_id):
        await self.target(caller, context_id, FileAccess.READ_WRITE)
        return self.runtime.receipts.get(command_id)


def _harness(tmp_path, *, agent: bool = False):
    registry = PluginRegistry()
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "sample",
            "version": "1.0.0",
            "description": "Sample",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": {
                        "optional": [
                            {"name": name}
                            for name in ("entries", "region", "token", "launch")
                        ]
                    },
                }
            },
        }
    )
    content = b"unit-package"
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=content,
            content_digest=sha256(content).hexdigest(),
            provided_surfaces=frozenset(),
        )
    )
    runtime = _Runtime(registry)
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    config = build_test_config_service(
        tmp_path, secret_backend=backend, instance_state=lambda: runtime.state
    )
    settings = SettingsUseCases(backend, config)
    plugins = PluginUseCases(
        registry,
        config,
        settings,
        MagicMock(spec=SetupDashboardPort),
        MagicMock(spec=PluginRuntimeLifecycle),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=run_sandbox_checks,
        ),
        MagicMock(spec=PluginAssetGrantAuthority),
        lambda manifest, available: (),
    )
    materializer = _Materializer(registry)
    queries = ContextRuntimeQueries(
        runtime.contexts,
        coordinator=runtime.coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    runtime.queries = queries
    agent_access = _Agent(runtime) if agent else MagicMock()
    service = ContextPluginUseCases(
        runtime,
        configurations=queries,
        plugins=plugins,
        settings=settings,
        config=config,
        secret_backend=backend,
        agent_access=agent_access,
    )
    return service, runtime, backend, materializer

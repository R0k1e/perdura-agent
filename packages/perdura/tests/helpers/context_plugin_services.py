"""Context Plugin application contracts over canonical commands and secret backend."""

from hashlib import sha256
from unittest.mock import MagicMock

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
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
from perdura.app.context_actor_access import ContextAccessDenied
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
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
)

from helpers.config_service import build_test_config_service
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.context_execution import bind_responsible, read_responsible
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests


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
        self.states = {
            record.context_id: bind_responsible(
                ContextState(
                    record=record,
                    definition_pins=tuple(
                        ContextDefinitionPin.from_binding(binding)
                        for binding in parent.declarations.plugin_bindings
                    ),
                )
            )
            for record in (parent, leaf)
        }
        self.coordinator = ContextAdmissionCoordinator()
        self.commands: list[Command] = []
        self.receipts: dict[CommandId, CommandCommitReceipt] = {}
        self.committed_messages = {}
        self.message_owners = {}
        self.definitions = {
            str(item.name): item
            for item in context_commands(
                ExecutionConfig(runtime_operation_timeout_seconds=5)
            )
        }
        self.command_registry = CommandDefinitionRegistry()
        for definition in self.definitions.values():
            self.command_registry.register(definition)
        self.command_registry.close()
        self.messages = {item.name: item for item in context_message_definitions()}
        self.queries: ContextRuntimeQueries | None = None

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
        definition = self.definitions[str(command.name)]
        fingerprint = self.command_registry.fingerprint(command)
        prior = self.receipts.get(command.command_id)
        if prior is not None:
            if prior.command_fingerprint != fingerprint:
                raise ValueError("Command identity was reused for a different input")
            return prior.receipt
        state = self.states[context_id]
        if not definition.authorizer(command.data, state):
            raise PermissionError("Command source refused")
        facts = definition.decision(command.data, state)
        updated = state
        for fact in facts:
            updated = self.messages[fact.meta.name].reducer(updated, fact)
            self.message_owners[fact.meta.id] = context_id
            self.committed_messages[fact.meta.id] = (
                LogPosition(len(self.committed_messages) + 1),
                1,
                fact,
            )
        if not isinstance(updated, ContextState):
            raise TypeError("Context reducer returned another state")
        self.states[context_id] = updated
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


class _Snapshots:
    def __init__(self, runtime: _Runtime):
        self.runtime = runtime

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        return self.runtime.states[context_id]

    def resident_state(self, context_id):
        return self.runtime.states[context_id]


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
            run_id=RunId("agent"),
            operation_id=OperationId("configure"),
        ):
            raise PermissionError("The admitted fixture caller is required")
        state = self.runtime.states[caller.context_id]
        run_by_id(state, caller.run_id)
        return state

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
            validate_declarations=validate_plugin_declaration_shape,
        ),
        MagicMock(spec=PluginAssetGrantAuthority),
        lambda manifest, available: (),
    )
    materializer = _Materializer(registry)
    queries = ContextRuntimeQueries(
        _Snapshots(runtime),
        coordinator=runtime.coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    runtime.queries = queries
    agent_access = MagicMock()
    if agent:
        source = runtime.states[ContextId("leaf")]
        lineage = ContextLineage(
            nodes=(runtime.states[ContextId("parent")].record, source.record)
        )
        runtime.states[source.record.context_id] = admit_run(
            source,
            RunInvocation(
                context_id=source.record.context_id,
                run_id=RunId("agent"),
                operation_id=OperationId("agent-admission"),
            ),
            lineage,
            configuration=resolve_context(lineage),
            responsible=read_responsible(source),
            system_recovery_ceiling=3,
        )
        agent_access = _Agent(runtime)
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

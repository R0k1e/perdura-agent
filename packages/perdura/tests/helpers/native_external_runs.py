"""Actual operator Context creation owners without starting a model or a Host."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.context import PluginShellRuntime
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_lifecycle import router
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.file_use_cases import FileUseCases
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.manager import PluginPackage
from perdura.infra.plugin.message_definition_package import (
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
    load_builtin_plugin_message_artifacts,
)
from perdura.infra.runtime.context_artifacts import NativeContextArtifactsFactory
from perdura.infra.runtime.context_delivery_targets import ContextDeliveryTargets
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.infra.runtime.context_external_creation import LocalExternalContextCreation
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileStore
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.creation import ACTIVATE_CONTEXT_CREATION
from perdura.kernel.context.definitions import (
    select_context_resources,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_definitions import PROVISION_CONTEXT
from perdura.kernel.instance.definition_state import select_resources
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.definitions import ResourceCommandDependencies
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OccurredAt, OperationId
from returns.result import Success
from starlette.middleware.base import BaseHTTPMiddleware

from helpers.actor_deadline import ACTOR_TEST_TIMEOUT_SECONDS
from helpers.builtin_plugins import (
    builtin_plugin_package_snapshot,
    register_builtin_plugin,
)
from helpers.config_service import build_test_config_service
from helpers.context_definitions import fixture_delivery_policy
from helpers.context_execution import responsible_descriptor
from helpers.external_context_bootstrap import _refuse_egress, _RejectAgent
from helpers.historical_step_commands import historical_step_writes
from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from helpers.workspace_folders import workspace_folder_policy


class _NoInstancePublications:
    async def load(self, message, state):
        raise AssertionError(
            "Catalog admission does not bind Instance package definitions"
        )


class _Observer:
    def publish(self, through_position):
        return Success(None)


class _InterruptBeforeActivation(ContextCommandAdmission):
    async def submit_held(self, context_id, command, *, deadline):
        if command.name == ACTIVATE_CONTEXT_CREATION and not self.interrupted:
            self.interrupted = True
            raise ContextRuntimeUnavailableError(context_id)
        return await super().submit_held(context_id, command, deadline=deadline)


class _ActorResources:
    def __init__(self, actor):
        self.actor = actor

    def snapshot(self):
        return self.actor.state.resources

    def writable(self):
        return True

    async def submit(self, command):
        return await self.actor.ref.ask(command, deadline=create_local_deadline(5))


class _CatalogActorControl:
    def __init__(self, actor, store, log: SQLiteMessageLog):
        self.actor = actor
        self.log = log
        self.resources = ResourceApplicationService(
            scope=ResourceScope.INSTANCE, store=store, access=_ActorResources(actor)
        )

    @property
    def state(self):
        return self.actor.state

    @property
    def control_plane_fault(self):
        return self.actor.fault_cause

    def command_time(self):
        return OccurredAt(3)

    async def read_instance_command_receipt(self, command_id):
        return await self.log.read_command_receipt(command_id)

    async def submit_instance(self, command):
        return await self.actor.ref.ask(command, deadline=create_local_deadline(5))

    def instance_resource_service(self):
        return self.resources


class _OperatorMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, capabilities):
        super().__init__(app)
        self.capabilities = capabilities

    async def dispatch(self, request, call_next):
        request.state.principal_id = "operator"
        request.state.capabilities = self.capabilities
        return await call_next(request)


@dataclass(frozen=True)
class ExternalRunServices:
    context_creation: LocalExternalContextCreation
    contexts: ContextUseCases


@dataclass(frozen=True)
class NativeExternalRuns:
    builtin_plugin_sources: tuple[str, ...]
    client: AsyncClient
    services: ExternalRunServices
    instance: _CatalogActorControl
    contexts: ContextSupervisor
    provisioning: ContextProvisioningService
    commands: ContextCommandAdmission
    configurations: ContextRuntimeQueries
    bootstrap: ExternalContextBootstrap
    coordinator: ContextAdmissionCoordinator
    reads: LocalOperatorContextReads
    settings: SettingsUseCases
    secret_backend: SecretOperationBackend
    conversation: ContextConversationDispatcher


def _core_bindings(packages: tuple[PluginPackage, ...]) -> tuple[PluginBinding, ...]:
    """The bindings a Host seeds Personal with, under its provisioning Message."""

    message_id = derive_message_id(
        derive_ingress_command_id(IdempotencyKey("create-personal"), PROVISION_CONTEXT),
        0,
    )
    return tuple(
        PluginBinding(
            name=name,
            version=version,
            content_digest=digest,
            binding_message_id=message_id,
        )
        for name, version, digest in sorted(builtin_plugin_package_identities(packages))
    )


def _verify_context_resource(root, record, state):
    if not isinstance(state, ContextState):
        raise ValueError("Context resource integrity requires Context state")
    return ContentAddressedResourceStore(
        context_resources_root(root, state.record.context_id)
    ).verify(record)


@asynccontextmanager
async def native_external_runs(
    root: Path,
    *,
    recover=False,
    interrupt_before_activation=False,
    delivery_policies=fixture_delivery_policy,
    execution_config: ExecutionConfig | None = None,
    capabilities=(),
    builtin_plugins: tuple[str, ...] = (),
):
    selected = {
        str(package.manifest.name): package
        for package in (builtin_plugin_package_snapshot() if builtin_plugins else ())
        if str(package.manifest.name) in builtin_plugins
    }
    missing = set(builtin_plugins) - selected.keys()
    if missing:
        raise LookupError(f"Canonical builtin fixture packages are absent: {missing}")
    # A core plugin is Host code: the registry holds it and Personal is seeded
    # with its binding. The others are admitted as packages with the Context.
    core = tuple(package for name, package in selected.items() if name in CORE_PLUGINS)
    builtin_plugin_sources = tuple(
        str(selected[name].root) for name in builtin_plugins if name not in CORE_PLUGINS
    )
    registry = PluginRegistry(withdrawn_tool_modules=frozenset())
    for package in core:
        register_builtin_plugin(
            PluginContext(
                plugin_name="builtin",
                egress=_refuse_egress,
                registry=registry,
                driver_registry=RuntimeDriverRegistry(
                    VFSDispatcher(), browser_driver=None
                ),
            ),
            str(package.manifest.name),
        )
    core_artifacts = load_builtin_plugin_message_artifacts(
        core, scope=MessageScope.CONTEXT
    )
    store = ContentAddressedResourceStore(instance_resources_root(root))
    definitions, installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    log = await SQLiteMessageLog.open(
        root / "instance.db",
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    initial = (
        (await recover_instance_state(log, host_defaults=TEST_HOST_DEFAULTS)).state
        if recover
        else build_empty_instance_state()
    )
    diagnostics = RuntimeDiagnosticFileStore(
        root / "diagnostics.jsonl", retention_max_records=100
    )
    try:
        async with InstanceActor.running(
            message_log=log,
            commands=build_instance_command_definitions(
                message_definitions=definitions,
                resource_integrity_validator=lambda record, state: store.verify(record),
            ),
            message_definitions=definitions,
            publication_loader=_NoInstancePublications(),
            publication_installer=installer,
            initial_state=initial,
            observer=_Observer(),
            mailbox_capacity=4,
        ) as actor:
            control = _CatalogActorControl(actor, store, log)
            backend = SecretOperationBackend(
                root / "secret-operations.json",
                LocalSecretBackend(root / "secrets.json"),
            )
            config = build_test_config_service(
                root,
                instance_dir=root,
                secret_backend=backend,
                instance_state=lambda: actor.state,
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
                    validate_declarations=plugin_package_root_store_for_tests().declarations.validate_declarations,
                ),
                MagicMock(spec=PluginAssetGrantAuthority),
                lambda manifest, available: (),
            )
            dispatcher = VFSDispatcher()
            factory = PluginContextFactory(
                plugin_registry=registry,
                driver_registry=RuntimeDriverRegistry(dispatcher, browser_driver=None),
                secret_service=config,
                shell_runtime=MagicMock(spec=PluginShellRuntime),
                egress=_refuse_egress,
            )
            async with ContextPluginRuntime(
                package_roots=plugin_package_root_store_for_tests(),
                registry=registry,
                context_factory=factory,
                dispatcher_factory=VFSDispatcher,
                cleanup_timeout_seconds=5,
                resolve_package=partial(plugins.exact_pinned_package, control),
                secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
                    configuration,
                    backend,
                    SameRunSecretWrites(
                        lambda owner: contexts.resident_state(owner), backend
                    ),
                ),
            ) as packages:
                resolved_execution_config = (
                    execution_config
                    if execution_config is not None
                    else ExecutionConfig(runtime_operation_timeout_seconds=5)
                )
                artifacts = NativeContextArtifactsFactory(
                    message_declarations=StoredPluginMessageDeclarationReader(
                        plugin_package_root_store_for_tests()
                    ),
                    instance_state=lambda: actor.state,
                    instance_package_reader=ResourcePluginPackageReader(
                        state_selector=select_resources,
                        store=store,
                        scope=ResourceScope.INSTANCE,
                    ),
                    builtin_package_identities=builtin_plugin_package_identities(core),
                    builtin_definitions=core_artifacts.definitions,
                    builtin_presentations=core_artifacts.presentations,
                    resource_dependencies=ResourceCommandDependencies(
                        state_selector=select_context_resources,
                        integrity_validator=partial(_verify_context_resource, root),
                    ),
                    execution_config=resolved_execution_config,
                    skill_is_effective=lambda configuration, plugin, name: any(
                        item.plugin_name == plugin and item.declaration.name == name
                        for item in plugins.effective_skills(
                            control, configuration=configuration
                        )
                    ),
                    delivery_policies=delivery_policies,
                )
                async with ContextSupervisor(
                    diagnostics=diagnostics,
                    activity=LogAdvanceHub(
                        location="External Run integration activity"
                    ),
                    instance_root=root,
                    directory=lambda: actor.state.contexts,
                    artifacts=artifacts,
                    clock=lambda: OccurredAt(2),
                    mailbox_capacity=4,
                    command_timeout_seconds=ACTOR_TEST_TIMEOUT_SECONDS,
                    shutdown_timeout_seconds=5,
                ).running() as contexts:
                    coordinator = ContextAdmissionCoordinator()
                    configurations = ContextRuntimeQueries(
                        contexts,
                        coordinator=coordinator,
                        defaults=ExecutionSettings(),
                        materializer=packages,
                    )
                    reads = LocalOperatorContextReads(
                        instance=control,
                        contexts=contexts,
                        configurations=configurations,
                        bindings=registry,
                    )
                    transports = ContextTransportPreparation(
                        instance_state=lambda: actor.state,
                        instance_policies=registry.resolve_delivery_policy,
                        targets=ContextDeliveryTargets(contexts),
                        configurations=configurations,
                        coordinator=coordinator,
                    )
                    command_type = (
                        _InterruptBeforeActivation
                        if interrupt_before_activation
                        else ContextCommandAdmission
                    )
                    commands = command_type(
                        actors=contexts, coordinator=coordinator, transports=transports
                    )
                    if isinstance(commands, _InterruptBeforeActivation):
                        commands.interrupted = False
                    resources = ContextResourceServices(
                        root, contexts, lambda: create_local_deadline(5)
                    )
                    file_runtime = LocalContextFileRuntime(
                        instance=control,
                        contexts=contexts,
                        reads=reads,
                        configurations=configurations,
                        coordinator=coordinator,
                        commands=commands,
                        resources=resources,
                        deadline=lambda: create_local_deadline(5),
                    )
                    files = FileUseCases(
                        runtime=file_runtime,
                        clock=control.command_time,
                        backend_files=LocalBackendFileAccess(instance_dir=root),
                    )
                    context_plugins = ContextPluginUseCases(
                        file_runtime,
                        configurations=configurations,
                        plugins=plugins,
                        settings=settings,
                        config=config,
                        secret_backend=backend,
                        agent_access=_RejectAgent(),
                    )
                    bootstrap = ExternalContextBootstrap(
                        runtime=file_runtime,
                        queries=configurations,
                        contexts=contexts,
                        plugins=plugins,
                        context_plugins=context_plugins,
                        files=files,
                    )

                    async def authorize(parent):
                        if parent is not None:
                            await configurations.require_context_access_held(parent)

                    provisioning = ContextProvisioningService(
                        LocalContextProvisioning(
                            instance=control,
                            contexts=contexts,
                            authorize=authorize,
                            clock=control.command_time,
                        ),
                        coordinator=coordinator,
                    )
                    if actor.state.contexts.personal_context_id is None:
                        await provisioning.create(
                            ContextProvisioningIntent(
                                context_id=ContextId("personal"),
                                parent_context_id=None,
                                layer=AgentRole.PERSONAL,
                                operation_id=OperationId("create-personal"),
                                title="Personal",
                                instructions="Coordinate",
                                parent_endpoint=None,
                                initial_responsible=responsible_descriptor(
                                    ContextId("personal")
                                ),
                                initial_declarations=ContextDeclarations(
                                    plugin_bindings=_core_bindings(core)
                                ),
                            )
                        )
                    creation = LocalExternalContextCreation(
                        secrets=backend,
                        folders=workspace_folder_policy(root),
                        directory=lambda: actor.state.contexts,
                        contexts=contexts,
                        reads=reads,
                        commands=commands,
                        coordinator=coordinator,
                        configurations=configurations,
                        provisioning=provisioning,
                        bootstrap=bootstrap,
                        instance_root=root,
                        clock=control.command_time,
                        deadline=lambda: create_local_deadline(5),
                    )
                    services = ExternalRunServices(
                        context_creation=creation,
                        contexts=ContextUseCases(
                            ContextDashboardQueries(
                                reads,
                                clock=control.command_time,
                                result_queries=ContextResultQueries(
                                    reads, clock=control.command_time
                                ),
                            ),
                            runtime=file_runtime,
                            provisioning=provisioning,
                            folders=workspace_folder_policy(
                                Path("/nonexistent-perdura-instance")
                            ),
                        ),
                    )
                    conversation = ContextConversationDispatcher(
                        definitions=lambda context_id: contexts.artifacts_for(
                            context_id
                        ).message_definitions,
                        contexts=contexts,
                        commands=commands,
                        configurations=configurations,
                        coordinator=coordinator,
                        deadline=lambda: create_local_deadline(5),
                        execution_config=resolved_execution_config,
                        resources=resources,
                        reopening=InboundWorkspaces(
                            coordinator=coordinator,
                            contexts=contexts,
                            commands=commands,
                            lineage_for_held=configurations.lineage_for_held,
                            directory=lambda: actor.state.contexts,
                            clock=control.command_time,
                            deadline=lambda: create_local_deadline(5),
                        ),
                    )
                    if recover:
                        await creation.reconcile()
                    http = FastAPI()
                    http.include_router(router)
                    http.add_middleware(_OperatorMiddleware, capabilities=capabilities)
                    http.dependency_overrides[get_application_services] = (
                        lambda: services
                    )
                    async with AsyncClient(
                        transport=ASGITransport(app=http),
                        base_url="http://backend",
                        headers={"X-Request-ID": "native-request"},
                    ) as client:
                        yield NativeExternalRuns(
                            builtin_plugin_sources,
                            client,
                            services,
                            control,
                            contexts,
                            provisioning,
                            commands,
                            configurations,
                            bootstrap,
                            coordinator,
                            reads,
                            settings,
                            backend,
                            conversation,
                        )
    finally:
        diagnostics.close()


@asynccontextmanager
async def historical_external_runs(root: Path, **kwargs):
    """Open a writer for old seed facts; reopen its store with normal definitions."""
    with historical_step_writes():
        async with native_external_runs(root, **kwargs) as opened:
            yield opened

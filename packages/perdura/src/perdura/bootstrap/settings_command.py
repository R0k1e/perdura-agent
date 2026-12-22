"""The settings-command composition: one Instance settings Command, no resident runtime.

It never spawns a process, starts the ZMQ hub, probes the OS sandbox,
or opens Task execution.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import (
    ExitStack,
    asynccontextmanager,
)
from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

from anyio import to_thread
from perdura.abi.execution.process_environment import (
    capture_host_execution_snapshot,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.app.application_services import (
    SettingsCommandServices,
)
from perdura.app.config.derive import project_inference_config
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.provider_app_registry import ProviderAppConfigRegistry
from perdura.app.config.service import ConfigService
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
)
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import (
    PluginRegistry,
)
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.provider_configuration_service import ProviderConfigurationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.config.bootstrap_reader import (
    project_runtime_host_config,
    resolve_final_bootstrap_config,
)
from perdura.infra.config.paths import (
    build_instance_paths,
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.config.store import ConfigStore
from perdura.infra.config.task_egress_proxy import resolve_task_egress_proxy
from perdura.infra.persistence.context.layout import CONTEXT_RUNTIME_CACHE_AREA
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_resources_root,
)
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.security.secrets.factory import (
    build_secret_backend,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
)
from perdura.infra.plugin.external_catalog.catalog import SignedExternalPluginCatalog
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
    open_github_marketplace_source,
)
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.install import (
    PluginContextFactory,
)
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.plugin.runtime_artifacts import (
    PinnedPluginRuntimeLifecycle,
    instance_resource_state,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.process.host_cli import HostCliExecutor
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import BrokerSpawnedProcess
from perdura.infra.process.protocol import (
    BrokerProcessId,
    ManagedProcessKind,
    ProcessStreamMode,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
    prepare_builtin_plugin_declarations,
    shipped_builtin_plugin_packages,
)
from perdura.infra.runtime.builtin_plugin_registry import (
    BUILTIN_PROVIDER_PLUGIN_NAMES,
    build_builtin_plugin_registry,
    open_builtin_provider_packages,
)
from perdura.infra.runtime.config.model_price import read_model_price_off_loop
from perdura.infra.runtime.execution.package_preparation import TaskPackagePreparation
from perdura.infra.runtime.execution.runtime_mode import (
    experimental_code_runtime_enabled,
)
from perdura.infra.runtime.execution.task_environment import (
    production_task_environment_seed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    InstanceRuntimeCapabilities,
    _open_validated_instance_lifecycle,
    new_change_setup_phase_command,
)
from perdura.infra.runtime.instance_lock import InstanceLockHolder
from perdura.infra.runtime.process_scratch import ProcessScratch, open_process_scratch
from perdura.infra.runtime.registration import (
    RuntimeDriverRegistry,
    build_vfs_dispatcher,
)
from perdura.infra.runtime.runtime_observer import (
    LogAdvanceObservation,
)
from perdura.infra.runtime.sandbox.network_egress import bind_host_configured_egress
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
)
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    ShellRuntimeServices,
    bind_external_shell_process_port,
    bind_one_shot_shell_process_port,
    bind_persistent_shell_session_port,
)
from perdura.infra.runtime.tree_discard import TreeDiscard
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.infra.setup.service import SetupService
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
    RuntimeDiagnosticSink,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.resource.models import ResourceScope
from perdura.primitive.identities import (
    ContextId,
)
from pydantic import BaseModel


class InstanceStateProvider:
    """Composition-root late binding of the live resident runtime.

    Several owner-scoped consumers — ``ConfigService`` secret reads, the shell
    task-scoped secret resolver, and the sudo approval authority — are wired
    before the instance lifecycle exists yet only run after startup. This
    provider exposes the live instance state, per-Job snapshots, the active Job
    index, and the Job command authority once the lifecycle binds, and raises a
    located error if any of them is used before the runtime is ready.
    """

    def __init__(self) -> None:
        self._runtime: InstanceLifecycle | None = None

    def bind(self, runtime: InstanceLifecycle) -> None:
        self._runtime = runtime

    def _require_runtime(self) -> InstanceLifecycle:
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError(
                "settings_command.InstanceStateProvider: resident runtime access "
                "attempted before the instance lifecycle was bound; "
                "the owner-scoped consumers require a started runtime"
            )
        return runtime

    def __call__(self) -> InstanceState:
        return self._require_runtime().state


class _RefusingProcessBroker:
    """A ``ProcessBrokerPort`` stand-in for composition modes that never run a Task.

    Settings-command composition skips resident-runtime machinery and never
    spawns a Task subprocess. Plugin/shell
    wiring that structurally requires *some* ``ProcessBrokerPort`` gets this
    refusing stand-in instead of paying for ``ProcessBroker.running()``'s
    real OS subprocess and readiness handshake. A call here would mean a
    settings write started doing Task-execution-shaped work, which is a
    composition bug; it fails loudly rather than silently launching a real
    process a settings write was never supposed to need.
    """

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        process_kind: ManagedProcessKind,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: ProcessStreamMode,
        stdout: ProcessStreamMode,
        stderr: ProcessStreamMode,
        new_session: bool,
        inherited_descriptors: tuple[int, ...],
        cwd_descriptor: int | None = None,
    ) -> BrokerSpawnedProcess:
        raise RuntimeError(
            "settings_command._RefusingProcessBroker.spawn: settings-command "
            f"composition mode never spawns a process; refused argv={argv!r}"
        )

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None:
        raise RuntimeError(
            "settings_command._RefusingProcessBroker.signal_nowait: "
            "settings-command composition mode never signals a process; "
            f"refused process_id={process_id!r}"
        )


@asynccontextmanager
async def _open_settings_command_capabilities(
    *,
    runtime: InstanceLifecycle,
    registry: PluginRegistry,
    config: ConfigService,
    bootstrap: FinalBootstrapConfig,
    secret_backend: SecretOperationBackend,
    asset_grants: SignedPluginAssetGrantAuthority,
    plugin_context_factory: PluginContextFactory,
    driver_registry: RuntimeDriverRegistry,
    package_archive: CanonicalPluginArchiveAdapter,
    process_registry: ProcessRegistry,
    runtime_diagnostic_sink: RuntimeDiagnosticSink,
    github_marketplace_source: GithubMarketplaceCatalogSource,
    host_egress: HostConfiguredEgressFactory,
    package_roots: PluginPackageRootStore,
    process_scratch: ProcessScratch,
) -> AsyncIterator[InstanceRuntimeCapabilities]:
    """Build the same capability object graph without resident I/O convergence.

    Settings-command composition skips resident-runtime machinery. Every
    field below is the same production type
    ``_open_instance_runtime_capabilities`` constructs, wired the same way —
    only the awaited convergence (builtin-binding reconcile, gateway
    migration, email/IM connects, ``JobObserverSupervisor`` entry) is
    omitted, because a settings-only Command never reaches code that depends
    on it having run.
    """
    host_cli = plugin_context_factory.shell_runtime.host_cli_executor
    if host_cli is None:
        raise ValueError("Installed catalog requires the configured Host CLI executor")

    settings = SettingsUseCases(secret_backend, config)

    async def unavailable_context_config(
        context_id: ContextId, name: str
    ) -> dict[str, object]:
        raise ContextRuntimeUnavailableError(context_id)

    setup_plugin_configs = SetupPluginConfigs(
        lifecycle=runtime, context_config=unavailable_context_config
    )
    setup = SetupService(
        plugin_registry=registry,
        config_service=config,
        inference_config_reader=lambda: project_inference_config(
            bootstrap=bootstrap,
            settings=runtime.state.settings,
        ),
        session_registry=GatewaySetupSessionRegistry(),
        instance_state=lambda: runtime.state,
        instance_commands=runtime.command_ref,
        settings=settings,
        settings_runtime=runtime,
        plugin_configs=setup_plugin_configs,
        change_setup_phase_command=new_change_setup_phase_command,
        native_code_runtime=experimental_code_runtime_enabled(),
        runtime_operation_timeout_seconds=(
            bootstrap.runtime.step_execution.runtime_operation_timeout_seconds
        ),
    )
    plugin_runtime_lifecycle = PinnedPluginRuntimeLifecycle(
        runtime=runtime,
        instance_resources_root=instance_resources_root(config.instance_dir),
        package_roots=package_roots,
        registry=registry,
        context_factory=plugin_context_factory,
    )
    plugins = PluginUseCases(
        registry,
        config,
        settings,
        setup,
        plugin_runtime_lifecycle,
        package_archive,
        asset_grants,
        EnvironmentPluginDependencyValidator(),
        external_catalog=SignedExternalPluginCatalog(
            CompositeExternalPluginCatalog(
                (
                    InstalledCliCatalogSource(
                        package_archive, process_registry, host_cli=host_cli
                    ),
                    github_marketplace_source,
                )
            ),
            SignedExternalPluginCandidateAuthority.create(),
        ),
    )
    setup_plugin_configs.bind(plugins)
    yield InstanceRuntimeCapabilities(
        setup=setup,
        settings=settings,
        plugins=plugins,
        plugin_runtime_lifecycle=plugin_runtime_lifecycle,
    )


@asynccontextmanager
async def open_settings_command(
    *,
    config: BaseModel | None,
    store_root: Path,
) -> AsyncIterator[SettingsCommandServices]:
    """Open the minimal composition a single Instance settings Command needs.

    Settings-command composition skips resident-runtime machinery. This
    keeps bootstrap config resolution, the exclusive instance lock
    (``hold_validated_instance_store``), current-state load/validation, and
    the normal Command->Message append pipeline
    (``_open_validated_instance_lifecycle`` with
    ``resident_capabilities=False``) — the real consistency guarantees. It
    never spawns ``ProcessBroker``'s OS subprocess, never starts ``ZMQHub``,
    never probes OS sandbox capabilities (``ProcessBoundaryResolver``), never
    loads the full builtin-plugin/driver graph, and never performs Job
    recovery/quarantine, Instance-scope Plugin binding convergence,
    email/IM connection, or resident Job-supervisor startup — all of that
    exists only to make Task execution possible, and a settings write never
    executes a Task.
    """
    paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=store_root)
    bootstrap = resolve_final_bootstrap_config(
        config,
        paths=paths,
        providers=provider_app_config_registry(),
    )
    _otel, security = project_runtime_host_config(bootstrap)
    async with hold_validated_instance_store(
        instance_root=paths.instance_dir,
        holder=InstanceLockHolder(
            pid=os.getpid(),
            started_at=time(),
            runtime_id=f"settings-command-{uuid4().hex}",
        ),
    ) as inspection:
        builtin_sources = await to_thread.run_sync(shipped_builtin_plugin_packages)
        with (
            InstanceCache.open(
                instance_cache_root(paths.instance_dir),
                keep={
                    PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(
                        instance_cache_root(paths.instance_dir)
                    ),
                    PLUGIN_PACKAGES_AREA: (
                        str(package.content_digest)
                        for package in builtin_sources
                        if str(package.manifest.name) in BUILTIN_PROVIDER_PLUGIN_NAMES
                    ),
                    EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,),
                },
            ) as instance_cache,
            ExitStack() as holds,
        ):
            package_roots = PluginPackageRootStore.for_user(instance_cache)
            await to_thread.run_sync(
                partial(
                    prepare_builtin_plugin_declarations,
                    package_roots,
                    builtin_sources,
                    names=BUILTIN_PROVIDER_PLUGIN_NAMES,
                )
            )
            provider_packages = holds.enter_context(
                open_builtin_provider_packages(package_roots, builtin_sources)
            )
            process_scratch = holds.enter_context(open_process_scratch(instance_cache))
            storage = ConfigStore(paths)
            plugin_registry = build_builtin_plugin_registry(provider_packages)
            secret_backend = SecretOperationBackend(
                instance_secrets_operations_path(paths.instance_dir),
                build_secret_backend(
                    bootstrap.runtime.security.secret_backend,
                    instance_secrets_dir(paths.instance_dir),
                ),
            )
            # No `MemoryRuntimes`/`register_host_data_plane_declarations` here:
            # both exist only for a live Job's Data Plane, which this composition
            # mode never opens, and a second `MemoryRuntimes` construction site
            # would violate the single-holder architecture invariant
            # (rule `memory-runtimes-constructed-once`).
            instance_state_provider = InstanceStateProvider()
            config_service = ConfigService(
                bootstrap_config=bootstrap,
                storage=storage,
                secret_backend=secret_backend,
                instance_state=instance_state_provider,
                plugin_registry=plugin_registry,
            )
            dispatcher = build_vfs_dispatcher(bootstrap)
            driver_registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
            process_registry = ProcessRegistry(_RefusingProcessBroker())
            process_home_registry = ProcessHomeRegistry(process_registry)

            settings_host_environment = capture_host_execution_snapshot(os.environ)
            host_egress = bind_host_configured_egress(
                resolve_task_egress_proxy(
                    security.task_egress_proxy,
                    settings_host_environment,
                ).proxy
            )
            host_cli_executor = HostCliExecutor(
                host_environment=settings_host_environment,
                host_execution=security.host_execution,
                process_registry=process_registry,
            )
            environments = TaskEnvironmentRegistry(
                seed=production_task_environment_seed(process_registry),
                runner=process_registry,
                shared_cache=shared_task_environment_cache(paths.instance_dir),
                discard=TreeDiscard(instance_cache, instance_root=paths.instance_dir),
            )
            shell_runtime = ShellRuntimeServices(
                task_environment_registry=environments,
                package_mutation_preparation=TaskPackagePreparation(
                    environments=environments,
                ),
                process_registry=process_registry,
                # A settings Command provisions no sealed runtime and installs nothing.
                sealed_runtime_distributions=frozenset,
                host_cli_executor=host_cli_executor,
                open_shell_session=bind_persistent_shell_session_port(
                    context_runtime_cache=instance_cache.area(
                        CONTEXT_RUNTIME_CACHE_AREA
                    ),
                    process_scratch=process_scratch,
                    host_environment=settings_host_environment,
                    host_execution=security.host_execution,
                    process_home_registry=process_home_registry,
                ),
                open_task_shell_process=bind_one_shot_shell_process_port(
                    context_runtime_cache=instance_cache.area(
                        CONTEXT_RUNTIME_CACHE_AREA
                    ),
                    process_scratch=process_scratch,
                    host_environment=settings_host_environment,
                    host_execution=security.host_execution,
                    process_home_registry=process_home_registry,
                    process_registry=process_registry,
                ),
                open_external_shell_process=bind_external_shell_process_port(
                    host_environment=settings_host_environment,
                    host_execution=security.host_execution,
                    process_registry=process_registry,
                ),
            )
            plugin_context_factory = PluginContextFactory(
                plugin_registry=plugin_registry,
                driver_registry=driver_registry,
                secret_service=config_service,
                shell_runtime=shell_runtime,
                egress=host_egress,
            )
            asset_grants = SignedPluginAssetGrantAuthority.create()
            package_archive = CanonicalPluginArchiveAdapter(
                process_scratch,
                validate_declarations=package_roots.declarations.validate_declarations,
            )
            # Unbound: this composition mode never opens a runtime_diagnostic_store
            # (see the module docstring above), so a published diagnostic buffers
            # harmlessly for the life of the settings Command and is discarded --
            # the same fate every other observer this mode wires already has.
            runtime_diagnostic_sink = BindableRuntimeDiagnosticSink()
            builtin_package_identities = builtin_plugin_package_identities(
                builtin_sources
            )
            async with _open_validated_instance_lifecycle(
                instance_root=paths.instance_dir,
                inspection=inspection,
                instance_publication_loader=(
                    PinnedPluginMessageDefinitionPublicationLoader(
                        ResourcePluginPackageReader(
                            state_selector=instance_resource_state,
                            store=ContentAddressedResourceStore(
                                instance_resources_root(paths.instance_dir)
                            ),
                            scope=ResourceScope.INSTANCE,
                        ),
                        builtin_package_identities,
                        declarations=StoredPluginMessageDeclarationReader(
                            package_roots
                        ),
                    )
                ),
                observer=LogAdvanceObservation(),
                mailbox_capacity=bootstrap.runtime.mailbox_queue_maxsize,
                runtime_operation_timeout_seconds=bootstrap.runtime.step_execution.runtime_operation_timeout_seconds,
                sandbox=bootstrap.runtime.security.sandbox,
                approval=bootstrap.runtime.security.approval,
                network=bootstrap.runtime.security.network,
                capability_factory=(
                    lambda runtime: _open_settings_command_capabilities(
                        runtime=runtime,
                        registry=plugin_registry,
                        config=config_service,
                        bootstrap=bootstrap,
                        secret_backend=secret_backend,
                        asset_grants=asset_grants,
                        plugin_context_factory=plugin_context_factory,
                        driver_registry=driver_registry,
                        package_archive=package_archive,
                        process_registry=process_registry,
                        runtime_diagnostic_sink=runtime_diagnostic_sink,
                        github_marketplace_source=open_github_marketplace_source(
                            package_archive,
                            extract_root=process_scratch.directory(
                                "github-marketplace-"
                            ),
                            manifest_cache_area=instance_cache.area(
                                EXTERNAL_CATALOG_AREA
                            ),
                            storage_guard=runtime.root_lease.require,
                        ),
                        host_egress=host_egress,
                        package_roots=package_roots,
                        process_scratch=process_scratch,
                    )
                ),
            ) as opened:
                lifecycle = opened.lifecycle
                instance_state_provider.bind(lifecycle)
                yield SettingsCommandServices(
                    provider_configuration=ProviderConfigurationService(
                        registry=plugin_registry,
                        settings=opened.capabilities.settings,
                        runtime=lifecycle,
                        read_price=lambda provider,
                        model_name: read_model_price_off_loop(
                            provider,
                            model_name,
                            resolve_capability=plugin_registry.resolve_provider_capability,
                        ),
                    ),
                    settings=opened.capabilities.settings,
                    runtime=lifecycle,
                )


def provider_app_config_registry() -> ProviderAppConfigRegistry:
    providers = ProviderAppConfigRegistry()
    providers.close()
    return providers


__all__ = [
    "InstanceStateProvider",
    "open_settings_command",
    "provider_app_config_registry",
]

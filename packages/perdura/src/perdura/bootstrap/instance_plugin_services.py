"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.config.derive import project_inference_config
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.run_manifest_use_cases import record_run_manifest
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.dependency_installation import (
    HostPluginDependencyInstallation,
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
)
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.plugin.runtime_artifacts import PinnedPluginRuntimeLifecycle
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    protected_directories,
    protected_storage,
    shared_task_environment_cache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    new_change_setup_phase_command,
)
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.infra.setup.playwright_runtime_probe import (
    BROWSER_PLUGIN_NAME,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.infra.setup.service import SetupService
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.instance.run_manifest import RunContextBounds
from perdura.primitive.identities import ContextId, PluginName


def _installed_browser_failure(manifest: PluginManifest) -> str | None:
    """Why the browser that was just installed does not start, if it does not."""

    if manifest.name != BROWSER_PLUGIN_NAME:
        return None
    probe = SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe()
    return probe.reason if probe.status is PlaywrightProbeStatus.FAILED else None


async def compose_instance_plugin_services(
    *,
    secret_backend: SecretOperationBackend,
    config: ConfigService,
    runtime: InstanceLifecycle,
    registry: PluginRegistry,
    bootstrap: FinalBootstrapConfig,
    package_roots: PluginPackageRootStore,
    plugin_context_factory: PluginContextFactory,
    package_archive: CanonicalPluginArchiveAdapter,
    asset_grants: SignedPluginAssetGrantAuthority,
    process_registry: ProcessRegistry,
    github_marketplace_source: GithubMarketplaceCatalogSource,
    host_environment: HostExecutionSnapshot,
    security: SecurityConfig,
    task_environment_registry: TaskEnvironmentRegistry,
    context_configurations: Callable[[], ContextRuntimeQueries],
    restart_host: Callable[[str], None],
    native_code_runtime: bool,
) -> tuple[
    SettingsUseCases,
    SetupPluginConfigs,
    SetupService,
    PinnedPluginRuntimeLifecycle,
    PluginUseCases,
    HostPluginDependencyInstallation,
    ContextRunSandboxProfileResolver,
]:
    host_cli = plugin_context_factory.shell_runtime.host_cli_executor
    if host_cli is None:
        raise ValueError("Installed catalog requires the configured Host CLI executor")
    settings = SettingsUseCases(secret_backend, config)

    async def context_setup_config(
        context_id: ContextId, name: str
    ) -> dict[str, object]:
        configuration = await context_configurations().plugin_configuration(
            context_id, None
        )
        selected = context_configurations().runtime_for(configuration).registry
        return project_context_runtime_config(
            PluginName(name),
            configuration=configuration,
            registry=selected,
            secret_backend=secret_backend,
        ).read_plugin_config_payload()

    setup_plugin_configs = SetupPluginConfigs(
        lifecycle=runtime, context_config=context_setup_config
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
        native_code_runtime=native_code_runtime,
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
    dependency_installation = HostPluginDependencyInstallation(
        instance_dir=config.instance_dir,
        process_registry=process_registry,
        absent_modules=registry.absent_tool_modules,
        unusable=_installed_browser_failure,
        restart_host=restart_host,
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
        dependency_installation=dependency_installation,
    )
    setup_plugin_configs.bind(plugins)
    started_with = project_inference_config(
        bootstrap=bootstrap, settings=runtime.state.settings
    )
    default_model = started_with.models.get(started_with.default_model_id)
    await record_run_manifest(
        runtime,
        bounds=RunContextBounds(
            observation_window=started_with.observation_window,
            observation_window_ceiling=started_with.observation_window_ceiling,
            context_window=None
            if default_model is None
            else default_model.context_window,
        ),
    )
    await plugins.reconcile_builtin_bindings(runtime)

    def sandbox_plugin_packages(
        configuration: ResolvedContext,
    ) -> tuple[PluginModulePackage, ...]:
        view = context_configurations().runtime_for(configuration)
        return tuple(
            package_roots.module_package(
                name=binding.name,
                content_digest=binding.content_digest,
                root=view.package_root(binding),
            )
            for selection in configuration.plugins
            if (binding := selection.binding) is not None
        )

    sandbox_profile = ContextRunSandboxProfileResolver(
        plugin_packages=sandbox_plugin_packages,
        instance_root=config.instance_dir,
        task_environment_cache_root=shared_task_environment_cache(
            config.instance_dir
        ).root,
        host_environment=host_environment,
        host_execution=security.host_execution,
        protected_storage_roots=protected_storage(config.instance_dir),
        protected_storage_directories=protected_directories(config.instance_dir),
        sealed_runtime_roots=task_environment_registry.sealed_runtime_roots,
    )
    return (
        settings,
        setup_plugin_configs,
        setup,
        plugin_runtime_lifecycle,
        plugins,
        dependency_installation,
        sandbox_profile,
    )

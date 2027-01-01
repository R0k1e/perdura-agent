"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.config.derive import project_inference_config
from perdura.app.context_actor_access import (
    ContextActorAccess,
    ContextChangeSubscription,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.run_manifest_use_cases import record_run_manifest
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.bootstrap.host_services import HostServices
from perdura.infra.persistence.instance.store_layout import instance_resources_root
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
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.runtime_artifacts import PinnedPluginRuntimeLifecycle
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    protected_directories,
    protected_storage,
    shared_task_environment_cache,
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
from perdura.kernel.context.resolution import BuiltContext
from perdura.kernel.instance.run_manifest import RunContextBounds
from perdura.primitive.identities import ContextId, PluginName


def _installed_browser_failure(manifest: PluginManifest) -> str | None:
    """Why the browser that was just installed does not start, if it does not."""

    if manifest.name != BROWSER_PLUGIN_NAME:
        return None
    probe = SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe()
    return probe.reason if probe.status is PlaywrightProbeStatus.FAILED else None


@dataclass(frozen=True)
class InstancePluginServices:
    settings: SettingsUseCases
    setup_plugin_configs: SetupPluginConfigs
    setup: SetupService
    plugins: PluginUseCases
    dependency_installation: HostPluginDependencyInstallation
    sandbox_profile: ContextRunSandboxProfileResolver


async def compose_instance_plugin_services(
    host: HostServices,
    runtime: InstanceLifecycle,
    *,
    context_configurations: Callable[[], ContextRuntimeQueries],
    contexts: Callable[[], ContextActorAccess],
    subscribe_changes: Callable[[], ContextChangeSubscription],
) -> InstancePluginServices:
    host_cli = host.plugin_context_factory.shell_runtime.host_cli_executor
    if host_cli is None:
        raise ValueError("Installed catalog requires the configured Host CLI executor")
    settings = SettingsUseCases(host.secret_backend, host.config)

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
            secret_backend=host.secret_backend,
        ).read_plugin_config_payload()

    setup_plugin_configs = SetupPluginConfigs(
        lifecycle=runtime, context_config=context_setup_config
    )
    setup = SetupService(
        plugin_registry=host.registry,
        config_service=host.config,
        inference_config_reader=lambda: project_inference_config(
            bootstrap=host.bootstrap,
            settings=runtime.state.settings,
        ),
        session_registry=GatewaySetupSessionRegistry(),
        instance_state=lambda: runtime.state,
        instance_commands=runtime.command_ref,
        settings=settings,
        settings_runtime=runtime,
        plugin_configs=setup_plugin_configs,
        change_setup_phase_command=new_change_setup_phase_command,
        runtime_operation_timeout_seconds=(
            host.bootstrap.runtime.execution.runtime_operation_timeout_seconds
        ),
    )
    plugin_runtime_lifecycle = PinnedPluginRuntimeLifecycle(
        runtime=runtime,
        instance_resources_root=instance_resources_root(host.instance_root),
        package_roots=host.package_roots,
        registry=host.registry,
        context_factory=host.plugin_context_factory,
    )
    dependency_installation = HostPluginDependencyInstallation(
        instance_dir=host.instance_root,
        process_registry=host.process_registry,
        absent_modules=host.registry.absent_tool_modules,
        unusable=_installed_browser_failure,
        restart_host=host.restart_for_dependencies,
        contexts=contexts,
        subscribe_changes=subscribe_changes,
        instance_state=lambda: runtime.state,
        registry=host.registry,
        personal_context=lambda: runtime.state.contexts.personal_context_id,
        clock=runtime.command_time,
        auto_install=host.auto_install_dependencies,
    )
    plugins = PluginUseCases(
        host.registry,
        host.config,
        settings,
        setup,
        plugin_runtime_lifecycle,
        host.package_archive,
        host.asset_grants,
        EnvironmentPluginDependencyValidator(),
        external_catalog=SignedExternalPluginCatalog(
            CompositeExternalPluginCatalog(
                (
                    InstalledCliCatalogSource(
                        host.package_archive, host.process_registry, host_cli=host_cli
                    ),
                    host.marketplace,
                )
            ),
            SignedExternalPluginCandidateAuthority.create(),
        ),
        dependency_installation=dependency_installation,
    )
    setup_plugin_configs.bind(plugins)
    started_with = project_inference_config(
        bootstrap=host.bootstrap, settings=runtime.state.settings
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
        configuration: BuiltContext,
    ) -> tuple[PluginModulePackage, ...]:
        view = context_configurations().runtime_for(configuration)
        return tuple(
            view.package(binding)
            for selection in configuration.plugins
            if (binding := selection.binding) is not None
        )

    sandbox_profile = ContextRunSandboxProfileResolver(
        plugin_packages=sandbox_plugin_packages,
        instance_root=host.instance_root,
        task_environment_cache_root=shared_task_environment_cache(
            host.instance_root
        ).root,
        host_environment=host.environment,
        host_execution=host.security.host_execution,
        protected_storage_roots=protected_storage(host.instance_root),
        protected_storage_directories=protected_directories(host.instance_root),
        sealed_runtime_roots=host.task_environments.sealed_runtime_roots,
    )
    return InstancePluginServices(
        settings=settings,
        setup_plugin_configs=setup_plugin_configs,
        setup=setup,
        plugins=plugins,
        dependency_installation=dependency_installation,
        sandbox_profile=sandbox_profile,
    )

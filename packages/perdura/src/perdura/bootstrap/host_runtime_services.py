"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path

from anyio import to_thread
from loguru import logger
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import (
    HostExecutionSnapshot,
    select_inherited_environment,
)
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.app.ablation_surfaces import absent_tool_modules, withdrawn_tool_modules
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.bootstrap.settings_command import InstanceStateProvider
from perdura.infra.config.paths import (
    PerduraPaths,
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.config.store import ConfigStore
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.declaration_store import (
    DeclarationReport,
    DeclarationSource,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
    open_github_marketplace_source,
)
from perdura.infra.plugin.install import create_plugin_runtime_registries
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    CanonicalPluginPackage,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.process.host_cli import HostCliExecutor
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.builtin_plugin_packages import (
    prepare_builtin_plugin_declarations,
)
from perdura.infra.runtime.execution.package_preparation import TaskPackagePreparation
from perdura.infra.runtime.execution.task_environment import (
    production_task_environment_seed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SealedRuntimeBound,
    shared_task_environment_cache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.registration import (
    RuntimeDriverRegistry,
    build_vfs_dispatcher,
)
from perdura.infra.runtime.sandbox.blob_store import reclaim_shared_blob_journals
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
)
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    ShellRuntimeServices,
    bind_external_shell_process_port,
    bind_one_shot_shell_process_port,
    bind_persistent_shell_session_port,
)
from perdura.infra.runtime.shutdown_debt import reclaim_shutdown_debt
from perdura.infra.runtime.tree_discard import TreeDiscard
from perdura.infra.setup.playwright_runtime_probe import (
    CHROMIUM_INSTALL_ACTION,
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.infra.setup.runtime_checks import record_host_sandbox_status
from perdura.infra.telemetry.startup import try_active
from perdura.kernel.config import SecurityConfig
from perdura.kernel.operation.task_group_support import run_both


@contextmanager
def _startup_phase(name: RuntimeStartupPhaseName) -> Iterator[None]:
    startup = try_active()
    recorder = nullcontext() if startup is None else startup.phase(name)
    with recorder:
        yield


def _admit_builtin_plugin_declarations(
    package_roots: PluginPackageRootStore,
    builtin_sources: tuple[CanonicalPluginPackage, ...],
) -> None:
    with _startup_phase(RuntimeStartupPhaseName.PLUGIN_DECLARATION):
        prepare_builtin_plugin_declarations(package_roots, builtin_sources)
    log_stale_shipped_declarations(
        package_roots.declarations.report(
            package.content_digest for package in builtin_sources
        )
    )


def log_stale_shipped_declarations(report: DeclarationReport) -> None:
    """Name stale shipped Builtin documents once, at the level their cost earns.

    A shipped set that exists but does not match the installed sources means
    every missing document was taken from the user's shared cache or admitted
    in its own child. Admission is the slow outcome, so it warns; documents
    all served from the shared cache cost nothing worth a warning.
    """

    if not report.shipped_stale:
        return
    shared = report.count(DeclarationSource.SHARED)
    admitted = report.count(DeclarationSource.ADMITTED)
    emit = logger.warning if admitted else logger.info
    emit(
        "[plugin-declarations] shipped Builtin declaration documents do not match "
        "the installed sources; shared_from_user_cache={shared} admitted={admitted} "
        "shipped={shipped}; regenerate them with the checkout's prepare step.",
        shared=shared,
        admitted=admitted,
        shipped=report.count(DeclarationSource.SHIPPED),
    )


def _probe_installed_browser() -> PlaywrightProbeResult:
    with _startup_phase(RuntimeStartupPhaseName.BROWSER_PROBE):
        return SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe()


async def _resolve_host_process_boundary(
    process_registry: ProcessRegistry,
    process_scratch: ProcessScratch,
) -> ResolvedProcessBoundary:
    with _startup_phase(RuntimeStartupPhaseName.PROCESS_BOUNDARY):
        return await ProcessBoundaryResolver(
            process_registry, scratch=process_scratch
        ).resolve()


async def prepare_host_plugin_sources(
    *,
    package_roots: PluginPackageRootStore,
    builtin_sources: tuple[CanonicalPluginPackage, ...],
    process_registry: ProcessRegistry,
    process_scratch: ProcessScratch,
) -> tuple[PlaywrightProbeResult, ResolvedProcessBoundary]:
    """Join independent declaration admission and runtime probes before readiness."""

    _, probes = await run_both(
        partial(
            to_thread.run_sync,
            partial(_admit_builtin_plugin_declarations, package_roots, builtin_sources),
        ),
        partial(
            run_both,
            partial(to_thread.run_sync, _probe_installed_browser),
            partial(_resolve_host_process_boundary, process_registry, process_scratch),
        ),
    )
    return probes


def log_browser_module_state(chromium: PlaywrightProbeResult) -> None:
    """State the browser module: ready, or why it is withdrawn at the level its cause deserves.

    A Chromium that was never installed is the normal state of a core-only
    install; a probe that could not run, or a browser that is present but does
    not launch, is a fault.
    """

    if chromium.status is not PlaywrightProbeStatus.FAILED:
        logger.info("[application_host] the browser module is ready")
        return
    if chromium.package_version == "not-installed" or (
        chromium.executable_path and not Path(chromium.executable_path).exists()
    ):
        logger.info(
            "[application_host] the browser module is not installed; run "
            "`{command}` to enable it.",
            command=CHROMIUM_INSTALL_ACTION,
        )
        return
    logger.warning(
        "[application_host] the browser module is withdrawn: {reason}",
        reason=chromium.reason,
    )


def prepare_host_plugin_registry(
    *,
    bootstrap: FinalBootstrapConfig,
    chromium: PlaywrightProbeResult,
    package_roots: PluginPackageRootStore,
    process_scratch: ProcessScratch,
    external_catalog_cache: CacheArea,
    storage_guard: Callable[[], None],
) -> tuple[
    PluginRegistry,
    CanonicalPluginArchiveAdapter,
    GithubMarketplaceCatalogSource,
]:
    log_browser_module_state(chromium)
    plugin_registry = create_plugin_runtime_registries(
        withdrawn_tool_modules=(
            withdrawn_tool_modules(
                bootstrap.runtime.ablation,
                chromium_ready=chromium.status is PlaywrightProbeStatus.OK,
            )
        ),
        absent_tool_modules=absent_tool_modules(
            chromium_ready=chromium.status is PlaywrightProbeStatus.OK
        ),
    ).plugin_registry
    package_archive = CanonicalPluginArchiveAdapter(
        process_scratch,
        validate_declarations=package_roots.declarations.validate_declarations,
    )
    # Extracted marketplace archives live in this process's scratch lease, so
    # they stay on disk as long as candidates built from them may be imported;
    # manifest records live in the Instance cache and outlive the process.
    github_marketplace_source = open_github_marketplace_source(
        package_archive,
        extract_root=process_scratch.directory("github-marketplace-"),
        manifest_cache_area=external_catalog_cache,
        storage_guard=storage_guard,
    )
    return (
        plugin_registry,
        package_archive,
        github_marketplace_source,
    )


def compose_host_configuration(
    *,
    paths: PerduraPaths,
    bootstrap: FinalBootstrapConfig,
    plugin_registry: PluginRegistry,
    storage: ConfigStore,
) -> tuple[InstanceStateProvider, SecretOperationBackend, ConfigService]:
    # Registration order is reading order on the Data Plane, so the host's own
    # contributions are declared before any Plugin package is loaded.
    # One holder per Instance: the Data Plane projection, recall, the memory
    # kernel ops and the Dashboard must read the very runtimes that were
    # bound -- each Job's and the instance's -- not equal copies of them.
    instance_state_provider = InstanceStateProvider()
    secret_backend = SecretOperationBackend(
        instance_secrets_operations_path(paths.instance_dir),
        build_secret_backend(
            bootstrap.runtime.security.secret_backend,
            instance_secrets_dir(paths.instance_dir),
        ),
    )
    config_service = ConfigService(
        bootstrap_config=bootstrap,
        storage=storage,
        secret_backend=secret_backend,
        instance_state=instance_state_provider,
        plugin_registry=plugin_registry,
    )
    return (instance_state_provider, secret_backend, config_service)


async def prepare_host_process_services(
    *,
    security: SecurityConfig,
    process_boundary: ResolvedProcessBoundary,
    bootstrap: FinalBootstrapConfig,
    paths: PerduraPaths,
    host_environment: HostExecutionSnapshot,
    process_registry: ProcessRegistry,
    tree_discard: TreeDiscard,
    context_runtime_cache: CacheArea,
    process_scratch: ProcessScratch,
    shutdown_deadline: float,
) -> tuple[
    SecurityConfig,
    RuntimeDriverRegistry,
    ProcessHomeRegistry,
    TaskEnvironmentRegistry,
    ShellRuntimeServices,
]:
    effective_security = security.model_copy(
        update={
            "host_execution": resolve_host_execution_policy(
                security.host_execution,
                process_boundary,
            )
        }
    )
    # The exact Host names a Task process receives, computed by the composition
    # every Task environment is built with; runtime-assigned values are not
    # Host variables and are not listed.
    logger.debug(
        "[task-environment] forwarded={forwarded!r}",
        forwarded=tuple(
            sorted(
                select_inherited_environment(
                    host_environment, effective_security.host_execution
                )
            )
        ),
    )
    await to_thread.run_sync(
        record_host_sandbox_status, paths.runtime_status_path, process_boundary
    )
    dispatcher = build_vfs_dispatcher(bootstrap)
    driver_registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    process_home_registry = ProcessHomeRegistry(process_registry)
    await reclaim_shutdown_debt(paths.instance_dir, reclaim_timeout=shutdown_deadline)
    retained_blob_names = await to_thread.run_sync(
        reclaim_shared_blob_journals,
        instance_shared_blob_owners_root(paths.instance_dir),
    )
    if retained_blob_names:
        raise RuntimeError(
            "Shared-memory ownership reclaim failed before Host startup; "
            f"retained_names={retained_blob_names!r}"
        )

    host_cli_executor = HostCliExecutor(
        host_environment=host_environment,
        host_execution=effective_security.host_execution,
        process_registry=process_registry,
    )
    # Composed before the Shell runtime, whose package installs warn about the
    # distributions the sealed runtime holds.
    task_environment_registry = TaskEnvironmentRegistry(
        seed=production_task_environment_seed(process_registry),
        runner=process_registry,
        shared_cache=shared_task_environment_cache(
            paths.instance_dir,
            bound=SealedRuntimeBound(
                keep=bootstrap.runtime.residency.task_environment_cache_keep,
                uv_cache_max_bytes=(
                    bootstrap.runtime.residency.task_environment_uv_cache_max_bytes
                ),
            ),
        ),
        discard=tree_discard,
    )
    shell_runtime = ShellRuntimeServices(
        task_environment_registry=task_environment_registry,
        package_mutation_preparation=TaskPackagePreparation(
            environments=task_environment_registry
        ),
        process_registry=process_registry,
        sealed_runtime_distributions=(
            task_environment_registry.sealed_runtime_distributions
        ),
        host_cli_executor=host_cli_executor,
        open_shell_session=bind_persistent_shell_session_port(
            context_runtime_cache=context_runtime_cache,
            process_scratch=process_scratch,
            host_environment=host_environment,
            host_execution=effective_security.host_execution,
            process_home_registry=process_home_registry,
        ),
        open_task_shell_process=bind_one_shot_shell_process_port(
            context_runtime_cache=context_runtime_cache,
            process_scratch=process_scratch,
            host_environment=host_environment,
            host_execution=effective_security.host_execution,
            process_home_registry=process_home_registry,
            process_registry=process_registry,
        ),
        open_external_shell_process=bind_external_shell_process_port(
            host_environment=host_environment,
            host_execution=effective_security.host_execution,
            process_registry=process_registry,
        ),
    )
    return (
        effective_security,
        driver_registry,
        process_home_registry,
        task_environment_registry,
        shell_runtime,
    )

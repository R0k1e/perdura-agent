"""The settings-command composition: one Instance settings Command, no resident runtime.

It builds no execution, setup or Plugin administration service.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import (
    ExitStack,
    asynccontextmanager,
    nullcontext,
)
from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

from anyio import to_thread
from perdura.app.application_services import (
    SettingsCommandServices,
)
from perdura.app.config.service import ConfigService
from perdura.app.provider_configuration_service import ProviderConfigurationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.config.bootstrap_reader import (
    resolve_final_bootstrap_config,
)
from perdura.infra.config.paths import (
    build_instance_paths,
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.config.store import ConfigStore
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
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.plugin.runtime_artifacts import (
    instance_resource_state,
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
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    _open_validated_instance_lifecycle,
)
from perdura.infra.runtime.instance_lock import InstanceLockHolder
from perdura.infra.runtime.runtime_observer import (
    LogAdvanceObservation,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.resource.models import ResourceScope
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


@asynccontextmanager
async def open_settings_command(
    *,
    config: BaseModel | None,
    store_root: Path,
) -> AsyncIterator[SettingsCommandServices]:
    """Open the minimal composition a single Instance settings Command needs.

    It keeps bootstrap config resolution, the exclusive instance lock
    (``hold_validated_instance_store``), current-state load and validation, and
    the normal Command->Message append pipeline
    (``_open_validated_instance_lifecycle``): the real consistency guarantees.
    The only capability is ``SettingsUseCases``; everything that exists to run
    a Task stays unbuilt.
    """
    paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=store_root)
    bootstrap = resolve_final_bootstrap_config(
        config,
        paths=paths,
    )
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
                runtime_operation_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
                sandbox=bootstrap.runtime.security.sandbox,
                approval=bootstrap.runtime.security.approval,
                network=bootstrap.runtime.security.network,
                capability_factory=(
                    lambda _lifecycle: nullcontext(
                        SettingsUseCases(secret_backend, config_service)
                    )
                ),
            ) as opened:
                lifecycle = opened.lifecycle
                instance_state_provider.bind(lifecycle)
                yield SettingsCommandServices(
                    provider_configuration=ProviderConfigurationService(
                        registry=plugin_registry,
                        settings=opened.capabilities,
                        runtime=lifecycle,
                        read_price=lambda provider,
                        model_name: read_model_price_off_loop(
                            provider,
                            model_name,
                            resolve_capability=plugin_registry.resolve_provider_capability,
                        ),
                    ),
                    settings=opened.capabilities,
                    runtime=lifecycle,
                )


__all__ = [
    "InstanceStateProvider",
    "open_settings_command",
]

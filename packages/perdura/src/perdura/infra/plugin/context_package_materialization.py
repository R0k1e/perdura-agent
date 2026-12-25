"""Load Context-pinned Plugin contributions through the existing package runtime."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Protocol

from anyio import Lock, move_on_after, to_thread
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.plugin.ui import PluginUiResolver
from perdura.app.plugin.package import PortablePluginPackage
from perdura.app.plugin_host.activation import PluginActivationRuntimeContext
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.execution.handle_recovery import ResourceAuthorityIndex
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.identities import ContextId, PluginName, RunId, SecretName
from pydantic import BaseModel, ConfigDict


class _ContributionConstructionInputs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_chain: tuple[ContextId, ...]
    plugins: tuple[tuple[ContextId, PluginName, PluginBinding | None], ...]
    configurations: tuple[
        tuple[ContextId, tuple[tuple[PluginName, ValidatedPluginConfig], ...]], ...
    ]
    secrets: tuple[tuple[ContextId, SecretName, InstanceSecretBinding | None], ...]


def _construction_key(configuration: ResolvedContext) -> str:
    inputs = _ContributionConstructionInputs(
        context_chain=tuple(item.context_id for item in configuration.lineage),
        plugins=tuple(
            (item.origin.context_id, item.name, item.binding)
            for item in configuration.plugins
        ),
        configurations=tuple(
            (
                scope.origin.context_id,
                tuple((item.name, item.config) for item in scope.configurations),
            )
            for scope in configuration.configuration_scopes
        ),
        secrets=tuple(
            (item.origin.context_id, item.name, item.binding)
            for item in configuration.secrets
        ),
    )
    return json.dumps(
        inputs.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )


class ContextPluginContextFactory(Protocol):
    def __call__(
        self,
        instance_key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext: ...


@dataclass(frozen=True)
class ContextPluginRuntimeView:
    registry: PluginRegistry
    driver_registry: RuntimeDriverRegistry
    dispatcher: IVFSDispatcher
    package_roots: tuple[tuple[PluginBinding, Path], ...]

    @property
    def resource_authority_index(self) -> ResourceAuthorityIndex:
        return self.driver_registry

    def package_root(self, binding: PluginBinding) -> Path:
        for admitted, root in self.package_roots:
            if admitted == binding:
                return root
        raise ValueError("Plugin pin is absent from this materialized configuration")


class ContextPluginRuntime:
    def __init__(
        self,
        *,
        registry: PluginRegistry,
        context_factory: ContextPluginContextFactory,
        dispatcher_factory: Callable[[], IVFSDispatcher],
        cleanup_timeout_seconds: float,
        resolve_package: Callable[[PluginBinding], PortablePluginPackage],
        secret_resolvers: Callable[[ResolvedContext], ContextSecretResolverFactory],
        package_roots: PluginPackageRootStore,
        workspace_authored: Callable[[PluginBinding], bool] | None = None,
        stop_clock: SharedStopClock | None = None,
    ) -> None:
        if cleanup_timeout_seconds <= 0:
            raise ValueError("Context Plugin cleanup timeout must be positive")
        self._cleanup_timeout_seconds = cleanup_timeout_seconds
        self._stop_clock = stop_clock
        self._registry = registry
        self._resolve_package = resolve_package
        self._workspace_authored = workspace_authored
        self._package_roots = package_roots
        self._secret_resolvers = secret_resolvers
        self._context_factory = context_factory
        self._dispatcher_factory = dispatcher_factory
        self._resources = AsyncExitStack()
        self._lock = Lock()
        self._views: dict[str, ContextPluginRuntimeView] = {}
        # Each view owns its package-root holds and Plugin owners, so one
        # Context's views close without closing another's.
        self._view_resources: dict[str, tuple[ContextId, AsyncExitStack]] = {}
        self._plugin_ui_resolver: PluginUiResolver | None = None
        self._active = False

    async def __aenter__(self) -> ContextPluginRuntime:
        if self._active:
            raise ValueError("Context Plugin runtime is already open")
        await self._resources.__aenter__()
        self._active = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._active = False
        self._views.clear()
        held = tuple(stack for _, stack in self._view_resources.values())
        self._view_resources.clear()
        for stack in reversed(held):
            await self._close_resources(stack, exc_type, exc, traceback)
        await self._close_resources(self._resources, exc_type, exc, traceback)

    async def release_views(self, context_id: ContextId) -> None:
        """Close every materialized view of `context_id`, releasing its holds.

        A later read of that Context materializes its view again.
        """

        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            released = tuple(
                key
                for key, (owner, _) in self._view_resources.items()
                if owner == context_id
            )
            stacks = [self._view_resources.pop(key)[1] for key in released]
            for key in released:
                self._views.pop(key, None)
        for stack in reversed(stacks):
            await self._close_resources(stack, None, None, None)

    async def ensure(self, configuration: ResolvedContext) -> None:
        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            configuration_key = _construction_key(configuration)
            if configuration_key in self._views:
                return
            registry = PluginRegistry(
                withdrawn_tool_modules=self._registry.withdrawn_tool_modules,
            )
            dispatcher = self._dispatcher_factory()
            drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
            if self._plugin_ui_resolver is not None:
                drivers.bind_plugin_ui_resolver(self._plugin_ui_resolver)
            resources = AsyncExitStack()
            package_roots: list[tuple[PluginBinding, Path]] = []
            try:
                loaded = await to_thread.run_sync(
                    partial(
                        self._load,
                        configuration,
                        registry=registry,
                        drivers=drivers,
                        resources=resources,
                        package_roots=package_roots,
                    )
                )
                for key, origin in loaded:
                    await registry.activate_owner(
                        key.registry_key,
                        PluginActivationRuntimeContext(
                            owner_kind=key.owner_kind,
                            owner_id=key.owner_id,
                            name=key.name,
                            plugin_version=key.plugin_version,
                            context_origin=origin,
                        ),
                    )
                    registry.mark_owner_loaded(key.registry_key)
            except BaseException as error:
                try:
                    await self._close_resources(
                        resources, type(error), error, error.__traceback__
                    )
                except BaseException as cleanup_error:
                    raise BaseExceptionGroup(
                        "Context Plugin activation and cleanup failed",
                        [error, cleanup_error],
                    ) from None
                raise
            self._view_resources[configuration_key] = (
                configuration.lineage[-1].context_id,
                resources,
            )
            self._views[configuration_key] = ContextPluginRuntimeView(
                registry, drivers, dispatcher, tuple(package_roots)
            )

    async def bind_plugin_ui(self, resolver: PluginUiResolver) -> None:
        """Bind the one Host resolver to current and future Context runtimes."""

        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            if self._plugin_ui_resolver is not None:
                raise ValueError(
                    "ContextPluginRuntime.bind_plugin_ui: a resolver is already bound"
                )
            for view in self._views.values():
                view.driver_registry.bind_plugin_ui_resolver(resolver)
            self._plugin_ui_resolver = resolver

    async def _close_resources(
        self,
        resources: AsyncExitStack,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        finished = False

        async def invoke() -> None:
            nonlocal finished
            await resources.__aexit__(exc_type, exc, traceback)
            finished = True

        with move_on_after(
            unwind_seconds(self._stop_clock, self._cleanup_timeout_seconds),
            shield=True,
        ):
            await invoke()
        if not finished:
            raise TimeoutError(
                "Context Plugin cleanup exceeded its Host shutdown budget"
            )

    @staticmethod
    async def _shutdown_owner(registry: PluginRegistry, owner: str) -> None:
        diagnostics = await registry.shutdown_owner(owner)
        if diagnostics:
            raise RuntimeError(
                f"Context Plugin shutdown callbacks failed; owner={owner!r} diagnostics={diagnostics!r}"
            )

    def runtime_for(self, configuration: BuiltContext) -> ContextPluginRuntimeView:
        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        view = self._views.get(_construction_key(configuration))
        if view is None:
            raise ValueError("Context Plugin configuration has not been materialized")
        return view

    def materialized_runtime(
        self, configuration: ResolvedContext
    ) -> ContextPluginRuntimeView | None:
        """Return the view already built for this configuration.

        A missing or inactive view is absent. This read does not materialize one.
        """

        if not self._active:
            return None
        return self._views.get(_construction_key(configuration))

    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[ContextPluginRuntimeView, ...]:
        """Every view already built for `context_id`, oldest first.

        An inactive runtime holds none. This read does not materialize one.
        """

        if not self._active:
            return ()
        return tuple(
            view
            for key, view in self._views.items()
            if (held := self._view_resources.get(key)) is not None
            and held[0] == context_id
        )

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            view = self._views.get(_construction_key(configuration))
        if view is not None:
            await view.driver_registry.release_run(context_id, run_id)

    def _host_package(self, binding: PluginBinding) -> PluginPackage:
        """A core plugin as the Host loaded it, held for the Host's lifetime."""

        loaded = self._registry.plugin_package(str(binding.name), str(binding.version))
        if loaded is None or loaded.content_digest != binding.content_digest:
            raise ValueError("Core plugin binding is not the one this Host ships")
        return PluginPackage(
            manifest=loaded.manifest,
            root=loaded.root,
            lease_lock=self._package_roots.module_package(
                name=loaded.manifest.name,
                content_digest=loaded.content_digest,
                root=loaded.root,
            ).lease_lock,
            content=loaded.content,
            content_digest=loaded.content_digest,
            declarations=loaded.declarations,
        )

    def _catalog_package(self, binding: PluginBinding) -> PortablePluginPackage:
        registration = self._resolve_package(binding)
        if (
            registration.manifest.name != binding.name
            or registration.manifest.version != binding.version
            or registration.content_digest != binding.content_digest
        ):
            raise ValueError("Context Plugin pin is absent from the exact Catalog")
        return registration

    def _hold_package(
        self,
        binding: PluginBinding,
        registration: PortablePluginPackage,
        resources: AsyncExitStack,
    ) -> PluginPackage:
        """Hold one package's verified root for as long as its view lives."""

        contents = read_plugin_package_contents(
            registration.content,
            expected_digest=registration.content_digest,
        )
        if contents.canonical_manifest() != registration.manifest:
            raise ValueError("Context Plugin Catalog manifest differs from its bytes")
        builtin = self._registry.plugin_package(str(binding.name), str(binding.version))
        trusted_builtin = (
            builtin is not None
            and builtin.content_digest == binding.content_digest
            and self._registry.has_owner(str(binding.name))
        )
        package = CanonicalPluginPackage(
            manifest=registration.manifest,
            content=registration.content,
            content_digest=registration.content_digest,
        )
        root = resources.enter_context(self._package_roots.hold(package))
        return PluginPackage(
            manifest=registration.manifest,
            root=root,
            lease_lock=self._package_roots.module_package(
                name=registration.manifest.name,
                content_digest=registration.content_digest,
                root=root,
            ).lease_lock,
            content=registration.content,
            content_digest=registration.content_digest,
            declarations=self._package_roots.declaration_document(
                package,
                trusted_builtin=trusted_builtin,
                workspace_authored=(
                    self._workspace_authored is not None
                    and self._workspace_authored(binding)
                ),
            )[0],
        )

    def _load(
        self,
        configuration: ResolvedContext,
        *,
        registry: PluginRegistry,
        drivers: RuntimeDriverRegistry,
        resources: AsyncExitStack,
        package_roots: list[tuple[PluginBinding, Path]],
    ) -> tuple[tuple[PluginInstanceKey, ContextRevision], ...]:
        loaded: list[tuple[PluginInstanceKey, ContextRevision]] = []
        for selected in configuration.plugins:
            binding = selected.binding
            if binding is None:
                continue
            key = PluginInstanceKey(
                owner_kind=OwnerScopeKind.CONTEXT,
                owner_id=str(selected.origin.context_id),
                name=binding.name,
                plugin_version=binding.version,
            )
            if binding.name in CORE_PLUGINS:
                if registry.has_owner(key.registry_key):
                    continue
                plugin = self._host_package(binding)
            else:
                registration = self._catalog_package(binding)
                if registry.has_owner(key.registry_key):
                    continue
                plugin = self._hold_package(binding, registration, resources)
            root = plugin.root
            manager = PluginManager(
                self._context_factory(
                    key,
                    registry=registry,
                    driver_registry=drivers,
                    context_secret_resolver_factory=self._secret_resolvers(
                        configuration
                    ),
                ),
                package_loader=lambda package=plugin: (package,),
            )
            status = manager.load_package(plugin)
            manager.record_package(plugin, status=status)
            if status.status is not PluginLoadStatus.LOADED:
                raise ValueError(f"Context Plugin registration failed: {status.error}")
            resources.callback(registry.unregister_owner, key.registry_key)
            resources.callback(drivers.release_owner, key.registry_key)
            resources.push_async_callback(
                self._shutdown_owner, registry, key.registry_key
            )
            invalid_ui = tuple(
                item
                for item in registry.list_plugin_ui_contributions()
                if item.instance_key == key
                and (
                    item.plugin_root is None
                    or item.plugin_root.resolve() != root.resolve()
                )
            )
            if invalid_ui:
                raise ValueError(
                    "Context Plugin UI asset root must be its verified package root"
                )
            loaded.append((key, selected.origin))
            package_roots.append((binding, root))
        registry.validate_contract_references()
        return tuple(loaded)


__all__ = ["ContextPluginRuntime", "ContextPluginRuntimeView"]

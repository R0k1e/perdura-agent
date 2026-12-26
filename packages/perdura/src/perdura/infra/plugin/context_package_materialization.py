"""Load Context-pinned Plugin contributions through the existing package runtime."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from types import TracebackType
from typing import Protocol

from anyio import Lock, move_on_after, to_thread
from loguru import logger
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.plugin.ui import PluginUiResolver
from perdura.app.plugin.package import PortablePluginPackage
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import (
    load_foreign_package,
    load_package,
    record_package,
    takes_operation_names,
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


@dataclass(frozen=True)
class _ViewInputs:
    """What of a configuration its Plugin view is built from."""

    context_chain: tuple[ContextId, ...]
    plugins: tuple[tuple[ContextId, PluginName, PluginBinding | None], ...]
    configurations: tuple[tuple[ContextId, PluginName, ValidatedPluginConfig], ...]
    secrets: tuple[tuple[ContextId, SecretName, InstanceSecretBinding | None], ...]

    @classmethod
    def of(cls, configuration: ResolvedContext) -> _ViewInputs:
        return cls(
            context_chain=tuple(item.context_id for item in configuration.lineage),
            plugins=tuple(
                (item.origin.context_id, item.name, item.binding)
                for item in configuration.plugins
            ),
            configurations=tuple(
                (scope.origin.context_id, item.name, item.config)
                for scope in configuration.configuration_scopes
                for item in scope.configurations
            ),
            secrets=tuple(
                (item.origin.context_id, item.name, item.binding)
                for item in configuration.secrets
            ),
        )

    def same_as(self, other: _ViewInputs) -> bool:
        # Python calls the JSON values true, 1 and 1.0 equal, a Plugin need not.
        return self == other and all(
            mine is theirs
            or json.dumps(mine.values, sort_keys=True)
            == json.dumps(theirs.values, sort_keys=True)
            for (*_, mine), (*_, theirs) in zip(
                self.configurations, other.configurations, strict=True
            )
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
    packages: tuple[tuple[PluginBinding, PluginModulePackage], ...]

    @property
    def resource_authority_index(self) -> ResourceAuthorityIndex:
        return self.driver_registry

    def package(self, binding: PluginBinding) -> PluginModulePackage:
        for admitted, package in self.packages:
            if admitted == binding:
                return package
        raise ValueError("Plugin pin is absent from this materialized configuration")


@dataclass(frozen=True)
class _HeldView:
    """One view with the package roots and Plugin owners only it holds."""

    inputs: _ViewInputs
    view: ContextPluginRuntimeView
    resources: AsyncExitStack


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
        # By Context, oldest first, so one Context's views close alone.
        self._views: dict[ContextId, list[_HeldView]] = {}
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
        held = [item for views in self._views.values() for item in views]
        self._views.clear()
        for item in reversed(held):
            await self._close_resources(item.resources, exc_type, exc, traceback)
        await self._close_resources(self._resources, exc_type, exc, traceback)

    async def release_views(self, context_id: ContextId) -> None:
        """Close every materialized view of `context_id`, releasing its holds.

        A later read of that Context materializes its view again.
        """

        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            released = self._views.pop(context_id, [])
        for item in reversed(released):
            await self._close_resources(item.resources, None, None, None)

    def _held(self, inputs: _ViewInputs) -> ContextPluginRuntimeView | None:
        return next(
            (
                item.view
                for item in self._views.get(inputs.context_chain[-1], ())
                if item.inputs.same_as(inputs)
            ),
            None,
        )

    async def ensure(self, configuration: ResolvedContext) -> None:
        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            inputs = _ViewInputs.of(configuration)
            if self._held(inputs) is not None:
                return
            registry = PluginRegistry(
                withdrawn_tool_modules=self._registry.withdrawn_tool_modules,
            )
            dispatcher = self._dispatcher_factory()
            drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
            if self._plugin_ui_resolver is not None:
                drivers.bind_plugin_ui_resolver(self._plugin_ui_resolver)
            resources = AsyncExitStack()
            packages: list[tuple[PluginBinding, PluginModulePackage]] = []
            try:
                await to_thread.run_sync(
                    partial(
                        self._load,
                        configuration,
                        registry=registry,
                        drivers=drivers,
                        resources=resources,
                        packages=packages,
                    )
                )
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
            self._views.setdefault(inputs.context_chain[-1], []).append(
                _HeldView(
                    inputs,
                    ContextPluginRuntimeView(
                        registry, drivers, dispatcher, tuple(packages)
                    ),
                    resources,
                )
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
            for views in self._views.values():
                for item in views:
                    item.view.driver_registry.bind_plugin_ui_resolver(resolver)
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
        view = self._held(_ViewInputs.of(configuration))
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
        return self._held(_ViewInputs.of(configuration))

    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[ContextPluginRuntimeView, ...]:
        """Every view already built for `context_id`, oldest first.

        An inactive runtime holds none. This read does not materialize one.
        """

        if not self._active:
            return ()
        return tuple(item.view for item in self._views.get(context_id, ()))

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        if not self._active:
            raise ValueError("Context Plugin runtime requires an open Host lifetime")
        async with self._lock:
            view = self._held(_ViewInputs.of(configuration))
        if view is not None:
            await view.driver_registry.release_run(context_id, run_id)

    def _open_package(
        self, binding: PluginBinding, resources: AsyncExitStack
    ) -> PluginPackage:
        """The package of one binding; the Host holds its Builtins itself."""

        shipped = self._shipped(binding)
        if shipped is not None:
            return shipped
        if binding.name in CORE_PLUGINS:
            raise ValueError("Core plugin binding is not the one this Host ships")
        return self._package_roots.open(
            self._resolve_package(binding),
            holds=resources,
            workspace_authored=self._workspace_authored is not None
            and self._workspace_authored(binding),
        )

    def _shipped(self, binding: PluginBinding) -> PluginPackage | None:
        """The Host's own Builtin, when the pin is exactly it."""

        package = self._registry.plugin_package(str(binding.name), str(binding.version))
        return (
            package
            if package is not None
            and package.content_digest == binding.content_digest
            and self._registry.has_owner(str(binding.name))
            else None
        )

    def _load(
        self,
        configuration: ResolvedContext,
        *,
        registry: PluginRegistry,
        drivers: RuntimeDriverRegistry,
        resources: AsyncExitStack,
        packages: list[tuple[PluginBinding, PluginModulePackage]],
    ) -> None:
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
            if registry.has_owner(key.registry_key):
                continue
            plugin = self._open_package(binding, resources)
            foreign = self._shipped(binding) is None
            context = self._context_factory(
                key,
                registry=registry,
                driver_registry=drivers,
                context_secret_resolver_factory=self._secret_resolvers(configuration),
            )
            if foreign:
                drivers.expect_foreign(key.registry_key)
                status = load_foreign_package(
                    context,
                    plugin,
                    operations_of_perdura=self._registry.operation_names(),
                )
            else:
                status = load_package(context, plugin)
            record_package(context, plugin, status=status)
            packages.append((binding, plugin.module))
            if takes_operation_names(status):
                # The Context works on without the code of this package, whose
                # page says why. Its Skills and MCP servers are files and stay.
                logger.warning(
                    "[plugin] {} is not loaded: {}", binding.name, status.error
                )
                drivers.release_owner(key.registry_key)
                continue
            if status.status is not PluginLoadStatus.LOADED:
                raise ValueError(f"Context Plugin registration failed: {status.error}")
            resources.callback(registry.unregister_owner, key.registry_key)
            resources.callback(drivers.release_owner, key.registry_key)
            resources.push_async_callback(
                self._shutdown_owner, registry, key.registry_key
            )
            registry.mark_owner_loaded(key.registry_key)
        registry.validate_contract_references()


__all__ = ["ContextPluginRuntime", "ContextPluginRuntimeView"]

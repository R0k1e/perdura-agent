"""Runtime-side plugin registration seams for host/composition-root wiring."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from anyio import CancelScope, move_on_after
from loguru import logger
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    EffectPreparation,
    KernelOperationRegistration,
    PluginKernelOpContextScope,
    PluginKernelOpProcessScope,
    PluginKernelOpRegistrar,
    PluginKernelOpRunScope,
    PluginKernelOpRuntimeOwner,
    PreparedEffectPort,
)
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    PluginContributionOwner,
    format_contribution_owner,
)
from perdura.abi.plugin.resource_driver import ResourceDriver
from perdura.abi.plugin.ui import PluginUiResolver
from perdura.kernel.agent.plugin_driver_registry import StartedRuntime
from perdura.kernel.execution.handle_authorities import (
    HeldObjectAuthority,
    HeldSessionAuthority,
)
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.identities import ContextId, RunId

# Type-boundary rationale: ResourceDriver's schema parameter is supplied by external Plugins at
# runtime, so the host registry must erase that one generic parameter.


@runtime_checkable
class BrowserDashboardDriver(ResourceDriver[Any], Protocol):
    """Narrow browser capability consumed by runtime registration and dashboards."""

    def ops(self) -> tuple[KernelOperationRegistration, ...]: ...

    def bind_plugin_ui(self, resolver: PluginUiResolver) -> None: ...


@dataclass(frozen=True)
class _RegistrarInstallation:
    """One registrar, the owner that installed it, and where it is bound."""

    registrar: PluginKernelOpRegistrar
    owner: str
    scope: PluginContributionOwner
    operations: tuple[KernelOperationRegistration, ...]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(operation.name for operation in self.operations)


@dataclass(frozen=True)
class _RegisteredEffectPreparation:
    """The actual installed provider owner accompanies its preparation."""

    name: str
    owner: str
    prepare: EffectPreparation

    async def __call__(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        await require_run_owned_operations(ctx).require_callable_availability(
            self.name, provider_owner=self.owner
        )
        return await self.prepare(arguments, ctx)


def _bind_source_admission(
    operation: KernelOperationRegistration, owner: str
) -> KernelOperationRegistration:
    if operation.prepare is None:
        return operation
    return replace(
        operation,
        prepare=_RegisteredEffectPreparation(operation.name, owner, operation.prepare),
    )


def _require_one_driver(
    registrars: list[str],
    *,
    location: str,
    handle_type: str,
    scope: PluginContributionOwner,
) -> None:
    """Refuse a scope that contributes two drivers for one Handle type."""

    if len(registrars) == 1:
        return
    raise ValueError(
        f"RuntimeDriverRegistry.{location}: one scope contributes two drivers "
        f"for one Handle type; handle_type={handle_type!r} "
        f"scope={format_contribution_owner(scope)!r} registrars={registrars!r}"
    )


class RuntimeDriverRegistry:
    """Single runtime-owned installation seam for kernel operation registrars.

    One installation, two derived views: the dispatcher index routes syscalls to
    the registrar, and ``resolve_held_object_authority`` finds the same registrar
    when a RESOURCE Handle it issued is read after a runtime
    replacement. Neither view is a second registration a Plugin author has to
    remember to perform.
    """

    def __init__(
        self,
        dispatcher: IVFSDispatcher | None,
        *,
        browser_driver: BrowserDashboardDriver | None,
    ) -> None:
        self._dispatcher = dispatcher
        self._browser_driver = browser_driver
        self._plugin_ui_resolver: PluginUiResolver | None = None
        self._plugin_ui_bound_drivers: dict[int, BrowserDashboardDriver] = {}
        self._pending: list[_RegistrarInstallation] = []
        self._installed: dict[int, _RegistrarInstallation] = {}
        self._foreign_runtimes: dict[str, list[StartedRuntime]] = {}

    def install_execution_registrar(
        self,
        registrar: PluginKernelOpRegistrar,
        *,
        owner: str,
        scope: PluginContributionOwner,
        module: str | None = None,
    ) -> None:
        if not owner.strip():
            raise ValueError(
                "RuntimeDriverRegistry.install_execution_registrar: owner must be "
                f"non-empty; registrar={type(registrar).__qualname__!r} "
                f"scope={format_contribution_owner(scope)!r}"
            )
        if not inspect.iscoroutinefunction(getattr(registrar, "shutdown", None)):
            raise ValueError(
                "RuntimeDriverRegistry.install_execution_registrar: a published "
                "driver requires asynchronous shutdown; "
                f"registrar={type(registrar).__qualname__!r} owner={owner!r} "
                f"scope={format_contribution_owner(scope)!r}"
            )
        registrar_id = id(registrar)
        if registrar_id in self._installed or any(
            entry.registrar is registrar for entry in self._pending
        ):
            raise ValueError(
                "RuntimeDriverRegistry execution registrar is already installed; "
                f"registrar={type(registrar).__qualname__!r} owner={owner!r} "
                f"scope={format_contribution_owner(scope)!r}"
            )
        ops = tuple(
            _bind_source_admission(operation.with_default_module(module), owner)
            for operation in registrar.ops()
        )
        if not ops:
            raise ValueError(
                "RuntimeDriverRegistry execution registrar must provide at least "
                f"one op; registrar={type(registrar).__qualname__!r} "
                f"owner={owner!r} scope={format_contribution_owner(scope)!r}"
            )
        self._track_special_driver(registrar)
        installation = _RegistrarInstallation(
            registrar=registrar,
            owner=owner,
            scope=scope,
            operations=ops,
        )
        dispatcher = self._dispatcher
        if dispatcher is None:
            self._pending.append(installation)
            return
        dispatcher.register_kernel_ops(ops, owner=scope)
        self._installed[registrar_id] = installation

    def bind_plugin_ui_resolver(self, resolver: PluginUiResolver) -> None:
        """Bind one Host resolver to every BrowserDriver owned by this registry."""

        if self._plugin_ui_resolver is not None:
            raise ValueError(
                "RuntimeDriverRegistry.bind_plugin_ui_resolver: a resolver is already bound"
            )
        self._plugin_ui_resolver = resolver
        drivers: list[BrowserDashboardDriver] = []
        if self._browser_driver is not None:
            drivers.append(self._browser_driver)
        drivers.extend(
            entry.registrar
            for entry in self._entries()
            if isinstance(entry.registrar, BrowserDashboardDriver)
        )
        seen: set[int] = set()
        for driver in drivers:
            if id(driver) in seen:
                continue
            seen.add(id(driver))
            self._bind_browser_driver(driver)

    async def open_context(self, context_id: ContextId) -> None:
        """Open the per-Context scope of every provider that declares one."""

        for registrar in self._context_scoped_registrars():
            await registrar.open_context(context_id)

    async def release_context(
        self,
        context_id: ContextId,
        *,
        allowance: Callable[[], float] | None = None,
    ) -> None:
        """Release the per-Context scope of every provider that declares one.

        Execution providers are host-resident and owner-scoped, so this
        registry is where the Host already knows all of them. Reaching them
        through their one installation seam is why no second registry of
        Context-scoped background work exists. One driver's failure or timeout
        does not skip the drivers installed after it. When ``allowance`` is
        set, each driver draws its own remaining share of the Host stop clock
        and is shielded from an outer cancel.
        """

        failures: list[Exception] = []
        for registrar in self._context_scoped_registrars():
            try:
                if allowance is None:
                    await registrar.release_context(context_id)
                else:
                    finished = False

                    async def invoke(
                        current: PluginKernelOpContextScope = registrar,
                    ) -> None:
                        nonlocal finished
                        await current.release_context(context_id)
                        finished = True

                    with (
                        CancelScope(shield=True),
                        move_on_after(max(allowance(), 0.0)),
                    ):
                        await invoke()
                    if not finished:
                        raise TimeoutError(
                            "Context driver release exceeded its Host stop allowance"
                        )
            except Exception as error:
                failures.append(error)
        if failures:
            raise RuntimeError(
                "Context driver release failed for one or more registrars"
            ) from failures[0]

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None:
        """Release the per-Run scope of every provider that declares one.

        Reached the same way as the Context-scoped release, for the same reason:
        this registry is where the Host already knows every provider.
        """

        for registrar in self._run_scoped_registrars():
            await registrar.release_run(context_id, run_id)

    def _context_scoped_registrars(self) -> tuple[PluginKernelOpContextScope, ...]:
        return tuple(
            registrar
            for registrar in self._registrars()
            if isinstance(registrar, PluginKernelOpContextScope)
        )

    async def release_process(self, context_id: ContextId) -> None:
        """Release what the resident process of the Context's code held."""

        for registrar in self._registrars():
            if isinstance(registrar, PluginKernelOpProcessScope):
                await registrar.release_process(context_id)

    def _run_scoped_registrars(self) -> tuple[PluginKernelOpRunScope, ...]:
        return tuple(
            registrar
            for registrar in self._registrars()
            if isinstance(registrar, PluginKernelOpRunScope)
        )

    def _registrars(self) -> tuple[PluginKernelOpRegistrar, ...]:
        installed = tuple(entry.registrar for entry in self._installed.values())
        pending = tuple(entry.registrar for entry in self._pending)
        return installed + pending

    def release_owner(self, owner: str) -> None:
        """Release every kernel operation this registration owner contributed."""

        self._foreign_runtimes.pop(owner, None)
        self._pending = [entry for entry in self._pending if entry.owner != owner]
        released = tuple(
            registrar_id
            for registrar_id, entry in self._installed.items()
            if entry.owner == owner
        )
        dispatcher = self._dispatcher
        for registrar_id in released:
            entry = self._installed.pop(registrar_id)
            if dispatcher is None:
                continue
            dispatcher.unregister_kernel_ops(entry.names, owner=entry.scope)

    def browser_driver(self) -> BrowserDashboardDriver | None:
        """The browser driver, or `None` when the browser module is withdrawn."""

        return self._browser_driver

    def resolve_held_object_authority(
        self,
        handle_type: str,
        *,
        chain: ContributionOwnerChain,
    ) -> HeldObjectAuthority | None:
        """Return the nearest bound owner's driver that holds *handle_type*."""

        for scope in chain:
            holders: list[HeldObjectAuthority] = [
                entry.registrar
                for entry in self._entries()
                if entry.scope == scope
                and isinstance(entry.registrar, HeldObjectAuthority)
                and handle_type in entry.registrar.held_handle_types
            ]
            if not holders:
                continue
            _require_one_driver(
                [type(one).__qualname__ for one in holders],
                location="resolve_held_object_authority",
                handle_type=handle_type,
                scope=scope,
            )
            return holders[0]
        return None

    def holds_sessions(self, context_id: ContextId) -> bool:
        """Whether releasing this Context could end something still open.

        A driver Perdura ships lists its sessions, and its other work is a
        recorded operation. Any other runtime may keep a connection, a task or
        plain memory without a record, so once it has started it counts as a
        session unless it lists its own.
        """

        return any(
            entry.registrar.held_by(context_id=context_id)
            for entry in self._entries()
            if isinstance(entry.registrar, HeldSessionAuthority)
        ) or any(
            (started := runtime.acquired) is not None
            and not isinstance(started, HeldSessionAuthority)
            for runtimes in self._foreign_runtimes.values()
            for runtime in runtimes
        )

    async def close_sessions(self, context_id: ContextId) -> None:
        """Close every session a driver lists for the Context."""

        for entry in self._entries():
            driver = entry.registrar
            if not isinstance(driver, HeldSessionAuthority):
                continue
            for session in driver.held_by(context_id=context_id):
                try:
                    await driver.release_held(session, context_id=context_id)
                except Exception:
                    logger.exception(
                        "A resting session could not be closed; "
                        "context_id={} handle_type={}",
                        context_id,
                        session.handle_type,
                    )

    def expect_foreign(self, owner: str) -> None:
        """`owner` is about to install a package Perdura does not ship."""

        self._foreign_runtimes[owner] = []

    def track_runtime(self, runtime: StartedRuntime, *, owner: str) -> None:
        """Remember a runtime `owner` may start, if its package is a foreign one."""

        if owner in self._foreign_runtimes:
            self._foreign_runtimes[owner].append(runtime)

    def session_authorities(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[HeldSessionAuthority, ...]:
        """Return every driver on *chain* that lists the sessions a Context holds."""

        scopes = frozenset(chain)
        found: list[HeldSessionAuthority] = []
        for entry in self._entries():
            registrar = entry.registrar
            if entry.scope not in scopes:
                continue
            if not isinstance(registrar, HeldSessionAuthority):
                continue
            if any(registrar is seen for seen in found):
                continue
            found.append(registrar)
        return tuple(found)

    def resolve_runtime_held_object_authority(
        self,
        handle_type: str,
        *,
        chain: ContributionOwnerChain,
    ) -> HeldObjectAuthority | None:
        """Read an acquired runtime's proofs without creating a cold provider."""
        registrar = self.resolve_held_object_authority(handle_type, chain=chain)
        if isinstance(registrar, PluginKernelOpRuntimeOwner):
            acquired = registrar.acquired_registrar
            return acquired if isinstance(acquired, HeldObjectAuthority) else None
        return registrar

    def _entries(self) -> tuple[_RegistrarInstallation, ...]:
        return (*self._installed.values(), *self._pending)

    def require_execution_registrar(
        self,
        operation_name: str,
        *,
        scope: PluginContributionOwner,
    ) -> PluginKernelOpRegistrar:
        matched = tuple(
            entry.registrar
            for entry in self._entries()
            if entry.scope == scope and operation_name in entry.names
        )
        if len(matched) != 1:
            raise RuntimeError(
                "RuntimeDriverRegistry.require_execution_registrar: expected "
                "exactly one registrar; "
                f"operation_name={operation_name!r} "
                f"scope={format_contribution_owner(scope)!r} "
                f"match_count={len(matched)}"
            )
        return matched[0]

    def resolve_execution_registrar(
        self,
        operation_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> PluginKernelOpRegistrar | None:
        """Select the same nearest contribution owner used by syscall dispatch."""
        for scope in chain:
            if any(
                entry.scope == scope and operation_name in entry.names
                for entry in self._entries()
            ):
                return self.require_execution_registrar(operation_name, scope=scope)
        return None

    def resolve_runtime_execution_registrar(
        self,
        operation_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> PluginKernelOpRegistrar | None:
        """Demand the selected provider for an explicit runtime authorization."""
        registrar = self.resolve_execution_registrar(operation_name, chain=chain)
        if isinstance(registrar, PluginKernelOpRuntimeOwner):
            return registrar.acquire_runtime_registrar()
        return registrar

    def is_operation_of_foreign_package(
        self, operation_name: str, *, chain: ContributionOwnerChain
    ) -> bool:
        """Whether a package Perdura does not ship serves this operation here."""

        registrar = self.resolve_execution_registrar(operation_name, chain=chain)
        return registrar is not None and any(
            entry.registrar is registrar and entry.owner in self._foreign_runtimes
            for entry in self._entries()
        )

    def _track_special_driver(self, handler: object) -> None:
        if isinstance(handler, BrowserDashboardDriver):
            self._browser_driver = handler
            self._bind_browser_driver(handler)

    def _bind_browser_driver(self, driver: BrowserDashboardDriver) -> None:
        resolver = self._plugin_ui_resolver
        if resolver is None:
            return
        driver_id = id(driver)
        if self._plugin_ui_bound_drivers.get(driver_id) is driver:
            return
        driver.bind_plugin_ui(resolver)
        self._plugin_ui_bound_drivers[driver_id] = driver

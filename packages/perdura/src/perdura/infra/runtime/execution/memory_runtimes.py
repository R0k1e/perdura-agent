"""Context-owned memory views share one serialized physical owner directory."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Protocol

from anyio import Lock, fail_after
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFileEvidence,
    MemoryFilesystemPort,
    MemoryFilesystemResource,
    MemoryRuntime,
)
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.context_memory_access import (
    ContextMemoryAccess,
    MemoryCaller,
    NativeMemoryCaller,
)
from perdura.app.plugin_host.product_assembly import ProductAssemblyKind
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.memory.message_recall import MemoryRecallPolicy
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, PluginName, PrincipalId, RunId

RECALL_POLICY_CONFIG_NAMES: Mapping[str, str] = {
    "recall_score_threshold": "score_threshold",
    "recall_hit_limit": "hit_limit",
    "recall_search_fanout": "search_fanout",
    "recall_query_char_limit": "query_char_limit",
}


class MemoryPluginRuntime(Protocol):
    @property
    def registry(self) -> PluginRegistry: ...


class MemoryRuntimeMaterializer(Protocol):
    async def ensure(self, configuration: ResolvedContext) -> None: ...
    def runtime_for(self, configuration: ResolvedContext) -> MemoryPluginRuntime: ...


class MemoryRuntimeResolver(Protocol):
    """Exact Context memory providers and current access for this call."""

    @property
    def owners(self) -> tuple[ContextId, ...]: ...
    async def authorize(self, owner: ContextId, access: FileAccess) -> None: ...
    def __call__(self, owner: ContextId) -> MemoryRuntime | None: ...


@dataclass(frozen=True)
class BoundMemory:
    runtimes: Mapping[ContextId, MemoryRuntime]
    recall_policy: MemoryRecallPolicy


@dataclass
class _MemoryInitialization:
    initialized: bool = False


class SerializedMemoryRuntime:
    def __init__(self, runtime: MemoryRuntime, owner: ContextId, lock: Lock) -> None:
        self._runtime = runtime
        self._owner = owner
        self._lock = lock
        self._initialization = _MemoryInitialization()

    @property
    def name(self) -> str:
        return self._runtime.name

    @property
    def root(self) -> Path:
        return self._runtime.root

    @property
    def injection_rule(self) -> str:
        return self._runtime.injection_rule

    def is_available(self) -> bool:
        return self._runtime.is_available()

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        runtime = SerializedMemoryRuntime(
            self._runtime.with_filesystem(filesystem), self._owner, self._lock
        )
        runtime._initialization = self._initialization
        return runtime

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        if context_id != self._owner:
            raise ValueError("A memory view cannot change its Context owner")
        return SerializedMemoryRuntime(
            self._runtime.bind_runtime(root=root, context_id=context_id),
            context_id,
            self._lock,
        )

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        return SerializedMemoryRuntime(
            self._runtime.with_plugin_configuration(values), self._owner, self._lock
        )

    async def initialize(self) -> None:
        async with self._lock:
            await self._initialize()

    async def _initialize(self) -> None:
        if not self._initialization.initialized:
            await self._runtime.initialize()
            self._initialization.initialized = True

    async def shutdown(self) -> None:
        async with self._lock:
            await self._runtime.shutdown()

    async def upsert(self, record: MemoryRecord) -> str:
        async with self._lock:
            await self._initialize()
            return await self._runtime.upsert(record)

    async def get(self, path: str) -> MemoryRecord:
        async with self._lock:
            await self._initialize()
            return await self._runtime.get(path)

    async def delete(self, path: str) -> bool:
        async with self._lock:
            await self._initialize()
            return await self._runtime.delete(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        async with self._lock:
            await self._initialize()
            return await self._runtime.search(
                query, filters=filters, limit=limit, offset=offset
            )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        async with self._lock:
            await self._initialize()
            return await self._runtime.build_context_snapshot()

    def shown_root_index_grant(self) -> tuple[str, str] | None:
        return (
            self._runtime.shown_root_index_grant()
            if isinstance(self._runtime, MemoryFileEvidence)
            else None
        )

    def mutated_index_names(self) -> tuple[str, ...]:
        return (
            self._runtime.mutated_index_names()
            if isinstance(self._runtime, MemoryFileEvidence)
            else ()
        )


@dataclass
class _HeldMemory:
    owner: ContextId
    runtime: MemoryRuntime | None
    policy: MemoryRecallPolicy
    resource: MemoryFilesystemResource | None = None
    initialization_failed: bool = False
    closed: bool = False


@dataclass(frozen=True)
class AuthorizedMemoryRuntime:
    runtime: MemoryRuntime
    owner: ContextId
    run: MemoryCaller
    access: ContextMemoryAccess
    resource: MemoryFilesystemResource

    async def prepare_access(self, access: FileAccess) -> MemoryAccessTarget:
        self.resource.require_current()
        prepared = await self.access.prepare(
            self.run, self.owner, self.resource, access
        )
        self.resource.require_current()
        return prepared

    @asynccontextmanager
    async def _hold(self, access: FileAccess) -> AsyncIterator[MemoryRuntime]:
        prepared = await self.prepare_access(access)
        async with self.access.hold(
            self.run, self.owner, access, prepared=prepared, resource=self.resource
        ) as filesystem:
            self.resource.require_current()
            yield self.runtime.with_filesystem(filesystem)
            self.resource.require_current()

    @asynccontextmanager
    async def hold_access(
        self, access: FileAccess, prepared: MemoryAccessTarget
    ) -> AsyncIterator[None]:
        async with self.access.hold(
            self.run, self.owner, access, prepared=prepared, resource=self.resource
        ):
            self.resource.require_current()
            yield
            self.resource.require_current()

    async def read_evidence(self, path: str) -> str:
        prepared = await self.prepare_access(FileAccess.READ_ONLY)
        async with self.access.hold(
            self.run,
            self.owner,
            FileAccess.READ_ONLY,
            prepared=prepared,
            resource=self.resource,
        ) as filesystem:
            return filesystem.read_text(self.root / path)

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        raise RuntimeError(
            "An authorized memory resource owns its operation capability"
        )

    @property
    def name(self) -> str:
        return self.runtime.name

    @property
    def root(self) -> Path:
        return self.runtime.root

    @property
    def injection_rule(self) -> str:
        return self.runtime.injection_rule

    def is_available(self) -> bool:
        return self.runtime.is_available()

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        if context_id != self.owner or root != self.root:
            raise ValueError("An authorized memory view cannot change its resource")
        return self

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        raise RuntimeError(
            "An admitted Run cannot reconfigure its bound memory provider"
        )

    async def initialize(self) -> None:
        raise RuntimeError("Memory provider lifetime belongs to the Host")

    async def shutdown(self) -> None:
        raise RuntimeError("Memory provider lifetime belongs to the Host")

    async def upsert(self, record: MemoryRecord) -> str:
        async with self._hold(FileAccess.READ_WRITE) as runtime:
            return await runtime.upsert(record)

    async def delete(self, path: str) -> bool:
        async with self._hold(FileAccess.READ_WRITE) as runtime:
            return await runtime.delete(path)

    async def get(self, path: str) -> MemoryRecord:
        async with self._hold(FileAccess.READ_ONLY) as runtime:
            return await runtime.get(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        async with self._hold(FileAccess.READ_ONLY) as runtime:
            return await runtime.search(
                query, filters=filters, limit=limit, offset=offset
            )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        async with self._hold(FileAccess.READ_ONLY) as runtime:
            return await runtime.build_context_snapshot()

    def shown_root_index_grant(self) -> tuple[str, str] | None:
        return (
            self.runtime.shown_root_index_grant()
            if isinstance(self.runtime, MemoryFileEvidence)
            else None
        )

    def mutated_index_names(self) -> tuple[str, ...]:
        return (
            self.runtime.mutated_index_names()
            if isinstance(self.runtime, MemoryFileEvidence)
            else ()
        )


@dataclass
class _OperatorMemoryAuthority:
    principal: PrincipalId
    active: bool = True

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        if not self.active:
            raise PermissionError("Operator memory observation has ended")
        if requirement.level is PermissionLevel.READ_WRITE:
            raise PermissionError(
                "Operator memory observation cannot mutate its filesystem"
            )


@dataclass(frozen=True)
class OperatorMemoryRuntime:
    """An authenticated operator's read capability, with the same held I/O boundary."""

    runtime: MemoryRuntime
    resource: MemoryFilesystemResource
    principal: PrincipalId

    @property
    def name(self) -> str:
        return self.runtime.name

    @property
    def root(self) -> Path:
        return self.runtime.root

    @property
    def injection_rule(self) -> str:
        return self.runtime.injection_rule

    def is_available(self) -> bool:
        return self.runtime.is_available()

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        raise PermissionError("Operator memory capability cannot be rebound")

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        raise PermissionError("Operator memory capability cannot change its store")

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        raise PermissionError("Operator memory reads cannot reconfigure the provider")

    async def initialize(self) -> None:
        raise RuntimeError("Memory provider lifetime belongs to the Host")

    async def shutdown(self) -> None:
        raise RuntimeError("Memory provider lifetime belongs to the Host")

    @asynccontextmanager
    async def _hold(self) -> AsyncIterator[MemoryRuntime]:
        authority = _OperatorMemoryAuthority(self.principal)
        filesystem = self.resource.filesystem(authority)
        try:
            yield self.runtime.with_filesystem(filesystem)
        finally:
            authority.active = False
            filesystem.close()

    async def upsert(self, record: MemoryRecord) -> str:
        raise PermissionError("Operator memory observation is read-only")

    async def delete(self, path: str) -> bool:
        raise PermissionError("Operator memory observation is read-only")

    async def get(self, path: str) -> MemoryRecord:
        async with self._hold() as runtime:
            return await runtime.get(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        async with self._hold() as runtime:
            return await runtime.search(
                query, filters=filters, limit=limit, offset=offset
            )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        async with self._hold() as runtime:
            return await runtime.build_context_snapshot()


class RunMemoryResolver:
    def __init__(
        self,
        memory: BoundMemory | None,
        *,
        run: MemoryCaller,
        access: ContextMemoryAccess,
    ) -> None:
        self._memory = memory
        self._run = run
        self._access = access

    @property
    def owners(self) -> tuple[ContextId, ...]:
        return () if self._memory is None else tuple(self._memory.runtimes)

    def __call__(self, owner: ContextId) -> MemoryRuntime | None:
        return None if self._memory is None else self._memory.runtimes.get(owner)

    async def authorize(self, owner: ContextId, access: FileAccess) -> None:
        if owner not in self.owners:
            raise PermissionError("Memory owner has no bound explicit resource grant")
        await self._access.authorize(self._run, owner, access)


class MemoryRuntimes:
    def __init__(
        self,
        *,
        materializer: MemoryRuntimeMaterializer,
        access: ContextMemoryAccess,
        secret_backend: SecretOperationPort,
        directories: ContextDirectories,
        cleanup_timeout_seconds: float,
        stop_clock: SharedStopClock | None = None,
    ) -> None:
        if cleanup_timeout_seconds <= 0:
            raise ValueError("Memory cleanup timeout must be positive")
        self._cleanup_timeout_seconds = cleanup_timeout_seconds
        self._stop_clock = stop_clock
        self._materializer = materializer
        self._access = access
        self._secret_backend = secret_backend
        self._directories = directories
        self._held: dict[str, _HeldMemory] = {}
        self._runs: dict[tuple[ContextId, RunId], BoundMemory | None] = {}
        # Workspaces on one existing folder share its store; writes serialize
        # per store root rather than per owner.
        self._root_locks: dict[Path, Lock] = {}
        self._binding_lock = Lock()
        self._resources = AsyncExitStack()
        self._active = False

    async def __aenter__(self) -> MemoryRuntimes:
        if self._active:
            raise ValueError("Memory runtime lifetime is already open")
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
        primary_failure: BaseException | None = exc
        cleanup_failures: list[Exception] = []
        try:
            await self._resources.__aexit__(exc_type, exc, traceback)
        except BaseException as error:
            primary_failure = error
            raise
        finally:
            for held in self._held.values():
                if held.resource is not None:
                    try:
                        held.resource.close()
                    except Exception as error:
                        if primary_failure is not None:
                            primary_failure.add_note(
                                f"Memory resource cleanup failed: {error}"
                            )
                        else:
                            cleanup_failures.append(error)
            self._held.clear()
            self._runs.clear()
            self._root_locks.clear()
            if cleanup_failures:
                raise ExceptionGroup("Memory resource cleanup failed", cleanup_failures)

    def _provider(
        self, configuration: ResolvedContext
    ) -> tuple[MemoryRuntime, MemoryRecallPolicy] | None:
        registry = self._materializer.runtime_for(configuration).registry
        if len(registry.memory_providers) > 1:
            raise ValueError("Context memory requires one effective memory provider")
        runtime = registry.resolve_product_runtime(
            kind=ProductAssemblyKind.MEMORY, selected_name=""
        )
        if runtime is None:
            return None
        values = project_context_runtime_config(
            PluginName(runtime.name),
            configuration=configuration,
            registry=registry,
            secret_backend=self._secret_backend,
        ).read_plugin_config_payload()
        policy = MemoryRecallPolicy.model_validate(
            {
                field: values[name]
                for name, field in RECALL_POLICY_CONFIG_NAMES.items()
                if name in values
            }
        )
        return runtime.with_plugin_configuration(values), policy

    async def ensure(self, configuration: ResolvedContext) -> _HeldMemory:
        """Prepare bound metadata; actual operations initialize the owner once."""

        if not self._active:
            raise ValueError("Memory binding requires an open Host lifetime")
        await self._materializer.ensure(configuration)
        key = configuration.model_dump_json()
        async with self._binding_lock:
            if key in self._held:
                return self._held[key]
            configured = self._provider(configuration)
            owner = configuration.lineage[-1].context_id
            if configured is None:
                held = _HeldMemory(owner, None, MemoryRecallPolicy())
            else:
                prototype, policy = configured
                root = self._directories.memory(owner)
                lock = self._root_locks.setdefault(root.resolve(), Lock())
                runtime = SerializedMemoryRuntime(
                    prototype.bind_runtime(
                        root=root,
                        context_id=owner,
                    ),
                    owner,
                    lock,
                )
                resource = self._access.bind_resource(owner, root)
                held = _HeldMemory(owner, runtime, policy, resource=resource)
                self._resources.push_async_callback(self._shutdown_held, held)
            self._held[key] = held
            return held

    def operator_runtime_for(
        self, configuration: ResolvedContext, principal: PrincipalId
    ) -> MemoryRuntime | None:
        held = self._held.get(configuration.model_dump_json())
        if held is None or held.runtime is None:
            return None
        if held.resource is None or held.closed:
            raise RuntimeError("Memory provider resource is unavailable")
        return OperatorMemoryRuntime(held.runtime, held.resource, principal)

    def is_bound(self, configuration: ResolvedContext) -> bool:
        held = self._held.get(configuration.model_dump_json())
        if held is not None and held.initialization_failed:
            raise RuntimeError("Context memory provider initialization failed")
        return held is not None and not held.closed

    async def _shutdown(self, runtime: MemoryRuntime) -> None:
        with fail_after(
            unwind_seconds(self._stop_clock, self._cleanup_timeout_seconds),
            shield=True,
        ):
            await runtime.shutdown()

    async def _shutdown_held(self, held: _HeldMemory) -> None:
        if held.closed:
            return
        if held.runtime is not None:
            await self._shutdown(held.runtime)
        if held.resource is not None:
            held.resource.close()
        held.closed = True

    async def release_context(self, context_id: ContextId) -> None:
        """Release this owner's provider bindings, retaining stores and other owners."""
        async with self._binding_lock:
            failures: list[Exception] = []
            for key, held in tuple(self._held.items()):
                if held.owner != context_id:
                    continue
                try:
                    await self._shutdown_held(held)
                except Exception as error:
                    failures.append(error)
                else:
                    del self._held[key]
            if failures:
                raise ExceptionGroup("Context memory release failed", failures)
            for key in tuple(self._runs):
                if key[0] == context_id:
                    del self._runs[key]

    async def binding(self, run: RunRecord) -> BoundMemory | None:
        memory = await self._binding(run)
        self._runs[(run.invocation.context_id, run.invocation.run_id)] = memory
        return memory

    async def native_binding(self, caller: NativeMemoryCaller) -> BoundMemory | None:
        """Bind an Inference or call without creating a Run memory identity."""
        return await self._binding(caller)

    async def native_resolver(self, caller: NativeMemoryCaller) -> RunMemoryResolver:
        return RunMemoryResolver(
            await self.native_binding(caller), run=caller, access=self._access
        )

    async def _binding(self, run: MemoryCaller) -> BoundMemory | None:
        memory_owner = (
            run.configuration.workspace_id or run.configuration.lineage[0].context_id
        )
        authorized = await self._access.authorize(
            run, memory_owner, FileAccess.READ_ONLY
        )
        own = await self.ensure(authorized)
        runtimes: dict[ContextId, MemoryRuntime] = {}
        if own.runtime is not None:
            if own.resource is None:
                raise RuntimeError("Bound memory has no acquired resource")
            runtimes[memory_owner] = AuthorizedMemoryRuntime(
                own.runtime, memory_owner, run, self._access, own.resource
            )
        for target in await self._access.targets(run):
            if target == memory_owner:
                continue
            configuration = await self._access.authorize(
                run, target, FileAccess.READ_ONLY
            )
            if configuration.lineage[-1].context_id != target:
                raise ValueError(
                    "Memory authorization returned another Context configuration"
                )
            held = await self.ensure(configuration)
            if held.runtime is not None:
                if held.resource is None:
                    raise RuntimeError("Bound memory has no acquired resource")
                runtimes[target] = AuthorizedMemoryRuntime(
                    held.runtime, target, run, self._access, held.resource
                )
        return BoundMemory(MappingProxyType(runtimes), own.policy) if runtimes else None

    def bound(self, *, context_id: ContextId, run_id: RunId) -> BoundMemory | None:
        key = (context_id, run_id)
        if key not in self._runs:
            raise RuntimeError("Run memory must be bound before execution")
        return self._runs[key]

    def resolver(self, run: RunRecord) -> RunMemoryResolver:
        return RunMemoryResolver(
            self.bound(
                context_id=run.invocation.context_id, run_id=run.invocation.run_id
            ),
            run=run,
            access=self._access,
        )

    async def memory_root(self, run: RunRecord) -> str | None:
        await self._materializer.ensure(run.configuration)
        if self._provider(run.configuration) is None:
            return None
        return self._directories.memory_relative(
            run.configuration.workspace_id or run.configuration.lineage[0].context_id
        )

    def shown_root_index_grants(self, run: RunRecord) -> tuple[tuple[str, str], ...]:
        memory = self.bound(
            context_id=run.invocation.context_id, run_id=run.invocation.run_id
        )
        if memory is None:
            return ()
        grants: list[tuple[str, str]] = []
        for runtime in memory.runtimes.values():
            if isinstance(runtime, MemoryFileEvidence):
                grant = runtime.shown_root_index_grant()
                if grant is not None:
                    grants.append(grant)
        return tuple(grants)

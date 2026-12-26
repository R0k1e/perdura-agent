"""The one environment manager -- and so the one lock -- per runtime root.

``TaskEnvironmentManager`` serializes provision and reclaim of one runtime
root with an ``anyio.Lock`` it owns, which only serializes callers that share
the manager object. This registry is the single holder: every consumer of a
runtime root asks it for the manager. It also holds the one sealed runtime
every manager provisions on.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from perdura.abi.plugin.permission import PythonEnvironmentPermissionObject
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.task_environment import (
    EnvironmentChange,
    SealedRuntime,
    TaskEnvironmentCommandRunner,
    TaskEnvironmentManager,
    TaskEnvironmentProvision,
    TaskEnvironmentSeed,
    TreeDiscardPort,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.primitive.identities import ContextId, InstanceId


class TaskEnvironmentRegistry:
    """Resolve one runtime root to the one manager that owns it."""

    def __init__(
        self,
        *,
        seed: TaskEnvironmentSeed,
        runner: TaskEnvironmentCommandRunner,
        shared_cache: SharedTaskEnvironmentCache,
        discard: TreeDiscardPort,
    ) -> None:
        self._runtime = SealedRuntime(
            seed=seed, runner=runner, shared_cache=shared_cache
        )
        self._runner = runner
        self._discard = discard
        self._managers: dict[Path, TaskEnvironmentManager] = {}

    def manager_for(self, runtime_root: Path) -> TaskEnvironmentManager:
        """Return the manager of this runtime root, creating it at most once."""

        resolved = runtime_root.resolve()
        manager = self._managers.get(resolved)
        if manager is None:
            manager = TaskEnvironmentManager(
                resolved,
                runtime=self._runtime,
                runner=self._runner,
                discard=self._discard,
            )
            self._managers[resolved] = manager
        return manager

    async def ensure(
        self,
        *,
        runtime_root: Path,
        shared_dir: Path,
        context_id: ContextId,
    ) -> TaskEnvironmentProvision:
        """Provision one environment through the manager that owns it."""

        return await self.manager_for(runtime_root).ensure(
            context_id=context_id, shared_dir=shared_dir
        )

    def _manager_for_environment(
        self, environment_root: Path
    ) -> TaskEnvironmentManager:
        selected = next(
            (
                manager
                for manager in self._managers.values()
                if manager.runtime_root == environment_root
            ),
            None,
        )
        if selected is None:
            raise PermissionError(
                "Python environment was not constructed by this Host owner"
            )
        return selected

    def require_identity(
        self, *, instance_id: InstanceId, context_id: ContextId, environment_root: Path
    ) -> PythonEnvironmentPermissionObject:
        birth = self._manager_for_environment(environment_root).require_birth(
            context_id
        )
        return birth.permission_object(instance_id)

    @asynccontextmanager
    async def lease(
        self,
        *,
        environment_root: Path,
        expected: PythonEnvironmentPermissionObject,
        changes: bool,
    ) -> AsyncIterator[EnvironmentChange]:
        manager = self._manager_for_environment(environment_root)
        async with manager.lease(
            context_id=expected.context_id,
            expected_birth=expected.environment_identity,
            changes=changes,
        ) as change:
            yield change

    async def reclaim(self, runtime_root: Path) -> None:
        """Discard this Context's venv through the manager that owns it."""

        await self.manager_for(runtime_root).reclaim()

    async def evict(
        self, runtime_root: Path, still_closed: Callable[[], Awaitable[bool]]
    ) -> bool:
        """Record and discard a closed Context's venv through its manager."""

        return await self.manager_for(runtime_root).evict(still_closed)

    def sealed_runtime_roots(self, runtime_root: Path) -> tuple[Path, ...]:
        """The sealed runtimes a sandbox of this runtime root must be able to read."""

        del runtime_root
        return self._runtime.proven_entries()

    async def require_python_runtime_source(self) -> PythonRuntimeSource:
        """Return only the source the single sealed runtime owner has prepared."""
        return await self._runtime.require_python_runtime_source()

    def sealed_runtime_distributions(self) -> frozenset[str]:
        """The distributions whose modules a sandbox child loads from the runtime."""

        return self._runtime.distributions()


__all__ = ["TaskEnvironmentRegistry"]

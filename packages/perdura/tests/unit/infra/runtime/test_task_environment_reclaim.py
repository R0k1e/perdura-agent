"""Reclaim of a Context environment, and native Run completion beside it.

The public contract is a venv path free at once, its tree waiting in the
Instance cache's discarded area, and the sealed runtime untouched. These cases
drive the manager and registry against tmp_path trees; they do not run uv.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_goal_completion import ContextGoalCompletion
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.bootstrap.context_run_completion import CompleteContextRun
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    runtime_environment_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_task_environments_root,
)
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.process.managed_process import ProcessOutput
from perdura.infra.runtime.context_goal_value_transfer import (
    FilesystemGoalResultTransfer,
)
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    TaskEnvironmentManager,
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import DISCARDED_AREA, InstanceCache
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import RunRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import ContextId, OccurredAt, RunId

_CONTEXT_ID = ContextId("environment/owner")
_RUN_ID = RunId("same-run")


class _UnusedSeed:
    async def identity(self) -> TaskEnvironmentSeedIdentity:
        raise AssertionError("reclaim must not build")

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        raise AssertionError("reclaim must not build")


class _UnusedRunner:
    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ProcessOutput:
        raise AssertionError("reclaim must not run a command")


class _RecordedDiscard:
    """The Host's discard port, renaming into a real Instance cache."""

    def __init__(self, cache: InstanceCache, instance_root: Path) -> None:
        self._cache = cache
        self._instance_root = instance_root
        self.keys: list[str] = []

    def discard(self, tree: Path) -> None:
        self.keys.append(self._cache.discard(tree, instance_root=self._instance_root))

    def discarded(self, key: str) -> Path:
        return self._cache.area(DISCARDED_AREA).entry(
            key,
        )


def _sealed_runtime(cache_root: Path) -> SealedRuntime:
    return SealedRuntime(
        seed=_UnusedSeed(),
        runner=_UnusedRunner(),
        shared_cache=SharedTaskEnvironmentCache(cache_root),
    )


def _plant_environment(environment_root: Path) -> Path:
    venv = runtime_environment_root(environment_root)
    venv.mkdir(parents=True)
    (venv / "marker").write_text("installed", encoding="utf-8")
    return venv


def _clone_is_present(environment_root: Path) -> bool:
    venv = runtime_environment_root(environment_root)
    return venv.exists() or venv.is_symlink()


def _clone_is_gone(environment_root: Path) -> bool:
    venv = runtime_environment_root(environment_root)
    return not venv.exists() and not venv.is_symlink()


async def test_reclaim_discards_the_venv_and_leaves_the_sealed_runtime(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    environment_root = context_environment_root(instance_root, _CONTEXT_ID)
    cache_root = instance_task_environments_root(instance_root)
    entry = cache_root / "sealed-runtime"
    entry.mkdir(parents=True)
    (entry / "kept").write_text("runtime", encoding="utf-8")
    _plant_environment(environment_root)

    with InstanceCache.open(instance_cache_root(instance_root)) as cache:
        discard = _RecordedDiscard(cache, instance_root)
        await TaskEnvironmentManager(
            environment_root,
            runtime=_sealed_runtime(cache_root),
            runner=_UnusedRunner(),
            discard=discard,
        ).reclaim()

        (key,) = discard.keys
        assert _clone_is_gone(environment_root)
        assert (discard.discarded(key) / "marker").read_text(
            encoding="utf-8"
        ) == "installed"
    assert (entry / "kept").read_text(encoding="utf-8") == "runtime"


async def test_reclaim_of_a_missing_venv_discards_nothing(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"
    environment_root = context_environment_root(instance_root, _CONTEXT_ID)

    with InstanceCache.open(instance_cache_root(instance_root)) as cache:
        discard = _RecordedDiscard(cache, instance_root)
        await TaskEnvironmentManager(
            environment_root,
            runtime=_sealed_runtime(tmp_path / "cache"),
            runner=_UnusedRunner(),
            discard=discard,
        ).reclaim()

    assert discard.keys == []
    assert _clone_is_gone(environment_root)


async def test_reclaim_discards_a_directory_a_symlink_and_a_file(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    target = tmp_path / "elsewhere"
    target.mkdir()
    shapes = {
        ContextId("directory"): lambda venv: venv.mkdir(parents=True),
        ContextId("link"): lambda venv: (
            venv.parent.mkdir(parents=True),
            venv.symlink_to(target, target_is_directory=True),
        ),
        ContextId("file"): lambda venv: (
            venv.parent.mkdir(parents=True),
            venv.write_text("not a directory", encoding="utf-8"),
        ),
    }
    with InstanceCache.open(instance_cache_root(instance_root)) as cache:
        registry = _registry(tmp_path / "cache", _RecordedDiscard(cache, instance_root))
        for context_id, plant in shapes.items():
            environment_root = context_environment_root(instance_root, context_id)
            plant(runtime_environment_root(environment_root))
            await registry.reclaim(environment_root)
            assert _clone_is_gone(environment_root)
    assert target.is_dir()


def _registry(cache_root: Path, discard: _RecordedDiscard) -> TaskEnvironmentRegistry:
    return TaskEnvironmentRegistry(
        seed=_UnusedSeed(),
        runner=_UnusedRunner(),
        shared_cache=SharedTaskEnvironmentCache(cache_root),
        discard=discard,
    )


class _ReleaseProvider:
    """A Plugin lifecycle port installed through the real driver registry."""

    def __init__(self, runtime_root: Path, *, fail: bool = False):
        self.runtime_root = runtime_root
        self.fail = fail
        self.released: list[tuple[ContextId, RunId]] = []

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return (
            KernelOperationRegistration(
                name="test.environment", provider=self.unused_operation
            ),
        )

    async def shutdown(self) -> None:
        return None

    async def unused_operation(self) -> object:
        raise AssertionError("Reclaim must not dispatch an operation")

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None:
        assert _clone_is_present(self.runtime_root)
        self.released.append((context_id, run_id))
        if self.fail:
            raise OSError("Driver release failed")


class _Snapshots:
    def __init__(
        self, state: ContextState, runtime_root: Path, provider: _ReleaseProvider
    ):
        self.state = state
        self.runtime_root = runtime_root
        self.provider = provider
        self.completed_reads: list[ContextId] = []

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def read_goal_creator_operation(self, context_id, operation_id):
        raise AssertionError("This Context has no creator Operation to read")

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert _clone_is_present(self.runtime_root)
        assert self.provider.released
        assert all(
            pair == (context_id, self.state.runs[0].invocation.run_id)
            for pair in self.provider.released
        )
        self.completed_reads.append(context_id)
        return self.resident_state(context_id)


class _UnusedCommands:
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        raise AssertionError("A directly admitted Run has no caller Handle to complete")


class _PreparedRuntime:
    def __init__(self, configuration: ResolvedContext, view: ContextPluginRuntimeView):
        self.configuration = configuration
        self.view = view

    async def ensure(self, configuration: ResolvedContext) -> None:
        assert configuration == self.configuration

    def runtime_for(self, configuration: ResolvedContext) -> ContextPluginRuntimeView:
        assert configuration == self.configuration
        return self.view

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        await self.runtime_for(configuration).driver_registry.release_run(
            context_id, run_id
        )


def _completion(
    instance_root: Path, *, fail_release: bool = False
) -> tuple[CompleteContextRun, RunRecord, Path, _Snapshots, _ReleaseProvider]:
    state = long_context(runs=2, steps_per_run=1, messages_per_run=0).state
    run = state.runs[0]
    runtime_root = context_environment_root(instance_root, run.invocation.context_id)
    _plant_environment(runtime_root)
    provider = _ReleaseProvider(runtime_root, fail=fail_release)
    dispatcher = VFSDispatcher()
    drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    drivers.install_execution_registrar(
        provider,
        owner="environment-reclaim-test",
        scope=(OwnerScopeKind.INSTANCE, "environment-reclaim-test"),
    )
    view = ContextPluginRuntimeView(
        registry=PluginRegistry(),
        driver_registry=drivers,
        dispatcher=dispatcher,
        package_roots=(),
    )
    snapshots = _Snapshots(state, runtime_root, provider)
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        snapshots,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=_PreparedRuntime(run.configuration, view),
    )
    complete = ContextGoalCompletion(
        contexts=snapshots,
        commands=_UnusedCommands(),
        coordinator=coordinator,
        deadline=lambda: create_local_deadline(10),
        return_values=FilesystemGoalResultTransfer(
            instance_root, lambda: OccurredAt(1)
        ),
    )

    callback = CompleteContextRun(queries, complete)
    return callback, run, runtime_root, snapshots, provider


async def test_native_completion_releases_the_runs_drivers_and_keeps_the_environment(
    tmp_path: Path,
) -> None:
    callback, run, environment_root, snapshots, provider = _completion(tmp_path)
    cache = instance_task_environments_root(tmp_path) / "kept"
    cache.mkdir(parents=True)
    (cache / "marker").write_text("shared", encoding="utf-8")

    await callback(run)

    assert provider.released == [(run.invocation.context_id, run.invocation.run_id)]
    assert _clone_is_present(environment_root)
    assert snapshots.completed_reads == [run.invocation.context_id]
    assert (cache / "marker").read_text(encoding="utf-8") == "shared"


async def test_unsettled_native_completion_preserves_all_leases(tmp_path: Path) -> None:
    callback, _, environment_root, snapshots, provider = _completion(tmp_path)
    active = snapshots.state.runs[1]

    with pytest.raises(ValueError, match="settled Run"):
        await callback(active)

    assert _clone_is_present(environment_root)
    assert provider.released == []
    assert snapshots.completed_reads == []


async def test_failed_driver_release_blocks_completion_and_keeps_the_environment(
    tmp_path: Path,
) -> None:
    callback, run, environment_root, snapshots, provider = _completion(
        tmp_path, fail_release=True
    )

    with pytest.raises(OSError, match="Driver release failed"):
        await callback(run)

    assert provider.released == [(run.invocation.context_id, run.invocation.run_id)]
    assert _clone_is_present(environment_root)
    assert snapshots.completed_reads == []


async def test_failed_driver_release_can_retry_before_completion(
    tmp_path: Path,
) -> None:
    callback, run, environment_root, snapshots, provider = _completion(
        tmp_path, fail_release=True
    )
    with pytest.raises(OSError, match="Driver release failed"):
        await callback(run)
    assert snapshots.completed_reads == []
    provider.fail = False
    await callback(run)
    assert provider.released == [(run.invocation.context_id, run.invocation.run_id)] * 2
    assert _clone_is_present(environment_root)
    assert snapshots.completed_reads == [run.invocation.context_id]

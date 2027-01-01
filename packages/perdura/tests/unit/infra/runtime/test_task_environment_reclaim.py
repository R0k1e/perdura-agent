"""Reclaim of a Context environment.

The public contract is a venv path free at once, its tree waiting in the
Instance cache's discarded area, and the sealed runtime untouched. These cases
drive the manager and registry against tmp_path trees; they do not run uv.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.workdir import runtime_environment_root
from perdura.infra.persistence.context.layout import context_environment_root
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_task_environments_root,
)
from perdura.infra.process.managed_process import ProcessOutput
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
from perdura.primitive.identities import ContextId

_CONTEXT_ID = ContextId("environment/owner")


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

"""Real uv coverage for the sealed runtime and the Context environments on it.

Installation scenarios count a PATH-shadowing `uv` wrapper's log, so "no real
uv invocation occurred" is an observation of the executed command set rather
than an inference from elapsed time. Proof memoization and in-flight joining
use a recording seed and runner: their observations concern proof calls and
filesystem walks, without installing a runtime.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import pytest
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from helpers.task_environment_workspace import (
    PERDURA_PROFILE_CACHE_KEY,
    FixtureWorkspace,
    build_counts,
    build_uv_wrapper,
    create_venv,
    run_uv_lock,
    write_fixture_workspace,
)
from helpers.work_counters import count_path_calls
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.sandbox import ProcessMode
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_runtime_root,
    runtime_environment_root,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessOutput,
    ProcessRegistry,
)
from perdura.infra.runtime.concurrent_preparation import ConcurrentPreparation
from perdura.infra.runtime.execution import task_environment
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    SealedRuntimeDamaged,
    TaskEnvironmentManager,
    TaskEnvironmentProvision,
    TaskEnvironmentSeedIdentity,
    UvWorkspaceTaskEnvironmentSeed,
    publish_shared_task_environment,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.sandbox.process_launch import (
    find_environment_python,
    find_venv_python,
    resolve_python_runtime_ro_paths,
)
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import ContextId, RunId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_CONCURRENT_PARTICIPANTS = 12
_SEQUENTIAL_TASKS = 4
_IMPORT_PROBE = (
    "from pathlib import Path; "
    "import perdura.infra.runtime.sandbox.bootstrap as bootstrap; "
    "print(Path(bootstrap.__file__).resolve())"
)


def _runtime_identity(label: str) -> str:
    return derive_run_runtime_identity(
        ContextId("context-environment-lifecycle"), RunId(label), 1
    )


_PROBE_SOURCE = '''"""Provision one Task environment in its own OS process."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    TaskEnvironmentManager,
    TaskEnvironmentSeedIdentity,
    UvWorkspaceTaskEnvironmentSeed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.sandbox.process_launch import find_venv_python


class NothingToDiscard:
    def discard(self, tree: Path) -> None:
        raise AssertionError(f"a fresh environment discards nothing: {tree}")


from perdura.primitive.identities import ContextId


async def main() -> None:
    workspace, cache_root, runtime_root, shared_dir = (
        Path(value) for value in sys.argv[1:5]
    )
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            await TaskEnvironmentManager(
                runtime_root,
                runtime=SealedRuntime(
                    seed=UvWorkspaceTaskEnvironmentSeed(workspace, runner=registry),
                    runner=registry,
                    shared_cache=SharedTaskEnvironmentCache(cache_root),
                ),
                runner=registry,
                discard=NothingToDiscard(),
            ).ensure(shared_dir=shared_dir, context_id=ContextId(runtime_root.parent.name))
        finally:
            await registry.shutdown_all()
    interpreter = find_venv_python(runtime_root)
    sys.stdout.write(
        json.dumps(
            {
                "selector_target": str((runtime_root / ".venv").resolve()),
                "interpreter": None if interpreter is None else str(interpreter),
            }
        )
    )


anyio.run(main)
'''


_ABRUPT_DEATH_SOURCE = '''"""Die holding one identity's build lock, with nothing published."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import anyio
from perdura.infra.runtime.execution.task_environment import (
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)


async def main() -> None:
    cache_root, perdura, perdura_abi = sys.argv[1:4]
    identity = TaskEnvironmentSeedIdentity(perdura=perdura, perdura_abi=perdura_abi)
    cache = SharedTaskEnvironmentCache(Path(cache_root))
    async with cache.build_lock(identity):
        staging = cache.open_staging(identity)
        staging.mkdir()
        (staging / "half-built").write_text("partial", encoding="utf-8")
        sys.stdout.write(str(staging))
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGKILL)


anyio.run(main)
'''


class _MoveAside:
    """Discard a replaced tree by one rename beside the test's own trees."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self.discarded: list[Path] = []

    def discard(self, tree: Path) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        target = self._directory / f"discarded-{len(self.discarded)}"
        tree.rename(target)
        self.discarded.append(target)


def _manager(
    runtime_root: Path,
    *,
    workspace: FixtureWorkspace,
    registry: ProcessRegistry,
    cache_root: Path,
    discard: _MoveAside | None = None,
) -> TaskEnvironmentManager:
    return TaskEnvironmentManager(
        runtime_root,
        runtime=SealedRuntime(
            seed=UvWorkspaceTaskEnvironmentSeed(workspace.root, runner=registry),
            runner=registry,
            shared_cache=SharedTaskEnvironmentCache(cache_root),
        ),
        runner=registry,
        discard=discard or _MoveAside(runtime_root.parent / "discarded"),
    )


def _sealed_runtime(cache_root: Path) -> Path:
    """The one published runtime under a test's cache root."""

    (entry,) = tuple(cache_root.glob("*/environment"))
    return entry


def _site_packages(environment_root: Path) -> Path:
    return next((environment_root / "lib").iterdir()) / "site-packages"


def _uv_subcommands(log_path: Path) -> tuple[str, ...]:
    if not log_path.is_file():
        return ()
    return tuple(
        line.split(" ", 1)[0]
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def _real_builds(log_path: Path) -> int:
    """Count seeded environments: one `uv sync` is one real build."""

    return _uv_subcommands(log_path).count("sync")


def _shadow_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir(exist_ok=True)
    command_log = tmp_path / "uv-commands.log"
    build_uv_wrapper(wrapper_directory, command_log)
    shadowed_path = f"{wrapper_directory}{os.pathsep}{os.environ.get('PATH', '')}"
    monkeypatch.setenv("PATH", shadowed_path)
    return command_log, shadowed_path


async def _assert_importable(runtime_root: Path, cache_root: Path) -> Path:
    """Import the bootstrap the way a sandbox child does: runtime first."""

    interpreter = find_venv_python(runtime_root)
    assert interpreter is not None, (
        f"selector resolves to no interpreter; runtime_root={str(runtime_root)!r}"
    )
    probe = await anyio.run_process(
        (str(interpreter), "-c", _IMPORT_PROBE),
        env=subprocess_environment(
            PYTHONPATH=str(_site_packages(_sealed_runtime(cache_root)))
        ),
        check=True,
    )
    return Path(probe.stdout.decode("utf-8", errors="strict").strip())


@pytest.mark.environment_install
async def test_a_fresh_context_gets_an_empty_venv_on_the_runtime_without_building(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    """A second Context creates only its empty venv; the runtime is not rebuilt.

    What the Context imports from perdura lives in the sealed runtime, and its
    own venv, inside its own root, holds nothing of it.
    """
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    cache_root = tmp_path / "shared-cache"
    shared_dir = tmp_path / "shared"

    first_root = tmp_path / "task-1" / "runtime"
    await _manager(
        first_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(shared_dir=shared_dir, context_id=ContextId((first_root).parent.name))

    command_log, _ = _shadow_uv(tmp_path, monkeypatch)
    second_root = tmp_path / "task-2" / "runtime"
    await _manager(
        second_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(shared_dir=shared_dir, context_id=ContextId((second_root).parent.name))
    second_target = (second_root / ".venv").resolve()

    assert _uv_subcommands(command_log) == ("venv",)
    assert second_target.is_relative_to(second_root.resolve())
    assert not (_site_packages(second_target) / "perdura").exists()
    imported = await _assert_importable(second_root, cache_root)
    assert imported.is_relative_to(_sealed_runtime(cache_root))


@pytest.mark.environment_install
async def test_prebuild_publishes_a_seed_that_both_entry_points_hold_to_the_host_import_path_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    """A prebuilt shared runtime serves Tasks without a private environment.

    Sharing adds no exemption to the refusals a private entry always had: an
    injected Host import path makes both the next prebuild and the next Task
    refuse rather than inherit it.
    """
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    cache_root = tmp_path / "shared-cache"

    def fixture_seed(runner: ProcessRegistry) -> UvWorkspaceTaskEnvironmentSeed:
        return UvWorkspaceTaskEnvironmentSeed(workspace.root, runner=runner)

    monkeypatch.setattr(
        task_environment, "production_task_environment_seed", fixture_seed
    )
    command_log, _ = _shadow_uv(tmp_path, monkeypatch)
    await publish_shared_task_environment(cache_root)
    await publish_shared_task_environment(cache_root)

    private_environments_before_task = tuple(cache_root.glob("*/.venv"))
    assert private_environments_before_task == ()
    assert _real_builds(command_log) == 1
    runtime_root = tmp_path / "task-1" / "runtime"
    await _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(
        shared_dir=tmp_path / "task-1" / "shared",
        context_id=ContextId(runtime_root.parent.name),
    )
    assert (await _assert_importable(runtime_root, cache_root)).is_relative_to(
        _sealed_runtime(cache_root)
    )
    assert _real_builds(command_log) == 1

    identity = await fixture_seed(process_registry).identity()
    site_packages = _site_packages(
        SharedTaskEnvironmentCache(cache_root).entry(identity)
    )
    # The runtime is sealed read-only; a privileged edit starts by undoing that.
    site_packages.chmod(0o755)
    (site_packages / "_perdura_kernel.pth").write_text(
        "/somewhere/else\n", encoding="utf-8"
    )

    second_root = tmp_path / "task-2" / "runtime"
    with pytest.raises(ValueError):
        await _manager(
            second_root,
            workspace=workspace,
            registry=process_registry,
            cache_root=cache_root,
        ).ensure(
            shared_dir=tmp_path / "task-2" / "shared",
            context_id=ContextId(second_root.parent.name),
        )
    with pytest.raises(ValueError):
        await publish_shared_task_environment(cache_root)


@pytest.mark.environment_install
async def test_one_tasks_write_reaches_neither_its_peer_nor_the_shared_entry(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """What is shared is the runtime, never a Context's environment."""
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    cache_root = tmp_path / "shared-cache"
    cache = SharedTaskEnvironmentCache(cache_root)
    identity = await UvWorkspaceTaskEnvironmentSeed(
        workspace.root, runner=process_registry
    ).identity()

    first_root = tmp_path / "task-1" / "runtime"
    second_root = tmp_path / "task-2" / "runtime"
    for runtime_root in (first_root, second_root):
        await _manager(
            runtime_root,
            workspace=workspace,
            registry=process_registry,
            cache_root=cache_root,
        ).ensure(
            shared_dir=runtime_root.parent / "shared",
            context_id=ContextId((runtime_root).parent.name),
        )

    first_target = (first_root / ".venv").resolve()
    second_target = (second_root / ".venv").resolve()
    private_marker = _site_packages(first_target) / "only_task_one.py"
    private_marker.write_text("VALUE = 'task-one'\n", encoding="utf-8")

    assert first_target != second_target
    assert not (_site_packages(second_target) / "only_task_one.py").exists()
    assert not (_site_packages(cache.entry(identity)) / "only_task_one.py").exists()
    imported = await _assert_importable(second_root, cache_root)
    assert imported.is_relative_to(cache.entry(identity))


@pytest.mark.environment_install
async def test_twelve_concurrent_processes_build_the_shared_entry_once(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """Twelve real OS processes race one empty cache; exactly one builds.

    Twelve independently launched processes, not twelve tasks in one event
    loop: an in-process lock would pass the second shape and still corrupt the
    first, which is the shape a wide xdist run actually produces.
    """
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    cache_root = tmp_path / "shared-cache"
    probe = tmp_path / "provision_probe.py"
    probe.write_text(_PROBE_SOURCE, encoding="utf-8")

    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir()
    command_log = tmp_path / "uv-commands.log"
    build_uv_wrapper(wrapper_directory, command_log)
    shadowed_path = f"{wrapper_directory}{os.pathsep}{os.environ.get('PATH', '')}"
    environment = subprocess_environment(
        also_forwarding=("UV_CACHE_DIR",),
        PATH=shadowed_path,
    )

    reports: list[dict[str, object]] = []

    async def provision(index: int) -> None:
        runtime_root = tmp_path / f"participant-{index}" / "runtime"
        completed = await anyio.run_process(
            (
                sys.executable,
                str(probe),
                str(workspace.root),
                str(cache_root),
                str(runtime_root),
                str(tmp_path / f"participant-{index}" / "shared"),
            ),
            env=environment,
            check=True,
        )
        reports.append(json.loads(completed.stdout.decode("utf-8")))

    async with anyio.create_task_group() as participants:
        for index in range(_CONCURRENT_PARTICIPANTS):
            participants.start_soon(provision, index)

    assert len(reports) == _CONCURRENT_PARTICIPANTS
    assert _real_builds(command_log) == 1, (
        "a shared cold start built more than once; "
        f"commands={_uv_subcommands(command_log)!r}"
    )
    identity = await UvWorkspaceTaskEnvironmentSeed(
        workspace.root, runner=process_registry
    ).identity()
    entry = SharedTaskEnvironmentCache(cache_root).entry(identity)
    targets = {str(report["selector_target"]) for report in reports}
    assert len(targets) == _CONCURRENT_PARTICIPANTS
    assert all(report["interpreter"] is not None for report in reports)
    for index in range(_CONCURRENT_PARTICIPANTS):
        runtime_root = tmp_path / f"participant-{index}" / "runtime"
        target = (runtime_root / ".venv").resolve()
        assert target.is_relative_to(runtime_root.resolve())
        imported = await _assert_importable(runtime_root, cache_root)
        assert imported.is_relative_to(entry)
    leftovers = tuple(
        candidate.name
        for candidate in entry.parent.iterdir()
        if candidate.name != entry.name
    )
    assert leftovers == (), f"the cache entry root holds partial builds; {leftovers!r}"


@pytest.mark.environment_install
async def test_many_tasks_build_one_environment_instead_of_one_each(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    """The before/after build count for N Tasks, measured in one run.

    "Before" is N Tasks that reach N separate cache roots, which is what a
    per-Task cache root -- and, equivalently, the per-Task build that preceded
    any cache -- costs. "After" is the same N Tasks reaching one root.
    """
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    command_log, _ = _shadow_uv(tmp_path, monkeypatch)

    for index in range(_SEQUENTIAL_TASKS):
        await _manager(
            tmp_path / f"private-{index}" / "runtime",
            workspace=workspace,
            registry=process_registry,
            cache_root=tmp_path / f"private-{index}" / "cache",
        ).ensure(
            shared_dir=tmp_path / f"private-{index}" / "shared",
            context_id=ContextId(
                (tmp_path / f"private-{index}" / "runtime").parent.name
            ),
        )
    unshared_builds = _real_builds(command_log)

    command_log.unlink()
    cache_root = tmp_path / "shared-cache"
    for index in range(_SEQUENTIAL_TASKS):
        await _manager(
            tmp_path / f"shared-{index}" / "runtime",
            workspace=workspace,
            registry=process_registry,
            cache_root=cache_root,
        ).ensure(
            shared_dir=tmp_path / f"shared-{index}" / "shared",
            context_id=ContextId(
                (tmp_path / f"shared-{index}" / "runtime").parent.name
            ),
        )
    shared_builds = _real_builds(command_log)

    assert unshared_builds == _SEQUENTIAL_TASKS
    assert shared_builds == 1


@pytest.mark.environment_install
async def test_a_builder_killed_before_publishing_blocks_no_later_builder(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A real SIGKILLed builder leaves a waiter a correct entry, not a corrupt one.

    The death is staged at the moment that produces the residue an abrupt death
    produces -- a lock held by a process that no longer exists, plus an
    unpublished staging directory -- rather than by racing a real `uv sync` to
    kill it mid-flight. Winning that race is not something a test can make
    deterministic: a build that finishes first turns the case into an ordinary
    reuse and the assertion into a coin flip. What the kill has to leave behind
    is identical either way, because publication is a single rename that has
    either happened or has not.
    """
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    cache_root = tmp_path / "shared-cache"
    cache = SharedTaskEnvironmentCache(cache_root)
    identity = await UvWorkspaceTaskEnvironmentSeed(
        workspace.root, runner=process_registry
    ).identity()
    probe = tmp_path / "abrupt_death_probe.py"
    probe.write_text(_ABRUPT_DEATH_SOURCE, encoding="utf-8")

    killed = await anyio.run_process(
        (
            sys.executable,
            str(probe),
            str(cache_root),
            identity.perdura,
            identity.perdura_abi,
        ),
        env=subprocess_environment(),
        check=False,
    )
    abandoned = Path(killed.stdout.decode("utf-8").strip())

    assert killed.returncode == -signal.SIGKILL
    assert abandoned.is_dir()
    assert not cache.entry(identity).exists()

    runtime_root = tmp_path / "task" / "runtime"
    await _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(
        shared_dir=tmp_path / "task" / "shared",
        context_id=ContextId((runtime_root).parent.name),
    )
    entry = cache.entry(identity)
    target = (runtime_root / ".venv").resolve()

    assert not abandoned.exists()
    assert [child.name for child in entry.parent.iterdir()] == [entry.name]
    assert target.is_relative_to(runtime_root.resolve())
    imported = await _assert_importable(runtime_root, cache_root)
    assert imported.is_relative_to(entry)


# --- folded from test_task_environment_cache_reuse.py ---


async def _sync_with_profile(root: Path, environment_root: Path, profile: str) -> None:
    await anyio.run_process(
        (
            "uv",
            "sync",
            "--active",
            "--frozen",
            "--no-editable",
            "--no-dev",
            "--package",
            "perdura",
            "--project",
            str(root),
        ),
        env=subprocess_environment(
            also_forwarding=("UV_CACHE_DIR",),
            VIRTUAL_ENV=str(environment_root),
            **{PERDURA_PROFILE_CACHE_KEY: profile},
        ),
        check=True,
    )


@pytest.mark.environment_install
async def test_distinct_task_envs_reuse_unchanged_workspace_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)

    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir()
    command_log = tmp_path / "uv-commands.log"
    build_uv_wrapper(wrapper_directory, command_log)
    original_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{wrapper_directory}{os.pathsep}{original_path}")

    seed = UvWorkspaceTaskEnvironmentSeed(workspace.root, runner=process_registry)
    first_environment = tmp_path / "task-1" / ".venv"
    second_environment = tmp_path / "task-2" / ".venv"
    await create_venv(first_environment)
    await seed(first_environment, uv_cache=tmp_path / "uv-cache")
    first_counts = build_counts(workspace.perdura_root, workspace.abi_root)
    await create_venv(second_environment)
    await seed(second_environment, uv_cache=tmp_path / "uv-cache")
    second_counts = build_counts(workspace.perdura_root, workspace.abi_root)

    assert first_counts == (1, 1)
    assert second_counts == first_counts, (
        "unchanged Task seeding rebuilt workspace wheels; "
        f"first_counts={first_counts!r} second_counts={second_counts!r}"
    )
    commands = command_log.read_text(encoding="utf-8").splitlines()
    # Two venvs, two group syncs, two installs, and one build per package.
    assert [command.split(" ", 1)[0] for command in commands].count("build") == 2
    assert len(commands) == 8
    assert all("--refresh-package" not in command for command in commands)


@pytest.mark.environment_install
async def test_source_change_rebuilds_only_the_affected_workspace_wheel(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    first_seed = UvWorkspaceTaskEnvironmentSeed(workspace.root, runner=process_registry)
    first_environment = tmp_path / "task-1" / ".venv"
    await create_venv(first_environment)
    await first_seed(first_environment, uv_cache=tmp_path / "uv-cache")
    first_counts = build_counts(workspace.perdura_root, workspace.abi_root)

    workspace.perdura_root.joinpath("src/perdura/__init__.py").write_text(
        "VALUE = 'perdura-changed'\n",
        encoding="utf-8",
    )
    second_environment = tmp_path / "task-2" / ".venv"
    await create_venv(second_environment)
    seed_program = """import sys
from pathlib import Path
import anyio
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.execution.task_environment import UvWorkspaceTaskEnvironmentSeed
async def main():
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            await UvWorkspaceTaskEnvironmentSeed(Path(sys.argv[1]), runner=registry)(
                Path(sys.argv[2]), uv_cache=Path(sys.argv[3]))
        finally:
            await registry.shutdown_all()
anyio.run(main)
"""
    await anyio.run_process(
        (
            sys.executable,
            "-c",
            seed_program,
            str(workspace.root),
            str(second_environment),
            str(tmp_path / "uv-cache"),
        ),
        env=subprocess_environment(),
    )

    assert first_counts == (1, 1)
    assert build_counts(workspace.perdura_root, workspace.abi_root) == (2, 1)


@pytest.mark.environment_install
async def test_build_profile_is_a_uv_cache_boundary(
    tmp_path: Path,
) -> None:
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    standard_environment = tmp_path / "standard" / ".venv"
    task_environment = tmp_path / "task-runtime" / ".venv"
    await create_venv(standard_environment)
    await _sync_with_profile(workspace.root, standard_environment, "standard")
    assert build_counts(workspace.perdura_root, workspace.abi_root) == (1, 1)

    await create_venv(task_environment)
    await _sync_with_profile(workspace.root, task_environment, "task-runtime")
    assert build_counts(workspace.perdura_root, workspace.abi_root) == (2, 1)

    third_environment = tmp_path / "task-runtime-again" / ".venv"
    await create_venv(third_environment)
    await _sync_with_profile(workspace.root, third_environment, "task-runtime")
    assert build_counts(workspace.perdura_root, workspace.abi_root) == (2, 1)


@pytest.mark.environment_install
async def test_a_source_change_builds_a_new_runtime_and_keeps_the_context_venv(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restarted Host runs on a new runtime; what the Context installed stays."""
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    runtime_root = tmp_path / "task" / "runtime"
    shared_dir = tmp_path / "shared"
    cache_root = tmp_path / "cache"

    await _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(shared_dir=shared_dir, context_id=ContextId((runtime_root).parent.name))
    installed = _site_packages((runtime_root / ".venv").resolve()) / "installed.py"
    installed.write_text("VALUE = 'kept'\n", encoding="utf-8")

    workspace.perdura_root.joinpath("src/perdura/__init__.py").write_text(
        "VALUE = 'perdura-after-host-upgrade'\n",
        encoding="utf-8",
    )
    # A fresh interpreter supplies the restarted Host's actual process scope.
    await anyio.run_process(
        (
            sys.executable,
            "-c",
            _PROBE_SOURCE,
            str(workspace.root),
            str(cache_root),
            str(runtime_root),
            str(shared_dir),
        ),
        env=subprocess_environment(),
    )

    assert len(tuple(cache_root.glob("*/environment"))) == 2
    assert installed.read_text(encoding="utf-8") == "VALUE = 'kept'\n"


@pytest.mark.environment_install
async def test_a_venv_of_another_python_minor_version_is_replaced_by_an_empty_one(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    runtime_root = tmp_path / "task" / "runtime"
    shared_dir = tmp_path / "shared"
    discard = _MoveAside(tmp_path / "discarded")
    manager = _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=tmp_path / "cache",
        discard=discard,
    )
    await manager.ensure(
        shared_dir=shared_dir, context_id=ContextId((runtime_root).parent.name)
    )
    venv = runtime_root / ".venv"
    (venv / "pyvenv.cfg").write_text("version_info = 3.12.9\n", encoding="utf-8")
    (venv / "installed-for-3.12.txt").write_text("old\n", encoding="utf-8")

    provision = await manager.ensure(
        shared_dir=shared_dir, context_id=ContextId((runtime_root).parent.name)
    )

    assert provision is TaskEnvironmentProvision.REPLACED
    assert not (venv / "installed-for-3.12.txt").exists()
    assert find_venv_python(runtime_root) is not None
    (moved,) = discard.discarded
    assert (moved / "installed-for-3.12.txt").read_text(encoding="utf-8") == "old\n"


@pytest.mark.environment_install
async def test_a_sealed_runtime_runs_on_the_host_python_and_downloads_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    """A machine whose only Python 3.13 is the Host's own builds without fetching one."""

    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    real_uv = shutil.which("uv")
    assert real_uv is not None
    uv_only = tmp_path / "uv-only"
    uv_only.mkdir()
    (uv_only / "uv").symlink_to(real_uv)
    python_installs = tmp_path / "uv-python-installs"
    python_installs.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join((str(uv_only), "/usr/bin", "/bin")))
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(python_installs))
    cache_root = tmp_path / "cache"

    await _manager(
        tmp_path / "task" / "runtime",
        workspace=workspace,
        registry=process_registry,
        cache_root=cache_root,
    ).ensure(
        shared_dir=tmp_path / "shared",
        context_id=ContextId((tmp_path / "task" / "runtime").parent.name),
    )

    sealed_python = find_environment_python(_sealed_runtime(cache_root))
    assert tuple(python_installs.iterdir()) == ()
    assert sealed_python is not None
    assert sealed_python.resolve() == Path(sys.executable).resolve()


# --- folded from test_task_environment_is_proven_once.py ---


class _RecordingSeed:
    """Populate only the files the sealed-runtime proof observes."""

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return TaskEnvironmentSeedIdentity(perdura="a" * 64, perdura_abi="b" * 64)

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del uv_cache
        module = (
            _site_packages_layout(environment_root)
            / "perdura/infra/runtime/sandbox/bootstrap.py"
        )
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("", encoding="utf-8")


class _RecordingRunner:
    """Record import proofs and materialize empty interpreter fixture files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.probes = 0
        self.created = 0

    @local_launch_effect(
        LaunchEffect.RECORDING,
        reason="Write synthetic interpreter and seed files and return ProcessOutput; no child process or installer runs.",
    )
    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> ProcessOutput:
        del timeout
        stdout = b""
        if command[1:3] == ("python", "dir"):
            stdout = str(self.root / "python").encode()
        elif command[1:2] == ("venv",):
            self.created += 1
            environment = Path(command[-1])
            (environment / "bin").mkdir(parents=True)
            # The sealed proof binds the venv to the Host-selected interpreter.
            (environment / "bin/python").symlink_to(sys.executable)
            _site_packages_layout(environment).mkdir(parents=True)
            (environment / "pyvenv.cfg").write_text(
                f"home = {Path(sys.executable).resolve().parent}\n"
                f"version_info = {sys.version_info.major}.{sys.version_info.minor}.0\n",
                encoding="utf-8",
            )
        elif command[1:2] == ("-c",):
            assert env is not None
            assert env["PYTHONDONTWRITEBYTECODE"] == "1"
            self.probes += 1
            environment = Path(command[0]).parent.parent
            stdout = str(
                _site_packages_layout(environment)
                / "perdura/infra/runtime/sandbox/bootstrap.py"
            ).encode()
        elif command[1:3] != ("pip", "freeze"):
            raise AssertionError(f"Unexpected recorded command: {command!r}")
        return ProcessOutput(stdout=stdout, stderr=b"", returncode=0)


async def test_a_runtime_is_proven_once_however_many_contexts_start_on_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_environment_cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _RecordingRunner(tmp_path)
    registry = TaskEnvironmentRegistry(
        seed=_RecordingSeed(),
        runner=runner,
        shared_cache=task_environment_cache,
        discard=_MoveAside(tmp_path / "discarded"),
    )
    first_root = tmp_path / "tasks" / "task-1"
    second_root = tmp_path / "tasks" / "task-2"
    shared_dir = tmp_path / "shared"
    await registry.ensure(
        runtime_root=first_root,
        shared_dir=shared_dir,
        context_id=ContextId((first_root).parent.name),
    )
    first_target = (first_root / ".venv").resolve()

    walks = count_path_calls(monkeypatch, "rglob")
    runner.probes = 0
    await registry.ensure(
        runtime_root=first_root,
        shared_dir=shared_dir,
        context_id=ContextId((first_root).parent.name),
    )
    await registry.ensure(
        runtime_root=second_root,
        shared_dir=shared_dir,
        context_id=ContextId((second_root).parent.name),
    )

    assert (runner.probes, walks.total()) == (0, 0)
    assert (first_root / ".venv").resolve() == first_target


class _InstalledPackageSeed(_RecordingSeed):
    """Seed one distribution with a RECORD, as an installer leaves it."""

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        await super().__call__(environment_root, uv_cache=uv_cache)
        site_packages = _site_packages_layout(environment_root)
        (site_packages / "demo_package").mkdir()
        (site_packages / "demo_package/__init__.py").write_text("", encoding="utf-8")
        metadata = site_packages / "demo_package-1.0.dist-info"
        metadata.mkdir()
        (metadata / "RECORD").write_text(
            "demo_package/__init__.py,,\ndemo_package-1.0.dist-info/RECORD,,\n",
            encoding="utf-8",
        )


def _uninstall_as_a_superuser(entry: Path) -> None:
    """Remove a package from a sealed runtime the way root's package manager can.

    Root needs no write permission, so lifting the seal stands in for it.
    """

    for directory, _, names in os.walk(entry):
        os.chmod(directory, 0o700)
        for name in names:
            if not Path(directory, name).is_symlink():
                os.chmod(Path(directory, name), 0o600)
    site_packages = _site_packages_layout(entry)
    shutil.rmtree(site_packages / "demo_package")
    shutil.rmtree(site_packages / "demo_package-1.0.dist-info")


async def test_a_runtime_a_superuser_damaged_is_rebuilt_by_the_next_context(
    tmp_path: Path,
) -> None:
    """File permissions cannot bind root, so the damage is detected and repaired.

    A package manager an Agent runs as root can uninstall from the shared
    runtime every Context imports. A Step does not launch on the damaged
    runtime; the next Context that acquires it replaces it at the same path,
    and a healthy runtime is acquired again without a rebuild.
    """

    cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _RecordingRunner(tmp_path)
    seed = _InstalledPackageSeed()

    def host() -> SealedRuntime:
        return SealedRuntime(seed=seed, runner=runner, shared_cache=cache)

    first = host()
    entry = await first.entry()
    _uninstall_as_a_superuser(entry)
    package = _site_packages_layout(entry) / "demo_package"
    assert not package.exists()

    with pytest.raises(SealedRuntimeDamaged):
        await host().require_python_runtime_source()

    venvs_before = runner.created
    repaired = await host().entry()

    assert repaired == entry
    assert runner.created == venvs_before + 1
    assert (package / "__init__.py").is_file()
    assert not entry.stat().st_mode & 0o222
    assert (await host().require_python_runtime_source()).site_packages
    assert len(tuple(cache.root.glob("*/environment"))) == 1
    assert not tuple(cache.root.glob("*/.evicted-*"))

    await host().entry()
    await first.entry()
    assert runner.created == venvs_before + 1


async def test_two_hosts_join_the_same_sealed_runtime_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_environment_cache = SharedTaskEnvironmentCache(tmp_path / "cache")
    runner = _RecordingRunner(tmp_path)
    seed = _RecordingSeed()
    await SealedRuntime(
        seed=seed, runner=runner, shared_cache=task_environment_cache
    ).entry()
    # A valid changed venv configuration needs a fresh proof of its new bytes.
    entry = task_environment_cache.entry(await seed.identity())
    configuration = entry / "pyvenv.cfg"
    # The runtime is sealed read-only; a privileged edit starts by undoing that.
    configuration.chmod(0o600)
    configuration.write_bytes(configuration.read_bytes() + b"\n")
    joined = anyio.Event()
    entered = anyio.Event()
    release = anyio.Event()
    proofs: list[Path] = []
    resolve = ConcurrentPreparation.resolve
    proof_callers = 0

    async def observed_join(preparation, key, prepare, **arguments):
        nonlocal proof_callers
        if (
            isinstance(key, tuple)
            and key
            and isinstance(key[0], TaskEnvironmentSeedIdentity)
        ):
            proof_callers += 1
            if proof_callers == 2:
                joined.set()
        return await resolve(preparation, key, prepare, **arguments)

    run = runner.run

    async def gated(command, **arguments):
        if command[1:2] == ("-c",):
            proofs.append(Path(command[0]).parent.parent)
            entered.set()
            await release.wait()
        return await run(command, **arguments)

    monkeypatch.setattr(ConcurrentPreparation, "resolve", observed_join)
    monkeypatch.setattr(runner, "run", gated)
    runtimes = [
        SealedRuntime(
            seed=seed,
            runner=runner,
            shared_cache=task_environment_cache,
        )
        for _ in range(2)
    ]
    first = asyncio.create_task(runtimes[0].entry())
    await entered.wait()
    second = asyncio.create_task(runtimes[1].entry())
    # Its identity and manifest reads run on worker threads that task
    # quiescence cannot see; wait for the join itself.
    await joined.wait()
    release.set()
    entries = await asyncio.gather(first, second)
    assert entries[0] == entries[1]
    assert proofs == [entries[0]]


@pytest.mark.environment_install
async def test_a_matching_seed_reuses_the_directory_the_task_edited(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    """A Context venv is reused as it stands, with what the Agent added.

    The second residency issues no uv command and does not read an install
    receipt: the command log of a shadowed uv stays empty, and the marker
    written into the directory survives.
    """

    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    runtime_root = tmp_path / "task" / "runtime"
    shared_dir = tmp_path / "shared"
    manager = _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=tmp_path / "shared-cache",
    )
    await manager.ensure(
        shared_dir=shared_dir, context_id=ContextId((runtime_root).parent.name)
    )
    marker = runtime_environment_root(runtime_root) / "task-added.txt"
    marker.write_text("kept\n", encoding="utf-8")
    command_log, _ = _shadow_uv(tmp_path, monkeypatch)

    await manager.ensure(
        shared_dir=shared_dir, context_id=ContextId((runtime_root).parent.name)
    )

    assert _uv_subcommands(command_log) == ()
    assert marker.read_text(encoding="utf-8") == "kept\n"
    assert runtime_environment_root(runtime_root).is_dir()
    assert not runtime_environment_root(runtime_root).is_symlink()


# --- folded from test_task_environment_uv_cache.py ---

_seatbelt_required = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="the macOS Host cache write roots exist only under Seatbelt",
)

# One child that tries to create a file in each directory it is given and
# prints `ok` or `denied:<errno name>` for each.
_CREATE_PROBE = r"""
import errno, json, os, sys

for name, directory in json.loads(sys.argv[1]).items():
    target = os.path.join(directory, "written-by-a-task")
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError as error:
        print(f"{name}=denied:{errno.errorcode.get(error.errno, error.errno)}")
    else:
        os.close(descriptor)
        os.unlink(target)
        print(f"{name}=ok")
"""


def _darwin_user_temporary_directory() -> str:
    """The per-user temporary directory, which no Seatbelt profile grants.

    `TMPDIR` cannot answer: the gate points it under `/tmp`.
    """

    return subprocess.run(
        ("getconf", "DARWIN_USER_TEMP_DIR"),
        env=subprocess_environment(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _shadow_uv_recording_its_cache(directory: Path, log_path: Path) -> Path:
    real_uv = shutil.which("uv")
    if real_uv is None:
        raise RuntimeError("test_task_environment_uv_cache: uv is not on PATH")
    directory.mkdir(parents=True)
    wrapper = directory / "uv"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"{shlex.quote(real_uv)} cache dir >> {shlex.quote(str(log_path))} "
        "2>/dev/null\n"
        f'exec {shlex.quote(real_uv)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return directory


@pytest.mark.asyncio
@_seatbelt_required
@pytest.mark.environment_install
async def test_a_task_cannot_write_the_uv_cache_its_environment_was_built_from(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """The build's uv cache is out of reach; the Task's own cache is not.

    The Host cache directories are no Task root; the composition that builds
    every Task environment names the Task's cache, so it is read from there.
    """

    workspace = write_fixture_workspace(tmp_path / "workspace")
    await run_uv_lock(workspace.root)
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    cache_log = tmp_path / "uv-cache-dirs.log"
    wrapper_directory = _shadow_uv_recording_its_cache(tmp_path / "bin", cache_log)
    monkeypatch.setenv(
        "PATH", f"{wrapper_directory}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    runtime_root = tmp_path / "task" / "runtime"
    # The cache root sits where the instance default puts it relative to a
    # Task: outside every write root. `tmp_path` cannot, because the gate roots
    # it under `/tmp`, which Seatbelt grants every Task.
    cache_directory = tempfile.TemporaryDirectory(
        prefix="uv-cache-boundary-",
        dir=_darwin_user_temporary_directory(),
    )
    request.addfinalizer(cache_directory.cleanup)
    await _manager(
        runtime_root,
        workspace=workspace,
        registry=process_registry,
        cache_root=Path(cache_directory.name),
    ).ensure(
        shared_dir=tmp_path / "task" / "shared",
        context_id=ContextId((runtime_root).parent.name),
    )
    build_caches = sorted(
        set(cache_log.read_text(encoding="utf-8").split()),
    )
    assert build_caches, "the build ran no uv command"

    workdir = tmp_path / "task" / "workdir"
    workdir.mkdir(parents=True)
    host_environment = capture_host_execution_snapshot(os.environ)
    task_cache = Path(
        build_task_process_environment(
            host_environment=host_environment,
            host_execution=HostExecutionPolicy(),
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
            workdir=None,
            runtime={},
        )["XDG_CACHE_HOME"]
    )
    task_cache.mkdir(parents=True, exist_ok=True)
    profile = base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
        ),
        workdir=workdir,
        runtime_root=runtime_root,
        storage_dir=workdir,
        host_environment=host_environment,
    )
    targets = {
        "task_cache": str(task_cache),
        **{f"build_cache_{index}": path for index, path in enumerate(build_caches)},
    }
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    command = build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=(sys.executable, "-c", _CREATE_PROBE, json.dumps(targets)),
        workdir=workdir,
        runtime_identity=_runtime_identity("uv-cache"),
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        sandbox_profile=profile,
        extra_ro_paths=tuple(str(path) for path in runtime_paths),
    )
    process = await ManagedProcess.spawn(
        command,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        env=subprocess_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    assert output.returncode == 0, output.stderr.decode("utf-8", errors="replace")
    outcomes = dict(
        line.split("=", 1)
        for line in output.stdout.decode("utf-8", errors="replace").splitlines()
        if "=" in line
    )

    assert outcomes == {
        "task_cache": "ok",
        **{
            f"build_cache_{index}": "denied:EPERM" for index in range(len(build_caches))
        },
    }, f"build_caches={build_caches!r}"


# --- folded from test_task_environment_native_libraries.py ---

_NATIVE_LIBRARY = Path("perdura") / "_native.cpython-313-darwin.so"
_seatbelt_profile_required = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="the Seatbelt profile is the macOS realization of the Task boundary",
)


# One child that tries every way a Context could change a sealed runtime file or
# its own environment and prints one line per attempt: `ok`, or `denied:<errno>`.
_BOUNDARY_PROBE = r"""
import errno, json, os, sys

paths = json.loads(sys.argv[1])
native, environment, artifacts = (
    paths["native"], paths["environment"], paths["artifacts"],
)

def attempt(name, action):
    try:
        action()
    except OSError as error:
        print(f"{name}=denied:{errno.errorcode.get(error.errno, error.errno)}")
    else:
        print(f"{name}=ok")

def read_native():
    with open(native, "rb") as handle:
        handle.read()

def append_native():
    with open(native, "ab") as handle:
        handle.write(b"changed")

def create_in_environment():
    with open(os.path.join(environment, "added.py"), "w") as handle:
        handle.write("changed = True\n")

def write_artifact():
    with open(os.path.join(artifacts, "note.txt"), "w") as handle:
        handle.write("the runtime root stays writable\n")

attempt("read_native", read_native)
attempt("write_artifact", write_artifact)
attempt("append_native", append_native)
attempt("chmod_native", lambda: os.chmod(native, 0o777))
attempt("unlink_native", lambda: os.unlink(native))
attempt("create_in_environment", create_in_environment)
"""


@pytest.mark.asyncio
@_seatbelt_profile_required
async def test_a_context_cannot_change_a_sealed_runtime_file_under_seatbelt(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A write, chmod, or unlink of a sealed runtime file is refused.

    The profile grants the runtime read-only; the Context's own environment
    directory stays writable. The runtime file's bytes stay as they were.
    """

    workdir = tmp_path / "task" / "workdir"
    context_id = ContextId("native-library-context")
    runtime_root = context_runtime_root(tmp_path, context_id)
    environment = runtime_environment_root(runtime_root)
    entry = tmp_path / "cache" / "environment"
    entry_native = _site_packages_layout(entry) / _NATIVE_LIBRARY
    entry_native.parent.mkdir(parents=True)
    entry_native.write_bytes(b"native library bytes\n")
    environment.mkdir(parents=True)
    artifacts = context_runtime_artifacts_root(tmp_path, context_id)
    artifacts.mkdir(parents=True)
    workdir.mkdir(parents=True)
    profile = base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
        ),
        workdir=workdir,
        runtime_root=runtime_root,
        storage_dir=workdir,
        sealed_runtime_roots=(entry,),
    )
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    probe_paths = {
        "native": str(entry_native.resolve()),
        "environment": str(environment.resolve()),
        "artifacts": str(artifacts.resolve()),
    }
    command = build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=(sys.executable, "-c", _BOUNDARY_PROBE, json.dumps(probe_paths)),
        workdir=workdir,
        runtime_identity=_runtime_identity("boundary"),
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        sandbox_profile=profile,
        extra_ro_paths=tuple(str(path) for path in runtime_paths),
    )
    process = await ManagedProcess.spawn(
        command,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        env=subprocess_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    assert output.returncode == 0, output.stderr.decode("utf-8", errors="replace")
    outcomes = dict(
        line.split("=", 1)
        for line in output.stdout.decode("utf-8", errors="replace").splitlines()
        if "=" in line
    )

    assert outcomes == {
        "read_native": "ok",
        "write_artifact": "ok",
        "append_native": "denied:EPERM",
        "chmod_native": "denied:EPERM",
        "unlink_native": "denied:EPERM",
        "create_in_environment": "ok",
    }
    assert entry_native.read_bytes() == b"native library bytes\n"
    assert (environment / "added.py").read_text(encoding="utf-8") == "changed = True\n"


def _site_packages_layout(environment_root: Path) -> Path:
    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return environment_root / "lib" / python_version / "site-packages"


pytestmark = pytest.mark.contract_family("runtime.namespace")


async def test_workspace_seed_identity_is_reused_without_another_source_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = write_fixture_workspace(tmp_path / "identity-workspace")
    (workspace.root / "uv.lock").write_text("fixture identity input\n")
    runner = _RecordingRunner(tmp_path)
    walks = count_path_calls(monkeypatch, "rglob")
    first = await UvWorkspaceTaskEnvironmentSeed(
        workspace.root, runner=runner
    ).identity()
    initial_walks = walks.total()
    assert initial_walks > 0
    seeds = [
        UvWorkspaceTaskEnvironmentSeed(workspace.root, runner=runner) for _ in range(32)
    ]
    identities = await asyncio.gather(*(seed.identity() for seed in seeds))
    assert identities == [first] * len(seeds)
    assert walks.total() == initial_walks

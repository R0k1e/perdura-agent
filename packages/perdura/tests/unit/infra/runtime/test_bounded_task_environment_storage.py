"""Closed environments leave and come back, and the sealed-runtime cache stays bounded.

These drive the environment manager and the shared cache against tmp_path
trees with the real uv: an evicted venv keeps a record of what it held and is
rebuilt from it, one that a killed install damaged is replaced the same way,
and an Instance-owned cache keeps only its bound.
"""

from __future__ import annotations

import os
import sys
import uuid
import zipfile
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
)
from perdura.infra.persistence.context.layout import runtime_environment_root
from perdura.infra.process.managed_process import ProcessOutput
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    TaskEnvironmentManager,
    TaskEnvironmentProvision,
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SealedRuntimeBound,
    SharedTaskEnvironmentCache,
    shared_task_environment_cache,
)
from perdura.infra.runtime.sandbox.process_launch import find_venv_python
from perdura.kernel.execution.sandbox_errors import TaskEnvironmentUnreadable
from perdura.primitive.identities import ContextId

_CONTEXT_ID = ContextId("environment/evicted")


class _Runner:
    """Run each command as a real child process, as the Host's registry does."""

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ProcessOutput:
        with anyio.fail_after(timeout or 120):
            completed = await anyio.run_process(command, env=env, check=False)
        return ProcessOutput(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


class _Runtime:
    """A sealed runtime stand-in: one venv of the Host's own Python."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def uv_cache(self) -> Path:
        return self._root / "uv"

    def hold_build_inputs(self) -> AbstractAsyncContextManager[None]:
        return SharedTaskEnvironmentCache(self._root).hold_build_inputs()

    async def entry(self) -> Path:
        entry = self._root / "entry"
        if not entry.exists():
            created = await anyio.run_process(
                ("uv", "venv", "--python", sys.executable, str(entry)),
                env=subprocess_environment(UV_CACHE_DIR=str(self.uv_cache)),
                check=False,
            )
            assert created.returncode == 0, created.stderr
        return entry


class _RenameDiscard:
    def __init__(self, root: Path) -> None:
        self._root = root

    def discard(self, tree: Path) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        tree.rename(self._root / uuid.uuid4().hex)


def _manager(tmp_path: Path, runner: _Runner | None = None) -> TaskEnvironmentManager:
    return TaskEnvironmentManager(
        tmp_path / "context" / "environment",
        runtime=_Runtime(tmp_path / "runtime"),
        runner=_Runner() if runner is None else runner,
        discard=_RenameDiscard(tmp_path / "discarded"),
    )


def _probe_wheel(directory: Path) -> Path:
    wheel = directory / "evicted_probe-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("evicted_probe.py", "VALUE = 7\n")
        archive.writestr(
            "evicted_probe-1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: evicted-probe\nVersion: 1.0\n",
        )
        archive.writestr(
            "evicted_probe-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: probe\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n",
        )
        archive.writestr("evicted_probe-1.0.dist-info/RECORD", "")
    return wheel


async def _closed() -> bool:
    return True


async def _open() -> bool:
    return False


@pytest.mark.anyio
async def test_an_evicted_empty_environment_comes_back(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    shared = tmp_path / "shared"
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.CREATED
    )
    venv = runtime_environment_root(manager.runtime_root)

    assert await manager.evict(_open) is False
    assert venv.is_dir()

    assert await manager.evict(_closed) is True
    assert not venv.exists()
    assert await manager.evict(_closed) is False

    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert find_venv_python(manager.runtime_root) is not None
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REUSED
    )


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_an_evicted_environment_is_rebuilt_with_what_it_held(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    shared = tmp_path / "shared"
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    interpreter = find_venv_python(manager.runtime_root)
    assert interpreter is not None
    wheel = _probe_wheel(tmp_path)
    installed = await anyio.run_process(
        ("uv", "pip", "install", "--python", str(interpreter), str(wheel)),
        env=subprocess_environment(UV_CACHE_DIR=str(tmp_path / "install-cache")),
        check=False,
    )
    assert installed.returncode == 0, installed.stderr

    assert await manager.evict(_closed) is True
    assert not runtime_environment_root(manager.runtime_root).exists()

    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    probe = await anyio.run_process(
        (str(interpreter), "-c", "import evicted_probe; print(evicted_probe.VALUE)"),
        env=subprocess_environment(),
        check=False,
    )
    assert probe.stdout.strip() == b"7", probe.stderr

    # A package command that was stopped after it removed a file of a
    # distribution is noticed, and the distribution comes back whole.
    birth = manager.require_birth(_CONTEXT_ID)
    with pytest.raises(anyio.EndOfStream):
        async with manager.lease(
            context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
        ) as change:
            await change.begin()
            (_site(manager) / "evicted_probe.py").unlink()
            raise anyio.EndOfStream
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert (_site(manager) / "evicted_probe.py").read_text() == "VALUE = 7\n"

    # A record that can no longer be installed brings an empty environment
    # back, and the Agent is told it was replaced.
    assert await manager.evict(_closed) is True
    wheel.unlink()
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert find_venv_python(manager.runtime_root) is not None


_PROBE_FILES = {
    "evicted_probe.py": "VALUE = 7\n",
    "evicted_probe-1.0.dist-info/METADATA": (
        "Metadata-Version: 2.1\nName: evicted-probe\nVersion: 1.0\n"
    ),
    "evicted_probe-1.0.dist-info/RECORD": (
        "evicted_probe.py,,\n"
        "evicted_probe-1.0.dist-info/METADATA,,\n"
        "evicted_probe-1.0.dist-info/RECORD,,\n"
    ),
}


def _site(manager: TaskEnvironmentManager) -> Path:
    venv = runtime_environment_root(manager.runtime_root)
    (site,) = venv.glob("lib/python*/site-packages")
    return site


def _write_probe(manager: TaskEnvironmentManager) -> Path:
    site = _site(manager)
    for name, content in _PROBE_FILES.items():
        (site / name).parent.mkdir(exist_ok=True)
        (site / name).write_text(content)
    return site


class _HostKilled(BaseException):
    """The Host is gone: nothing after this point runs in it."""


class _RecordingInstaller(_Runner):
    """Creates real empty venvs and answers for the installer without one."""

    def __init__(
        self, *, killed: bool = False, frozen: str = "evicted-probe==1.0\n"
    ) -> None:
        self.frozen = frozen
        self.exit_code = 0
        self.manager: TaskEnvironmentManager | None = None
        self.requested: list[str] = []
        self._killed = killed

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ProcessOutput:
        if command[1] != "pip":
            return await super().run(command, env=env, timeout=timeout)
        if command[2] == "freeze":
            return ProcessOutput(returncode=0, stdout=self.frozen.encode(), stderr=b"")
        if self._killed:
            raise _HostKilled
        assert self.manager is not None
        self.requested.append(Path(command[-1]).read_text())
        if self.exit_code != 0:
            return ProcessOutput(returncode=self.exit_code, stdout=b"", stderr=b"")
        _write_probe(self.manager)
        return ProcessOutput(returncode=0, stdout=b"", stderr=b"")


def _host(
    tmp_path: Path, *, killed: bool = False
) -> tuple[TaskEnvironmentManager, _RecordingInstaller]:
    """The one manager a Host has of this environment."""

    installer = _RecordingInstaller(killed=killed)
    installer.manager = _manager(tmp_path, installer)
    return installer.manager, installer


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("left", "provision"),
    [
        ("nothing", TaskEnvironmentProvision.REUSED),
        ("a change that shows nowhere", TaskEnvironmentProvision.REPLACED),
        ("files without a record", TaskEnvironmentProvision.REPLACED),
        ("a record without its files", TaskEnvironmentProvision.REPLACED),
        ("files without their record", TaskEnvironmentProvision.REPLACED),
    ],
)
async def test_what_a_killed_install_left_is_not_used(
    tmp_path: Path, left: str, provision: TaskEnvironmentProvision
) -> None:
    shared = tmp_path / "shared"
    manager, _ = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    site = _write_probe(manager)
    # What the Agent wrote itself belongs to no distribution and is no damage.
    (site / "own_module.py").write_text("OWN = 1\n")
    effects: dict[str, Callable[[], object]] = {
        "a change that shows nowhere": lambda: None,
        "files without a record": lambda: (site / "half.py").write_text("x = 1\n"),
        "a record without its files": (site / "evicted_probe.py").unlink,
        "files without their record": (
            site / "evicted_probe-1.0.dist-info" / "RECORD"
        ).unlink,
    }
    birth = manager.require_birth(_CONTEXT_ID)
    with pytest.raises(_HostKilled):
        async with manager.lease(
            context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
        ) as change:
            if left == "nothing":
                raise _HostKilled
            await change.begin()
            before = {at: at.stat().st_mtime_ns for at in (site, *site.iterdir())}
            effects[left]()
            # A file system may keep times too coarse to tell this change.
            for at, changed_at in before.items():
                if at.exists():
                    os.utime(at, ns=(changed_at, changed_at))
            raise _HostKilled

    next_host, installer = _host(tmp_path)
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared) is provision
    )
    rebuilt = provision is TaskEnvironmentProvision.REPLACED
    assert installer.requested == (["evicted-probe==1.0\n"] if rebuilt else [])
    assert not (site / "half.py").exists()
    assert (site / "evicted_probe.py").read_text() == "VALUE = 7\n"
    assert (site / "own_module.py").exists() is not rebuilt
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REUSED
    )


@pytest.mark.anyio
async def test_a_command_stopped_before_it_changed_anything_costs_nothing(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    manager, _ = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    site = _write_probe(manager)
    birth = manager.require_birth(_CONTEXT_ID)
    with pytest.raises(TimeoutError):
        async with manager.lease(
            context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
        ):
            raise TimeoutError
    # The Agent goes on in the same environment and writes into it.
    (site / "own_module.py").write_text("OWN = 1\n")

    next_host, installer = _host(tmp_path)
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REUSED
    )
    assert installer.requested == []


@pytest.mark.anyio
async def test_a_change_that_ended_leaves_nothing_to_look_at(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    manager, _ = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    birth = manager.require_birth(_CONTEXT_ID)
    async with manager.lease(
        context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
    ) as change:
        await change.begin()
        site = _write_probe(manager)
        await change.ended()
    (site / "own_module.py").write_text("OWN = 1\n")

    next_host, _ = _host(tmp_path)
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REUSED
    )
    assert (site / "own_module.py").exists()


@pytest.mark.anyio
async def test_a_change_after_one_that_was_cut_off_is_part_of_the_rebuild(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    installer = _RecordingInstaller(frozen="")
    manager = installer.manager = _manager(tmp_path, installer)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    birth = manager.require_birth(_CONTEXT_ID)
    with pytest.raises(TimeoutError):
        async with manager.lease(
            context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
        ) as cut_off:
            await cut_off.begin()
            raise TimeoutError
    installer.frozen = "evicted-probe==1.0\n"
    async with manager.lease(
        context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
    ) as change:
        await change.begin()
        await change.ended()

    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert installer.requested == ["evicted-probe==1.0\n"]


@pytest.mark.anyio
async def test_a_rebuild_a_killed_host_left_is_done_again(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    manager, _ = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    site = _write_probe(manager)
    assert await manager.evict(_closed) is True
    rebuilding, _ = _host(tmp_path, killed=True)
    with pytest.raises(_HostKilled):
        await rebuilding.ensure(context_id=_CONTEXT_ID, shared_dir=shared)

    next_host, installer = _host(tmp_path)
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert installer.requested == ["evicted-probe==1.0\n"]
    assert (site / "evicted_probe.py").read_text() == "VALUE = 7\n"


@pytest.mark.anyio
async def test_a_distribution_whose_file_is_gone_does_not_cost_the_others(
    tmp_path: Path,
) -> None:
    kept, gone = tmp_path / "my kept.whl", tmp_path / "gone.whl"
    kept.touch()
    others = f"evicted-probe==1.0\nkept @ {kept.as_uri()}\n"
    shared = tmp_path / "shared"
    installer = _RecordingInstaller(frozen=f"{others}gone @ {gone.as_uri()}\n")
    manager = installer.manager = _manager(tmp_path, installer)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    assert await manager.evict(_closed) is True

    # The Agent is still told that not everything came back.
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert installer.requested == [others]


def _beside(manager: TaskEnvironmentManager, name: str) -> Path:
    root = manager.runtime_root
    return root.parent / f".{root.name}-{name}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("unread", "provision"),
    [
        ("receipt", TaskEnvironmentProvision.REUSED),
        ("interpreter version", TaskEnvironmentProvision.REUSED),
        ("record", TaskEnvironmentProvision.REPLACED),
    ],
)
async def test_an_environment_that_cannot_be_read_now_is_kept(
    tmp_path: Path, unread: str, provision: TaskEnvironmentProvision
) -> None:
    shared = tmp_path / "shared"
    manager, installer = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    site = _write_probe(manager)
    if unread == "record":
        assert await manager.evict(_closed) is True
    path = {
        "receipt": _beside(manager, "birth.json"),
        "interpreter version": runtime_environment_root(manager.runtime_root)
        / "pyvenv.cfg",
        "record": _beside(manager, "installed.txt"),
    }[unread]
    aside = tmp_path / "aside"
    path.rename(aside)
    path.symlink_to(path)

    with pytest.raises(TaskEnvironmentUnreadable, match="It is kept"):
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)

    path.unlink()
    aside.rename(path)
    assert await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared) is provision
    assert (site / "evicted_probe.py").exists()
    rebuilt = provision is TaskEnvironmentProvision.REPLACED
    assert installer.requested == (["evicted-probe==1.0\n"] if rebuilt else [])


@pytest.mark.anyio
async def test_packages_that_could_not_be_installed_stay_listed(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    manager, installer = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    installer.frozen = "evicted-probe==1.0\nother==1.0\n"
    assert await manager.evict(_closed) is True

    installer.exit_code, installer.frozen = 1, ""
    ensured = [await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)]
    # The Agent goes on without them and installs something of its own.
    birth = manager.require_birth(_CONTEXT_ID)
    async with manager.lease(
        context_id=_CONTEXT_ID, expected_birth=birth.birth_id, changes=True
    ) as change:
        await change.begin()
        (_site(manager) / "own.py").write_text("OWN = 1\n")
        installer.frozen = "other==2.0\nown==1.0\n"
        await change.ended()
    ensured.append(await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared))
    assert ensured == [TaskEnvironmentProvision.REPLACED] * 2
    assert (_site(manager) / "own.py").exists()
    installer.exit_code = 0
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REBUILT
    )
    assert (_site(manager) / "own.py").exists()
    installer.frozen += "evicted-probe==1.0\n"
    assert await manager.evict(_closed) is True

    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert installer.requested == [
        "evicted-probe==1.0\nother==1.0\n",
        *["other==2.0\nown==1.0\nevicted-probe==1.0\n"] * 3,
    ]
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REUSED
    )


@pytest.mark.anyio
async def test_a_reinstall_that_was_cut_off_is_done_again_on_an_empty_venv(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    manager, installer = _host(tmp_path)
    await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
    assert await manager.evict(_closed) is True

    installer.exit_code, installer.frozen = -9, ""
    assert (
        await manager.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    (_site(manager) / "half.py").write_text("x = 1\n")

    next_host, installer = _host(tmp_path)
    assert (
        await next_host.ensure(context_id=_CONTEXT_ID, shared_dir=shared)
        is TaskEnvironmentProvision.REPLACED
    )
    assert installer.requested == ["evicted-probe==1.0\n"]
    assert not (_site(next_host) / "half.py").exists()


def _identity(seed: int) -> TaskEnvironmentSeedIdentity:
    return TaskEnvironmentSeedIdentity(
        perdura=f"{seed:064x}", perdura_abi=f"{seed + 100:064x}"
    )


def _plant(cache: SharedTaskEnvironmentCache, seed: int, used_at: int) -> Path:
    identity = _identity(seed)
    entry = cache.entry(identity)
    entry.mkdir(parents=True)
    (entry / "site").write_text("runtime", encoding="utf-8")
    os.utime(entry.parent, (used_at, used_at))
    return entry


def test_an_instance_owned_cache_keeps_its_current_runtime_and_the_newest_others(
    tmp_path: Path,
) -> None:
    cache = SharedTaskEnvironmentCache(
        tmp_path / "task-environments",
        bound=SealedRuntimeBound(keep=2, uv_cache_max_bytes=0),
    )
    current = _plant(cache, 1, used_at=1_000)
    newest_other = _plant(cache, 2, used_at=4_000)
    older = _plant(cache, 3, used_at=3_000)
    oldest = _plant(cache, 4, used_at=2_000)

    evicted = cache.evict_beyond_bound(_identity(1))

    assert len(evicted) == 2
    assert current.is_dir()
    assert newest_other.is_dir()
    assert not older.exists()
    assert not oldest.exists()
    names = {path.name for path in cache.root.iterdir()}
    assert current.parent.name in names
    assert newest_other.parent.name in names
    assert older.parent.name not in names
    assert oldest.parent.name not in names
    assert not any(name.startswith(".evicted-") for name in names)
    # A second call finds nothing beyond the bound.
    assert cache.evict_beyond_bound(_identity(1)) == ()


def test_a_shared_cache_is_never_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, str(tmp_path / "shared"))
    cache = shared_task_environment_cache(
        tmp_path / "instance",
        bound=SealedRuntimeBound(keep=1, uv_cache_max_bytes=0),
    )
    kept = [_plant(cache, seed, used_at=1_000 + seed) for seed in (1, 2, 3)]

    cache.uv_cache.mkdir()
    (cache.uv_cache / "payload").write_bytes(b"shared")
    assert cache.evict_beyond_bound(_identity(1)) == ()
    assert cache.reclaim_build_inputs() is None
    assert (cache.uv_cache / "payload").read_bytes() == b"shared"
    assert all(entry.is_dir() for entry in kept)


class _Seed:
    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return _identity(1)

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        raise AssertionError("the bound never builds")


@pytest.mark.anyio
async def test_a_uv_build_cache_over_its_bound_is_cleaned(tmp_path: Path) -> None:
    cache = SharedTaskEnvironmentCache(
        tmp_path / "task-environments",
        bound=SealedRuntimeBound(keep=1, uv_cache_max_bytes=64 * 1024),
    )
    bucket = cache.uv_cache / "archive-v0" / "entry"
    bucket.mkdir(parents=True)
    (bucket / "payload").write_bytes(os.urandom(256 * 1024))
    runtime = SealedRuntime(seed=_Seed(), runner=_Runner(), shared_cache=cache)

    await runtime.enforce_bound(_identity(1))

    remaining = (
        sum(path.stat().st_size for path in cache.uv_cache.rglob("*") if path.is_file())
        if cache.uv_cache.exists()
        else 0
    )
    assert remaining <= 64 * 1024


@pytest.mark.anyio
async def test_a_uv_build_cache_within_its_bound_is_kept(tmp_path: Path) -> None:
    cache = SharedTaskEnvironmentCache(
        tmp_path / "task-environments",
        bound=SealedRuntimeBound(keep=1, uv_cache_max_bytes=1024 * 1024),
    )
    bucket = cache.uv_cache / "archive-v0" / "entry"
    bucket.mkdir(parents=True)
    (bucket / "payload").write_bytes(os.urandom(16 * 1024))
    runtime = SealedRuntime(seed=_Seed(), runner=_Runner(), shared_cache=cache)

    await runtime.enforce_bound(_identity(1))

    assert (bucket / "payload").is_file()


@pytest.mark.anyio
async def test_build_inputs_are_reclaimed_only_after_all_builders_release(
    tmp_path: Path,
) -> None:
    cache = SharedTaskEnvironmentCache(
        tmp_path / "task-environments",
        bound=SealedRuntimeBound(keep=1, uv_cache_max_bytes=32 * 1024),
    )
    current = _plant(cache, 1, used_at=1_000)
    wheel_store = cache.root / "workspace-wheels"
    for path in (cache.uv_cache, wheel_store):
        path.mkdir()
        (path / "input").write_bytes(b"x" * (24 * 1024))
    runtime = SealedRuntime(seed=_Seed(), runner=_Runner(), shared_cache=cache)
    second = SharedTaskEnvironmentCache(cache.root)

    async with cache.hold_build_inputs():
        async with second.hold_build_inputs():
            await runtime.enforce_bound(_identity(1))
            assert (cache.uv_cache / "input").is_file()
        await runtime.enforce_bound(_identity(1))
        assert (wheel_store / "input").is_file()
    await runtime.enforce_bound(_identity(1))

    assert not cache.uv_cache.exists()
    assert not wheel_store.exists()
    assert (current / "site").read_text(encoding="utf-8") == "runtime"

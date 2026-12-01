from __future__ import annotations

import array
import asyncio
import errno
import os
import shutil
import socket
import sys
import sysconfig
import venv
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProfile,
    sandbox_profile_allows,
)
from perdura.abi.plugin.capability import AccessScope
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.runtime.execution.python_runtime_source import (
    PythonRuntimeSource,
    capture_python_runtime_source,
)
from perdura.infra.runtime.sandbox import isolated_bootstrap, process_launch
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldDirectoryAnchor,
    HeldFileAnchor,
    prepare_missing_anchored,
    walk_anchored,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.execution.termination import core_dump_path


def test_held_view_resolves_absolute_links_inside_its_root(tmp_path: Path) -> None:
    root = tmp_path / "view"
    root.mkdir()
    (root / "inside").mkdir()
    (root / "inside" / "value").write_bytes(b"captured view")
    (root / "alias").symlink_to("/inside", target_is_directory=True)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    try:
        target = walk_anchored(anchor, "/alias/../inside/value")
        try:
            assert str(target.canonical_path) == "/inside/value"
            assert target.read_bytes(limit=100) == b"captured view"
            with pytest.raises(ValueError):
                target.read_bytes(limit=2)
        finally:
            target.close()
        with pytest.raises(FileNotFoundError):
            walk_anchored(anchor, "/missing")
        with pytest.raises(NotADirectoryError):
            walk_anchored(anchor, "/inside/value/")
    finally:
        anchor.close()


def test_held_view_refuses_retarget_even_when_new_bytes_match(tmp_path: Path) -> None:
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "value").write_bytes(b"same bytes")
    alias = tmp_path / "alias"
    alias.symlink_to("first", target_is_directory=True)
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    target = walk_anchored(anchor, "/alias/value")
    try:
        assert target.read_bytes(limit=100) == b"same bytes"
        alias.unlink()
        alias.symlink_to("second", target_is_directory=True)
        with pytest.raises(PermissionError):
            target.require_current()
    finally:
        target.close()
        anchor.close()


def test_held_view_prepare_reads_no_target_bytes_and_lease_close_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "value").write_bytes(b"private bytes")
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)

    def refuse_read(descriptor: int, size: int, offset: int) -> bytes:
        raise RuntimeError("Preparation attempted a byte read")

    with monkeypatch.context() as preparation:
        preparation.setattr(os, "pread", refuse_read)
        target = walk_anchored(anchor, "/value")
    try:
        anchor.close()
        with pytest.raises(PermissionError):
            target.require_current()
    finally:
        target.close()


def test_held_view_refuses_replaced_parent_and_missing_target(tmp_path: Path) -> None:
    parent = tmp_path / "directory"
    parent.mkdir()
    (parent / "value").write_bytes(b"original")
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    target = walk_anchored(anchor, "/directory/value")
    try:
        parent.rename(tmp_path / "previous")
        parent.mkdir()
        with pytest.raises(FileNotFoundError):
            target.require_current()
        (parent / "value").write_bytes(b"original")
        with pytest.raises(PermissionError):
            target.require_current()
    finally:
        target.close()
        anchor.close()


def test_held_view_symlink_loop_is_bounded(tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to("loop")
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    try:
        with pytest.raises(OSError) as failure:
            walk_anchored(anchor, "/loop")
        assert failure.value.errno == errno.ELOOP
    finally:
        anchor.close()


def test_held_exact_file_anchor_owns_only_the_selected_descriptor(
    tmp_path: Path,
) -> None:
    path = tmp_path / "selected"
    path.write_bytes(b"selected file")
    descriptor = os.open(path, os.O_RDONLY)
    anchor = HeldFileAnchor(descriptor)
    os.close(descriptor)
    anchor.require_current()
    anchor.close()
    with pytest.raises(PermissionError):
        anchor.require_current()
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(PermissionError):
            HeldFileAnchor(directory)
    finally:
        os.close(directory)


def test_held_missing_leaf_refuses_new_collision_and_dangling_link(
    tmp_path: Path,
) -> None:
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    target = prepare_missing_anchored(anchor, "/new")
    try:
        assert str(target.canonical_path) == "/new"
        target.require_current()
        (tmp_path / "new").symlink_to("missing")
        with pytest.raises(FileExistsError):
            target.require_current()
        with pytest.raises(FileExistsError):
            prepare_missing_anchored(anchor, "/new")
        (tmp_path / "new").unlink()
        (tmp_path / "new").write_bytes(b"another writer")
        with pytest.raises(FileExistsError):
            target.require_current()
        assert (tmp_path / "new").read_bytes() == b"another writer"
    finally:
        target.close()
        anchor.close()


def test_held_missing_leaf_requires_existing_parent_and_current_lease(
    tmp_path: Path,
) -> None:
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    anchor = HeldDirectoryAnchor(descriptor)
    os.close(descriptor)
    try:
        prospective = prepare_missing_anchored(anchor, "/absent/leaf")
        try:
            with pytest.raises(FileNotFoundError):
                with prospective.borrow_parent():
                    raise AssertionError(
                        "A missing parent cannot authorize a leaf creation"
                    )
            assert not (tmp_path / "absent").exists()
        finally:
            prospective.close()
        target = prepare_missing_anchored(anchor, "/leaf")
        try:
            anchor.close()
            with pytest.raises(PermissionError):
                target.require_current()
        finally:
            target.close()
    finally:
        anchor.close()


def _host_runtime_source() -> PythonRuntimeSource:
    # These launch-profile tests use the test runner's actual interpreter
    # installation, not a Task entry or a stand-in source authorization flag.
    return capture_python_runtime_source(
        entry=Path(sys.prefix),
        site_packages=Path(sysconfig.get_path("purelib")),
        seed_identity=("launch-profile-unit", "host-interpreter"),
        host_launcher=Path(sys.executable).resolve(),
        host_support_roots=(Path(sys.base_prefix),),
    )


async def _wait_for_probe_entry(entered: anyio.Event, owner: asyncio.Task) -> None:
    observation = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait(
            (owner, observation), return_when=asyncio.FIRST_COMPLETED
        )
        if owner in done:
            await owner
            raise AssertionError("the owner completed without starting its probe")
    finally:
        observation.cancel()
        await asyncio.gather(observation, return_exceptions=True)


@pytest.mark.parametrize("fails", [False, True])
async def test_concurrent_runtime_path_requests_join_one_attempt_and_retry_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    fails: bool,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    attempts: list[Path] = []
    error = RuntimeError("runtime probe refused")
    interpreter = (
        tmp_path
        / ("failed-runtime" if fails else "successful-runtime")
        / "bin"
        / "python"
    )
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()

    async def discover(python: Path, *, process_registry: ProcessRegistry):
        attempts.append(python)
        entered.set()
        await release.wait()
        if fails:
            raise error
        return (python.parent.parent,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", discover)
    first = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await _wait_for_probe_entry(entered, first)
    second = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await anyio.wait_all_tasks_blocked()
    release.set()
    outcomes = await asyncio.gather(first, second, return_exceptions=True)
    assert attempts == [interpreter]
    if fails:
        assert outcomes == [error, error]
        with pytest.raises(RuntimeError):
            await process_launch.resolve_python_runtime_ro_paths(
                interpreter, process_registry=process_registry
            )
        assert attempts == [interpreter, interpreter]
    else:
        assert outcomes == [(interpreter.parent.parent,), (interpreter.parent.parent,)]


async def test_cancelling_a_runtime_path_waiter_keeps_the_owners_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    attempts: list[Path] = []
    interpreter = tmp_path / "runtime" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()

    async def discover(python: Path, *, process_registry: ProcessRegistry):
        attempts.append(python)
        entered.set()
        await release.wait()
        return (python.parent.parent,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", discover)
    first = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await _wait_for_probe_entry(entered, first)
    second = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await anyio.wait_all_tasks_blocked()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    assert await first == (interpreter.parent.parent,)
    assert attempts == [interpreter]


async def test_cancelling_the_runtime_path_owner_releases_joiners_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    attempts: list[Path] = []
    interpreter = tmp_path / "runtime" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()

    async def discover(python: Path, *, process_registry: ProcessRegistry):
        attempts.append(python)
        entered.set()
        await release.wait()
        return (python.parent.parent,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", discover)
    first = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await _wait_for_probe_entry(entered, first)
    second = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )
    )
    await anyio.wait_all_tasks_blocked()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert await process_launch.resolve_python_runtime_ro_paths(
        interpreter, process_registry=process_registry
    ) == (interpreter.parent.parent,)
    assert attempts == [interpreter, interpreter]


async def test_distinct_interpreters_prepare_independently(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    interpreters = tuple(
        tmp_path / name / "bin" / "python" for name in ("first", "second")
    )
    for interpreter in interpreters:
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()

    async def discover(python: Path, *, process_registry: ProcessRegistry):
        if python == interpreters[0]:
            entered.set()
            await release.wait()
        return (python.parent.parent,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", discover)
    first = asyncio.create_task(
        process_launch.resolve_python_runtime_ro_paths(
            interpreters[0], process_registry=process_registry
        )
    )
    await _wait_for_probe_entry(entered, first)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            second = await process_launch.resolve_python_runtime_ro_paths(
                interpreters[1], process_registry=process_registry
            )
        assert second == (interpreters[1].parent.parent,)
    finally:
        release.set()
        await first


async def test_two_event_loops_share_the_process_owned_runtime_path_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    entered = Event()
    joined = Event()
    release = Event()
    attempts: list[Path] = []
    interpreter = tmp_path / "runtime" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()

    async def discover(python: Path, *, process_registry: ProcessRegistry):
        attempts.append(python)
        entered.set()
        await asyncio.to_thread(release.wait)
        return (python.parent.parent,)

    async def use(notify_join: bool) -> tuple[Path, ...]:
        if notify_join:
            asyncio.get_running_loop().call_soon(joined.set)
        return await process_launch.resolve_python_runtime_ro_paths(
            interpreter, process_registry=process_registry
        )

    async def from_other_loop(notify_join: bool) -> tuple[Path, ...]:
        return await anyio.to_thread.run_sync(lambda: asyncio.run(use(notify_join)))

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", discover)
    first = asyncio.create_task(from_other_loop(False))
    second: asyncio.Task[tuple[Path, ...]] | None = None
    try:
        assert await anyio.to_thread.run_sync(entered.wait, 5)
        second = asyncio.create_task(from_other_loop(True))
        assert await anyio.to_thread.run_sync(joined.wait, 5)
    finally:
        release.set()
        first_result = await first
        second_result = await second if second is not None else None
    assert first_result == second_result == (interpreter.parent.parent,)
    assert attempts == [interpreter]


def test_find_venv_python_reads_the_environment_interpreter(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "task"
    interpreter = runtime_root / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(Path(sys.executable).resolve())

    found = process_launch.find_venv_python(runtime_root)

    assert found == interpreter.absolute()
    assert found.resolve() == Path(sys.executable).resolve()


async def test_venv_runtime_probe_is_async_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A discovery child that never answers is stopped at the launch backstop."""

    silent = tmp_path / ".venv" / "bin" / "python"
    silent.parent.mkdir(parents=True)
    silent.write_text("#!/bin/sh\nexec sleep 3600\n", encoding="utf-8")
    silent.chmod(0o755)
    launched: list[ManagedProcess] = []
    started = asyncio.Event()
    spawn = ManagedProcess.spawn

    async def record_spawn(args: list[str], **kwargs: object) -> ManagedProcess:
        process = await spawn(args, **kwargs)
        launched.append(process)
        started.set()
        return process

    monkeypatch.setattr(ManagedProcess, "spawn", record_spawn)
    with held_loop_clock() as clock:
        discovery = asyncio.create_task(
            process_launch.discover_venv_runtime_paths(
                silent, process_registry=process_registry
            )
        )
        await started.wait()
        # Let the discovery arm its wait on the child before time moves.
        for _ in range(16):
            await asyncio.sleep(0)
        assert not discovery.done()
        clock.advance(LAUNCH_BACKSTOP_SECONDS + 1.0)
        with pytest.raises(RuntimeError) as raised:
            await discovery

    [child] = launched
    unanswered = raised.value.__cause__
    assert isinstance(unanswered, process_launch.RuntimePathProbeUnanswered)
    assert unanswered.pid == child.pid
    assert not child.is_alive


async def test_python_runtime_ro_paths_exclude_host_sources(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    install_root = tmp_path / "managed-python"
    interpreter = install_root / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    venv_python = tmp_path / "task" / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(interpreter)
    stdlib = install_root / "lib" / "python3.13"
    stdlib.mkdir(parents=True)
    source_root = tmp_path / "source"
    source_root.mkdir()

    async def _runtime_paths(
        _venv_python: Path, *, process_registry: ProcessRegistry
    ) -> tuple[Path, ...]:
        del process_registry
        return (stdlib,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", _runtime_paths)

    monkeypatch.setattr(sys, "path", [str(source_root)])
    resolved = await process_launch.resolve_python_runtime_ro_paths(
        venv_python, process_registry=process_registry
    )

    assert resolved == (
        install_root.resolve(),
        (tmp_path / "task" / ".venv").resolve(),
    )


async def test_mount_paths_keep_the_directory_alias_a_venv_points_through(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A mount makes a name exist; the interpreter symlink names the alias.

    `uv` installs a managed Python under a versionless alias that symlinks to the
    versioned directory, and points each venv at the alias. Resolving the alias
    away leaves the sandbox without the path the symlink names, and every Step
    dies with `bwrap: execvp .../.venv/bin/python: No such file or directory`.
    """
    versioned = tmp_path / "cpython-3.13.13-linux-x86_64-gnu"
    (versioned / "bin").mkdir(parents=True)
    (versioned / "lib").mkdir()
    interpreter = versioned / "bin" / "python3.13"
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    alias = tmp_path / "cpython-3.13-linux-x86_64-gnu"
    alias.symlink_to(versioned, target_is_directory=True)

    venv = tmp_path / "task-venv"
    (venv / "bin").mkdir(parents=True)
    venv_python = venv / "bin" / "python"
    venv_python.symlink_to(alias / "bin" / "python3.13")

    async def _probe(
        _python: Path, *, process_registry: ProcessRegistry
    ) -> tuple[Path, ...]:
        del process_registry
        return (versioned / "lib",)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", _probe)

    mounts = await process_launch.resolve_python_runtime_ro_paths(
        venv_python, process_registry=process_registry
    )

    assert alias in mounts
    assert versioned in mounts
    assert venv in mounts


async def test_full_access_widens_the_child_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The child's own file and process reach is part of the isolation release.

    The Task's permission profile is untouched: only the copy the bootstrap
    child is handed is widened, for every mode that releases isolation.
    """

    handed: list[SandboxProfile | None] = []

    async def _no_runtime_paths(
        venv_python: Path, *, process_registry: ProcessRegistry
    ) -> tuple[Path, ...]:
        del venv_python, process_registry
        return ()

    def _capture(**kwargs: object) -> list[str]:
        profile = kwargs["sandbox_profile"]
        assert profile is None or isinstance(profile, SandboxProfile)
        handed.append(profile)
        return []

    monkeypatch.setattr(
        process_launch, "resolve_python_runtime_ro_paths", _no_runtime_paths
    )
    monkeypatch.setattr(process_launch, "build_isolated_subprocess_cmd", _capture)
    profile = SandboxProfile(
        profile_id="read-only-task",
        file_read_roots=(str(tmp_path),),
        process_mode=ProcessMode.DENY,
    )

    await process_launch.build_subprocess_cmd(
        venv_python=tmp_path / "python",
        python_runtime_source=_host_runtime_source(),
        workdir=tmp_path,
        chdir=None,
        cmd_addr="tcp://127.0.0.1:1",
        evt_addr="tcp://127.0.0.1:2",
        runtime_identity="runtime-1",
        runtime_artifacts_root=tmp_path / "runtime" / "artifacts",
        process_boundary=resolve_boundary_for_mode(None, SandboxMode.FULL_ACCESS),
        process_registry=process_registry,
        sandbox_profile=profile,
    )

    [child_profile] = handed
    assert child_profile is not None
    assert child_profile.process_mode is ProcessMode.ALLOW
    assert child_profile.file_read_roots == ("/",)
    assert child_profile.file_write_roots == ("/",)
    assert profile.file_write_roots == ()


@pytest.mark.parametrize("staging_link", (None, "parent", "residency"))
async def test_only_the_python_launch_can_write_its_current_residency_dump(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    staging_link: str | None,
) -> None:
    artifacts = tmp_path / "runtime" / "artifacts"
    identity = "current-residency"
    dump = core_dump_path(artifacts, identity)
    if staging_link is not None:
        link = dump.parent.parent if staging_link == "parent" else dump.parent
        target = tmp_path / "foreign-runtime"
        target.mkdir()
        link.parent.mkdir(parents=True)
        link.symlink_to(target, target_is_directory=True)

    common = SandboxProfile(
        profile_id="context-profile",
        runtime_ro_paths=(str(artifacts.parent),),
    )
    handed: list[SandboxProfile] = []

    async def no_runtime_paths(*args: object, **kwargs: object) -> tuple[Path, ...]:
        return ()

    def capture(**kwargs: object) -> list[str]:
        profile = kwargs["sandbox_profile"]
        assert isinstance(profile, SandboxProfile)
        handed.append(profile)
        return ["python"]

    monkeypatch.setattr(
        process_launch, "resolve_python_runtime_ro_paths", no_runtime_paths
    )
    monkeypatch.setattr(process_launch, "build_isolated_subprocess_cmd", capture)

    async def launch() -> list[str]:
        return await process_launch.build_subprocess_cmd(
            venv_python=tmp_path / "python",
            python_runtime_source=_host_runtime_source(),
            workdir=tmp_path / "workspace",
            chdir=None,
            cmd_addr="tcp://127.0.0.1:1",
            evt_addr="tcp://127.0.0.1:2",
            runtime_identity=identity,
            runtime_artifacts_root=artifacts,
            process_boundary=ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.SEATBELT,
                guarantees=(),
            ),
            process_registry=process_registry,
            sandbox_profile=common,
        )

    if staging_link is not None:
        with pytest.raises(ValueError):
            await launch()
        assert handed == []
        return

    await launch()
    [python_profile] = handed
    for path in (dump, dump.with_suffix(".json.tmp")):
        assert not sandbox_profile_allows(
            common,
            scope=AccessScope.FILE,
            op="write",
            selectors={"path": str(path.resolve())},
        )
        assert sandbox_profile_allows(
            python_profile,
            scope=AccessScope.FILE,
            op="write",
            selectors={"path": str(path.resolve())},
        )
    foreign_dump = core_dump_path(artifacts, "foreign-residency")
    assert not sandbox_profile_allows(
        python_profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": str(foreign_dump.resolve())},
    )
    assert common.runtime_rw_paths == ()


@pytest.mark.parametrize("first", ["host", "task"])
async def test_runtime_paths_of_one_environment_never_answer_for_another(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    first: str,
) -> None:
    """Two environments built on one interpreter are two answers.

    A Host `.venv` and a Task environment both point at the same managed
    CPython. Whichever is asked about first must not decide what the other is
    granted: the Task would be refused its own interpreter, or handed the Host's
    environment instead of its own.
    """
    interpreter = tmp_path / f"managed-python-{first}" / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    environments = {
        name: tmp_path / f"{first}-first" / name / ".venv" for name in ("host", "task")
    }
    for environment in environments.values():
        (environment / "bin").mkdir(parents=True)
        (environment / "bin" / "python").symlink_to(interpreter)
    probes: list[Path] = []

    async def _runtime_paths(
        venv_python: Path, *, process_registry: ProcessRegistry
    ) -> tuple[Path, ...]:
        del process_registry
        probes.append(venv_python)
        return (venv_python.parent.parent,)

    monkeypatch.setattr(process_launch, "discover_venv_runtime_paths", _runtime_paths)
    order = ("host", "task") if first == "host" else ("task", "host")
    answers = {
        name: await process_launch.resolve_python_runtime_ro_paths(
            environments[name] / "bin" / "python", process_registry=process_registry
        )
        for name in order
    }
    repeated = await process_launch.resolve_python_runtime_ro_paths(
        environments[order[0]] / "bin" / "python", process_registry=process_registry
    )

    for name, other in (("host", "task"), ("task", "host")):
        assert environments[name] in answers[name]
        assert environments[other] not in answers[name]
    assert repeated == answers[order[0]]
    assert len(probes) == 2


async def test_runtime_discovery_does_not_execute_task_startup_or_grant_editable_host_paths(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    environment = tmp_path / "environment"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    site = Path(
        sysconfig.get_path(
            "purelib", vars={"base": str(environment), "platbase": str(environment)}
        )
    )
    site.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "not-an-interpreter-root"
    outside.mkdir()
    startup_marker = tmp_path / "sitecustomize-ran"
    editable_marker = tmp_path / "executable-pth-ran"
    (site / "sitecustomize.py").write_text(
        "from pathlib import Path\nPath(" + repr(str(startup_marker)) + ").touch()\n"
    )
    (site / "untrusted-editable.pth").write_text(
        str(outside)
        + "\nimport pathlib; pathlib.Path("
        + repr(str(editable_marker))
        + ").touch()\n"
    )
    roots = await process_launch.discover_venv_runtime_paths(
        environment / "bin" / "python", process_registry=process_registry
    )
    assert not startup_marker.exists()
    assert not editable_marker.exists()
    assert outside not in roots
    assert any(site.is_relative_to(root) for root in roots)


async def test_isolated_entry_exports_before_task_startup_and_preserves_late_editable_imports(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """This exercises trusted entry ordering, not a native isolation profile."""
    environment = tmp_path / "environment"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    task_site = Path(
        sysconfig.get_path(
            "purelib", vars={"base": str(environment), "platbase": str(environment)}
        )
    )
    task_site.mkdir(parents=True, exist_ok=True)
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    editable = tmp_path / "editable"
    editable.mkdir()
    (editable / "editable_project.py").write_text("value = 'editable-imported'\n")
    (cwd / "workspace_project.py").write_text("value = 'workspace-imported'\n")
    marker = tmp_path / "task-startup"
    launcher_marker = tmp_path / "task-launcher-executed"
    task_launcher = environment / "bin" / "python"
    task_launcher.unlink()
    task_launcher.write_text(
        "#!/bin/sh\nprintf unexpected > " + str(launcher_marker) + "\nexit 91\n"
    )
    task_launcher.chmod(0o700)
    pth_marker = tmp_path / "task-pth-startup"
    cwd_marker = tmp_path / "cwd-socket-imported"
    (cwd / "socket.py").write_text(
        "from pathlib import Path\nPath(" + repr(str(cwd_marker)) + ").touch()\n"
    )
    (task_site / "sitecustomize.py").write_text(
        "import resource\nfrom pathlib import Path\nPath("
        + repr(str(marker))
        + ").write_text(str(resource.getrlimit(resource.RLIMIT_CORE)[0]))\n"
    )
    (task_site / "editable.pth").write_text(
        str(editable)
        + "\nimport pathlib, resource; pathlib.Path("
        + repr(str(pth_marker))
        + ").write_text(str(resource.getrlimit(resource.RLIMIT_CORE)[0]))\n"
    )
    sealed = tmp_path / "sealed-runtime"
    package = sealed
    for part in ("perdura", "infra", "runtime", "sandbox"):
        package = package / part
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").touch()
    shutil.copyfile(isolated_bootstrap.__file__, package / "isolated_bootstrap.py")
    (package / "bootstrap.py").write_text(
        "import resource\nfrom pathlib import Path\n"
        "from perdura.infra.runtime.sandbox.isolated_bootstrap import activate_task_environment\n"
        "assert not Path(" + repr(str(marker)) + ").exists()\n"
        "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
        "activate_task_environment(" + repr(str(environment)) + ")\n"
        "import editable_project, workspace_project\n"
        "assert editable_project.value == 'editable-imported'\n"
        "assert workspace_project.value == 'workspace-imported'\n"
        "assert Path(" + repr(str(marker)) + ").read_text() == '0'\n"
        "assert Path(" + repr(str(pth_marker)) + ").read_text() == '0'\n"
    )
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    descriptors: list[int] = []
    try:
        process = await ManagedProcess.spawn_bootstrap(
            (
                sys.executable,
                "-I",
                "-S",
                isolated_bootstrap.__file__,
                str(sealed),
            ),
            view_export=sender,
            registry=process_registry,
            cwd=str(cwd),
        )
        sender.close()
        payload, ancillary, flags, _address = await asyncio.to_thread(
            receiver.recvmsg, 128, socket.CMSG_SPACE(3 * array.array("i").itemsize)
        )
        for level, kind, data in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                received = array.array("i")
                received.frombytes(data)
                descriptors.extend(received)
        assert not flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC)
        assert payload == (
            isolated_bootstrap.LINUX_VIEW_EXPORT
            if sys.platform == "linux"
            else isolated_bootstrap.ROOT_VIEW_EXPORT
        )
        assert len(descriptors) == (3 if sys.platform == "linux" else 1)
        root = os.fstat(descriptors[-1])
        actual_root = os.stat("/")
        assert (root.st_dev, root.st_ino) == (actual_root.st_dev, actual_root.st_ino)
        assert not marker.exists()
        assert not launcher_marker.exists()
        assert not pth_marker.exists()
        assert not cwd_marker.exists()
        receiver.send(isolated_bootstrap.VIEW_EXPORT_ACK)
        result = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert result.returncode == 0, result.stderr
        assert result.stdout == b""
        assert marker.read_text() == "0"
        assert not launcher_marker.exists()
        assert pth_marker.read_text() == "0"
        assert not cwd_marker.exists()
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        receiver.close()
        sender.close()

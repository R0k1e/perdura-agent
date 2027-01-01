"""Behavior: a Host CLI reads ordinary home configuration and writes privately.

CLI cases run a real executable installed on the Host through real bubblewrap. The
executable is generic on purpose -- it resolves by bare name from the Host
``PATH``, looks for its configuration under ``$HOME`` and writes its session
back there -- because that is the shape every authenticated CLI has and no
product knows which one an operator installed.

What is proven here cannot be proven with a double: that the Task home at the
Host home's path shows ordinary Host configuration while the CLI's own
install still runs, that the write reached a Context-private layer and left the
Host home unchanged, that another Context cannot see it, that the same Context
can, and that the Host process this suite runs in never had its own environment
touched.

Release cases use real descriptors and filesystem scratch behind the platform
constructor seam, so cancellation and confirmed removal run on every Host.
"""

from __future__ import annotations

import asyncio
import os
import platform
import shlex
import shutil
import stat
import tempfile
from asyncio import gather
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import anyio
import psutil
import pytest
import uvloop
from helpers.host_environment import real_host_execution_snapshot
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    EnvironmentInheritance,
    EnvironmentValue,
    HostExecutionPolicy,
    HostFilesystemMode,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProcessHome,
    SandboxProfile,
    masked_home_view,
    process_home_private_roots,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox import process_home as process_home_module
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
    confined_protected_files,
    confined_protected_roots,
    runtime_process_home,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.held_filesystem_view import HeldDirectoryAnchor
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeLease,
    ProcessHomeRegistry,
    ProcessHomeUnavailable,
    TaskProcessHomeNamespace,
    UnreleasedProcessHome,
    reclaim_process_home,
)
from perdura.infra.runtime.sandbox.temp_root import sandbox_temp_root

_bwrap = shutil.which("bwrap")
_PROCESS_REGISTRY: ProcessRegistry | None = None


@pytest.fixture(autouse=True)
def _bind_process_registry(process_registry: ProcessRegistry) -> Iterator[None]:
    global _PROCESS_REGISTRY
    _PROCESS_REGISTRY = process_registry
    try:
        yield
    finally:
        _PROCESS_REGISTRY = None


def _process_home_registry() -> ProcessHomeRegistry:
    if _PROCESS_REGISTRY is None:
        raise RuntimeError("test_host_cli_process_home requires process_registry")
    return ProcessHomeRegistry(_PROCESS_REGISTRY)


def _process_registry() -> ProcessRegistry:
    if _PROCESS_REGISTRY is None:
        raise RuntimeError("test_host_cli_process_home requires process_registry")
    return _PROCESS_REGISTRY


_bwrap_required = pytest.mark.skipif(
    platform.system() != "Linux" or _bwrap is None,
    reason="the copy-on-write Host home needs Linux user and mount namespaces",
)

# What a Shell session used to be given: a fixed system path and a home nobody
# on this host has logged into.
_LEGACY_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_LEGACY_HOME = "/root"

_FIXTURE_CLI_NAME = "example-agent-cli"
_FIXTURE_CLI_SOURCE = """#!/bin/sh
set -e
config="$HOME/.example-agent/config.json"
if [ -f "$config" ]; then
  echo "login=$(cat "$config")"
else
  echo "no-login"
fi
mkdir -p "$HOME/.example-agent"
printf '%s\\n' "$1" >> "$HOME/.example-agent/session.json"
cat "$HOME/.example-agent/session.json"
"""


def _runtime_identity(run_label: str) -> str:
    return f"process-home-{run_label}"


def _install_fixture_cli(install_root: Path) -> Path:
    """Install a real executable on the Host, the way a package manager would."""

    binary_dir = install_root / ".local" / "toolchain" / "bin"
    binary_dir.mkdir(parents=True, exist_ok=True)
    executable = binary_dir / _FIXTURE_CLI_NAME
    executable.write_text(_FIXTURE_CLI_SOURCE, encoding="utf-8")
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return executable


def _authenticate_host_home(host_home: Path) -> Path:
    configuration = host_home / ".example-agent" / "config.json"
    configuration.parent.mkdir(parents=True, exist_ok=True)
    configuration.write_text('{"account":"host-user"}', encoding="utf-8")
    return configuration


def _host_snapshot(*, host_home: Path, install_root: Path):
    binary_dir = install_root / ".local" / "toolchain" / "bin"
    return capture_host_execution_snapshot(
        {
            "PATH": f"{binary_dir}:{os.environ.get('PATH', '')}",
            "HOME": str(host_home),
            "LANG": "C.UTF-8",
        }
    )


def _profile_for(
    *,
    runtime_identity: str,
    workdir: Path,
    snapshot,
    policy: HostExecutionPolicy,
) -> SandboxProfile:
    workdir.mkdir(parents=True, exist_ok=True)
    return base_sandbox_profile(
        facts=FilesystemFacts(),
        access_seed=SandboxAccessSeed(
            file_read_roots=("/",)
            if policy.host_filesystem is HostFilesystemMode.READ_ONLY
            else (str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.ALLOW,
        ),
        workdir=workdir,
        runtime_root=workdir / "runtime",
        storage_dir=workdir,
        host_filesystem=policy.host_filesystem,
        host_environment=snapshot,
        process_home=runtime_process_home(
            facts=FilesystemFacts(),
            host_environment=snapshot,
            host_execution=policy,
            runtime_root=workdir / "runtime",
            merged_root=workdir.parent / "merged",
            isolation_released=SandboxMode.WORKSPACE_WRITE.releases_isolation,
        ),
    )


async def _run_cli(
    *,
    registry: ProcessHomeRegistry,
    process_registry: ProcessRegistry,
    runtime_identity: str,
    profile: SandboxProfile,
    workdir: Path,
    environment: dict[str, str],
    argument: str,
    executable: str = _FIXTURE_CLI_NAME,
) -> tuple[int, str]:
    lease = None
    if profile.process_home is not None:
        lease = await registry.acquire(
            runtime_identity=runtime_identity,
            process_home=profile.process_home,
            profile=profile,
        )
    command = build_bwrap_cmd(
        ["/bin/sh", "-c", f"{executable} {argument} 2>&1"],
        workdir,
        sandbox_profile=profile,
    )
    try:
        process = await ManagedProcess.spawn(
            tuple(command) if lease is None else lease.wrap(command),
            kind=ManagedProcessKind.PROBE,
            cwd=str(workdir),
            env=environment,
            stdout=-1,
            stderr=-1,
            pass_fds=() if lease is None else lease.pass_fds,
            registry=process_registry,
        )
        output = await process.communicate()
    finally:
        if lease is not None:
            await lease.release()
    return (
        output.returncode if output.returncode is not None else -1,
        output.stdout.decode("utf-8", errors="replace"),
    )


def _owned_home(root: Path) -> SandboxProcessHome:
    host_home = root / "host-home"
    host_home.mkdir()
    home = SandboxProcessHome(
        host_home=str(host_home),
        lower=str(host_home),
        upper=str(root / "upper"),
        work=str(root / "work"),
        merged=str(root / "merged"),
    )
    for path in (home.upper, home.work, home.merged):
        Path(path).mkdir()
    return home


def _descriptor_namespace(home: SandboxProcessHome) -> TaskProcessHomeNamespace:
    descriptor = os.open(home.merged, os.O_RDONLY | os.O_DIRECTORY)
    try:
        merged_anchor = HeldDirectoryAnchor(descriptor)
    finally:
        os.close(descriptor)
    return TaskProcessHomeNamespace(
        runtime_identity="owned-home",
        process_home=home,
        user_namespace_fd=os.open(os.devnull, os.O_RDONLY),
        mount_namespace_fd=os.open(os.devnull, os.O_RDONLY),
        merged_anchor=merged_anchor,
    )


def _install_home_constructor(monkeypatch: pytest.MonkeyPatch) -> None:
    async def create(
        *,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        credential_files: tuple[Path, ...],
    ) -> TaskProcessHomeNamespace:
        del credential_files
        for value in (
            process_home.lower,
            process_home.upper,
            process_home.work,
            process_home.merged,
        ):
            Path(value).mkdir(parents=True, exist_ok=True)
        return _descriptor_namespace(process_home)

    initialize = ProcessHomeRegistry.__init__

    def initialize_registry(registry, process_registry, **arguments):
        initialize(registry, process_registry, namespace_factory=create, **arguments)

    monkeypatch.setattr(ProcessHomeRegistry, "__init__", initialize_registry)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_uses_new_registry", [False, True])
async def test_cancelled_last_home_lease_remains_owned_until_release_finishes(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    replacement_uses_new_registry: bool,
) -> None:
    home = _owned_home(tmp_path)
    _install_home_constructor(monkeypatch)
    registry = ProcessHomeRegistry(process_registry)
    lease = await registry.acquire(runtime_identity="owned-home", process_home=home)
    entered = Event()
    proceed = Event()
    finished = Event()
    discard = process_home_module.shutil.rmtree

    def gated_discard(path, *args, **kwargs) -> None:
        if Path(path) != Path(home.work):
            return discard(path, *args, **kwargs)
        entered.set()
        try:
            if not proceed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("home destruction was not released")
            discard(path, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(process_home_module.shutil, "rmtree", gated_discard)
    release = asyncio.create_task(lease.release())
    replacement_acquisition: asyncio.Task[ProcessHomeLease] | None = None
    try:
        assert await anyio.to_thread.run_sync(
            entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release
        assert registry.unreleased_namespaces() == (
            UnreleasedProcessHome(runtime_identity="owned-home", process_home=home),
        )
        acquiring = anyio.Event()
        acquired = anyio.Event()
        replacement_registry = (
            ProcessHomeRegistry(process_registry)
            if replacement_uses_new_registry
            else registry
        )

        async def acquire_replacement() -> ProcessHomeLease:
            acquiring.set()
            replacement_lease = await replacement_registry.acquire(
                runtime_identity="owned-home", process_home=home
            )
            acquired.set()
            return replacement_lease

        replacement_acquisition = asyncio.create_task(acquire_replacement())
        await acquiring.wait()
        assert not acquired.is_set()
        proceed.set()
        await lease.release()
        replacement = await replacement_acquisition
        await replacement.release()
        assert registry.unreleased_namespaces() == ()
    finally:
        proceed.set()
        with suppress(asyncio.CancelledError):
            await release
        await lease.release()
        if replacement_acquisition is not None:
            replacement = await replacement_acquisition
            await replacement.release()
        assert await anyio.to_thread.run_sync(
            finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


@pytest.mark.asyncio
async def test_retrying_cancelled_home_close_preserves_a_recycled_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _owned_home(tmp_path)
    namespace = _descriptor_namespace(home)
    descriptor = namespace.user_namespace_fd
    entered = Event()
    proceed = Event()
    finished = Event()
    discard = process_home_module.shutil.rmtree

    def gated_discard(path, *args, **kwargs) -> None:
        if Path(path) != Path(home.work):
            return discard(path, *args, **kwargs)
        entered.set()
        try:
            if not proceed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("home destruction was not released")
            discard(path, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(process_home_module.shutil, "rmtree", gated_discard)
    close = asyncio.create_task(namespace.aclose())
    owns_replacement = False
    try:
        assert await anyio.to_thread.run_sync(
            entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close
        replacement = os.open(home.lower, os.O_RDONLY)
        if replacement != descriptor:
            os.dup2(replacement, descriptor)
            os.close(replacement)
        owns_replacement = True
        proceed.set()
        await namespace.aclose()
        assert os.fstat(descriptor).st_ino == Path(home.lower).stat().st_ino
    finally:
        proceed.set()
        with suppress(asyncio.CancelledError):
            await close
        await namespace.aclose()
        assert await anyio.to_thread.run_sync(
            finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        if owns_replacement:
            with suppress(OSError):
                os.close(descriptor)


@pytest.mark.asyncio
async def test_home_release_failure_keeps_the_namespace_owned(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _owned_home(tmp_path)
    _install_home_constructor(monkeypatch)
    registry = ProcessHomeRegistry(process_registry)
    lease = await registry.acquire(runtime_identity="owned-home", process_home=home)
    (Path(home.merged) / "still-mounted").write_text("occupied", encoding="utf-8")

    with pytest.raises(OSError):
        await lease.release()

    assert registry.unreleased_namespaces() == (
        UnreleasedProcessHome(runtime_identity="owned-home", process_home=home),
    )
    with pytest.raises(OSError):
        await registry.acquire(runtime_identity="owned-home", process_home=home)


@pytest.mark.asyncio
async def test_new_host_reclaim_cannot_publish_paths_an_old_worker_still_deletes(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _owned_home(tmp_path)
    _install_home_constructor(monkeypatch)
    old_registry = ProcessHomeRegistry(process_registry)
    lease = await old_registry.acquire(runtime_identity="owned-home", process_home=home)
    entered = Event()
    proceed = Event()
    finished = Event()
    discard = process_home_module.shutil.rmtree

    def gated_discard(path, *args, **kwargs) -> None:
        if Path(path) != Path(home.work):
            return discard(path, *args, **kwargs)
        if not entered.is_set():
            entered.set()
            try:
                if not proceed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    raise TimeoutError("old Host destruction was not released")
                discard(path, *args, **kwargs)
            finally:
                finished.set()
        else:
            discard(path, *args, **kwargs)

    monkeypatch.setattr(process_home_module.shutil, "rmtree", gated_discard)
    release = asyncio.create_task(lease.release())
    replacement: ProcessHomeLease | None = None
    try:
        assert await anyio.to_thread.run_sync(
            entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release
        entry = UnreleasedProcessHome(runtime_identity="owned-home", process_home=home)
        # product-budget: the test holds the lease, so the reclaim stays blocked; the window only ends this attempt
        with anyio.move_on_after(0.1) as reclaim_scope:
            await reclaim_process_home(entry)
        if reclaim_scope.cancelled_caught:
            proceed.set()
            await lease.release()
            await reclaim_process_home(entry)
        new_registry = ProcessHomeRegistry(process_registry)
        replacement = await new_registry.acquire(
            runtime_identity="owned-home", process_home=home
        )
        Path(home.work).mkdir(exist_ok=True)
        Path(home.merged).mkdir(exist_ok=True)
        replacement_scratch = Path(home.work) / "replacement.txt"
        replacement_scratch.write_text("new Host", encoding="utf-8")
        proceed.set()
        await lease.release()

        assert replacement_scratch.read_text(encoding="utf-8") == "new Host"
        assert reclaim_scope.cancelled_caught
    finally:
        proceed.set()
        await lease.release()
        if replacement is not None:
            await replacement.release()
        assert await anyio.to_thread.run_sync(
            finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


@pytest.mark.asyncio
async def test_namespace_destruction_result_survives_its_first_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _owned_home(tmp_path)
    namespace = _descriptor_namespace(home)
    entered = Event()
    proceed = Event()
    finished = Event()
    loop_finished = Event()
    discard = process_home_module.shutil.rmtree

    def gated_discard(path, *args, **kwargs) -> None:
        if Path(path) != Path(home.work):
            return discard(path, *args, **kwargs)
        entered.set()
        try:
            if not proceed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("cross-loop destruction was not released")
            discard(path, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(process_home_module.shutil, "rmtree", gated_discard)

    async def close_in_first_loop() -> None:
        close = asyncio.create_task(namespace.aclose())
        try:
            assert await anyio.to_thread.run_sync(
                entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close
        finally:
            if not close.done():
                close.cancel()
                await asyncio.gather(close, return_exceptions=True)

    def run_first_loop() -> None:
        try:
            asyncio.run(close_in_first_loop())
        finally:
            loop_finished.set()

    first_loop = Thread(target=run_first_loop, daemon=True)
    first_loop.start()
    try:
        assert await anyio.to_thread.run_sync(
            loop_finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        with pytest.raises(TimeoutError):
            # product-budget: the test holds the close, so it cannot return; the window only observes that
            with anyio.fail_after(0.1):
                await namespace.aclose()
        proceed.set()
        await namespace.aclose()
    finally:
        proceed.set()
        assert await anyio.to_thread.run_sync(
            finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        await anyio.to_thread.run_sync(
            first_loop.join, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert not first_loop.is_alive()


class TestHostCliProcessHome:
    @pytest.mark.asyncio
    @_bwrap_required
    async def test_the_default_policy_resolves_a_host_cli_and_ordinary_configuration(
        self,
        tmp_path: Path,
    ) -> None:
        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-a" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-a"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        assert profile.process_home is not None
        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile,
                workdir=workdir,
                environment=build_task_process_environment(
                    host_environment=snapshot,
                    host_execution=policy,
                    task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                    workdir=workdir,
                    runtime={},
                ),
                argument="first",
            )
        finally:
            await registry.aclose()

        assert code == 0, output
        assert '"account":"host-user"' in output
        assert "first" in output

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_a_fixed_system_path_and_root_home_reach_neither(
        self,
        tmp_path: Path,
    ) -> None:
        """The environment a Shell session used to be given cannot do this."""

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        legacy_policy = HostExecutionPolicy(
            inherit=EnvironmentInheritance.NONE,
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL,
            set=(
                EnvironmentValue(name="PATH", value=_LEGACY_SYSTEM_PATH),
                EnvironmentValue(name="HOME", value=_LEGACY_HOME),
            ),
        )
        workdir = tmp_path / "run-legacy" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-legacy"),
            workdir=workdir,
            snapshot=snapshot,
            policy=legacy_policy,
        )
        assert profile.process_home is None
        environment = build_task_process_environment(
            host_environment=snapshot,
            host_execution=legacy_policy,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
            workdir=workdir,
            runtime={},
        )
        assert environment["PATH"] == _LEGACY_SYSTEM_PATH
        assert environment["HOME"] == _LEGACY_HOME
        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-legacy"),
                profile=profile,
                workdir=workdir,
                environment=environment,
                argument="first",
            )
            absolute_code, absolute_output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-legacy"),
                profile=profile,
                workdir=workdir,
                environment=environment,
                argument="first",
                executable=str(
                    host_home / ".local" / "toolchain" / "bin" / _FIXTURE_CLI_NAME
                ),
            )
        finally:
            await registry.aclose()

        # The fixed system path cannot resolve a Host-installed executable.
        assert code != 0
        # Naming it outright does not help either: neither the executable nor
        # the login state it reads is inside the Run filesystem namespace.
        assert absolute_code != 0

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_a_cli_write_is_private_and_the_host_home_is_unchanged(
        self,
        tmp_path: Path,
    ) -> None:
        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        configuration = _authenticate_host_home(host_home)
        configuration_bytes = configuration.read_bytes()
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-a" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-a"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        assert profile.process_home is not None
        environment = build_task_process_environment(
            host_environment=snapshot,
            host_execution=policy,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
            workdir=workdir,
            runtime={},
        )
        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile,
                workdir=workdir,
                environment=environment,
                argument="session-one",
            )
            assert code == 0, output

            # The same Run, a new process: its own earlier write is still there.
            second_code, second_output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile,
                workdir=workdir,
                environment=environment,
                argument="session-two",
            )
        finally:
            await registry.aclose()

        assert second_code == 0, second_output
        assert "session-one" in second_output
        assert "session-two" in second_output

        assert not (host_home / ".example-agent" / "session.json").exists()
        assert configuration.read_bytes() == configuration_bytes
        upper_session = (
            Path(profile.process_home.upper) / ".example-agent" / "session.json"
        )
        assert upper_session.is_file()
        assert "session-one" in upper_session.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_two_tasks_never_share_an_upper_layer(self, tmp_path: Path) -> None:
        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        environments: dict[str, tuple[SandboxProfile, Path, dict[str, str]]] = {}
        for run_label in ("run-a", "run-b"):
            runtime_identity = _runtime_identity(run_label)
            workdir = tmp_path / run_label / "workdir"
            profile = _profile_for(
                runtime_identity=runtime_identity,
                workdir=workdir,
                snapshot=snapshot,
                policy=policy,
            )
            environments[run_label] = (
                profile,
                workdir,
                build_task_process_environment(
                    host_environment=snapshot,
                    host_execution=policy,
                    task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                    workdir=workdir,
                    runtime={},
                ),
            )
        registry = _process_home_registry()
        try:
            profile_a, workdir_a, environment_a = environments["run-a"]
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile_a,
                workdir=workdir_a,
                environment=environment_a,
                argument="only-run-a",
            )
            assert code == 0, output

            profile_b, workdir_b, environment_b = environments["run-b"]
            other_code, other_output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-b"),
                profile=profile_b,
                workdir=workdir_b,
                environment=environment_b,
                argument="only-run-b",
            )
        finally:
            await registry.aclose()

        assert other_code == 0, other_output
        assert "only-run-b" in other_output
        assert profile_a.process_home is not None
        assert profile_b.process_home is not None
        assert profile_a.process_home.upper != profile_b.process_home.upper

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_two_concurrent_processes_of_one_task_share_one_view(
        self,
        tmp_path: Path,
    ) -> None:
        """A Run runs its Python process and a Shell session at the same time.

        Two overlay mounts over one upper directory is undefined behaviour, so
        both processes join one namespace rather than each assembling its own.
        """

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-a" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-a"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        assert profile.process_home is not None
        environment = build_task_process_environment(
            host_environment=snapshot,
            host_execution=policy,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
            workdir=workdir,
            runtime={},
        )
        registry = _process_home_registry()
        try:
            held = await registry.acquire(
                runtime_identity=_runtime_identity("run-a"),
                process_home=profile.process_home,
            )
            try:
                results = await gather(
                    *(
                        _run_cli(
                            registry=registry,
                            process_registry=_process_registry(),
                            runtime_identity=_runtime_identity("run-a"),
                            profile=profile,
                            workdir=workdir,
                            environment=environment,
                            argument=f"concurrent-{index}",
                        )
                        for index in range(4)
                    )
                )
            finally:
                await held.release()
        finally:
            await registry.aclose()

        for code, output in results:
            assert code == 0, output
        session = Path(profile.process_home.upper) / ".example-agent" / "session.json"
        recorded = session.read_text(encoding="utf-8")
        for index in range(4):
            assert f"concurrent-{index}" in recorded

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_running_a_host_cli_never_touches_this_process_environment(
        self,
        tmp_path: Path,
    ) -> None:
        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-a" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-a"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        before = dict(os.environ)
        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile,
                workdir=workdir,
                environment=build_task_process_environment(
                    host_environment=snapshot,
                    host_execution=policy,
                    task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                    workdir=workdir,
                    runtime={},
                ),
                argument="probe",
            )
        finally:
            await registry.aclose()

        assert code == 0, output
        assert dict(os.environ) == before
        assert real_host_execution_snapshot().mapping() == before

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_the_view_assembles_at_the_real_sandbox_temporary_root(
        self,
        tmp_path: Path,
    ) -> None:
        """Production assembles the view under the sandbox temporary root.

        That root is replaced by a private tmpfs inside the sandbox, so this
        proves the bind source is resolved outside it rather than through the
        namespace being built.
        """

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        runtime_identity = _runtime_identity(f"run-{uuid4().hex}")
        workdir = tmp_path / runtime_identity / "workdir"
        workdir.mkdir(parents=True)
        profile = base_sandbox_profile(
            facts=FilesystemFacts(),
            access_seed=SandboxAccessSeed(
                file_read_roots=("/",),
                file_write_roots=(str(workdir),),
                process_mode=ProcessMode.ALLOW,
            ),
            workdir=workdir,
            runtime_root=workdir / "runtime",
            storage_dir=workdir,
            host_filesystem=policy.host_filesystem,
            host_environment=snapshot,
            process_home=runtime_process_home(
                facts=FilesystemFacts(),
                host_environment=snapshot,
                host_execution=policy,
                runtime_root=workdir / "runtime",
                merged_root=Path(sandbox_temp_root(FilesystemFacts())),
                isolation_released=SandboxMode.WORKSPACE_WRITE.releases_isolation,
            ),
        )
        assert profile.process_home is not None
        assert profile.process_home.merged.startswith(
            sandbox_temp_root(FilesystemFacts())
        )
        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=runtime_identity,
                profile=profile,
                workdir=workdir,
                environment=build_task_process_environment(
                    host_environment=snapshot,
                    host_execution=policy,
                    task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                    workdir=workdir,
                    runtime={},
                ),
                argument="temp-root",
            )
        finally:
            await registry.aclose()

        assert code == 0, output
        assert '"account":"host-user"' in output
        assert not Path(profile.process_home.merged).exists()

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_the_private_upper_outlives_a_delegated_workspace(
        self,
        tmp_path: Path,
    ) -> None:
        """A Run that gives back its workspace keeps what its CLI wrote.

        The upper layer belongs to the Run's own storage root, not to the
        directory a Context happened to delegate, so unmounting one leaves the
        other untouched.
        """

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        task_storage_root = tmp_path / "run-a" / "storage"
        delegated_workspace = tmp_path / "worktrees" / "impl-r42"
        task_storage_root.mkdir(parents=True)
        delegated_workspace.mkdir(parents=True)
        profile = base_sandbox_profile(
            facts=FilesystemFacts(),
            access_seed=SandboxAccessSeed(
                file_read_roots=(str(delegated_workspace),),
                file_write_roots=(str(delegated_workspace), str(task_storage_root)),
                process_mode=ProcessMode.ALLOW,
            ),
            workdir=delegated_workspace,
            runtime_root=task_storage_root / "runtime",
            storage_dir=task_storage_root,
            host_filesystem=policy.host_filesystem,
            host_environment=snapshot,
            process_home=runtime_process_home(
                facts=FilesystemFacts(),
                host_environment=snapshot,
                host_execution=policy,
                runtime_root=task_storage_root / "runtime",
                merged_root=tmp_path / "merged",
                isolation_released=SandboxMode.WORKSPACE_WRITE.releases_isolation,
            ),
        )
        assert profile.process_home is not None
        assert Path(profile.process_home.upper).is_relative_to(task_storage_root)
        assert not Path(profile.process_home.upper).is_relative_to(delegated_workspace)

        registry = _process_home_registry()
        try:
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("run-a"),
                profile=profile,
                workdir=delegated_workspace,
                environment=build_task_process_environment(
                    host_environment=snapshot,
                    host_execution=policy,
                    task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                    workdir=delegated_workspace,
                    runtime={},
                ),
                argument="before-unmount",
            )
        finally:
            await registry.aclose()

        assert code == 0, output
        shutil.rmtree(delegated_workspace)

        session = Path(profile.process_home.upper) / ".example-agent" / "session.json"
        assert session.is_file()
        assert "before-unmount" in session.read_text(encoding="utf-8")

    @_bwrap_required
    def test_the_view_is_assembled_and_joined_on_the_production_event_loop(
        self,
        tmp_path: Path,
    ) -> None:
        """The runtime serves on uvloop, and its children are not fork-clean.

        A libuv-spawned child still carries a second thread where a
        between-fork-and-exec callback would run, and both entering and
        creating a user namespace need a single-threaded caller: the kernel
        answers EINVAL. Every Run boot failed that way until the namespace work
        moved into a process of its own, so this drives the same flow on the
        loop the runtime actually uses.
        """

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-uvloop" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-uvloop"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        assert profile.process_home is not None
        environment = build_task_process_environment(
            host_environment=snapshot,
            host_execution=policy,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
            workdir=workdir,
            runtime={},
        )

        async def run() -> tuple[int, str]:
            async with ProcessBroker.running() as broker:
                process_registry = ProcessRegistry(broker)
                registry = ProcessHomeRegistry(process_registry)
                try:
                    return await _run_cli(
                        registry=registry,
                        process_registry=process_registry,
                        runtime_identity=_runtime_identity("run-uvloop"),
                        profile=profile,
                        workdir=workdir,
                        environment=environment,
                        argument="on-uvloop",
                    )
                finally:
                    await registry.aclose()
                    await process_registry.shutdown_all()

        code, output = uvloop.run(run())

        assert code == 0, output
        assert '"account":"host-user"' in output
        assert "on-uvloop" in output

    @pytest.mark.asyncio
    @_bwrap_required
    async def test_a_read_only_host_root_leaves_the_task_workdir_writable(
        self,
        tmp_path: Path,
    ) -> None:
        """Reading the whole Host is not the same as losing the writable Run."""

        host_home = tmp_path / "host-home"
        host_home.mkdir()
        _install_fixture_cli(host_home)
        _authenticate_host_home(host_home)
        # Outside every base mount, outside the private tmpfs and outside the
        # Host home, so only the read-only Host root can reach it.
        outside = Path("/var/tmp") / f"perdura-host-root-probe-{uuid4().hex}"
        outside.write_text("host-readable", encoding="utf-8")
        snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        workdir = tmp_path / "run-a" / "workdir"
        profile = _profile_for(
            runtime_identity=_runtime_identity("run-a"),
            workdir=workdir,
            snapshot=snapshot,
            policy=policy,
        )
        assert profile.process_home is not None
        registry = _process_home_registry()
        try:
            lease = await registry.acquire(
                runtime_identity=_runtime_identity("run-a"),
                process_home=profile.process_home,
            )
            command = build_bwrap_cmd(
                [
                    "/bin/sh",
                    "-c",
                    f"cat {outside} && echo task-output > {workdir}/result.txt "
                    f"&& (echo denied > {outside} 2>/dev/null "
                    f"&& echo HOST_WRITE_SUCCEEDED || echo host-write-refused)",
                ],
                workdir,
                sandbox_profile=profile,
            )
            try:
                process = await ManagedProcess.spawn(
                    lease.wrap(command),
                    kind=ManagedProcessKind.PROBE,
                    cwd=str(workdir),
                    env=build_task_process_environment(
                        host_environment=snapshot,
                        host_execution=policy,
                        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                        workdir=workdir,
                        runtime={},
                    ),
                    stdout=-1,
                    stderr=-1,
                    pass_fds=lease.pass_fds,
                    registry=_process_registry(),
                )
                output = await process.communicate()
            finally:
                await lease.release()
        finally:
            await registry.aclose()
            outside_content = outside.read_text(encoding="utf-8")
            outside.unlink()

        stdout = output.stdout.decode("utf-8", errors="replace")
        assert "host-readable" in stdout, (
            f"returncode={output.returncode!r} "
            f"stderr={output.stderr.decode('utf-8', errors='replace')!r}"
        )
        assert (workdir / "result.txt").read_text(encoding="utf-8").strip() == (
            "task-output"
        )
        assert outside_content == "host-readable"


@pytest.mark.asyncio
@_bwrap_required
async def test_ordinary_home_lower_preserves_native_protected_alias_and_future_masks(
    tmp_path: Path,
) -> None:
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    _install_fixture_cli(host_home)
    _authenticate_host_home(host_home)
    ordinary = host_home / ".config" / "gh" / "hosts.yml"
    ordinary.parent.mkdir(parents=True)
    ordinary.write_text("ordinary-home-evidence", encoding="utf-8")
    secret = host_home / ".ssh" / "id_fixture"
    secret.parent.mkdir()
    secret.write_text("protected-home-evidence", encoding="utf-8")
    alias = ordinary.parent / "protected-link"
    alias.symlink_to(secret)
    private = host_home / ".perdura"
    private.mkdir()
    snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
    policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
    workdir = tmp_path / "context" / "workdir"
    profile = _profile_for(
        runtime_identity=_runtime_identity("masked-home"),
        workdir=workdir,
        snapshot=snapshot,
        policy=policy,
    )
    profile = profile.model_copy(
        update={
            "file_excluded_roots": (*profile.file_excluded_roots, str(secret.parent)),
            "file_scoped_roots": (*profile.file_scoped_roots, str(private)),
        }
    )
    environment = build_task_process_environment(
        host_environment=snapshot,
        host_execution=policy,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        workdir=workdir,
        runtime={},
    )
    registry = _process_home_registry()
    try:
        code, output = await _run_cli(
            registry=registry,
            process_registry=_process_registry(),
            runtime_identity=_runtime_identity("masked-home"),
            profile=profile,
            workdir=workdir,
            environment=environment,
            executable="/bin/cat",
            argument=shlex.quote(str(ordinary)),
        )
        assert code == 0, output
        assert "ordinary-home-evidence" in output
        # This source did not exist when the profile was compiled or its home
        # namespace first opened. Its whole scoped parent remains hidden.
        future = private / "future-sibling" / "_instance" / "db" / "domain.db"
        future.parent.mkdir(parents=True)
        future.write_text("future-private-evidence", encoding="utf-8")
        for denied in (secret, alias, future):
            code, output = await _run_cli(
                registry=registry,
                process_registry=_process_registry(),
                runtime_identity=_runtime_identity("masked-home"),
                profile=profile,
                workdir=workdir,
                environment=environment,
                executable="/bin/cat",
                argument=shlex.quote(str(denied)),
            )
            assert code != 0, output
            assert "protected-home-evidence" not in output
            assert "future-private-evidence" not in output
    finally:
        await registry.aclose()
    assert ordinary.read_text() == "ordinary-home-evidence"
    assert secret.read_text() == "protected-home-evidence"


@pytest.mark.asyncio
async def test_home_mask_construction_never_follows_an_upper_symlink(
    tmp_path: Path, process_registry: ProcessRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _owned_home(tmp_path)
    trap = tmp_path / "host-trap"
    trap.mkdir()
    marker = trap / "unchanged"
    marker.write_text("host-trap-evidence")
    (Path(home.upper) / ".local").symlink_to(trap)
    profile = SandboxProfile(
        profile_id="upper-no-follow",
        process_home=home,
        file_excluded_roots=(
            str(Path(home.host_home) / ".local" / "share" / "keyrings"),
        ),
    )
    _install_home_constructor(monkeypatch)
    registry = ProcessHomeRegistry(process_registry)
    lease = await registry.acquire(
        runtime_identity="owned-home", process_home=home, profile=profile
    )
    try:
        assert not (Path(home.upper) / ".local").is_symlink()
        assert (Path(home.upper) / ".local" / "share" / "keyrings").is_dir()
        assert sorted(path.name for path in trap.iterdir()) == ["unchanged"]
        assert marker.read_text() == "host-trap-evidence"
    finally:
        await lease.release()
        await registry.aclose()


@pytest.mark.asyncio
async def test_a_hidden_credential_file_leaves_nothing_in_the_private_upper(
    tmp_path: Path, process_registry: ProcessRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _owned_home(tmp_path)
    host_home = Path(home.host_home)
    (host_home / "dotfiles").mkdir()
    (host_home / ".docker").symlink_to(host_home / "dotfiles")
    files = tuple(
        str(host_home / name)
        for name in (".netrc", ".docker/config.json", "dotfiles/config.json")
    )
    profile = SandboxProfile(
        profile_id="hidden-files",
        process_home=home,
        file_excluded_roots=(
            *files,
            str(host_home / ".ssh"),
            *process_home_private_roots(home),
        ),
        file_excluded_files=files,
    )
    _install_home_constructor(monkeypatch)
    registry = ProcessHomeRegistry(process_registry)
    lease = await registry.acquire(
        runtime_identity="owned-home", process_home=home, profile=profile
    )
    try:
        # What a program meets at each name is read through the assembled view
        # by the Linux tests below.
        assert [entry.name for entry in Path(home.upper).iterdir()] == [".ssh"]
    finally:
        await lease.release()
        await registry.aclose()


@pytest.mark.asyncio
async def test_a_home_whose_masks_the_task_could_change_is_refused(
    tmp_path: Path, process_registry: ProcessRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _owned_home(tmp_path)
    file = str(Path(home.host_home) / ".netrc")
    _install_home_constructor(monkeypatch)
    registry = ProcessHomeRegistry(process_registry)
    with pytest.raises(ProcessHomeUnavailable):
        await registry.acquire(
            runtime_identity="owned-home",
            process_home=home,
            profile=SandboxProfile(
                profile_id="reachable-masks",
                process_home=home,
                file_excluded_roots=(file,),
                file_excluded_files=(file,),
            ),
        )
    await registry.aclose()


@pytest.fixture
def overlay_home() -> Iterator[Path]:
    """A home on the container's own overlay root; other machines have none."""

    [root] = [
        item for item in psutil.disk_partitions(all=True) if item.mountpoint == "/"
    ]
    if root.fstype != "overlay" or not os.access("/srv", os.W_OK):
        pytest.skip("needs a writable directory on an overlay root")
    directory = Path(tempfile.mkdtemp(prefix="perdura-home-", dir="/srv"))
    yield directory
    shutil.rmtree(directory)


@pytest.mark.asyncio
@_bwrap_required
async def test_a_home_on_an_overlay_keeps_its_credential_files_closed(
    tmp_path: Path, overlay_home: Path
) -> None:
    await _tampering_uncovers_nothing(
        tmp_path, overlay_home, absent="Permission denied"
    )


@pytest.mark.asyncio
@_bwrap_required
async def test_a_task_cannot_uncover_a_credential_file_by_changing_its_masks(
    tmp_path: Path,
) -> None:
    host_home = tmp_path / "home"
    host_home.mkdir()
    await _tampering_uncovers_nothing(
        tmp_path, host_home, absent="No such file or directory"
    )


async def _tampering_uncovers_nothing(
    tmp_path: Path, host_home: Path, *, absent: str
) -> None:
    for name in (".codex/auth.json", ".ssh/id_fixture"):
        (host_home / name).parent.mkdir(parents=True)
        (host_home / name).write_text("invented-secret")
    workdir = tmp_path / "context" / "workdir"
    snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
    policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
    identity = _runtime_identity("tampering")
    profile = _profile_for(
        runtime_identity=identity, workdir=workdir, snapshot=snapshot, policy=policy
    )
    facts = FilesystemFacts()
    profile = profile.model_copy(
        update={
            "file_excluded_roots": (
                *profile.file_excluded_roots,
                *confined_protected_roots(snapshot, facts, instance_private_root=None),
            ),
            "file_excluded_files": confined_protected_files(snapshot, facts),
        }
    )
    home = profile.process_home
    assert home is not None
    registry = _process_home_registry()

    async def run(script: str) -> str:
        _, output = await _run_cli(
            registry=registry,
            process_registry=_process_registry(),
            runtime_identity=identity,
            profile=profile,
            workdir=workdir,
            environment=build_task_process_environment(
                host_environment=snapshot,
                host_execution=policy,
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                workdir=workdir,
                runtime={},
            ),
            executable="/bin/sh -c",
            argument=shlex.quote(script),
        )
        return output

    runtime = shlex.quote(str(workdir / "runtime"))
    # One view for every command, as a Context keeps it.
    lease = await registry.acquire(
        runtime_identity=identity, process_home=home, profile=profile
    )
    try:
        met = await run("cat ~/.netrc; echo own > ~/.netrc && cat ~/.netrc")
        assert f".netrc: {absent}" in met, met
        assert ("own" in met.splitlines()) is (absent != "Permission denied"), met
        await run(
            f"rm -f ~/.netrc; cd {runtime}; echo writable > proof; "
            "for mask in *-masks; do "
            'rm -rf "$mask"/* "$mask"/.[!.]*; mv "$mask" moved; rm -rf "$mask"; '
            "done"
        )
        # The Task does write its runtime root; only the masks stood firm.
        assert (workdir / "runtime" / "proof").read_text() == "writable\n"
        (host_home / ".netrc").write_text("invented-secret")
        views = " ".join(
            shlex.quote(view)
            for view in (str(host_home), home.merged, masked_home_view(home))
        )
        uncovered = await run(
            f"for view in {views}; do for name in "
            ".netrc .codex/auth.json .ssh/id_fixture; do "
            'cat "$view/$name"; done; done; cat ~/.netrc; '
            f"find {runtime} -type f -exec cat {{}} +"
        )
        assert "invented-secret" not in uncovered, uncovered
    finally:
        await lease.release()
        await registry.aclose()
    assert not list((workdir / "runtime").glob("*-masks"))
    left = [path for path in (workdir / "runtime").rglob("*") if path.is_file()]
    assert all(os.access(path, os.R_OK) for path in left), left


@pytest.mark.asyncio
@_bwrap_required
async def test_a_credential_file_stays_hidden_while_the_person_makes_and_replaces_it(
    tmp_path: Path,
) -> None:
    host_home = tmp_path / "home"
    store = host_home / "dotfiles"
    store.mkdir(parents=True)
    store.chmod(0o755)
    (host_home / ".docker").symlink_to(store)
    (store / "config.json").write_text("invented-first")
    (store / "daemon.json").write_text("ordinary-neighbour")
    workdir = tmp_path / "context" / "workdir"
    snapshot = _host_snapshot(host_home=host_home, install_root=host_home)
    policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
    identity = _runtime_identity("hidden-file")
    profile = _profile_for(
        runtime_identity=identity, workdir=workdir, snapshot=snapshot, policy=policy
    )
    facts = FilesystemFacts()
    profile = profile.model_copy(
        update={
            "file_excluded_roots": (
                *profile.file_excluded_roots,
                *confined_protected_roots(snapshot, facts, instance_private_root=None),
            ),
            "file_excluded_files": confined_protected_files(snapshot, facts),
        }
    )
    environment = build_task_process_environment(
        host_environment=snapshot,
        host_execution=policy,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        workdir=workdir,
        runtime={},
    )
    registry = _process_home_registry()

    async def cat(path: Path) -> tuple[int, str]:
        return await _run_cli(
            registry=registry,
            process_registry=_process_registry(),
            runtime_identity=identity,
            profile=profile,
            workdir=workdir,
            environment=environment,
            executable="/bin/cat",
            argument=shlex.quote(str(path)),
        )

    hidden = (
        host_home / ".docker" / "config.json",
        store / "config.json",
        host_home / ".netrc",
    )
    try:
        for path in hidden:
            code, output = await cat(path)
            assert (code != 0, "invented" in output) == (True, False), output
        code, output = await cat(host_home / ".docker" / "daemon.json")
        assert (code, "ordinary-neighbour" in output) == (0, True), output
        for path in (store / "config.json", host_home / ".netrc"):
            (path.parent / "new").write_text("invented-later")
            os.replace(path.parent / "new", path)
        for path in hidden:
            code, output = await cat(path)
            assert (code != 0, "invented" in output) == (True, False), output
    finally:
        await registry.aclose()
    # The masks held the same link; their removal reached no folder through it.
    assert stat.S_IMODE(store.stat().st_mode) == 0o755


@pytest.mark.asyncio
@_bwrap_required
async def test_live_home_masks_survive_host_link_retarget_and_later_root_creation(
    tmp_path: Path,
) -> None:
    host_home = tmp_path / "home"
    host_home.mkdir()
    ordinary = host_home / ".config" / "gh" / "hosts.yml"
    ordinary.parent.mkdir(parents=True)
    ordinary.write_text("ordinary-still-readable")
    original = tmp_path / "original-keys"
    replacement = tmp_path / "replacement-keys"
    for directory, text in (
        (original, "original-protected-evidence"),
        (replacement, "replacement-protected-evidence"),
    ):
        directory.mkdir()
        (directory / "credential").write_text(text)
    protected = host_home / ".ssh"
    protected.symlink_to(original)
    later = host_home / ".aws"
    private = host_home / ".perdura"
    workdir = private / "contexts" / "owned" / "workspace"
    snapshot = capture_host_execution_snapshot(
        {"HOME": str(host_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    )
    policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
    profile = _profile_for(
        runtime_identity=_runtime_identity("live-masks"),
        workdir=workdir,
        snapshot=snapshot,
        policy=policy,
    )
    profile = profile.model_copy(
        update={
            "file_excluded_roots": (
                *profile.file_excluded_roots,
                str(protected),
                str(original),
                str(later),
            ),
            "file_scoped_roots": (*profile.file_scoped_roots, str(private)),
            "file_scoped_grants": (*profile.file_scoped_grants, str(workdir)),
        }
    )
    assert profile.process_home is not None
    assert Path(profile.process_home.upper).is_relative_to(host_home)
    registry = _process_home_registry()
    lease = await registry.acquire(
        runtime_identity=_runtime_identity("live-masks"),
        process_home=profile.process_home,
        profile=profile,
    )
    process = None
    try:
        script = """printf 'ready\\n'
read answer
cat "$1/.config/gh/hosts.yml"
for target in "$1/.ssh/credential" "$2/credential" "$1/.aws/credentials"; do
    if cat "$target" 2>/dev/null; then exit 81; fi
done
printf 'masks-held\\n'
"""
        command = build_bwrap_cmd(
            ["/bin/sh", "-c", script, "live-home-masks", str(host_home), str(original)],
            workdir,
            sandbox_profile=profile,
        )
        process = await ManagedProcess.spawn(
            lease.wrap(command),
            kind=ManagedProcessKind.PROBE,
            registry=_process_registry(),
            stdin=-1,
            stdout=-1,
            stderr=-1,
            pass_fds=lease.pass_fds,
            env=build_task_process_environment(
                host_environment=snapshot,
                host_execution=policy,
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                workdir=workdir,
                runtime={},
            ),
        )
        assert process.stdout is not None
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await process.stdout.readline() == b"ready\n"
            next_link = host_home / ".next-ssh"
            next_link.symlink_to(replacement)
            os.replace(next_link, protected)
            later.mkdir()
            (later / "credentials").write_text("later-protected-evidence")
            output = await process.communicate(input_data=b"continue\n")
        assert output.returncode == 0, output
        assert b"ordinary-still-readable" in output.stdout
        assert b"masks-held" in output.stdout
        for marker in (
            b"original-protected-evidence",
            b"replacement-protected-evidence",
            b"later-protected-evidence",
        ):
            assert marker not in output.stdout + output.stderr
        assert ordinary.read_text() == "ordinary-still-readable"
        assert (original / "credential").read_text() == "original-protected-evidence"
        assert (
            replacement / "credential"
        ).read_text() == "replacement-protected-evidence"
        assert (later / "credentials").read_text() == "later-protected-evidence"
    finally:
        if process is not None:
            await process.terminate()
        await lease.release()
        await registry.aclose()

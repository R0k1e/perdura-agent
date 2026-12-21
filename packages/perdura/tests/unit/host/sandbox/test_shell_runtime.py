from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.sandbox import (
    SandboxProfile,
    sandbox_profile_excludes_path,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.shell_denial import (
    ShellBoundaryDenialDetails,
    shell_boundary_denial,
)
from perdura.abi.plugin.shell_runtime import AgentShellLaunchOwner
from perdura.abi.tool.results import ShellResult, ShellStream
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox import tool_runtime_configuration
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.shell import PersistentShell, ShellInvocation
from perdura.primitive.identities import ContextId, RunId


@pytest.mark.anyio
async def test_open_shell_does_not_resolve_or_mount_task_python_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    captured: dict[str, object] = {}

    class _Sandbox:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def isolated_cmd(self) -> list[str]:
            return ["bash"]

    class _Shell:
        def __init__(self, *, namespaces, **kwargs: object) -> None:
            captured["shell"] = kwargs
            self.namespaces = namespaces

        async def stop(self) -> None:
            await self.namespaces.aclose()

        async def start_ready(self, cwd: str) -> None:
            captured["cwd"] = cwd

    monkeypatch.setattr(tool_runtime_configuration, "BoundarySandbox", _Sandbox)
    monkeypatch.setattr(tool_runtime_configuration, "PersistentShell", _Shell)

    _shell_runtime_cache = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    _shell_host_environment = real_host_execution_snapshot()
    _shell_host_policy = resolve_host_execution_policy(
        HostExecutionPolicy(),
        ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
        ),
    )
    with _shell_runtime_cache.hold(
        context_runtime_cache_key(ContextId("shell-context")),
        build=Path.mkdir,
        verify=Path.is_dir,
    ) as _shell_runtime_root:
        with native_shell_launch(
            workdir=tmp_path / "workspace",
            context_id=ContextId("shell-context"),
            run_id=RunId("shell-run"),
            host_environment=_shell_host_environment,
            host_execution=_shell_host_policy,
            runtime_ro_paths=(),
            runtime_root=_shell_runtime_root,
        ) as _shell_launch:
            result = await tool_runtime_configuration.open_persistent_shell_session(
                host_environment=_shell_host_environment,
                host_execution=_shell_host_policy,
                process_home_registry=ProcessHomeRegistry(process_registry),
                workdir=tmp_path / "workspace",
                shared_dir=None,
                context_id=ContextId("shell-context"),
                owner=AgentShellLaunchOwner(RunId("shell-run")),
                process_boundary=ResolvedProcessBoundary(
                    kind=ProcessBoundaryKind.MANAGED_PROCESS,
                    guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
                ),
                sandbox_profile=_shell_launch.plan.profile,
                process_scratch=process_scratch_for_tests(),
                filesystem_plan=_shell_launch.plan,
                launch_directory=_shell_launch.directory,
                task_dotenv=_shell_launch.task_dotenv,
                context_runtime_cache=_shell_runtime_cache,
            )

    assert result is not None
    assert captured["workdir"] == tmp_path / "workspace"
    assert captured["chdir"] == tmp_path / "workspace"
    assert captured["cwd"] == str(tmp_path / "workspace")
    assert captured.get("extra_ro_paths", ()) == ()
    assert inspect.iscoroutinefunction(
        tool_runtime_configuration.open_persistent_shell_session
    )
    await result.stop()


def test_external_enoent_is_detected_when_pipeline_tail_masks_exit_code() -> None:
    result = detect_boundary_violation(
        exit_code=0,
        stderr=("find: '/srv/example/project/packages': No such file or directory"),
        writable_roots=("/task/workdir",),
        cwd="/task/workdir",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
    )

    assert result is not None
    assert result["boundary_violation"] is True
    assert result["denied_path"] == "/srv/example/project/packages"
    assert result["writable_roots"] == ["/task/workdir"]
    guidance = result["guidance"]
    assert isinstance(guidance, str)


@pytest.mark.parametrize(
    ("stderr", "readable_roots", "withheld_roots", "path"),
    (
        (
            "bash: line 1: /home/user/notes/a.txt: Operation not permitted",
            ("/home/user",),
            (),
            "/home/user/notes/a.txt",
        ),
        (
            "touch: cannot touch '/srv/data/a.txt': Read-only file system",
            (),
            (),
            "/srv/data/a.txt",
        ),
        (
            "bash: line 1: /Users/Shared/a.txt: Operation not permitted",
            ("/home/user",),
            (),
            "/Users/Shared/a.txt",
        ),
        (
            "cat: /home/user/Library/Keychains/login.keychain-db: Operation not permitted",
            ("/home/user",),
            ("/home/user/Library/Keychains",),
            "/home/user/Library/Keychains/login.keychain-db",
        ),
        (
            "touch: cannot touch '/home/user/Library/Keychains/a': Read-only file system",
            ("/home/user",),
            ("/home/user/Library/Keychains",),
            "/home/user/Library/Keychains/a",
        ),
    ),
)
def test_a_structural_shell_refusal_preserves_output_without_inventing_a_card(
    stderr: str,
    readable_roots: tuple[str, ...],
    withheld_roots: tuple[str, ...],
    path: str,
) -> None:
    fields = detect_boundary_violation(
        exit_code=1,
        stderr=stderr,
        writable_roots=("/task/workdir",),
        readable_roots=readable_roots,
        withheld_roots=withheld_roots,
        cwd="/task/workdir",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
    )
    assert fields is not None
    error = shell_boundary_denial(
        {**fields, "exit_code": 1, "stdout": "partial output", "stderr": stderr},
        invocation_id="refused-command",
    )
    assert error is not None
    details = ShellBoundaryDenialDetails.model_validate(error.details)
    assert details.exit_code == 1
    assert details.stdout == "partial output"
    assert details.stderr == stderr
    assert details.denied_path == path
    assert details.permission_refusals == ()


def test_workdir_enoent_stays_an_ordinary_missing_path_even_with_zero_exit() -> None:
    result = detect_boundary_violation(
        exit_code=0,
        stderr="find: '/task/workdir/missing': No such file or directory",
        writable_roots=("/task/workdir",),
        cwd="/task/workdir",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
    )

    assert result is None


# A Linux Host whose instance lives under /tmp: the Task's private /tmp is a
# writable root, and the instance is a scoped root inside it that only the
# Task's own workspace is granted from.
_TMP_INSTANCE = "/tmp/perdura-instance"
_TMP_INSTANCE_WORKSPACE = f"{_TMP_INSTANCE}/contexts/c/workspace"
_TMP_INSTANCE_PROFILE = SandboxProfile(
    profile_id="instance-under-private-tmp",
    file_read_roots=("/",),
    file_write_roots=("/tmp", _TMP_INSTANCE_WORKSPACE),
    file_scoped_roots=(_TMP_INSTANCE,),
    file_scoped_grants=(_TMP_INSTANCE_WORKSPACE,),
)


def _tmp_instance_refusal(stderr: str) -> dict[str, object] | None:
    return detect_boundary_violation(
        exit_code=1,
        stderr=stderr,
        writable_roots=("/tmp", _TMP_INSTANCE_WORKSPACE),
        cwd=_TMP_INSTANCE_WORKSPACE,
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        withheld=lambda path: sandbox_profile_excludes_path(
            _TMP_INSTANCE_PROFILE, path=path, op="read"
        ),
    )


@pytest.mark.parametrize(
    "stderr",
    (
        f"cat: {_TMP_INSTANCE}/_instance/db/domain.db: No such file or directory",
        f"touch: cannot touch '{_TMP_INSTANCE}/_instance/x': Read-only file system",
    ),
)
def test_host_storage_under_the_private_tmp_is_a_refusal_not_a_task_miss(
    stderr: str,
) -> None:
    fields = _tmp_instance_refusal(stderr)

    assert fields is not None
    error = shell_boundary_denial(
        {**fields, "exit_code": 1, "stdout": "", "stderr": stderr},
        invocation_id="host-storage-read",
    )
    assert error is not None
    details = ShellBoundaryDenialDetails.model_validate(error.details)
    assert details.denied_path is not None
    assert details.denied_path.startswith(f"{_TMP_INSTANCE}/_instance/")
    assert details.permission_refusals == ()


@pytest.mark.parametrize(
    "path", ("/tmp/scratch/missing", f"{_TMP_INSTANCE_WORKSPACE}/missing")
)
def test_a_task_owned_miss_under_the_private_tmp_stays_ordinary(path: str) -> None:
    assert _tmp_instance_refusal(f"cat: {path}: No such file or directory") is None


@asynccontextmanager
async def _session_in_this_test() -> AsyncIterator[PersistentShell]:
    """A session whose process broker runs on the loop of the test that uses it."""

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        session = PersistentShell(
            host_environment=real_host_execution_snapshot(),
            host_execution=HostExecutionPolicy(),
            registry=registry,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        )
        session.start(".")
        try:
            yield session
        finally:
            await session.stop()
            await registry.shutdown_all()


@pytest.mark.anyio
async def test_a_line_of_any_length_is_returned_whole_and_keeps_the_session() -> None:
    """A single line far longer than one read is the command's output, whole.

    A line over the stream reader's own search limit once ended the session,
    and was later replaced by a marker naming a Host file. It is neither: the
    result holds every byte, and the session runs the next command.
    """

    async with _session_in_this_test() as shell:
        long_line = await asyncio.wait_for(
            shell.execute(
                (
                    "bash",
                    "-c",
                    "head -c 200000 /dev/zero | tr '\\0' 'a'; echo; echo after >&2",
                ),
                None,
            ),
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        assert shell.failure_summary is None
        assert long_line == ShellResult(
            stdout="a" * 200000,
            stderr="after",
            exit_code=0,
            order=long_line.order,
        )
        assert sorted((run.stream, run.lines) for run in long_line.order) == sorted(
            [(ShellStream.STDOUT, 1), (ShellStream.STDERR, 1)]
        )
        sibling = await asyncio.wait_for(
            shell.execute(("echo", "still-alive"), None),
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        assert shell.failure_summary is None
        assert sibling.stdout == "still-alive"
        assert sibling.exit_code == 0


async def _a_shell_with_a_command_in_flight(
    process_registry: ProcessRegistry, workdir: Path
) -> tuple[PersistentShell, ManagedProcess, ShellInvocation]:
    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        registry=process_registry,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    shell.start(str(workdir))
    processes: list[ManagedProcess] = []
    spawn = process_registry.spawn

    async def record_spawn(*args, **kwargs) -> ManagedProcess:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(process_registry, "spawn", record_spawn)
        invocation = await shell.spawn(("sleep", "600"), None)
    [managed] = processes
    return shell, managed, invocation


@pytest.mark.asyncio
async def test_host_shutdown_stopping_the_shell_is_not_an_unexpected_death(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The Host's shutdown terminates every live process, a Shell's bash
    included. Its output ending is that stop arriving, so nothing is reported
    as an unexpected death, while the session still ends and its in-flight
    invocation learns why."""

    errors: list[str] = []
    sink = logger.add(errors.append, level="ERROR")
    shell, _managed, invocation = await _a_shell_with_a_command_in_flight(
        process_registry, tmp_path
    )
    try:
        await process_registry.shutdown_all(grace_s=5.0)
        with pytest.raises(RuntimeError, match="stopped by its owner"):
            await asyncio.wait_for(
                invocation.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
    finally:
        logger.remove(sink)
        await shell.stop()

    assert errors == []
    assert shell.failure_summary is not None


@pytest.mark.asyncio
async def test_a_shell_killed_by_nobody_who_owns_it_is_still_an_unexpected_death(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    errors: list[str] = []
    sink = logger.add(errors.append, level="ERROR")
    shell, managed, invocation = await _a_shell_with_a_command_in_flight(
        process_registry, tmp_path
    )
    try:
        managed.kill()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(
                invocation.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        failure = shell.failure_summary
        assert failure is not None
        with pytest.raises(RuntimeError):
            await shell.execute(("echo", "must-not-run"), None)
        assert shell.failure_summary == failure
    finally:
        logger.remove(sink)
        await shell.stop()

    assert any("died unexpectedly" in message for message in errors)

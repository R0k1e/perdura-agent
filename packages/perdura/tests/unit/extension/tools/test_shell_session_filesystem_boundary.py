"""Where a Shell session's filesystem boundary comes from, and what it is not.

A committed filesystem-profile change spends the session identity, driven by
the profile the next request already carries rather than by anything watching a
mount revision. A session's own working directory is meanwhile its own: moving
it changes no Task authority.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.handle_classes import hold_handle_class
from helpers.prepared_shell_context import (
    recorded_shell_context,
    shell_context_resources,
)
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.context import FilesystemDirectoryPort, StepKernelCtx
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import TaskSessionControlledEgressRoute
from perdura.abi.execution.process_boundary import (
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import (
    SandboxProfile,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.notice.agent_context import AgentHandleRecoveryOutcome
from perdura.abi.plugin.ownership import OwnerScopeKind, contribution_owner_chain
from perdura.abi.plugin.shell_runtime import (
    ShellCancelOutcome,
    ShellInvocationPort,
    ShellLaunchOwner,
    ShellReleaseFence,
)
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.results import ShellResult
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.shell_runtime_ports import detect_boundary_violation
from perdura.kernel.execution.handle_recovery import plan_handle_recovery
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_generation import NamespaceHandleBinding
from perdura.plugins.builtin.shell.driver import ShellDriver, ShellSessionHandle
from perdura.primitive.identities import ContextId, OperationId, RunId


@pytest.fixture(autouse=True)
def _source_resources():
    with shell_context_resources():
        yield


async def _open(driver: ShellDriver, session_id: str, ctx: StepKernelCtx) -> None:
    prepared = await driver.prepare_new_session({"connect_id": session_id}, ctx)
    try:
        await prepared.invoke(ctx)
    finally:
        prepared.close()


async def _close(driver: ShellDriver, session_id: str, ctx: StepKernelCtx) -> None:
    prepared = await driver.prepare_close({"session_id": session_id}, ctx)
    await prepared.invoke(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("nearest_holds_session", (True, False))
async def test_a_retained_shell_recovers_from_its_context_driver_without_acquisition(
    tmp_path: Path,
    nearest_holds_session: bool,
) -> None:
    context_id = ContextId("job-1")
    opener = _RecordingSessionOpener()
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    parent_driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    await _open(
        parent_driver,
        "retained-session",
        _ctx(_filesystem_inputs(tmp_path, shared=tmp_path)),
    )
    if nearest_holds_session:
        await _open(
            driver,
            "retained-session",
            _ctx(_filesystem_inputs(tmp_path, shared=tmp_path)),
        )
    registry = RuntimeDriverRegistry(None, browser_driver=None)
    registry.install_execution_registrar(
        driver,
        owner="shell",
        scope=(OwnerScopeKind.CONTEXT, str(context_id)),
        module="shell",
    )
    parent_id = ContextId("parent")
    registry.install_execution_registrar(
        parent_driver,
        owner="parent-shell",
        scope=(OwnerScopeKind.CONTEXT, str(parent_id)),
        module="shell",
    )
    handles = HandleClassRegistry()
    hold_handle_class(handles, ShellSessionHandle)
    recovered = await plan_handle_recovery(
        (
            NamespaceHandleBinding(
                public_path="session",
                handle_type="ShellSessionHandle",
                identity=(("session_id", "retained-session"),),
            ),
        ),
        handle_classes=handles,
        authorities={},
        resource_authority_index=registry,
        context_id=context_id,
        chain=contribution_owner_chain(context_lineage=(parent_id, context_id)),
    )
    expected = (
        AgentHandleRecoveryOutcome.RECONCILED
        if nearest_holds_session
        else AgentHandleRecoveryOutcome.UNRECONCILED
    )
    assert recovered.report[0].outcome is expected
    assert dict(recovered.handles[0].data) == {"session_id": "retained-session"}
    assert len(opener.shells) == 1 + int(nearest_holds_session)
    assert all(not shell.stopped for shell in opener.shells)


class _FakeShell:
    def __init__(self, cwd: str) -> None:
        self._cwd = cwd
        self.stopped = False

    def get_cwd(self) -> str:
        return self._cwd

    def move_to(self, cwd: str) -> None:
        """Stand in for the agent running `cd` inside this one session."""
        self._cwd = cwd

    async def execute(
        self,
        command: tuple[str, ...],
        timeout: int,
    ) -> ShellResult:
        del command, timeout
        return ShellResult(stdout="", stderr="", exit_code=0)

    async def spawn_with_env(
        self,
        command: tuple[str, ...],
        timeout: int,
        *,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        before_release: ShellReleaseFence | None = None,
    ) -> ShellInvocationPort:
        del command, timeout, env, stdin_text, before_release
        raise AssertionError("spawning is outside this scenario")

    async def cancel_invocation(self, invocation_id: str) -> ShellCancelOutcome:
        del invocation_id
        raise AssertionError("cancelling is outside this scenario")

    async def stop(self) -> None:
        self.stopped = True


class _RecordingSessionOpener:
    def __init__(self) -> None:
        self.shells: list[_FakeShell] = []
        self.workdirs: list[Path] = []

    async def __call__(
        self,
        *,
        workdir: Path,
        shared_dir: Path | None,
        context_id: str,
        owner: ShellLaunchOwner,
        process_boundary: ResolvedProcessBoundary,
        sandbox_profile: SandboxProfile,
        filesystem_plan: ExecutionFilesystemPlan,
        launch_directory: FilesystemDirectoryPort,
        task_dotenv: CapturedTaskDotenv,
        network_egress: object | None = None,
        task_session_controlled_routes: tuple[
            TaskSessionControlledEgressRoute, ...
        ] = (),
        start_cwd: Path | None = None,
        initial_operation_id: OperationId | None = None,
        process_registry: object | None = None,
    ) -> _FakeShell:
        assert initial_operation_id is None
        launch_directory.require_current()
        del filesystem_plan, task_dotenv
        del (
            shared_dir,
            context_id,
            owner,
            process_boundary,
            sandbox_profile,
            network_egress,
            task_session_controlled_routes,
            start_cwd,
            process_registry,
        )
        shell = _FakeShell(str(workdir))
        self.shells.append(shell)
        self.workdirs.append(workdir)
        return shell


@dataclass(frozen=True)
class _FilesystemInputs:
    workspace: Path
    shared: Path


def _filesystem_inputs(workspace: Path, *, shared: Path) -> _FilesystemInputs:
    return _FilesystemInputs(workspace=workspace, shared=shared)


def _ctx(profile: _FilesystemInputs) -> StepKernelCtx:
    return recorded_shell_context(
        workdir=profile.workspace,
        shared_dir=profile.shared,
        context_id=ContextId("job-1"),
        run_id=RunId("task-1"),
    )


@pytest.mark.asyncio
async def test_a_reconnect_under_a_revoked_filesystem_profile_is_refused(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "worktrees" / "child"
    shared = tmp_path / "job" / "shared"
    replacement_shared = tmp_path / "job" / "shared-2"
    for directory in (workspace, shared, replacement_shared):
        directory.mkdir(parents=True)
    opener = _RecordingSessionOpener()
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    before = _filesystem_inputs(workspace, shared=shared)
    await _open(driver, "session-1", _ctx(before))
    assert len(opener.shells) == 1

    after = _filesystem_inputs(workspace, shared=replacement_shared)
    with pytest.raises(RuntimeError, match="profile was revoked"):
        await _open(driver, "session-1", _ctx(after))

    assert opener.shells[0].stopped is True

    with pytest.raises(ResourceClosed):
        await _open(driver, "session-1", _ctx(after))


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_profile", (False, True))
async def test_cancelled_driver_release_keeps_its_session_until_stop_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoke_profile: bool
) -> None:
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def held_stop(shell: _FakeShell) -> None:
        stopping.set()
        await release.wait()
        shell.stopped = True

    monkeypatch.setattr(_FakeShell, "stop", held_stop)
    opener = _RecordingSessionOpener()
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    profile = _filesystem_inputs(tmp_path, shared=tmp_path / "shared")
    ctx = _ctx(profile)
    await _open(driver, "session-1", ctx)
    first_close = asyncio.create_task(
        _open(
            driver,
            "session-1",
            _ctx(_filesystem_inputs(tmp_path, shared=tmp_path / "replacement")),
        )
        if revoke_profile
        else _close(driver, "session-1", ctx)
    )
    await stopping.wait()
    first_close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_close
    second_started = asyncio.Event()

    async def retry_release() -> None:
        second_started.set()
        await _close(driver, "session-1", ctx)

    retry = asyncio.create_task(retry_release())
    try:
        await second_started.wait()
        assert not retry.done(), "a retry forgot the session before stop completed"
    finally:
        release.set()
        await retry
    assert opener.shells[0].stopped is True


@pytest.mark.asyncio
async def test_an_unchanged_profile_keeps_the_same_live_session(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "worktrees" / "child"
    shared = tmp_path / "job" / "shared"
    for directory in (workspace, shared):
        directory.mkdir(parents=True)
    opener = _RecordingSessionOpener()
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    profile = _filesystem_inputs(workspace, shared=shared)

    await _open(driver, "session-1", _ctx(profile))
    await _open(driver, "session-1", _ctx(profile))

    assert len(opener.shells) == 1
    assert opener.shells[0].stopped is False


@pytest.mark.asyncio
async def test_a_session_working_directory_is_not_task_workspace_authority(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "worktrees" / "child"
    subdir = workspace / "subdir"
    shared = tmp_path / "job" / "shared"
    for directory in (subdir, shared):
        directory.mkdir(parents=True)
    opener = _RecordingSessionOpener()
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=opener,
        boundary_violation_detector=detect_boundary_violation,
    )
    profile = _filesystem_inputs(workspace, shared=shared)
    ctx = _ctx(profile)

    await _open(driver, "session-1", ctx)
    opener.shells[0].move_to(str(subdir))
    await _open(driver, "session-2", ctx)

    assert opener.shells[0].get_cwd() == str(subdir)
    assert opener.shells[1].get_cwd() == str(workspace)
    assert opener.workdirs == [workspace, workspace]


def test_the_shell_driver_exposes_no_task_workspace_mutation() -> None:
    driver = ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=_RecordingSessionOpener(),
        boundary_violation_detector=detect_boundary_violation,
    )

    operations = {registration.name for registration in driver.ops()}

    assert not any(
        "workdir" in name or "workspace" in name or "mount" in name
        for name in operations
    )

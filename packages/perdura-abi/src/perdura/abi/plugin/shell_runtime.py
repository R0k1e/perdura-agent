"""Persistent-shell plugin runtime boundary contracts (single authority).

These Protocols and callable aliases describe the shell-session abstraction the
shell plugin driver consumes. The concrete session factory and
boundary-violation detector are implemented in ``infra`` and injected into the
driver by the composition root.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum, unique
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import (
    ExecutionFileAdmission,
    FilesystemDirectoryPort,
)
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import AppPortOperationOrigin
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.permission import ExecutionEnvironmentPermissionObject
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.secret_boundary import ResolvedSecretArguments
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    ShellInvocationExecutionKind,
    ShellInvocationIdentity,
)
from perdura.abi.tool.results import ShellExecutionInterval, ShellOutput, ShellResult
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.primitive.identities import ContextId, InstanceId, OperationId, RunId


@unique
class ShellRunningAs(StrEnum):
    """Where a pending invocation is, which decides what can end it alone.

    ``PROCESS_GROUP`` is a command running as a process group of its own: its
    timeout and a cancel end that group and nothing else. ``SESSION_SHELL`` is
    a builtin or shell function running inside the session's own bash: it has
    no group, so only its own return or closing the session ends it.
    """

    NOT_STARTED = "not_started"
    PROCESS_GROUP = "process_group"
    SESSION_SHELL = "session_shell"


@unique
class ShellCancelOutcome(StrEnum):
    """What cancelling one invocation of a session did."""

    CANCELLED = "cancelled"
    ALREADY_ENDED = "already_ended"
    RUNS_IN_SESSION_SHELL = "runs_in_session_shell"


class ShellCommandOutlivedItsEnd(RuntimeError):
    """A command asked to end did not report its end within the control bound."""


class ShellCommandOutcomeUnknown(RuntimeError):
    """A command may have run, and its end was not seen."""


class ShellSessionEndedItself(RuntimeError):
    """The session's bash exited while it was running a command itself.

    A builtin, function, ``source`` or ``eval`` has no process of its own, so
    what ends a script there, such as a failure under ``set -e``, ends the
    session with it.
    """

    def __init__(self, exit_status: int) -> None:
        super().__init__(
            f"the session's bash exited with status {exit_status} while it ran a "
            "command itself, so the session is over. Under `set -e` or `set -u` a "
            "failure in a sourced script, eval or function does this. Open a new "
            "session, and run such a script as its own process: ['bash', 'script.sh']."
        )
        self.exit_status = exit_status


@runtime_checkable
class ObservedShellInvocation(Protocol):
    def execution_interval(self) -> ShellExecutionInterval | None: ...


class ShellInvocationPort(Protocol):
    @property
    def invocation_id(self) -> str: ...

    @property
    def completion(self) -> asyncio.Future[ShellResult]:
        """The command's result.

        It raises ``subprocess.TimeoutExpired``, carrying the output so far,
        when the invocation's own deadline elapsed.
        """
        ...

    @property
    def running_as(self) -> ShellRunningAs | None:
        """Where the invocation is while it is pending; ``None`` once it ended."""
        ...

    def output(self) -> ShellOutput:
        """Everything the command has written so far, the open line included."""
        ...


type ShellReleaseFence = Callable[[], Awaitable[None]]


class PersistentShellPort(Protocol):
    def refresh_network_egress(self, authority: NetworkEgressPort) -> None: ...

    @property
    def network_injections(self) -> tuple[NetworkDestinationRequirement, ...]: ...

    def get_cwd(self) -> str: ...

    @property
    def failed(self) -> bool:
        """Whether the persistent process is lost and the session cannot run more."""
        ...

    def begin_network_invocation(self, operation_id: str) -> None:
        """Bind this session's network mediation to one executing invocation.

        Called before the command can open a socket, so a refusal the session's
        gateway makes is attributable to a live operation.
        """
        ...

    def close_network_invocation(
        self, operation_id: str
    ) -> tuple[PermissionRefusal, ...]:
        """The canonical network refusals this invocation observed.

        Empty when nothing was refused. Repeating the call returns the same
        answer, because the terminal result may be read more than once.
        """
        ...

    async def execute(
        self,
        command: tuple[str, ...],
        timeout: int | None,
    ) -> ShellResult: ...

    async def spawn_with_env(
        self,
        command: tuple[str, ...],
        timeout: int | None,
        *,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        before_release: ShellReleaseFence | None = None,
    ) -> ShellInvocationPort: ...

    async def cancel_invocation(self, invocation_id: str) -> ShellCancelOutcome:
        """End one invocation and leave the session and its queue as they are.

        An invocation that has not started is taken out of the queue. A
        running process group is killed, and the call returns once the session
        reports it gone. An invocation running in the session's own bash is
        not touched and the outcome says so.
        """
        ...

    async def stop(self) -> None: ...


class ShellBoundaryViolationDetector(Protocol):
    def __call__(
        self,
        *,
        exit_code: int | None,
        stderr: str,
        writable_roots: tuple[str, ...],
        cwd: str,
        process_boundary: ResolvedProcessBoundary,
        readable_roots: tuple[str, ...] = (),
        withheld_roots: tuple[str, ...] = (),
        home_miss: Callable[[str], bool] | None = None,
        read_allowed: Callable[[str], bool] | None = None,
        withheld: Callable[[str], bool] | None = None,
        system_path: Callable[[str], bool] | None = None,
        protected: Callable[[str], bool] | None = None,
        credential_files: tuple[str, ...] = (),
        stdout: str = "",
    ) -> dict[str, object] | None: ...


@runtime_checkable
class BoundedShellCapture(Protocol):
    def bound_output(self, byte_limit: int) -> None: ...


@dataclass(frozen=True)
class AgentShellLaunchOwner:
    """The Agent that acquires a persistent receiver for its Context.

    A Step names its Run; code names none, and its receivers serve every
    CodeRun of the Context.
    """

    run_id: RunId | None


StepShellLaunchOwner = AgentShellLaunchOwner


ContextShellLaunchOwner = AppPortOperationOrigin
ShellLaunchOwner = AgentShellLaunchOwner | ContextShellLaunchOwner


class ShellLaunchContext(ExecutionFileAdmission, Protocol):
    @property
    def instance_id(self) -> InstanceId: ...

    @property
    def context_id(self) -> ContextId: ...

    @property
    def workdir(self) -> Path | None: ...

    @property
    def shared_dir(self) -> Path | None: ...

    @property
    def process_boundary(self) -> ResolvedProcessBoundary: ...

    @property
    def network_egress(self) -> NetworkEgressPort | None: ...

    @property
    def task_session_controlled_routes(
        self,
    ) -> tuple[TaskSessionControlledEgressRoute, ...]: ...


class ShellExecutionEnvironmentPort(Protocol):
    def __call__(
        self, execution_kind: ShellInvocationExecutionKind, ctx: ShellLaunchContext
    ) -> ExecutionEnvironmentPermissionObject: ...


class ShellReceiverReleaseUncertain(RuntimeError):
    """The fresh receiver could not be confirmed stopped."""


@runtime_checkable
class SubscriptionShellExecutionPort(Protocol):
    async def run_subscription_spawn(
        self,
        *,
        ctx: ShellLaunchContext,
        owner: ContextShellLaunchOwner,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        call: ShellSpawnArguments,
        authorize_open: Callable[[], Awaitable[ResolvedSecretArguments | None]],
        stdout_limit: int | None = None,
    ) -> SubscriptionShellOutcome: ...


@dataclass(frozen=True)
class SubscriptionShellOutcome:
    completion: HandleCompletion
    execution: ShellExecutionInterval | None


class OpenPersistentShellSessionPort(Protocol):
    async def __call__(
        self,
        *,
        workdir: Path,
        shared_dir: Path | None,
        context_id: ContextId,
        owner: ShellLaunchOwner,
        process_boundary: ResolvedProcessBoundary,
        sandbox_profile: SandboxProfile,
        filesystem_plan: ExecutionFilesystemPlan,
        launch_directory: FilesystemDirectoryPort,
        task_dotenv: CapturedTaskDotenv,
        process_registry: object | None,
        network_egress: NetworkEgressPort | None = None,
        task_session_controlled_routes: tuple[
            TaskSessionControlledEgressRoute, ...
        ] = (),
        start_cwd: Path | None = None,
        initial_operation_id: OperationId | None = None,
    ) -> PersistentShellPort: ...


class OneShotShellProcessPort(Protocol):
    @property
    def network_refusals(self) -> tuple[PermissionRefusal, ...]: ...

    async def result(
        self,
        *,
        stdin_text: str | None,
        timeout: float | None,
        operation_id: str,
    ) -> ShellResult: ...

    def output(self) -> ShellOutput:
        """Everything the process has written so far, the open line included."""
        ...

    async def cancel(self) -> None: ...


class OpenOneShotShellProcessPort(Protocol):
    async def __call__(
        self,
        *,
        command: tuple[str, ...],
        workdir: Path,
        cwd: Path,
        context_id: ContextId,
        run_id: RunId | None,
        process_boundary: ResolvedProcessBoundary,
        sandbox_profile: SandboxProfile,
        filesystem_plan: ExecutionFilesystemPlan,
        launch_directory: FilesystemDirectoryPort,
        task_dotenv: CapturedTaskDotenv,
        shared_dir: Path | None,
        network_egress: NetworkEgressPort | None,
        task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...],
        environment: dict[str, str],
        operation_id: str,
        http_egress: bool = False,
    ) -> OneShotShellProcessPort:
        """Start one command; `http_egress` asks for the Task's HTTP egress proxy.

        Where no transparent gateway exists, a command that must reach the
        network -- a package install from an index -- is given a proxy that
        the Task's own network permission still mediates.
        """
        ...


__all__ = [
    "OneShotShellProcessPort",
    "OpenOneShotShellProcessPort",
    "OpenPersistentShellSessionPort",
    "PersistentShellPort",
    "ShellBoundaryViolationDetector",
    "ShellCancelOutcome",
    "ShellCommandOutcomeUnknown",
    "ShellCommandOutlivedItsEnd",
    "ShellInvocationPort",
    "ShellRunningAs",
    "ShellSessionEndedItself",
    "StepShellLaunchOwner",
]

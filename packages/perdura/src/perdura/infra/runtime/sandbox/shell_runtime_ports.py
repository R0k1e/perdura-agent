from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from perdura.abi.execution.context import (
    FilesystemDirectoryPort,
    StepKernelCtx,
)
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import (
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.network_permission import (
    OngoingOperationEgressPort,
    ResourceNetworkEgressPort,
)
from perdura.abi.plugin.package_runtime import (
    PACKAGE_COMMAND_TIMEOUT_SECONDS,
    PackageAction,
    PackageCommandPort,
    PackageListRequest,
    PackageMutationPreparationPort,
    PackageMutationRequest,
    PackageRequest,
    PreparedPackageCommand,
    PreparedPackageExecution,
)
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
)
from perdura.abi.plugin.shell_runtime import (
    OpenOneShotShellProcessPort,
    OpenPersistentShellSessionPort,
    PersistentShellPort,
    ShellBoundaryViolationDetector,
    ShellLaunchContext,
    ShellLaunchOwner,
)
from perdura.abi.tool.handle_ready import ShellInvocationExecutionKind
from perdura.abi.tool.results import ShellResult
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.sandbox.boundary_violation import (
    detect_boundary_violation as _detect_boundary_violation,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.process_launch import find_venv_python
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_external_shell_process as _open_external_shell_process,
)
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_one_shot_shell_process as _open_one_shot_shell_process,
)
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_persistent_shell_session as _open_persistent_shell_session,
)
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    shell_execution_credential,
)
from perdura.primitive.identities import ContextId, OperationId


def detect_boundary_violation(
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
) -> dict[str, object] | None:
    return _detect_boundary_violation(
        exit_code=exit_code,
        stderr=stderr,
        writable_roots=writable_roots,
        cwd=cwd,
        process_boundary=process_boundary,
        readable_roots=readable_roots,
        withheld_roots=withheld_roots,
        home_miss=home_miss,
        read_allowed=read_allowed,
        withheld=withheld,
        system_path=system_path,
    )


async def open_persistent_shell_session(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
    workdir: Path,
    shared_dir: Path | None,
    context_id: ContextId,
    owner: ShellLaunchOwner,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    filesystem_plan: ExecutionFilesystemPlan,
    launch_directory: FilesystemDirectoryPort,
    task_dotenv: CapturedTaskDotenv,
    process_registry: object | None = None,
    network_egress: NetworkEgressPort | None = None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = (),
    start_cwd: Path | None = None,
    initial_operation_id: OperationId | None = None,
) -> PersistentShellPort:
    if process_registry is not None and not isinstance(
        process_registry, ProcessRegistry
    ):
        raise TypeError(
            "open_persistent_shell_session: process_registry must be a "
            f"ProcessRegistry or None actual_type={type(process_registry).__name__}"
        )
    return await _open_persistent_shell_session(
        host_environment=host_environment,
        host_execution=host_execution,
        process_home_registry=process_home_registry,
        process_scratch=process_scratch,
        context_runtime_cache=context_runtime_cache,
        workdir=workdir,
        shared_dir=shared_dir,
        context_id=context_id,
        owner=owner,
        process_boundary=process_boundary,
        sandbox_profile=sandbox_profile,
        filesystem_plan=filesystem_plan,
        launch_directory=launch_directory,
        task_dotenv=task_dotenv,
        process_registry=process_registry,
        network_egress=network_egress,
        task_session_controlled_routes=task_session_controlled_routes,
        start_cwd=start_cwd,
        initial_operation_id=initial_operation_id,
    )


def bind_persistent_shell_session_port(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
) -> OpenPersistentShellSessionPort:
    """Bind the startup Host execution facts a Shell session cannot resolve.

    The Shell Plugin knows a Task's workdir and profile; what the Host process
    inherited at startup and which policy selects from it are composition-root
    facts, so they are bound here rather than travelling through the Plugin.
    """

    return partial(
        open_persistent_shell_session,
        host_environment=host_environment,
        host_execution=host_execution,
        process_home_registry=process_home_registry,
        process_scratch=process_scratch,
        context_runtime_cache=context_runtime_cache,
    )


def bind_one_shot_shell_process_port(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
    process_registry: ProcessRegistry,
) -> OpenOneShotShellProcessPort:
    return partial(
        _open_one_shot_shell_process,
        host_environment=host_environment,
        host_execution=host_execution,
        process_home_registry=process_home_registry,
        process_scratch=process_scratch,
        context_runtime_cache=context_runtime_cache,
        process_registry=process_registry,
    )


def bind_external_shell_process_port(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_registry: ProcessRegistry,
) -> OpenOneShotShellProcessPort:
    return partial(
        _open_external_shell_process,
        host_environment=host_environment,
        host_execution=host_execution,
        process_registry=process_registry,
    )


@dataclass(frozen=True)
class ShellRuntimeServices:
    process_registry: object | None
    task_environment_registry: TaskEnvironmentRegistry
    package_mutation_preparation: PackageMutationPreparationPort
    open_shell_session: OpenPersistentShellSessionPort
    # The distributions the sealed runtime holds, whose modules every sandbox
    # child loads before anything installed in its Context venv.
    sealed_runtime_distributions: Callable[[], frozenset[str]]
    # Host protocol connectors (for example Codex App Server) use the same
    # executable, environment, broker, and lifecycle authority as Shell.
    host_cli_executor: HostCliExecutorPort | None = None
    open_task_shell_process: OpenOneShotShellProcessPort | None = None
    open_external_shell_process: OpenOneShotShellProcessPort | None = None
    boundary_violation_detector: ShellBoundaryViolationDetector = (
        detect_boundary_violation
    )

    def execution_environment(
        self, execution_kind: ShellInvocationExecutionKind, ctx: ShellLaunchContext
    ) -> ExecutionEnvironmentPermissionObject:
        host = self.host_cli_executor
        if host is None:
            raise PermissionError("Shell principal metadata is unavailable")
        boundary = (
            ExecutionEnvironmentBoundary.HOST
            if execution_kind is ShellInvocationExecutionKind.EXTERNAL
            else ExecutionEnvironmentBoundary.ELEVATED
            if execution_kind is ShellInvocationExecutionKind.SUDO
            else ExecutionEnvironmentBoundary.SANDBOX
        )
        if (
            execution_kind is not ShellInvocationExecutionKind.EXTERNAL
            and ctx.process_boundary.kind is ProcessBoundaryKind.BWRAP
            and not ctx.process_boundary.isolation_released
        ):
            credential = shell_execution_credential(
                persistent=execution_kind
                is ShellInvocationExecutionKind.PERSISTENT_SESSION
            )
            principal = f"task-namespace-credential:{credential.value}"
        else:
            principal = host.execution_environment(
                instance_id=ctx.instance_id, context_id=ctx.context_id
            ).principal_identity
        return ExecutionEnvironmentPermissionObject(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            boundary=boundary,
            principal_identity=principal,
        )

    def require_package_environment(
        self,
        ctx: StepKernelCtx,
    ) -> tuple[Path, OpenOneShotShellProcessPort, Path]:
        interpreter = find_venv_python(ctx.environment_root)
        if interpreter is None:
            raise ValueError("me.packages: the Run environment is unavailable")
        launcher = self.open_task_shell_process
        if launcher is None or ctx.workdir is None:
            raise ValueError("me.packages: the Run process boundary is unavailable")
        return interpreter, launcher, ctx.workdir

    def runtime_distributions(self) -> frozenset[str]:
        return self.sealed_runtime_distributions()

    @property
    def package_command(self) -> PackageCommandPort:
        return ManagedPackageCommands(self)


@dataclass(frozen=True)
class ManagedPackageCommands:
    services: ShellRuntimeServices

    async def prepare(
        self,
        action: PackageAction,
        request: PackageRequest,
        ctx: StepKernelCtx,
    ) -> PreparedPackageExecution:
        interpreter, _, workdir = self.services.require_package_environment(ctx)
        verb = "uninstall" if action is PackageAction.REMOVE else action.value
        command = ("uv", "pip", verb, "--python", str(interpreter))
        if action is PackageAction.LIST:
            if not isinstance(request, PackageListRequest):
                raise ValueError("Package list requires a list request")
            command += ("--format", "json")
        else:
            if not isinstance(request, PackageMutationRequest):
                raise ValueError("Package mutation requires a distribution request")
            command += (request.spec,)
        prepared = PreparedPackageCommand(
            action=action,
            request=request,
            environment=self.services.task_environment_registry.require_identity(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                environment_root=ctx.environment_root,
            ),
            context_id=ctx.context_id,
            run_id=ctx.run_id,
            interpreter=interpreter,
            workdir=workdir,
            argv=command,
        )
        return await self.services.package_mutation_preparation(prepared, ctx)

    async def __call__(
        self,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult:
        return await prepared.run(
            ctx,
            partial(
                self._launch, ctx=ctx, operation_id=operation_id, prepared=prepared
            ),
        )

    async def _launch(
        self,
        command: PreparedPackageCommand,
        *,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        operation_id: str,
    ) -> ShellResult:
        if (command.context_id, command.run_id) != (ctx.context_id, ctx.run_id):
            raise PermissionError(
                "The prepared package command belongs to another execution"
            )
        launcher = self.services.open_task_shell_process
        if launcher is None:
            raise ValueError("me.packages: the Run process boundary is unavailable")
        task_dotenv = await prepared.task_environment.capture(
            ctx,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        # The command runs on after its call has returned, and may outlive the
        # code that made the call. Until it ends, its traffic asks through its
        # own Operation, then has the current permissions of its Context.
        ended = asyncio.Event()
        egress = ctx.network_egress
        if isinstance(egress, OngoingOperationEgressPort):
            egress = egress.for_operation(operation_id)
        if isinstance(egress, ResourceNetworkEgressPort):
            egress = egress.live_or_resource_background(lambda: not ended.is_set())
        async with ctx.authorized_execution(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        ) as plan:
            prepared.launch_directory.require_current()
            prepared.task_environment.require_current()
            process = await launcher(
                command=command.argv,
                workdir=command.workdir,
                cwd=command.workdir,
                context_id=command.context_id,
                run_id=command.run_id,
                process_boundary=ctx.process_boundary,
                sandbox_profile=plan.profile,
                filesystem_plan=plan,
                launch_directory=prepared.launch_directory,
                task_dotenv=task_dotenv,
                shared_dir=ctx.shared_dir,
                network_egress=egress,
                task_session_controlled_routes=ctx.task_session_controlled_routes,
                environment={
                    **dict(command.process_environment),
                    "UV_LINK_MODE": "hardlink",
                },
                operation_id=operation_id,
                http_egress=command.action is not PackageAction.LIST,
            )
        try:
            async with asyncio.timeout(PACKAGE_COMMAND_TIMEOUT_SECONDS):
                return await process.result(
                    stdin_text=None, timeout=None, operation_id=operation_id
                )
        finally:
            ended.set()
            await process.cancel()


__all__ = [
    "ShellRuntimeServices",
    "bind_one_shot_shell_process_port",
    "bind_persistent_shell_session_port",
    "detect_boundary_violation",
    "open_persistent_shell_session",
]

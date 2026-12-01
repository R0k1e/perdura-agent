"""A package Handle states the outcome its command actually reached."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MethodType
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.task_environment import (
    ManagedEnvironmentOwner,
    empty_managed_environment,
    host_file_service_context,
)
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.execution.run_owned_operations import RunOwnedOperationPort
from perdura.abi.execution.sandbox import sandbox_profile_allows
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.package_runtime import (
    PackageAction,
    PackageListRequest,
    PackageMutationRequest,
    PackageRequest,
    PreparedPackageCommand,
    PreparedPackageExecution,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PythonEnvironmentPermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
)
from perdura.abi.tool.results import ShellResult
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    runtime_environment_uv_cache,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.package_preparation import TaskPackagePreparation
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.sandbox.shell_runtime_ports import ShellRuntimeServices
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.plugins.builtin.primitives.package_provider import PackageExecutionProvider
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    EndpointId,
    InstanceId,
    OperationId,
    RunId,
)


@dataclass
class _Permissions:
    record: ContextRecord

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if context_id != self.record.context_id:
            raise PermissionError("This source owns another Context")
        return ContextLineage(nodes=(self.record,))

    def grant(self, requirements: tuple[PermissionRequirement, ...]) -> None:
        permissions = materialize_permission_rules(
            PermissionRulesDraft(
                rules=tuple(
                    ObjectPermissionRuleDraft(
                        object=item.object,
                        level=item.level,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    )
                    for item in requirements
                )
            ),
            context_id=self.record.context_id,
            goal_epoch=self.record.permission_goal_epoch,
            command_id=CommandId("package-completion-grants"),
        )
        self.record = self.record.model_copy(
            update={
                "declarations": self.record.declarations.model_copy(
                    update={"permissions": permissions}
                )
            }
        )


def _file_service(context, permissions: _Permissions, request: pytest.FixtureRequest):
    @asynccontextmanager
    async def policy():
        yield CurrentFilePolicy(
            instance_id=context.instance_id,
            context_id=context.context_id,
            goal_epoch=permissions.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(permissions.record,)),
        )

    files = host_file_service_context(context, policy)
    request.addfinalizer(files.close)
    target = files.prepare_target(str(context.workdir))
    try:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **target.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ,
        )
    finally:
        target.close()
    runtime = files.prepare_target(str(context.runtime_root))
    try:
        runtime_requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **runtime.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ_WRITE,
        )
    finally:
        runtime.close()
    permissions.grant((requirement, runtime_requirement))


def _execution_plan(
    context, permissions: _Permissions, root: Path, environment_root: Path
):
    private = root / "shared"
    private.mkdir(parents=True)
    home = root / "host-home"
    home.mkdir()
    projection = ContextFilesystemProjection(
        context_id=context.context_id,
        run_id=context.run_id,
        workdir=context.workdir,
        shared_root=private,
        user_root=context.workdir,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )
    compiler = ContextRunSandboxProfileResolver(
        instance_root=root,
        task_environment_cache_root=root / "sealed-cache",
        host_environment=real_host_execution_snapshot(HOME=str(home)),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: (),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda _: (),
        plugin_packages=lambda _: (),
    )
    settings = ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
    lineage = ContextLineage(nodes=(permissions.record,))
    run = RunRecord(
        permission_goal_epoch=permissions.record.permission_goal_epoch,
        invocation=RunInvocation(
            context_id=context.context_id,
            run_id=context.run_id,
            operation_id=OperationId("package-context-open"),
        ),
        responsible_endpoint_id=EndpointId(f"context:{context.context_id}"),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=None, description="Package command"
        ),
        configuration=resolve_context(lineage, defaults=settings),
        system_recovery_ceiling=3,
    )

    def compile_current(policy: CurrentFilePolicy):
        return compiler(
            activation=RunActivation(
                run=run,
                goal_signature=ContextGoalSignature(),
                attempt=AttemptOrdinal(1),
                settings=settings,
                file_policy=policy,
            ),
            projection=projection,
            runtime_root=root / "runtime",
            environment_root=environment_root,
            media_inputs_root=root / "media-inputs",
            constructor_private_tmp=False,
        )

    context.execution_profile_resolver = compile_current
    context.permission_revision = lambda: object()
    context.authorized_execution_routes = MethodType(
        LiveStepKernelContext.authorized_execution_routes, context
    )
    context.authorized_execution = MethodType(
        LiveStepKernelContext.authorized_execution, context
    )


class RecordingPackageCommands:
    def __init__(
        self,
        *,
        environment: ManagedEnvironmentOwner | None = None,
        preparation: TaskPackagePreparation | None = None,
        release: asyncio.Event | None = None,
        command_result=None,
    ) -> None:
        self.environment = environment
        self.preparation = preparation
        self.release = release
        self.command_result = command_result
        self.executed: list[PreparedPackageCommand] = []

    async def prepare(
        self, action: PackageAction, request: PackageRequest, ctx: StepKernelCtx
    ) -> PreparedPackageExecution:
        environment, preparation = self.environment, self.preparation
        if environment is None or preparation is None:
            raise AssertionError("The completion-only port must not prepare an effect")
        command = PreparedPackageCommand(
            action=action,
            request=request,
            environment=environment.require_identity(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                environment_root=ctx.environment_root,
            ),
            context_id=ctx.context_id,
            run_id=ctx.run_id,
            interpreter=environment.interpreter(),
            workdir=ctx.workdir,
            argv=(),
        )
        return await preparation(command, ctx)

    async def __call__(
        self,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult:
        async def launch(command: PreparedPackageCommand) -> ShellResult:
            self.executed.append(command)
            if self.release is not None:
                await self.release.wait()
            if self.command_result is not None:
                return await self.command_result()
            return ShellResult(stdout="installed", stderr="", exit_code=0)

        return await prepared.run(ctx, launch)


@pytest.mark.parametrize(
    "outcome",
    [
        OperationOutcome.SUCCEEDED,
        OperationOutcome.FAILED,
        OperationOutcome.CANCELLED,
        OperationOutcome.TIMED_OUT,
    ],
)
async def test_package_completion_reports_the_command_outcome(
    outcome: OperationOutcome,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    request: pytest.FixtureRequest,
) -> None:
    async def command() -> ShellResult:
        if outcome is OperationOutcome.CANCELLED:
            raise asyncio.CancelledError
        if outcome is OperationOutcome.TIMED_OUT:
            raise TimeoutError
        return ShellResult(
            stdout="output",
            stderr="",
            exit_code=0 if outcome is OperationOutcome.SUCCEEDED else 1,
        )

    completion = await _completed_command(
        command, PackageAction.LIST, tmp_path, process_registry, request
    )
    assert completion.status is outcome


async def _completed_install(
    result: ShellResult, tmp_path, process_registry, request
) -> object:
    async def command():
        return result

    return await _completed_command(
        command, PackageAction.INSTALL, tmp_path, process_registry, request
    )


async def test_an_installer_that_exits_non_zero_fails_with_its_stderr_tail(
    tmp_path, process_registry, request
) -> None:
    stderr = "\n".join(f"resolving line {index}" for index in range(400))
    completion = await _completed_install(
        ShellResult(
            stdout="", stderr=f"{stderr}\nerror: tls handshake eof", exit_code=2
        ),
        tmp_path,
        process_registry,
        request,
    )

    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.FAILED
    assert completion.error.code == "runtime_package_failed"
    details = completion.error.details
    assert (details["action"], details["spec"], details["exit_code"]) == (
        "install",
        "pypdf",
        2,
    )
    stderr_tail = details["stderr_tail"]
    assert isinstance(stderr_tail, str)
    # The tail is the end of the installer's stderr, bounded far below its size.
    assert stderr_tail.endswith("error: tls handshake eof")
    assert len(stderr_tail) < len(stderr) // 10
    assert stderr_tail in completion.error.agent_sentence


async def test_a_successful_install_returns_its_output_without_an_exit_code(
    tmp_path, process_registry, request
) -> None:
    completion = await _completed_install(
        ShellResult(stdout="Installed 1 package", stderr="", exit_code=0),
        tmp_path,
        process_registry,
        request,
    )

    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status is OperationOutcome.SUCCEEDED
    assert set(completion.result.value) == {"stdout", "stderr", "warning"}


async def test_package_submission_keeps_exact_context_run_and_native_completion(
    tmp_path: Path, process_registry: ProcessRegistry, request: pytest.FixtureRequest
):
    completed = asyncio.Event()
    release = asyncio.Event()

    operations = MagicMock(spec=RunOwnedOperationPort)
    operations.submit_handle_operation = AsyncMock()
    operations.complete_handle_operation = AsyncMock(
        side_effect=lambda completion: completed.set()
    )
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("package-instance")
    context.context_id = ContextId("package-owner")
    context.run_id = RunId("same-run")
    context.run_owned_operations = operations
    environment = await empty_managed_environment(
        root=tmp_path / "environment",
        context_id=context.context_id,
        runner=process_registry,
    )
    context.environment_root = environment.root
    context.workdir = tmp_path / "workspace"
    context.workdir.mkdir()
    permissions = _Permissions(
        ContextRecord(
            context_id=context.context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            goal="Install one package",
        )
    )
    context.live_permissions = ContextLivePermissions(context.context_id, permissions)
    context.filesystem_ownership = ()
    context.shared_dir = None
    context.runtime_root = tmp_path / "runtime"
    context.runtime_root.mkdir()
    _file_service(context, permissions, request)
    command_port = RecordingPackageCommands(
        environment=environment,
        preparation=TaskPackagePreparation(environments=environment),
        release=release,
    )
    provider = PackageExecutionProvider(command_port, runtime_distributions=frozenset)
    await provider.open_context(context.context_id)
    try:
        prepared = await next(
            item
            for item in provider.ops()
            if item.name == "runtime.package.install.start"
        ).prepare({"spec": "example==1"}, context)
        assert prepared.requirements[0].level is PermissionLevel.READ_WRITE
        target = prepared.requirements[0].object
        assert isinstance(target, PythonEnvironmentPermissionObject)
        assert target.context_id == context.context_id
        operations.submit_handle_operation.assert_not_awaited()
        decision = await context.live_permissions.resolve(
            prepared.requirements, ownership=prepared.ownership
        )
        assert any(
            isinstance(item.object, NetworkEndpointPermissionObject)
            for item in prepared.requirements
        )
        assert not decision.missing
        assert not decision.denied
        permissions.grant(prepared.requirements)
        result = await prepared.invoke(context)
        submission = operations.submit_handle_operation.call_args.args[0]
        assert submission.identity.package_id == result["package_id"]
        assert str(submission.operation_id) == result["operation_id"]
        release.set()
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await completed.wait()
        completion = operations.complete_handle_operation.call_args.args[0]
        assert completion.operation_id == submission.operation_id
        assert completion.identity == submission.identity
        assert completion.status is OperationOutcome.SUCCEEDED
        assert command_port.executed == [prepared.provider_input]
    finally:
        release.set()
        await provider.release_context(context.context_id)


@pytest.mark.parametrize("owner", ["first", "second"])
async def test_package_command_uses_the_exact_run_environment_and_owner_pair(
    tmp_path: Path,
    owner: str,
    process_registry: ProcessRegistry,
    request: pytest.FixtureRequest,
):
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("package-instance")
    context.context_id = ContextId(owner)
    context.run_id = RunId("same-run")
    instance_root = tmp_path / "instance"
    context.environment_root = context_environment_root(
        instance_root, context.context_id
    )
    context.workdir = tmp_path / owner / "workdir"
    context.workdir.mkdir(parents=True)
    environment = await empty_managed_environment(
        root=context.environment_root,
        context_id=context.context_id,
        runner=process_registry,
    )
    interpreter = environment.interpreter()
    permissions = _Permissions(
        ContextRecord(
            context_id=context.context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            goal="Read the installed environment",
        )
    )
    context.live_permissions = ContextLivePermissions(context.context_id, permissions)
    context.filesystem_ownership = ()
    context.shared_dir = None
    context.runtime_root = instance_root / "runtime"
    context.runtime_root.mkdir(parents=True)
    _file_service(context, permissions, request)
    process = MagicMock()
    process.result = AsyncMock(
        return_value=ShellResult(stdout="[]", stderr="", exit_code=0)
    )
    process.cancel = AsyncMock()
    launch = AsyncMock(return_value=process)
    uv_cache = runtime_environment_uv_cache(context.environment_root)
    _execution_plan(context, permissions, instance_root, environment.root)
    runtime = ShellRuntimeServices(
        process_registry=None,
        task_environment_registry=MagicMock(
            spec=TaskEnvironmentRegistry, require_identity=environment.require_identity
        ),
        package_mutation_preparation=TaskPackagePreparation(environments=environment),
        open_shell_session=AsyncMock(),
        sealed_runtime_distributions=frozenset,
        open_task_shell_process=launch,
    )
    for action in (PackageAction.INSTALL, PackageAction.REMOVE):
        mutation = await runtime.package_command.prepare(
            action, PackageMutationRequest(spec="example"), context
        )
        decision = await context.live_permissions.resolve(
            mutation.requirements, ownership=mutation.ownership
        )
        # The owner's environment is inside the sandbox. Network on admits
        # an install; the index endpoints stay named and are not an ask.
        endpoints = tuple(
            item
            for item in mutation.requirements
            if isinstance(item.object, NetworkEndpointPermissionObject)
        )
        assert bool(endpoints) is (action is PackageAction.INSTALL)
        assert not decision.missing
        assert not decision.denied
        mutation.close()
    launch.assert_not_awaited()
    prepared = await runtime.package_command.prepare(
        PackageAction.LIST, PackageListRequest(), context
    )
    command = prepared.command
    prepared.transfer()
    frozen_workdir = context.workdir
    context.workdir = tmp_path / "changed-workdir"
    context.environment_root = tmp_path / "changed-environment"
    context.run_id = RunId("other-run")
    with pytest.raises(PermissionError):
        await runtime.package_command(
            prepared, context, operation_id="rejected-command"
        )
    launch.assert_not_awaited()
    context.run_id = RunId("same-run")
    result = await runtime.package_command(
        prepared, context, operation_id="package-command"
    )
    assert result.stdout == "[]"
    arguments = launch.call_args.kwargs
    assert arguments["command"] == command.argv
    assert str(interpreter) in arguments["command"]
    assert (arguments["context_id"], arguments["run_id"]) == (
        context.context_id,
        context.run_id,
    )
    assert arguments["workdir"] == frozen_workdir
    plan = arguments["filesystem_plan"]
    assert arguments["sandbox_profile"] == plan.profile
    assert arguments["launch_directory"].host_path == frozen_workdir
    for operation in ("read", "list", "write", "delete"):
        assert sandbox_profile_allows(
            arguments["sandbox_profile"],
            scope=AccessScope.FILE,
            op=operation,
            selectors={"path": str(uv_cache / "entry")},
        )
        assert not sandbox_profile_allows(
            arguments["sandbox_profile"],
            scope=AccessScope.FILE,
            op=operation,
            selectors={"path": str(instance_root / "sibling" / "token")},
        )
    assert arguments["environment"].items() >= {
        ("UV_CACHE_DIR", str(uv_cache)),
        ("UV_LINK_MODE", "hardlink"),
        ("UV_NO_CONFIG", "true"),
    }


pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _completed_command(command, action, tmp_path, process_registry, request):
    completed = asyncio.Event()
    release = asyncio.Event()

    operations = MagicMock(spec=RunOwnedOperationPort)
    operations.submit_handle_operation = AsyncMock()
    operations.complete_handle_operation = AsyncMock(
        side_effect=lambda completion: completed.set()
    )
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("package-instance")
    context.context_id = ContextId("package-owner")
    context.run_id = RunId("same-run")
    context.run_owned_operations = operations
    environment = await empty_managed_environment(
        root=tmp_path / "environment",
        context_id=context.context_id,
        runner=process_registry,
    )
    context.environment_root = environment.root
    context.workdir = tmp_path / "workspace"
    context.workdir.mkdir()
    permissions = _Permissions(
        ContextRecord(
            context_id=context.context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            goal="Install one package",
        )
    )
    context.live_permissions = ContextLivePermissions(context.context_id, permissions)
    context.filesystem_ownership = ()
    context.shared_dir = None
    context.runtime_root = tmp_path / "runtime"
    context.runtime_root.mkdir()
    _file_service(context, permissions, request)
    command_port = RecordingPackageCommands(
        environment=environment,
        preparation=TaskPackagePreparation(environments=environment),
        release=release,
        command_result=command,
    )
    provider = PackageExecutionProvider(command_port, runtime_distributions=frozenset)
    await provider.open_context(context.context_id)
    release.set()
    try:
        arguments = {} if action is PackageAction.LIST else {"spec": "pypdf"}
        prepared = await next(
            item
            for item in provider.ops()
            if item.name == f"runtime.package.{action.value}.start"
        ).prepare(arguments, context)
        permissions.grant(prepared.requirements)
        await prepared.invoke(context)
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await completed.wait()
        assert command_port.executed == [prepared.provider_input]
        return operations.complete_handle_operation.call_args.args[0]
    finally:
        await provider.shutdown()

"""A package Handle states the outcome its command actually reached."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MethodType
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.context_sandbox_profile import CodeAuthority, compiled_for_code
from helpers.host_environment import real_host_execution_snapshot
from helpers.task_environment import (
    ManagedEnvironmentOwner,
    empty_managed_environment,
    host_file_service_context,
)
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.handle_work import (
    HandleWorkFailed,
    PreparedHandleWork,
    handle_token,
)
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import sandbox_profile_allows
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.access_level import AccessScope, FilesystemObjectExtent
from perdura.abi.plugin.package_runtime import (
    PackageAction,
    PackageListRequest,
    PackageMutationRequest,
    PackageRequest,
    PreparedPackageCommand,
    PreparedPackageExecution,
)
from perdura.abi.plugin.permission import (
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
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.plugins.builtin.primitives.package_provider import PackageExecutionProvider
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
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
    configuration = resolve_context(
        ContextLineage(nodes=(permissions.record,)), defaults=settings
    )

    def compile_current(policy: CurrentFilePolicy):
        return compiled_for_code(
            compiler,
            CodeAuthority(policy=policy, configuration=configuration),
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
        command_result=None,
    ) -> None:
        self.environment = environment
        self.preparation = preparation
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
            if self.command_result is not None:
                return await self.command_result()
            return ShellResult(stdout="installed", stderr="", exit_code=0)

        return await prepared.run(ctx, launch)


@pytest.mark.parametrize("ended", [1, OSError("no process")])
async def test_a_package_command_states_why_it_failed(
    ended: int | Exception,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    request: pytest.FixtureRequest,
) -> None:
    async def command() -> ShellResult:
        if isinstance(ended, Exception):
            raise ended
        return ShellResult(stdout="output", stderr="", exit_code=ended)

    async with _begun_command(
        command, PackageAction.LIST, tmp_path, process_registry, request
    ) as work:
        with pytest.raises(HandleWorkFailed) as failed:
            await work.run()
    assert failed.value.outcome is OperationOutcome.FAILED
    assert failed.value.error.code == "runtime_package_failed"


@pytest.mark.parametrize(
    ("outcome", "code", "stated"),
    [
        (
            OperationOutcome.CANCELLED,
            "runtime_package_cancelled",
            "me.packages.install('pypdf') was cancelled. "
            "It had started and may have taken effect.",
        ),
        (
            OperationOutcome.TIMED_OUT,
            "runtime_package_timed_out",
            "me.packages.install('pypdf') reached its deadline. "
            "It had started and may have taken effect.",
        ),
    ],
)
async def test_a_stopped_package_command_is_worded_as_the_agent_called_it(
    outcome: OperationOutcome,
    code: str,
    stated: str,
    tmp_path: Path,
    process_registry: ProcessRegistry,
    request: pytest.FixtureRequest,
) -> None:
    async def command() -> ShellResult:
        raise TimeoutError

    async with _begun_command(
        command, PackageAction.INSTALL, tmp_path, process_registry, request
    ) as work:
        # The runtime reads the limit of the command port as this work's limit.
        with pytest.raises(TimeoutError):
            await work.run()
        assert work.stopped is not None
        error = work.stopped(outcome)
    assert (error.code, error.agent_sentence) == (code, stated)


async def test_an_installer_that_exits_non_zero_fails_with_its_stderr_tail(
    tmp_path: Path, process_registry: ProcessRegistry, request: pytest.FixtureRequest
) -> None:
    stderr = "\n".join(f"resolving line {index}" for index in range(400))

    async def command() -> ShellResult:
        return ShellResult(
            stdout="", stderr=f"{stderr}\nerror: tls handshake eof", exit_code=2
        )

    async with _begun_command(
        command, PackageAction.INSTALL, tmp_path, process_registry, request
    ) as work:
        with pytest.raises(HandleWorkFailed) as failed:
            await work.run()

    error = failed.value.error
    assert failed.value.outcome is OperationOutcome.FAILED
    assert error.code == "runtime_package_failed"
    details = error.details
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
    assert stderr_tail in error.agent_sentence


async def test_a_successful_install_returns_its_output_without_an_exit_code(
    tmp_path: Path, process_registry: ProcessRegistry, request: pytest.FixtureRequest
) -> None:
    async def command() -> ShellResult:
        return ShellResult(stdout="Installed 1 package", stderr="", exit_code=0)

    async with _begun_command(
        command, PackageAction.INSTALL, tmp_path, process_registry, request
    ) as work:
        value = await work.run()
    assert value == {"stdout": "Installed 1 package", "stderr": "", "warning": None}


async def test_preparing_an_install_asks_only_for_its_sources_and_starts_nothing(
    tmp_path: Path, process_registry: ProcessRegistry, request: pytest.FixtureRequest
) -> None:
    async with _prepared_command(
        None, PackageAction.INSTALL, tmp_path, process_registry, request
    ) as (prepared, context, commands):
        assert prepared.requirements[0].level is PermissionLevel.READ_WRITE
        target = prepared.requirements[0].object
        assert isinstance(target, PythonEnvironmentPermissionObject)
        assert target.context_id == context.context_id
        decision = await context.live_permissions.resolve(
            prepared.requirements, ownership=prepared.ownership
        )
        assert any(
            isinstance(item.object, NetworkEndpointPermissionObject)
            for item in prepared.requirements
        )
        assert not decision.missing
        assert not decision.denied
        assert commands.executed == []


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
            instructions="Read the installed environment",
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


@asynccontextmanager
async def _prepared_command(command, action, tmp_path, process_registry, request):
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("package-instance")
    context.context_id = ContextId("package-owner")
    context.run_id = RunId("same-run")
    context.operation_id = OperationId("package-call")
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
            instructions="Install one package",
        )
    )
    context.live_permissions = ContextLivePermissions(context.context_id, permissions)
    context.filesystem_ownership = ()
    context.shared_dir = None
    context.runtime_root = tmp_path / "runtime"
    context.runtime_root.mkdir()
    _file_service(context, permissions, request)
    commands = RecordingPackageCommands(
        environment=environment,
        preparation=TaskPackagePreparation(environments=environment),
        command_result=command,
    )
    provider = PackageExecutionProvider(commands, runtime_distributions=frozenset)
    arguments = {} if action is PackageAction.LIST else {"spec": "pypdf"}
    prepare = next(
        item.prepare
        for item in provider.ops()
        if item.name == f"runtime.package.{action.value}.start"
    )
    assert prepare is not None
    prepared = await prepare(arguments, context)
    assert isinstance(prepared, PreparedHandleWork)
    permissions.grant(prepared.requirements)
    try:
        yield prepared, context, commands
    finally:
        prepared.close()


@asynccontextmanager
async def _begun_command(command, action, tmp_path, process_registry, request):
    async with _prepared_command(
        command, action, tmp_path, process_registry, request
    ) as (prepared, context, commands):
        assert prepared.begin is not None
        work = await prepared.begin(context)
        assert commands.executed == []
        assert work.handle == {"package_id": handle_token(context.operation_id)}
        yield work
        assert commands.executed in ([], [prepared.provider_input])

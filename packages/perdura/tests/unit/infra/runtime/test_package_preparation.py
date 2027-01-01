"""Managed package preparation retains actual environment births.

Network on admits an install's index endpoints without a stored rule. Network
off with approval never refuses that install before the command is launched.
A stored rule does not open or close the network.
"""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.task_environment import (
    empty_managed_environment,
    host_file_service_context,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.package_runtime import (
    PackageAction,
    PackageListRequest,
    PackageMutationRequest,
    PreparedPackageCommand,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionDeniedError,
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
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.package_preparation import TaskPackagePreparation
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentProvision
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import CommandId, ContextId, InstanceId, RunId


@dataclass
class _CurrentLineage:
    record: ContextRecord
    edits: int = 0
    network: bool = True
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if context_id != self.record.context_id:
            raise PermissionError("The fixture owns another Context")
        return ContextLineage(
            nodes=(self.record,),
            network=self.network,
            approval=self.approval,
        )

    def replace_rules(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        deny: PermissionRequirement | None = None,
    ) -> None:
        self.edits += 1
        rules = [
            ObjectPermissionRuleDraft(
                object=item.object,
                level=item.level,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
            for item in requirements
        ]
        if deny is not None:
            rules.append(
                ObjectPermissionRuleDraft(
                    object=deny.object,
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
            )
        permissions = materialize_permission_rules(
            PermissionRulesDraft(rules=tuple(rules)),
            context_id=self.record.context_id,
            goal_epoch=self.record.permission_goal_epoch,
            command_id=CommandId(f"package-rules:{self.edits}"),
        )
        self.record = self.record.model_copy(
            update={
                "declarations": self.record.declarations.model_copy(
                    update={"permissions": permissions}
                )
            }
        )


@asynccontextmanager
async def _fixture(tmp_path: Path, process_registry: ProcessRegistry):
    owner = ContextId("package-owner")
    environment = await empty_managed_environment(
        root=tmp_path / "environment", context_id=owner, runner=process_registry
    )
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("package-instance")
    context.context_id = owner
    context.run_id = RunId("package-run")
    context.environment_root = environment.root
    context.workdir = tmp_path / "workspace"
    context.workdir.mkdir()
    context.filesystem_ownership = ()
    context.shared_dir = None
    context.runtime_root = tmp_path / "runtime"
    context.runtime_root.mkdir()
    lineage = _CurrentLineage(
        ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Package work",
        )
    )
    context.live_permissions = ContextLivePermissions(owner, lineage)

    @asynccontextmanager
    async def policy():
        yield CurrentFilePolicy(
            instance_id=context.instance_id,
            context_id=owner,
            goal_epoch=lineage.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(lineage.record,)),
        )

    files = host_file_service_context(context, policy)
    cwd = files.prepare_target(str(context.workdir))
    try:
        cwd_requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **cwd.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ,
        )
    finally:
        cwd.close()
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
    lineage.replace_rules((cwd_requirement, runtime_requirement))
    producer = TaskPackagePreparation(environments=environment)
    try:
        yield environment, context, lineage, producer
    finally:
        files.close()


def _command(environment, context, action: PackageAction) -> PreparedPackageCommand:
    return PreparedPackageCommand(
        action=action,
        request=PackageListRequest()
        if action is PackageAction.LIST
        else PackageMutationRequest(
            spec="example-package==1"
            if action is PackageAction.INSTALL
            else "example-package"
        ),
        environment=environment.require_identity(
            instance_id=context.instance_id,
            context_id=context.context_id,
            environment_root=context.environment_root,
        ),
        context_id=context.context_id,
        run_id=context.run_id,
        interpreter=environment.interpreter(),
        workdir=context.workdir,
        argv=(),
    )


def _sources(prepared) -> tuple[PermissionRequirement, ...]:
    return tuple(
        requirement
        for requirement in prepared.requirements
        if isinstance(requirement.object, NetworkEndpointPermissionObject)
    )


def _without_environment(prepared) -> tuple[PermissionRequirement, ...]:
    """Every rule the command needs except one on its own environment."""
    return tuple(
        requirement
        for requirement in prepared.requirements
        if not isinstance(requirement.object, PythonEnvironmentPermissionObject)
    )


@pytest.mark.parametrize("action", tuple(PackageAction))
async def test_preparation_has_no_installer_effect_and_asks_only_for_its_sources(
    tmp_path: Path, process_registry: ProcessRegistry, action: PackageAction
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        command = _command(environment, context, action)
        prepared = await producer(command, context)
        launch = AsyncMock(
            return_value=ShellResult(stdout="done", stderr="", exit_code=0)
        )
        launch.assert_not_awaited()
        decision = await context.live_permissions.resolve(
            prepared.requirements, ownership=prepared.ownership
        )
        # The Context's own environment is inside the sandbox. Network on
        # admits an install's index endpoints; they stay named on the command.
        assert not decision.missing
        assert not decision.denied
        assert bool(_sources(prepared)) is (action is PackageAction.INSTALL)
        lineage.replace_rules(_without_environment(prepared))
        prepared.transfer()
        result = await prepared.run(context, launch)
        assert result.stdout == "done"
        launch.assert_awaited_once_with(prepared.command)
        assert prepared.command.environment == command.environment
        assert prepared.command.context_id == context.context_id
        assert prepared.command.interpreter == command.interpreter
        if action is PackageAction.INSTALL:
            assert prepared.command.argv[-1] == command.request.spec


async def test_network_off_never_denies_an_install_before_launch(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        prepared = await producer(
            _command(environment, context, PackageAction.INSTALL), context
        )
        lineage.replace_rules(prepared.requirements)
        lineage.network = False
        lineage.approval = ApprovalPolicy.NEVER
        launch = AsyncMock()
        prepared.transfer()
        with pytest.raises(PermissionDeniedError):
            await prepared.run(context, launch)
        launch.assert_not_awaited()


async def test_a_replacement_birth_is_owned_and_the_replaced_one_does_not_launch(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        before = environment.require_identity(
            instance_id=context.instance_id,
            context_id=context.context_id,
            environment_root=context.environment_root,
        )
        stale = await producer(
            _command(environment, context, PackageAction.REMOVE), context
        )
        lineage.replace_rules(_without_environment(stale))
        await environment.manager.reclaim()
        await environment.manager.ensure(
            context_id=context.context_id, shared_dir=tmp_path / "shared"
        )
        launch = AsyncMock(
            return_value=ShellResult(stdout="done", stderr="", exit_code=0)
        )
        stale.transfer()
        with pytest.raises(PermissionError):
            await stale.run(context, launch)
        launch.assert_not_awaited()
        replacement = await producer(
            _command(environment, context, PackageAction.REMOVE), context
        )
        assert replacement.command.environment != before
        assert replacement.command.environment.context_id == before.context_id
        replacement.transfer()
        result = await replacement.run(context, launch)
        assert result.stdout == "done"
        launch.assert_awaited_once_with(replacement.command)


async def test_a_command_for_another_contexts_environment_is_refused(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        _lineage,
        producer,
    ):
        own = _command(environment, context, PackageAction.INSTALL)
        foreign = own.model_copy(
            update={
                "environment": own.environment.model_copy(
                    update={"context_id": ContextId("another-context")}
                )
            }
        )
        with pytest.raises(PermissionError):
            await producer(foreign, context)


@pytest.mark.parametrize(
    ("action", "exit_code", "provision"),
    [
        (PackageAction.LIST, -9, TaskEnvironmentProvision.REUSED),
        (PackageAction.INSTALL, 0, TaskEnvironmentProvision.REUSED),
        (PackageAction.INSTALL, 1, TaskEnvironmentProvision.REUSED),
        (PackageAction.INSTALL, -9, TaskEnvironmentProvision.REPLACED),
        (PackageAction.INSTALL, 137, TaskEnvironmentProvision.REPLACED),
        (PackageAction.REMOVE, None, TaskEnvironmentProvision.REPLACED),
    ],
)
async def test_an_environment_whose_installer_was_cut_off_is_rebuilt(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    action: PackageAction,
    exit_code: int | None,
    provision: TaskEnvironmentProvision,
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        prepared = await producer(_command(environment, context, action), context)
        lineage.replace_rules(prepared.requirements)

        async def launch(command: PreparedPackageCommand) -> ShellResult:
            if exit_code is None:
                raise TimeoutError
            return ShellResult(stdout="", stderr="", exit_code=exit_code)

        prepared.transfer()
        with pytest.raises(TimeoutError) if exit_code is None else nullcontext():
            await prepared.run(context, launch)

        assert (
            await environment.manager.ensure(
                context_id=context.context_id, shared_dir=tmp_path / "shared"
            )
            is provision
        )


async def test_cancelling_an_effect_releases_the_environment_before_reclaim(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        prepared = await producer(
            _command(environment, context, PackageAction.INSTALL), context
        )
        lineage.replace_rules(prepared.requirements)
        running, reclaiming, reclaimed = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

        async def launch(command):
            running.set()
            await asyncio.Event().wait()

        async def reclaim():
            reclaiming.set()
            await environment.manager.reclaim()
            reclaimed.set()

        prepared.transfer()
        effect = asyncio.create_task(prepared.run(context, launch))
        cleanup = None
        try:
            await running.wait()
            cleanup = asyncio.create_task(reclaim())
            await reclaiming.wait()
            assert not reclaimed.is_set()
            effect.cancel()
            with pytest.raises(asyncio.CancelledError):
                await effect
            await cleanup
        finally:
            effect.cancel()
            await asyncio.gather(effect, return_exceptions=True)
            if cleanup is not None:
                await cleanup
        assert reclaimed.is_set()
        with pytest.raises(PermissionError):
            environment.require_identity(
                instance_id=context.instance_id,
                context_id=context.context_id,
                environment_root=context.environment_root,
            )


@pytest.mark.parametrize("replacement", ("workdir", "dotenv"))
async def test_replaced_prepared_filesystem_inputs_do_not_launch_an_installer(
    tmp_path: Path, process_registry: ProcessRegistry, replacement: str
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        prepared = await producer(
            _command(environment, context, PackageAction.INSTALL), context
        )
        lineage.replace_rules(prepared.requirements)
        if replacement == "workdir":
            context.workdir.rename(tmp_path / "original-workspace")
            context.workdir.mkdir()
            expected_error = PermissionError
        else:
            (context.workdir / ".env").write_text("PACKAGE_FIXTURE=new-input\n")
            expected_error = FileExistsError
        launch = AsyncMock()
        prepared.transfer()
        with pytest.raises(expected_error):
            await prepared.run(context, launch)
        launch.assert_not_awaited()


pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.mark.parametrize("host", ("127.0.0.1", "[::1]", "localhost"))
async def test_a_task_local_index_is_the_tasks_own_endpoint_under_any_spelling(
    tmp_path: Path, process_registry: ProcessRegistry, host: str
) -> None:
    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        _lineage,
        _producer,
    ):
        producer = TaskPackagePreparation(
            environments=environment, index_urls=(f"http://{host}:8123/simple",)
        )
        prepared = await producer(
            _command(environment, context, PackageAction.INSTALL), context
        )
        try:
            # A stored rule does not allow or deny. Network on is not a leaving.
            assert any(
                isinstance(requirement.object, NetworkEndpointPermissionObject)
                and requirement.object.host == "localhost"
                and requirement.object.port == 8123
                for requirement in prepared.requirements
            )
        finally:
            prepared.close()


@pytest.mark.parametrize("action", tuple(PackageAction))
async def test_permissions_off_owns_the_constructed_package_cache(
    tmp_path: Path, process_registry: ProcessRegistry, action: PackageAction
) -> None:
    """The constructed package cache is inside writable roots, so on-request does not ask."""

    async with _fixture(tmp_path, process_registry) as (
        environment,
        context,
        lineage,
        producer,
    ):
        lineage.replace_rules(())
        prepared = await producer(_command(environment, context, action), context)
        try:
            decision = await context.live_permissions.resolve(
                prepared.requirements, ownership=prepared.ownership
            )
            assert not decision.denied
            assert not decision.missing
        finally:
            prepared.close()

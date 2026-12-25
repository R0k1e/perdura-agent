"""The traffic of a package command is admitted for as long as the command runs.

The installer runs after the call that started it has returned, and may still
run when the code that made the call has ended. The network authority is the
real one; the test only says which call or Operation is live.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.package_runtime import PackageAction
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.abi.tool.results import ShellResult
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    ManagedPackageCommands,
    ShellRuntimeServices,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("the-call-that-returned")
_COMMAND = OperationId("the-package-command")
_INDEX = NetworkDestinationRequirement(host="index.example", port=443)


@dataclass
class _Live:
    """Which Operations are live, and which of them were asked."""

    operations: set[OperationId]
    asked: list[OperationId] = field(default_factory=list)


@dataclass(frozen=True)
class _Operation:
    """The permission source of one Operation, refused once it is not live."""

    live: _Live
    operation_id: OperationId

    def for_operation(self, operation_id: str) -> _Operation:
        return _Operation(self.live, OperationId(operation_id))

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> GrantedObject:
        del reason, ownership

        async def resolve() -> None:
            self.live.asked.append(self.operation_id)
            if self.operation_id not in self.live.operations:
                raise ContextAccessDenied("The Operation is not live")

        return unwrap_grant(await grant_objects(resolve, requirements, revision=0))


@dataclass(frozen=True)
class _Resident:
    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == self.state.record.context_id
        return ContextLineage(nodes=(self.state.record,))


@asynccontextmanager
async def _a_running_command(
    tmp_path: Path, live: _Live
) -> AsyncIterator[tuple[TaskEgressAuthority, Callable[[], Awaitable[object]]]]:
    """Run one package command; yield its network and what ends it."""

    boundary = NativeRunOperationBoundary(tmp_path)
    contexts = _Resident(boundary.state)
    context_id = contexts.state.record.context_id
    ctx = MagicMock(spec=StepKernelCtx)
    ctx.context_id = context_id
    ctx.run_id = None
    ctx.network_egress = TaskEgressAuthority(
        admission=CallNetworkAdmission(
            call=_Operation(live, _CALL),
            operation_id=_CALL,
            context=ContextNetworkAdmission(
                context_id=context_id,
                approval_grants=HostApprovalGrants(),
                contexts=contexts,
                live_permissions=ContextOwnedPermissions(
                    ContextLivePermissions(context_id, contexts), boundary.coordinator
                ),
                resource_is_open=lambda: True,
            ),
        )
    )

    @asynccontextmanager
    async def authorized_execution(*_: object, **__: object) -> AsyncIterator[object]:
        yield MagicMock()

    ctx.authorized_execution = authorized_execution
    command = MagicMock(
        context_id=context_id,
        run_id=None,
        action=PackageAction.INSTALL,
        process_environment={},
    )
    prepared = MagicMock(task_environment=MagicMock(capture=AsyncMock()))

    async def run(_: object, launch: Callable[[object], Awaitable[object]]) -> object:
        return await launch(command)

    prepared.run = run
    launched: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    installed = asyncio.Event()

    async def result(**_: object) -> ShellResult:
        await installed.wait()
        return ShellResult(stdout="", stderr="", exit_code=0)

    async def launch(**arguments: object) -> object:
        launched.set_result(arguments["network_egress"])
        return MagicMock(result=result, cancel=AsyncMock())

    commands = ManagedPackageCommands(
        MagicMock(spec=ShellRuntimeServices, open_task_shell_process=launch)
    )
    async with asyncio.TaskGroup() as group:
        running = group.create_task(commands(prepared, ctx, operation_id=str(_COMMAND)))

        async def end() -> object:
            installed.set()
            return await running

        network = await launched
        assert isinstance(network, TaskEgressAuthority)
        try:
            yield network, end
        finally:
            installed.set()


async def test_its_traffic_asks_through_its_own_operation(tmp_path: Path) -> None:
    live = _Live({_COMMAND})
    async with _a_running_command(tmp_path, live) as (network, _):
        await network.authorize(_INDEX)
    assert live.asked == [_COMMAND]


async def test_it_goes_on_after_the_code_that_started_it_ended(tmp_path: Path) -> None:
    live = _Live(set())
    async with _a_running_command(tmp_path, live) as (network, end):
        await network.authorize(_INDEX)
        await end()
        with pytest.raises(NetworkEgressDenied):
            await network.authorize(_INDEX)

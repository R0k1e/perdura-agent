"""The traffic of a one-shot command is admitted for as long as the command runs.

A package command and a ``shell.sudo`` command both start here. Each runs after
the call that started it has returned, and may still run when the code that
made the call has ended. The command, its network route and the network
authority are the real ones; the test only says which call or Operation is live.
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.process_launch import resolve_python_runtime_ro_paths
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_one_shot_shell_process,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, OperationId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
        reason="Linux needs the installed namespace constructor: the controlled apt "
        "contract proves the same route there",
    ),
]

_CALL = OperationId("the-call-that-returned")
_COMMAND = OperationId("the-one-shot-command")
_INDEX = NetworkDestinationRequirement(host="index.example", port=80)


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


class _Resident(HeldContexts):
    """One Context the Host holds, and the lineage it stands in."""

    def __init__(self, context_id: ContextId) -> None:
        self.record = ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="One-shot command",
            instructions="",
        )
        super().__init__((HeldContext(self.record),))

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == self.record.context_id
        return ContextLineage(nodes=(self.record,))


async def _serve_the_index(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    await reader.readuntil(b"\r\n\r\n")
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: close\r\n\r\nthe index"
    )
    await writer.drain()
    writer.close()


def _network(live: _Live) -> tuple[ContextId, TaskEgressAuthority]:
    context_id = ContextId("one-shot-context")
    contexts = _Resident(context_id)
    return context_id, TaskEgressAuthority(
        admission=CallNetworkAdmission(
            call=_Operation(live, _CALL),
            operation_id=_CALL,
            context=ContextNetworkAdmission(
                context_id=context_id,
                approval_grants=HostApprovalGrants(),
                contexts=contexts,
                live_permissions=ContextOwnedPermissions(
                    ContextLivePermissions(context_id, contexts),
                    ContextAdmissionCoordinator(),
                ),
                resource_is_open=lambda: True,
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_operations",
    ((_COMMAND,), ()),
    ids=("its code runs", "its code has ended"),
)
async def test_a_one_shot_command_reaches_its_index(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    live_operations: tuple[OperationId, ...],
) -> None:
    live = _Live(set(live_operations))
    context_id, network = _network(live)
    run_id = RunId("one-shot-index")
    workdir = tmp_path / "work"
    workdir.mkdir()
    snapshot = real_host_execution_snapshot()
    policy = resolve_host_execution_policy(
        HostExecutionPolicy(), SHARED_LOOPBACK_BOUNDARY
    )
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    area = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    index = await asyncio.start_server(_serve_the_index, host="127.0.0.1", port=0)
    homes = ProcessHomeRegistry(process_registry)
    with (
        area.hold(
            context_runtime_cache_key(context_id), build=Path.mkdir, verify=Path.is_dir
        ) as runtime_root,
        native_shell_launch(
            workdir=workdir,
            context_id=context_id,
            run_id=run_id,
            host_environment=snapshot,
            host_execution=policy,
            runtime_ro_paths=runtime_paths,
            runtime_root=runtime_root,
        ) as launch,
    ):
        async with index:
            process = await open_one_shot_shell_process(
                host_environment=snapshot,
                host_execution=policy,
                process_home_registry=homes,
                process_scratch=process_scratch_for_tests(),
                context_runtime_cache=area,
                workdir=workdir,
                shared_dir=None,
                context_id=context_id,
                run_id=run_id,
                process_boundary=SHARED_LOOPBACK_BOUNDARY,
                sandbox_profile=launch.plan.profile,
                filesystem_plan=launch.plan,
                launch_directory=launch.directory,
                task_dotenv=launch.task_dotenv,
                process_registry=process_registry,
                network_egress=network,
                task_session_controlled_routes=(
                    TaskSessionControlledEgressRoute(
                        task_destination=_INDEX,
                        host_source=NetworkDestinationRequirement(
                            host="127.0.0.1", port=index.sockets[0].getsockname()[1]
                        ),
                    ),
                ),
                command=(
                    "/bin/sh",
                    "-c",
                    'echo "$http_proxy"; exec /usr/bin/curl -sS --fail '
                    f"http://{_INDEX.host}/",
                ),
                cwd=workdir,
                environment={},
                operation_id=str(_COMMAND),
            )
            result = await process.result(
                stdin_text=None,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                operation_id=str(_COMMAND),
            )
    await homes.aclose()
    assert result.exit_code == 0, result
    route, served = result.stdout.splitlines()
    assert served == "the index"
    # The call that started the command has ended, so nothing asks through it.
    assert set(live.asked) == {_COMMAND}
    # The route ends with the command, and with it every admission it had.
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", int(route.rpartition(":")[2]))

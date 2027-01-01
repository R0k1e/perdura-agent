"""A command that code starts joins the private home of its Context.

Only a boundary that builds the home gives one. Real shells in that home are
in ``integration/runtime/test_a_task_reads_only_what_was_granted.py``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.host_environment import real_host_execution_snapshot
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.coderun.kernel_context import code_run_kernel_context
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import ContextId, InstanceId

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("kind", "sandbox", "shares"),
    (
        (ProcessBoundaryKind.BWRAP, SandboxMode.WORKSPACE_WRITE, True),
        (ProcessBoundaryKind.BWRAP, SandboxMode.READ_ONLY, True),
        (ProcessBoundaryKind.BWRAP, SandboxMode.FULL_ACCESS, False),
        (ProcessBoundaryKind.SEATBELT, SandboxMode.WORKSPACE_WRITE, False),
    ),
)
async def test_a_command_joins_the_private_home_where_one_is_built(
    tmp_path: Path, kind: ProcessBoundaryKind, sandbox: SandboxMode, shares: bool
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    context_id = ContextId("context")
    lineage = ContextLineage(
        nodes=(
            ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions="",
            ),
        ),
        sandbox=sandbox,
    )
    policy = CurrentFilePolicy(
        instance_id=InstanceId("shared-home"),
        context_id=context_id,
        goal_epoch=lineage.nodes[0].permission_goal_epoch,
        lineage=lineage,
    )
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=context_id,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    runtime = MagicMock(
        instance_root=tmp_path / "instance",
        process_boundary=ResolvedProcessBoundary(kind=kind, guarantees=()),
        profile=ContextRunSandboxProfileResolver(
            instance_root=tmp_path / "instance",
            task_environment_cache_root=tmp_path / "task-environments",
            host_environment=real_host_execution_snapshot(HOME=str(home)),
            host_execution=HostExecutionPolicy(
                host_filesystem=HostFilesystemMode.READ_ONLY
            ),
            protected_storage_roots=lambda: (),
            protected_storage_directories=lambda: (),
            sealed_runtime_roots=lambda root: (),
            plugin_packages=lambda activation: (),
        ),
        im_operations=AsyncMock(),
        scoped_im=MagicMock(effective_sessions=AsyncMock()),
    )
    drivers = runtime.configurations.runtime_for.return_value.driver_registry
    drivers.is_operation_of_foreign_package.return_value = False
    request = MagicMock()
    request.name = "shell.new_session"

    context = await code_run_kernel_context(
        runtime,
        request=request,
        operations=MagicMock(context_id=context_id),
        contexts=MagicMock(),
        configuration=resolve_context(lineage),
        policy=policy,
        security=MagicMock(),
        filesystem=build_context_filesystem_projection(
            user_namespace=roots.workspace_namespace,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=None,
            roots=roots,
            user_root=roots.workspace,
        ),
        files=MagicMock(),
        network=None,
        deadline=MagicMock(),
    )
    joined = context.execution_profile_resolver(policy).profile.process_home

    assert (joined is not None) is shares
    if joined is not None:
        assert joined.host_home == str(home)

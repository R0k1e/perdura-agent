"""Compile Shell test launch metadata from allocated directories and actual records.

This compiler fixture supplies no native-process attestation or authorization peer.
"""

from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    InstanceId,
    OperationId,
    RunId,
)

from helpers.host_environment import real_host_execution_snapshot
from helpers.process_scratch import process_scratch_for_tests


def compiled_shell_filesystem_plan(
    *,
    root: Path | None = None,
    policy: CurrentFilePolicy | None = None,
    projection: ContextFilesystemProjection | None = None,
    run_id: RunId | None = None,
) -> CompiledRunSandboxProfile:
    root = (
        root
        if root is not None
        else process_scratch_for_tests().directory("shell-plan-")
    )
    workspace = root / "workspace"
    shared = root / "shared"
    home = root / "host-home"
    for directory in (workspace, shared, home):
        directory.mkdir(exist_ok=True)
    record = ContextRecord(
        context_id=ContextId("context-1"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        goal="Shell injection",
    )
    if policy is not None:
        record = policy.lineage.nodes[-1]
    lineage = ContextLineage(nodes=(record,))
    settings = ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
    run = RunRecord(
        permission_goal_epoch=record.permission_goal_epoch,
        invocation=RunInvocation(
            context_id=record.context_id,
            run_id=RunId("run-1") if run_id is None else run_id,
            operation_id=OperationId("shell-fixture"),
        ),
        responsible_endpoint_id=EndpointId("context:context-1"),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=None, description="Shell injection"
        ),
        configuration=resolve_context(lineage, defaults=settings),
        system_recovery_ceiling=3,
    )
    policy = (
        policy
        if policy is not None
        else CurrentFilePolicy(
            instance_id=InstanceId("shell-injection"),
            context_id=record.context_id,
            goal_epoch=record.permission_goal_epoch,
            lineage=lineage,
        )
    )
    constructed_projection = projection is not None
    projection = (
        projection
        if projection is not None
        else ContextFilesystemProjection(
            context_id=record.context_id,
            run_id=run.invocation.run_id,
            workdir=workspace,
            shared_root=shared,
            user_root=workspace,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        )
    )
    return ContextRunSandboxProfileResolver(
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
    )(
        activation=RunActivation(
            run=run,
            goal_signature=ContextGoalSignature(),
            attempt=AttemptOrdinal(1),
            settings=settings,
            file_policy=policy,
        ),
        projection=projection,
        runtime_root=context_runtime_root(root, record.context_id)
        if constructed_projection
        else root / "runtime",
        environment_root=context_environment_root(root, record.context_id)
        if constructed_projection
        else root / "environment",
        media_inputs_root=context_media_inputs_root(root, record.context_id)
        if constructed_projection
        else root / "media",
        constructor_private_tmp=False,
    )

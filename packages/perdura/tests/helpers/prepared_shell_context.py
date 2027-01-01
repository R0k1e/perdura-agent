"""Current policy and held sources for recorded Shell transport boundaries.

No interpreter is provisioned: callers replace the OS process transport and
must not use this metadata fixture as an environment-birth or native-view proof.
"""

from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MethodType
from unittest.mock import MagicMock

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.infra.persistence.context.layout import (
    context_media_inputs_root,
    context_runtime_root,
    context_shared_root,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import CommandId, ContextId, InstanceId, RunId

from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.shell_filesystem_plan import compiled_shell_filesystem_plan
from helpers.task_environment import host_file_service_context


@dataclass
class _Resources:
    releases: ExitStack = field(default_factory=ExitStack)
    roots: dict[tuple[Path, ContextId], Path] = field(default_factory=dict)


_active: _Resources | None = None


@contextmanager
def shell_context_resources():
    """Scope source descriptors to one serial pytest test, including child tasks."""
    global _active
    previous = _active
    resources = _Resources()
    _active = resources
    try:
        yield
    finally:
        _active = previous
        resources.releases.close()


@dataclass
class _Policy:
    record: ContextRecord

    async def lineage(self, context_id):
        if context_id != self.record.context_id:
            raise PermissionError("This fixture has no foreign Context")
        return ContextLineage(nodes=(self.record,))


def recorded_shell_context(
    *,
    workdir: Path,
    context_id: ContextId,
    run_id: RunId,
    shared_dir: Path | None = None,
    operations=None,
) -> StepKernelCtx:
    if _active is None:
        raise RuntimeError("Shell metadata fixture requires its resource scope")
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    key = (workdir, context_id)
    root = _active.roots.get(key)
    if root is None:
        root = process_scratch_for_tests().directory("shell-metadata-")
        _active.roots[key] = root
    shared = context_shared_root(root, context_id) if shared_dir is None else shared_dir
    if shared == workdir:
        shared = context_shared_root(root, context_id)
    shared.mkdir(parents=True, exist_ok=True)
    runtime = context_runtime_root(root, context_id)
    media = context_media_inputs_root(root, context_id)
    for directory in (runtime, media):
        directory.mkdir(parents=True, exist_ok=True)
    projection = ContextFilesystemProjection(
        context_id=context_id,
        run_id=run_id,
        workdir=workdir,
        shared_root=shared,
        user_root=workdir,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )
    projection.reference_inputs_root.mkdir(parents=True, exist_ok=True)
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("shell-metadata")
    context.context_id = context_id
    context.run_id = run_id
    context.workdir = workdir
    context.runtime_root = runtime
    context.shared_dir = shared
    context.process_boundary = SHARED_LOOPBACK_BOUNDARY
    context.network_egress = None
    context.task_session_controlled_routes = ()
    context.run_owned_operations = (
        operations if operations is not None else UnexpectedRunOwnedOperations()
    )
    context.filesystem_ownership = projection.ownership(
        context.instance_id, resolve=Path.resolve
    )
    current = _Policy(
        ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Recorded Shell transport",
        )
    )
    context.live_permissions = ContextLivePermissions(context_id, current)

    @asynccontextmanager
    async def policy():
        yield CurrentFilePolicy(
            instance_id=context.instance_id,
            context_id=context_id,
            goal_epoch=current.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(current.record,)),
        )

    files = host_file_service_context(context, policy, projection=projection)
    _active.releases.callback(files.close)
    target = files.prepare_target(str(workdir))
    try:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **target.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ_WRITE,
        )
    finally:
        target.close()
    permissions = materialize_permission_rules(
        PermissionRulesDraft(
            rules=(
                ObjectPermissionRuleDraft(
                    object=requirement.object,
                    level=requirement.level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        ),
        context_id=context_id,
        goal_epoch=current.record.permission_goal_epoch,
        command_id=CommandId("shell-workspace-rule"),
    )
    current.record = current.record.model_copy(
        update={
            "declarations": current.record.declarations.model_copy(
                update={"permissions": permissions}
            )
        }
    )

    async def reject_missing(*args, **kwargs):
        raise PermissionError(
            "The recorded Shell fixture has no operator approval transport"
        )

    context.require_permissions = reject_missing
    context.execution_profile_resolver = (
        lambda current_policy: compiled_shell_filesystem_plan(
            root=root, policy=current_policy, projection=projection, run_id=run_id
        )
    )
    context.permission_revision = lambda: object()
    context.authorized_execution_routes = MethodType(
        LiveStepKernelContext.authorized_execution_routes, context
    )
    context.authorized_execution = MethodType(
        LiveStepKernelContext.authorized_execution, context
    )
    return context

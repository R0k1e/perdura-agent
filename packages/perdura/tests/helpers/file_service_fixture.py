"""Actual Host file-service descriptors and canonical policy for component calls."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import MethodType
from unittest.mock import MagicMock

from perdura.abi.execution.context import FilesystemCreationPort, FilesystemTargetPort
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    RunId,
    StepId,
)

from helpers.task_environment import host_file_service_context
from helpers.verified_routes import bind_filesystem_admission


@contextmanager
def file_service_fixture(context: MagicMock, workdir: Path) -> Iterator[None]:
    """Own actual sources until the provider finishes, with no fabricated grants."""
    context.instance_id = InstanceId("file-service-component")
    context.context_id = ContextId("file-service-context")
    context.run_id = RunId("file-service-run")
    context.operation_id = OperationId("file-service-effect")
    context.step_id = StepId("file-service-step")
    context.runtime_root = workdir.parent / "runtime"
    context.media_inputs_root = context.runtime_root / "media-inputs"
    context.private_root = context.runtime_root / "shared"
    for path in (
        workdir,
        context.runtime_root,
        context.media_inputs_root,
        context.private_root,
    ):
        path.mkdir(parents=True, exist_ok=True)
    projection = ContextFilesystemProjection(
        context_id=context.context_id,
        run_id=context.run_id,
        workdir=workdir,
        shared_root=context.private_root,
        user_root=workdir,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )
    context.filesystem_ownership = projection.ownership(
        context.instance_id, resolve=Path.resolve
    )
    record = ContextRecord(
        context_id=context.context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="File component fixture",
        instructions="Read actual allocated sources",
    )

    @asynccontextmanager
    async def current_policy() -> AsyncIterator[CurrentFilePolicy]:
        yield CurrentFilePolicy(
            instance_id=context.instance_id,
            context_id=context.context_id,
            goal_epoch=record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(record,)),
        )

    fixture = host_file_service_context(context, current_policy, projection=projection)
    try:
        target = fixture.prepare_target(str(context.media_inputs_root))
        try:
            artifact = ObjectPermissionRule(
                id="actual-media-directory",
                object=FilesystemPermissionObject(
                    **target.identity.model_dump(),
                    extent=FilesystemObjectExtent.DIRECTORY,
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=context.context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
        finally:
            target.close()
        record = record.model_copy(
            update={
                "declarations": ContextDeclarations(
                    permissions=PermissionConfiguration(rules=(artifact,))
                )
            }
        )
        context.filesystem_proposal_veto = MethodType(
            LiveStepKernelContext.filesystem_proposal_veto, context
        )
        bind_filesystem_admission(context)

        async def prepare(
            path: str,
            *,
            required_access: FileAccess,
            extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
            follow_final_symlink: bool = True,
        ) -> FilesystemTargetPort:
            async with current_policy() as policy:
                return fixture.resource.prepare_target(
                    path,
                    extent,
                    is_write=required_access is FileAccess.READ_WRITE,
                    follow_final_symlink=follow_final_symlink,
                    proposal_veto=context.filesystem_proposal_veto(
                        policy, required_access
                    ),
                )

        async def creation(
            path: str, *, required_access: FileAccess = FileAccess.READ_WRITE
        ) -> FilesystemCreationPort:
            async with current_policy() as policy:
                return fixture.resource.prepare_creation(
                    path,
                    is_write=required_access is FileAccess.READ_WRITE,
                    proposal_veto=context.filesystem_proposal_veto(
                        policy, required_access
                    ),
                )

        async def require_permissions(
            requirements: tuple[PermissionRequirement, ...],
            *,
            reason: str = "Component permission check",
            ownership: tuple[PermissionRequirement, ...] = (),
            refusal_aliases: FilesystemRefusalAliases = (),
            disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        ) -> None:
            async with current_policy() as policy:
                decision = policy.resolve(
                    requirements, ownership=ownership, refusal_aliases=refusal_aliases
                )
                if decision.denied:
                    raise PermissionDeniedError(decision.denied)
                if decision.missing:
                    raise PermissionUnavailableError(decision.missing)

        context.prepare_file_service_target = prepare
        context.prepare_file_service_creation = creation
        context.require_permissions = require_permissions
        yield
    finally:
        fixture.close()

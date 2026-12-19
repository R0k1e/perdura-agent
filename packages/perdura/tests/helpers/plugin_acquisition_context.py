"""Actual native-view and current-permission context for Plugin acquisition tests."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import StepOperationOrigin, SyscallRequest
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRule,
    ObjectPermissionRuleDraft,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId

from helpers.actor_deadline import actor_test_deadline
from helpers.granted_objects import granted
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.run_owned_operations import UnexpectedRunOwnedOperations


@dataclass
class CurrentLineage:
    record: ContextRecord
    rule_sequence: int = 0
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    ancestors: tuple[ContextRecord, ...] = ()
    protected_read_roots: tuple[str, ...] = ()

    async def lineage(self, context_id):
        assert context_id == self.record.context_id
        return ContextLineage(
            nodes=(*self.ancestors, self.record),
            approval=self.approval,
            protected_read_roots=self.protected_read_roots,
        )

    def grant(self, *requirements: PermissionRequirement) -> None:
        self._replace_rules(
            tuple(
                ObjectPermissionRuleDraft(
                    object=requirement.object,
                    level=requirement.level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
                for requirement in requirements
            )
        )

    def refuse(self, identity):
        self.refuse_object(FilesystemPermissionObject(**identity.model_dump()))

    def refuse_object(self, target: PermissionObject) -> None:
        self._replace_rules(
            (
                ObjectPermissionRuleDraft(
                    object=target,
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        )

    def _replace_rules(self, requirements: tuple[ObjectPermissionRuleDraft, ...]):
        replaced = {requirement.object for requirement in requirements}
        rules = tuple(
            rule
            for rule in self.record.declarations.permissions.rules
            if rule.object not in replaced
        )
        offset = self.rule_sequence
        self.rule_sequence += len(requirements)
        additions = tuple(
            ObjectPermissionRule(
                id=f"acquisition-rule-{offset + index}",
                object=requirement.object,
                level=requirement.level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=self.record.context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            for index, requirement in enumerate(requirements)
        )
        self.record = self.record.model_copy(
            update={
                "declarations": self.record.declarations.model_copy(
                    update={
                        "permissions": PermissionConfiguration(
                            rules=(*rules, *additions)
                        )
                    }
                )
            }
        )


class CurrentPermissionOperations(UnexpectedRunOwnedOperations):
    """No outbound operation; permission decisions use the actual resolver."""

    def __init__(self, live):
        self.live = live

    async def require_permissions(
        self,
        requirements,
        *,
        reason="",
        ownership=(),
        disclosure=None,
        refusal_aliases=(),
        display=None,
    ):
        decision = await self.live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionError("Actual policy has missing File authority")
        return granted(requirements)


@asynccontextmanager
async def context(
    root,
    *,
    home: Path | None = None,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    workspace: bool = False,
):
    root.mkdir()
    private = root / "private"
    private.mkdir()
    owner, run = ContextId("archive-owner"), RunId("archive-run")
    parent = (
        ContextRecord(
            context_id=ContextId("archive-personal"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="Assist the person",
        )
        if workspace
        else None
    )
    user_root = root / "user" if workspace else root
    user_root.mkdir(exist_ok=True)
    projection = ContextFilesystemProjection(
        context_id=owner,
        run_id=run,
        workdir=root,
        shared_root=private,
        user_root=user_root,
        workspace_namespace=FilesystemNamespace.TASK,
        user_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=owner,
        user_owner_context_id=parent.context_id if parent is not None else owner,
    )
    source = CurrentLineage(
        ContextRecord(
            context_id=owner,
            parent_context_id=parent.context_id if parent is not None else None,
            layer=AgentRole.WORKSPACE if workspace else AgentRole.PERSONAL,
            title="Archive",
            instructions="Author a Plugin",
        ),
        approval=approval,
        ancestors=() if parent is None else (parent,),
    )
    live = ContextLivePermissions(owner, source)

    @asynccontextmanager
    async def policy():
        yield CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=owner,
            goal_epoch=source.record.permission_goal_epoch,
            lineage=await source.lineage(owner),
            home=home,
        )

    views = NativeFilesystemViews()
    async with acquired_native_filesystem_view(
        bindings=projection.source_bindings(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        ownership=projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        instance_id=LOCAL_INSTANCE_ID,
        context_id=owner,
        run_id=run,
        views=views,
    ):
        ctx = LiveStepKernelContext(
            context_id=owner,
            workspace_context_id=owner if workspace else None,
            context_lineage=tuple(
                record.context_id for record in (*source.ancestors, source.record)
            ),
            run_id=run,
            step_id=StepId("archive-step"),
            operation_id=OperationId("archive-call"),
            operation_origin=StepOperationOrigin(step_id=StepId("archive-step")),
            request=SyscallRequest(
                name="plugin.dev.pack",
                arguments={},
                result_authority=MessageAuthority.RUNTIME,
            ),
            workdir=root,
            private_root=private,
            filesystem_projection=projection,
            filesystem_views=views,
            file_policy_resolver=policy,
            # Acquisition never launches a Task; actual policy resolves the
            # obligations before this unused filesystem projection is yielded.
            execution_profile_resolver=lambda policy: CompiledRunSandboxProfile(
                profile=SandboxProfile(profile_id="archive"),
                sources=FilesystemSourceRegistry(
                    instance_id=LOCAL_INSTANCE_ID,
                    bindings=projection.source_bindings(
                        LOCAL_INSTANCE_ID, resolve=Path.resolve
                    ),
                ),
                ownership=projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
                bindings=(),
            ),
            runtime_root=root / "runtime",
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=None,
            settings=ExecutionSettings(),
            input_resource_ids=(),
            readonly_resource_roots=(),
            effective_sandbox_profile=SandboxProfile(profile_id="archive"),
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
            pending_signals=frozenset(),
            runtime_config_resolver=MagicMock(),
            memory_runtime_resolver=MagicMock(),
            run_owned_operations=CurrentPermissionOperations(live),
            context_operations=MagicMock(),
            live_permissions=live,
            gateway_sessions=MagicMock(),
            email_connections=MagicMock(),
            email_operations=MagicMock(),
            im_operations=MagicMock(),
            deadline=actor_test_deadline(),
        )
        yield ctx, source

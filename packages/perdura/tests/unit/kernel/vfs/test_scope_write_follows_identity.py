"""Scoped writes admit the actual owning Context and reserve operator statements."""

from dataclasses import dataclass, field
from time import monotonic

import pytest
from perdura.abi.execution.context import (
    ExecutionSettings,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import PreparedHandleWork
from perdura.abi.execution.scope_write import (
    ContextPrincipal,
    ScopeWriter,
    ScopeWriteRefusalCode,
    ScopeWriteRefused,
)
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver
from perdura.primitive.identities import ContextId, InstanceId, RunId


@dataclass
class Context:
    instance_id: InstanceId = field(default_factory=lambda: InstanceId("setup-test"))
    context_id: ContextId = field(default_factory=lambda: ContextId("owner"))
    context_lineage: tuple[ContextId, ...] = field(
        default_factory=lambda: (ContextId("owner"),)
    )
    run_id: RunId = field(default_factory=lambda: RunId("run"))
    deadline: LocalDeadline = field(
        default_factory=lambda: LocalDeadline(monotonic() + 300)
    )
    settings: ExecutionSettings = field(default_factory=ExecutionSettings)
    workdir: None = None


@pytest.mark.anyio
@pytest.mark.parametrize("scope", (OwnerScopeKind.CONTEXT, OwnerScopeKind.INSTANCE))
@pytest.mark.parametrize("target", [None, "owner", "foreign"])
async def test_setup_scope_admission_checks_actual_context_target(scope, target):
    arguments = {"platform": "email", "name": "inbox", "scope": scope.value}
    if target is not None:
        arguments["context_id"] = target
    ctx = Context()
    driver = IMSetupDriver()
    if target == "foreign":
        with pytest.raises(PermissionError):
            await driver.prepare_begin(arguments, ctx)
    elif scope is OwnerScopeKind.INSTANCE:
        with pytest.raises(ScopeWriteRefused) as refused:
            await driver.prepare_begin(arguments, ctx)
        refusal = refused.value
        assert refusal.code is ScopeWriteRefusalCode.BEYOND_IDENTITY
        assert refusal.operation == "comms.setup.begin"
        assert refusal.scope is OwnerScopeKind.INSTANCE
        assert refusal.caller == ContextPrincipal(context_id=ctx.context_id)
        assert refusal.writable_by == (ScopeWriter.OPERATOR,)
        assert refusal.statement is None
    else:
        prepared = await driver.prepare_begin(arguments, ctx)
        decision = CurrentFilePolicy(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            goal_epoch=0,
            lineage=ContextLineage(
                nodes=(
                    ContextRecord(
                        context_id=ctx.context_id,
                        parent_context_id=None,
                        layer=AgentRole.PERSONAL,
                        title="Setup",
                        instructions="",
                    ),
                )
            ),
        ).resolve(prepared.requirements, ownership=prepared.ownership)
        assert not decision.denied and not decision.missing
        assert isinstance(prepared, PreparedHandleWork)
        request = prepared.provider_input
        assert isinstance(request, IMSetupSessionStartRequest)
        assert request.owner == IMProfileOwner.context(ctx.context_id)

"""A workspace grant holds for its Context until the Context closes.

Work that ends in any way and revised instructions keep the goal epoch and its
rules, and a grant recorded in that epoch is what admits a network leaving.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.workspace_grants import GRANT_WORKSPACE, GrantWorkspace
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import InstanceId, MessageId, OccurredAt

_INSTANCE = InstanceId("one-time-grants-hold-for-the-goal")


def _reads(host: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=_INSTANCE,
            namespace=NetworkNamespace.TASK,
            host=host,
            port=443,
        ),
        level=PermissionLevel.READ,
    )


_ALLOWED = _reads("www.example.com")
_OTHER = _reads("other.example")
_ENTRY = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="www.example.com:443")


async def _watching(path: Path) -> LivedContext:
    """A workspace whose goal has a rule that a person approved for it."""

    context = await open_lived_context(path, layer=AgentRole.WORKSPACE)
    await context.permits(
        ObjectPermissionRule(
            id="approved",
            object=_ALLOWED.object,
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.TASK,
            owner_context_id=CONTEXT,
            goal_epoch=0,
            provenance=PermissionRuleProvenance.APPROVED_REQUEST,
            approval_message_id=MessageId("approval"),
        )
    )
    return context


def _access(now: ContextNow):
    record = now.record
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=record.context_id,
        goal_epoch=record.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(record,),
            network=False,
            approval=ApprovalPolicy.NEVER,
            workspace_grants=now.workspace_grants,
        ),
    ).resolve((_ALLOWED, _OTHER))


async def _grant(context: LivedContext) -> None:
    """A person allows the host for the task while one call waits."""

    now = await _now(context)
    await context.happens(
        GRANT_WORKSPACE,
        GrantWorkspace(
            context_id=now.record.context_id,
            goal_epoch=now.record.permission_goal_epoch,
            entries=(_ENTRY,),
            request_message_id=MessageId("card"),
            message_id=MessageId("granted"),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )


async def _now(context: LivedContext) -> ContextNow:
    return await context.store.read(context_now)


async def test_a_stored_task_rule_alone_admits_no_leaving(tmp_path: Path) -> None:
    context = await _watching(tmp_path / "domain.db")
    now = await _now(context)
    assert now.record.declarations.permissions.rules

    bare = _access(now)

    assert bare.denied == (_ALLOWED, _OTHER)
    assert bare.missing == bare.asks == ()
    await context.close()


@pytest.mark.parametrize("ending", ["answered", "failed", "instructed anew"])
async def test_a_grant_outlives_the_work_it_was_given_in(
    tmp_path: Path, ending: str
) -> None:
    context = await _watching(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Watch the price page."))
    await _grant(context)

    if ending == "answered":
        await context.concludes(inference)
    elif ending == "failed":
        await context.fails(
            inference,
            RunFailure(
                category=ErrorCategory.SANDBOX_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime lost"),
                agent_sentence="Runtime lost",
                exit_code=1,
            ),
        )
    else:
        await context.is_told("Watch another page.")

    now = await _now(context)
    record = now.record
    assert record.permission_goal_epoch == 0
    assert [rule.id for rule in record.declarations.permissions.rules] == ["approved"]
    kept = _access(now)
    assert kept.allowed == (_ALLOWED,)
    assert kept.denied == (_OTHER,)
    await context.close()

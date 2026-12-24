"""A workspace grant holds for its Context until the Context closes.

Work that ends in any way and revised instructions keep the goal epoch and its
rules, and a grant recorded in that epoch is what admits a network leaving.
"""

from __future__ import annotations

from contextvars import Context
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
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
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_workspace_grants,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import context_record
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import InstanceId, MessageId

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


def _access(record: ContextRecord):
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=record.context_id,
        goal_epoch=record.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(record,), network=False, approval=ApprovalPolicy.NEVER
        ),
    ).resolve((_ALLOWED, _OTHER))


def _grant(grants: HostApprovalGrants, record: ContextRecord) -> None:
    """A person allows the host while one call of this goal waits."""

    with bind_approval_grants(
        grants, str(record.context_id), record.permission_goal_epoch
    ):
        note_workspace_grants((_ENTRY,))


def _later_access(grants: HostApprovalGrants, record: ContextRecord):
    with bind_approval_grants(
        grants, str(record.context_id), record.permission_goal_epoch
    ):
        return _access(record)


async def _record(context: LivedContext) -> ContextRecord:
    return await context.store.read(context_record)


async def test_a_stored_task_rule_alone_admits_no_leaving(tmp_path: Path) -> None:
    context = await _watching(tmp_path / "domain.db")
    record = await _record(context)
    assert record.declarations.permissions.rules

    bare = _access(record)

    assert bare.denied == (_ALLOWED, _OTHER)
    assert bare.missing == bare.asks == ()
    await context.close()


@pytest.mark.parametrize("ending", ["answered", "failed", "instructed anew"])
async def test_a_grant_outlives_the_work_it_was_given_in(
    tmp_path: Path, ending: str
) -> None:
    context = await _watching(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Watch the price page."))
    grants = HostApprovalGrants()
    # A call has its own context, so a later one reads only what is kept.
    Context().run(_grant, grants, await _record(context))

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

    record = await _record(context)
    assert record.permission_goal_epoch == 0
    assert [rule.id for rule in record.declarations.permissions.rules] == ["approved"]
    kept = Context().run(_later_access, grants, record)
    assert kept.allowed == (_ALLOWED,)
    assert kept.denied == (_OTHER,)
    await context.close()

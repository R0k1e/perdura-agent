"""Admission freezes a lineage. Account ownership still follows the current record."""

from pathlib import Path

from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import ContextId, OperationId, RunId

_HOME = Path("/Users/someone")
_ACCOUNT = MessagingAccountPermissionObject(
    instance_id=LOCAL_INSTANCE_ID,
    owner=IMProfileOwner.context(ContextId("selected-context")),
    platform="example",
    profile_name="main",
    account_identity="acct",
    service_identity="https://example.test",
)


def _context(
    context_id: ContextId,
    declarations: ContextDeclarations | None = None,
    *,
    epoch: int = 0,
) -> ContextState:
    if declarations is None:
        declarations = ContextDeclarations()
    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Retain useful work",
                permission_goal_epoch=epoch,
                declarations=declarations,
            ),
        )
    )


def _admit(state: ContextState, run_id: RunId | None = None) -> ContextState:
    if run_id is None:
        run_id = RunId("run")
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=state.record.context_id,
            run_id=run_id,
            operation_id=OperationId(f"invoke-{run_id}"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _account(level: PermissionLevel = PermissionLevel.READ) -> PermissionRequirement:
    return PermissionRequirement(object=_ACCOUNT, level=level)


def _context_read() -> PermissionRequirement:
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("selected-context")
        ),
        level=PermissionLevel.READ,
    )


def _protected() -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(_HOME / ".ssh" / "id_rsa"),
        ),
        level=PermissionLevel.READ,
    )


def _rule(
    owner: ContextId,
    level: PermissionLevel,
    *,
    lifetime: PermissionRuleLifetime = PermissionRuleLifetime.CONTINUING,
    epoch: int | None = None,
    target: ContextPermissionObject
    | MessagingAccountPermissionObject
    | FilesystemPermissionObject
    | None = None,
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"{owner}-{level.value}-{lifetime.value}",
        object=_ACCOUNT if target is None else target,
        level=level,
        lifetime=lifetime,
        owner_context_id=owner,
        goal_epoch=epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def test_parent_none_denies_an_account_and_a_context_read_stays_allowed() -> None:
    parent_id, child_id = ContextId("parent"), ContextId("child")
    parent = _context(
        parent_id,
        ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(_rule(parent_id, PermissionLevel.NONE),)
            )
        ),
    ).record
    child = _context(
        child_id,
        ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(_rule(child_id, PermissionLevel.READ),)
            )
        ),
    ).record.model_copy(update={"parent_context_id": parent_id})
    account = _account()
    context_read = _context_read()
    denied = resolve_context_permissions(
        ContextLineage(nodes=(parent, child)),
        (account, context_read),
        goal_epoch=0,
        ownership=(account,),
    )
    assert denied.denied == (account,)
    assert denied.allowed == (context_read,)
    assert denied.missing == denied.asks == ()
    neutral = _context(ContextId("neutral")).record
    unmatched = resolve_context_permissions(
        ContextLineage(nodes=(neutral,)), (account,), goal_epoch=0
    )
    assert unmatched.missing == (account,)
    assert unmatched.allowed == unmatched.denied == unmatched.asks == ()
    assert not unmatched.permits_effect
    owned = resolve_context_permissions(
        ContextLineage(nodes=(neutral,)),
        (account,),
        goal_epoch=0,
        ownership=(account,),
    )
    assert owned.allowed == (account,)
    assert owned.denied == owned.missing == ()


def test_run_admission_freezes_lineage_while_current_account_rules_change() -> None:
    owner = ContextId("owner")
    ordinary = PermissionConfiguration(rules=(_rule(owner, PermissionLevel.READ),))
    state = _context(owner, ContextDeclarations(permissions=ordinary))
    admitted = _admit(state)
    account = _account()
    context_read = _context_read()
    protected = _protected()
    frozen = admitted.runs[0].configuration
    assert frozen.lineage[0].revision == 0
    assert frozen.permission_scopes[0].permissions.rules == ordinary.rules
    original = ContextLineage(nodes=(state.record,), approval=ApprovalPolicy.NEVER)
    assert resolve_context_permissions(
        original, (account, context_read), goal_epoch=0, home=_HOME
    ).allowed == (account, context_read)
    assert resolve_context_permissions(
        original, (protected,), goal_epoch=0, home=_HOME
    ).denied == (protected,)
    changed = state.record.model_copy(
        update={
            "revision": 1,
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=(
                        _rule(owner, PermissionLevel.NONE),
                        _rule(
                            owner,
                            PermissionLevel.READ_WRITE,
                            target=_protected().object,
                        ),
                    )
                )
            ),
        }
    )
    current = ContextLineage(nodes=(changed,), approval=ApprovalPolicy.NEVER)
    refused = resolve_context_permissions(
        current, (account, context_read, protected), goal_epoch=0, home=_HOME
    )
    assert refused.denied == (account, protected)
    assert refused.allowed == (context_read,)
    assert refused.missing == refused.asks == ()
    assert resolve_context_permissions(
        original, (account,), goal_epoch=0, home=_HOME
    ).allowed == (account,)
    assert resolve_context_permissions(
        current, (protected,), goal_epoch=0, home=_HOME
    ).denied == (protected,)


def test_task_rules_follow_the_leaf_owner_and_its_goal_epoch() -> None:
    owner = ContextId("owner")
    state = _context(
        owner,
        ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(
                    _rule(
                        owner,
                        PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.TASK,
                        epoch=3,
                    ),
                )
            )
        ),
        epoch=3,
    )
    account = _account()
    lineage = ContextLineage(nodes=(state.record,))
    assert resolve_context_permissions(
        lineage, (account,), goal_epoch=99
    ).permits_effect
    moved = state.record.model_copy(update={"permission_goal_epoch": 4})
    assert resolve_context_permissions(
        ContextLineage(nodes=(moved,)), (account,), goal_epoch=3
    ).missing == (account,)
    child = _context(ContextId("child"), epoch=3).record.model_copy(
        update={"parent_context_id": owner}
    )
    assert resolve_context_permissions(
        ContextLineage(nodes=(state.record, child)), (account,), goal_epoch=3
    ).missing == (account,)

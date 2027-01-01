"""Sandbox decisions ignore stored rules. Account ownership does not."""

from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, EscalationKind
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId

_INSTANCE = InstanceId("permission-property")
_OWNER = ContextId("owner")
_ROOT = ContextId("root")
_HOME = Path("/Users/someone")
_LEVELS = st.lists(st.sampled_from(tuple(PermissionLevel)), max_size=12)
_ACCOUNT = MessagingAccountPermissionObject(
    instance_id=_INSTANCE,
    owner=IMProfileOwner.context(_OWNER),
    platform="example",
    profile_name="main",
    account_identity="acct",
    service_identity="https://example.test",
)


def _rules(
    levels: list[PermissionLevel],
    target: PermissionObject,
    *,
    owner: ContextId = _OWNER,
) -> tuple[ObjectPermissionRule, ...]:
    return tuple(
        ObjectPermissionRule(
            id=f"rule-{index}",
            object=target,
            level=level,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=owner,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        for index, level in enumerate(levels)
    )


def _record(
    context_id: ContextId,
    rules: tuple[ObjectPermissionRule, ...],
    *,
    parent: ContextId | None = None,
) -> ContextRecord:
    return ContextRecord(
        context_id=context_id,
        parent_context_id=parent,
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=str(context_id),
        instructions="",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=rules)
        ),
    )


def _sandbox_requirements() -> tuple[PermissionRequirement, ...]:
    ordinary = FilesystemPermissionObject(
        instance_id=_INSTANCE,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/srv/perdura-outside/notes.txt",
    )
    protected = ordinary.model_copy(update={"path": str(_HOME / ".ssh" / "id_rsa")})
    return (
        PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=_INSTANCE, context_id=ContextId("target")
            ),
            level=PermissionLevel.READ,
        ),
        PermissionRequirement(object=ordinary, level=PermissionLevel.READ),
        PermissionRequirement(object=protected, level=PermissionLevel.READ),
        PermissionRequirement(object=ordinary, level=PermissionLevel.READ_WRITE),
        PermissionRequirement(
            object=NetworkEndpointPermissionObject(
                instance_id=_INSTANCE,
                namespace=NetworkNamespace.HOST,
                host="api.example.com",
                port=443,
            ),
            level=PermissionLevel.READ_WRITE,
        ),
    )


def _sandbox_decision(
    levels: list[PermissionLevel], *, network: bool, approval: ApprovalPolicy
):
    target = _sandbox_requirements()[1].object
    return resolve_context_permissions(
        ContextLineage(
            nodes=(_record(_OWNER, _rules(levels, target)),),
            network=network,
            approval=approval,
        ),
        _sandbox_requirements(),
        goal_epoch=0,
        home=_HOME,
    )


@given(levels=_LEVELS, network=st.booleans())
def test_stored_rules_do_not_change_sandbox_decisions(
    levels: list[PermissionLevel], network: bool
) -> None:
    approval = ApprovalPolicy.ON_REQUEST if network else ApprovalPolicy.NEVER
    decided = _sandbox_decision(levels, network=network, approval=approval)
    bare = _sandbox_decision([], network=network, approval=approval)
    assert decided == bare
    assert decided == _sandbox_decision(
        list(reversed(levels)), network=network, approval=approval
    )
    assert decided.origins == ()
    context, ordinary, protected, outside, endpoint = _sandbox_requirements()
    if network:
        assert decided.allowed == (context, ordinary, endpoint)
        assert decided.missing == (protected, outside)
        assert {item.kind for item in decided.asks} == {
            EscalationKind.READ_PROTECTED,
            EscalationKind.WRITE_OUTSIDE,
        }
        return
    assert decided.allowed == (context, ordinary)
    assert decided.denied == (protected, outside, endpoint)
    assert decided.missing == decided.asks == ()


def _covers(level: PermissionLevel, required: PermissionLevel) -> bool:
    return level is PermissionLevel.READ_WRITE or required is PermissionLevel.READ


def _account_decision(
    levels: list[PermissionLevel],
    required: PermissionLevel,
    *,
    owned: bool,
    reverse: bool = False,
):
    requirement = PermissionRequirement(object=_ACCOUNT, level=required)
    rules = _rules(levels, _ACCOUNT)
    decision = resolve_context_permissions(
        ContextLineage(
            nodes=(_record(_OWNER, tuple(reversed(rules)) if reverse else rules),)
        ),
        (requirement,),
        goal_epoch=0,
        ownership=(requirement,) if owned else (),
    )
    return requirement, decision


@given(
    levels=_LEVELS,
    required=st.sampled_from((PermissionLevel.READ, PermissionLevel.READ_WRITE)),
    owned=st.booleans(),
)
def test_account_ownership_denies_without_asking(
    levels: list[PermissionLevel],
    required: PermissionLevel,
    owned: bool,
) -> None:
    """Missing authority cannot execute; asking belongs to a live operation."""
    requirement, decision = _account_decision(levels, required, owned=owned)
    _, reversed_decision = _account_decision(
        levels, required, owned=owned, reverse=True
    )
    # Rule order may reorder disclosures, but not authority or rule identities.
    assert decision.model_dump(
        exclude={"blocks", "origins"}
    ) == reversed_decision.model_dump(exclude={"blocks", "origins"})
    assert frozenset(decision.blocks) == frozenset(reversed_decision.blocks)
    assert frozenset(decision.origins) == frozenset(reversed_decision.origins)
    assert decision.asks == ()
    covered = PermissionLevel.NONE not in levels and (
        owned or any(_covers(level, required) for level in levels)
    )
    if covered:
        assert decision.allowed == (requirement,)
        assert decision.denied == decision.missing == decision.blocks == ()
        return
    assert decision.allowed == ()
    assert not decision.permits_effect
    if PermissionLevel.NONE in levels:
        assert decision.denied == (requirement,)
        assert decision.missing == ()
        assert decision.blocks
    else:
        assert decision.missing == (requirement,)
        assert decision.denied == decision.blocks == ()


def test_a_parent_none_denies_an_account_a_child_all_rule_would_own() -> None:
    prohibition = ObjectPermissionRule(
        id="parent-none",
        object=_ACCOUNT,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_ROOT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    broad = ObjectPermissionRule(
        id="child-all",
        object=AllPermissionObjects(instance_id=_INSTANCE),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_OWNER,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    requirement = PermissionRequirement(
        object=_ACCOUNT, level=PermissionLevel.READ_WRITE
    )
    decision = resolve_context_permissions(
        ContextLineage(
            nodes=(
                _record(_ROOT, (prohibition,)),
                _record(_OWNER, (broad,), parent=_ROOT),
            )
        ),
        (requirement,),
        goal_epoch=0,
        ownership=(requirement,),
    )
    assert decision.denied == (requirement,)
    assert decision.missing == decision.asks == ()
    assert decision.allowed == ()

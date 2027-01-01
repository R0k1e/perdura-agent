"""A blocking-rule edit may store only a lifetime the authority enforces."""

import pytest
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalRuleChange,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    ChannelPermissionObject,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.authorization import (
    domain_rules_for_approval,
    replace_rules,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ChannelId, ContextId, InstanceId, MessageId

_INSTANCE = InstanceId("local")


def _channel(owner: str) -> ChannelPermissionObject:
    return ChannelPermissionObject(
        instance_id=_INSTANCE,
        context_id=ContextId(owner),
        channel_id=ChannelId("other-channel"),
    )


def _account(owner: str) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.context(ContextId(owner)),
        platform="email",
        profile_name="vendor",
        account_identity="vendor@example.test",
        service_identity="mailbox",
    )


def _none(rule_id: str, owner: str, obj) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=obj,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=ContextId(owner),
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _record(context_id: str, parent: str | None, rules, *, epoch: int = 0):
    return ContextRecord(
        context_id=ContextId(context_id),
        parent_context_id=None if parent is None else ContextId(parent),
        layer=AgentRole.WORKSPACE,
        instructions="Use the recorded object",
        permission_goal_epoch=epoch,
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=tuple(rules))
        ),
    )


def _block(rule: ObjectPermissionRule, writer: str, requester: str, *, broader: bool):
    return AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=ContextId(writer),
        writer_revision=0,
        object=rule.object,
        level=rule.level,
        lifetime=rule.lifetime,
        broader=broader,
        requesting_context_id=ContextId(requester),
    )


def _change(
    block: AuthorizationBlock,
    lifetime: PermissionRuleLifetime,
    level: PermissionLevel = PermissionLevel.READ,
):
    return ApprovalRuleChange(
        rule_id=block.rule_id,
        writer_context_id=block.writer_context_id,
        expected_revision=block.writer_revision,
        level=level,
        lifetime=lifetime,
        acknowledged_broader=block.broader,
    )


def _replace(record: ContextRecord, change, block):
    return replace_rules(
        record.declarations.permissions.rules,
        (change,),
        writer_context_id=record.context_id,
        writer_revision=record.revision,
        goal_epoch=record.permission_goal_epoch,
        blocks=(block,),
    )


def _with_rules(
    record: ContextRecord, rules, *, epoch: int | None = None
) -> ContextRecord:
    updated = record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={"permissions": PermissionConfiguration(rules=tuple(rules))}
            )
        }
    )
    if epoch is None:
        return updated
    return updated.model_copy(update={"permission_goal_epoch": epoch})


def _decide(lineage: ContextLineage, requirement: PermissionRequirement):
    leaf = lineage.nodes[-1]
    return resolve_context_permissions(
        lineage, (requirement,), goal_epoch=leaf.permission_goal_epoch
    )


def test_a_channel_block_accepts_continuing_removal_and_refuses_a_task_limit():
    channel = _channel("owner")
    requirement = PermissionRequirement(object=channel, level=PermissionLevel.READ)
    record = _record("owner", None, (_none("channel-none", "owner", channel),))
    block = _block(
        record.declarations.permissions.rules[0], "owner", "owner", broader=False
    )
    with pytest.raises(ValueError):
        _replace(record, _change(block, PermissionRuleLifetime.TASK), block)
    removed = _replace(record, _change(block, PermissionRuleLifetime.CONTINUING), block)
    current = _decide(
        ContextLineage(nodes=(_with_rules(record, removed),)), requirement
    )
    later = _decide(
        ContextLineage(nodes=(_with_rules(record, removed, epoch=1),)),
        requirement,
    )
    assert current.allowed == (requirement,)
    assert later.allowed == (requirement,)
    assert current.denied == later.denied == ()


def test_an_ancestor_block_cannot_pretend_to_be_task_limited():
    channel = _channel("parent")
    requirement = PermissionRequirement(object=channel, level=PermissionLevel.READ)
    parent = _record("parent", None, (_none("ancestor-channel", "parent", channel),))
    child = _record("child", "parent", ())
    block = _block(
        parent.declarations.permissions.rules[0], "parent", "child", broader=True
    )
    with pytest.raises(ValueError):
        _replace(parent, _change(block, PermissionRuleLifetime.TASK), block)
    removed = _replace(parent, _change(block, PermissionRuleLifetime.CONTINUING), block)
    opened = _decide(
        ContextLineage(nodes=(_with_rules(parent, removed), child)), requirement
    )
    assert opened.allowed == (requirement,)
    assert opened.denied == ()


def test_an_ancestor_account_block_stays_blocked_until_a_continuing_edit():
    account = _account("child")
    requirement = PermissionRequirement(
        object=account, level=PermissionLevel.READ_WRITE
    )
    parent = _record("parent", None, (_none("ancestor-account", "parent", account),))
    child = _record("child", "parent", ())
    block = _block(
        parent.declarations.permissions.rules[0], "parent", "child", broader=True
    )
    with pytest.raises(ValueError):
        _replace(parent, _change(block, PermissionRuleLifetime.TASK), block)
    still = _decide(ContextLineage(nodes=(parent, child)), requirement)
    assert still.denied == (requirement,)
    removed = _replace(
        parent,
        _change(block, PermissionRuleLifetime.CONTINUING, PermissionLevel.READ_WRITE),
        block,
    )
    opened = _decide(
        ContextLineage(nodes=(_with_rules(parent, removed), child)), requirement
    )
    assert opened.allowed == (requirement,)
    assert opened.denied == ()


def test_a_local_account_block_requires_a_continuing_operator_edit():
    account = _account("owner")
    requirement = PermissionRequirement(object=account, level=PermissionLevel.READ)
    record = _record("owner", None, (_none("local-account", "owner", account),))
    block = _block(
        record.declarations.permissions.rules[0], "owner", "owner", broader=False
    )
    with pytest.raises(ValueError):
        _replace(record, _change(block, PermissionRuleLifetime.TASK), block)
    replaced = _replace(
        record, _change(block, PermissionRuleLifetime.CONTINUING), block
    )
    assert replaced[0].lifetime is PermissionRuleLifetime.CONTINUING
    assert replaced[0].goal_epoch is None
    current = _decide(
        ContextLineage(nodes=(_with_rules(record, replaced),)), requirement
    )
    later = _decide(
        ContextLineage(
            nodes=(
                _with_rules(record, replaced).model_copy(
                    update={"permission_goal_epoch": record.permission_goal_epoch + 1}
                ),
            )
        ),
        requirement,
    )
    assert current.allowed == (requirement,)
    assert current.denied == ()
    assert later.allowed == (requirement,)
    assert later.denied == ()
    assert later.missing == ()


def test_a_missing_account_keeps_precise_task_and_continuing_grants():
    account = _account("owner")
    requirement = PermissionRequirement(object=account, level=PermissionLevel.READ)
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        permissions=(
            PermissionRequest(requirements=(requirement,), reason="Use the mailbox"),
        ),
        goal_epoch=3,
    )
    task = domain_rules_for_approval(
        request,
        decision=ApprovalDecision.APPROVE,
        owner_context_id=ContextId("owner"),
        request_message_id=MessageId("approval-request"),
    )
    continuing = domain_rules_for_approval(
        request,
        decision=ApprovalDecision.ALWAYS,
        owner_context_id=ContextId("owner"),
        request_message_id=MessageId("approval-request"),
    )
    assert task[0].lifetime is PermissionRuleLifetime.TASK
    assert task[0].goal_epoch == 3
    assert continuing[0].lifetime is PermissionRuleLifetime.CONTINUING
    assert continuing[0].goal_epoch is None
    record = _record("owner", None, task, epoch=3)
    assert _decide(ContextLineage(nodes=(record,)), requirement).allowed == (
        requirement,
    )
    expired = record.model_copy(update={"permission_goal_epoch": 4})
    asked = _decide(ContextLineage(nodes=(expired,)), requirement)
    assert asked.missing == (requirement,)
    assert asked.allowed == ()

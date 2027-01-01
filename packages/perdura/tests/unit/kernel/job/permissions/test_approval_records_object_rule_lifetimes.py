"""Canonical approval answers authorize frozen objects for their exact lifetime."""

from itertools import count

import pytest
from helpers.context_store import CONTEXT
from helpers.row_approvals import ask_approval, resolve_approval
from helpers.row_commands import refuse
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    ApprovalRuleChange,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    AuthorizationBlock,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PluginBindingPermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.interaction_commands import RESOLVE_INTERACTION
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, MessageId

_FILE = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=InstanceId("local"),
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/release/reports",
        extent=FilesystemObjectExtent.DIRECTORY,
    ),
    level=PermissionLevel.READ,
)
_NETWORK = PermissionRequirement(
    object=NetworkEndpointPermissionObject(
        instance_id=InstanceId("local"),
        namespace=NetworkNamespace.HOST,
        host="api.example.com",
        port=443,
    ),
    level=PermissionLevel.READ_WRITE,
)
_PLUGIN = PermissionRequirement(
    object=PluginBindingPermissionObject(
        instance_id=InstanceId("local"),
        context_id=CONTEXT,
        package_name="supplier-mail",
    ),
    level=PermissionLevel.READ_WRITE,
)
_REQUIREMENTS = (_FILE, _NETWORK, _PLUGIN)
_folders = count()
_REQUEST = PermissionRequest(
    requirements=_REQUIREMENTS,
    reason="Read the report and contact its supplier",
)


def _child_of(parent: ContextRecord) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId("approval-child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        instructions="Continue supplier work",
    )


def _decide(lineage: ContextLineage, requirements=_REQUIREMENTS):
    return resolve_context_permissions(
        lineage, requirements, goal_epoch=lineage.nodes[-1].permission_goal_epoch
    )


async def test_task_approval_does_not_grant_file_network_or_plugin_authority(tmp_path):
    result = await resolve_approval(
        tmp_path / str(next(_folders)), ApprovalDecision.APPROVE, (_REQUEST,)
    )
    owner = result.record
    assert owner.declarations.permissions == result.before.declarations.permissions
    assert owner.revision == result.before.revision
    decision = _decide(ContextLineage(nodes=(owner,)))
    assert decision.allowed == (_FILE, _NETWORK)
    assert decision.missing == (_PLUGIN,)
    assert decision.asks[0].kind is EscalationKind.PLUGIN_CHANGE
    assert decision.denied == ()
    assert result.untouched == result.untouched_before
    later = _decide(ContextLineage(nodes=(owner,)))
    assert later.allowed == (_FILE, _NETWORK)
    child = _child_of(owner)
    assert _decide(ContextLineage(nodes=(owner, child))).allowed == (_FILE, _NETWORK)
    closed = _decide(
        ContextLineage(nodes=(owner,), network=False, approval=ApprovalPolicy.NEVER)
    )
    assert closed.allowed == (_FILE,)
    assert closed.denied == (_NETWORK, _PLUGIN)
    assert closed.asks == ()


async def test_continuing_approval_does_not_change_a_descendant_or_another_context(
    tmp_path,
):
    result = await resolve_approval(
        tmp_path / str(next(_folders)), ApprovalDecision.ALWAYS, (_REQUEST,)
    )
    owner = result.record
    child = _child_of(owner)
    descendant = _decide(ContextLineage(nodes=(owner, child)))
    unrelated = ContextRecord(
        context_id=ContextId("another-root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Other work",
    )
    other = _decide(ContextLineage(nodes=(unrelated,)))
    assert descendant.allowed == other.allowed == (_FILE, _NETWORK)
    assert descendant.missing == other.missing == (_PLUGIN,)
    assert child.declarations.permissions == PermissionConfiguration()
    assert owner.declarations.permissions.rules == ()


async def test_approval_cannot_authorize_a_different_target_or_increase_its_level(
    tmp_path,
):
    result = await resolve_approval(
        tmp_path / str(next(_folders)), ApprovalDecision.APPROVE, (_REQUEST,)
    )
    owner = result.record
    assert owner.declarations.permissions.rules == ()
    stronger_file = _FILE.model_copy(update={"level": PermissionLevel.READ_WRITE})
    other_network = _NETWORK.model_copy(
        update={
            "object": _NETWORK.object.model_copy(update={"host": "other.example.com"})
        }
    )
    opened = _decide(ContextLineage(nodes=(owner,)), (stronger_file, other_network))
    assert opened.allowed == (other_network,)
    assert opened.missing == (stronger_file,)
    assert opened.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    closed = ContextLineage(
        nodes=(owner,), network=False, approval=ApprovalPolicy.NEVER
    )
    refused = _decide(closed, (_NETWORK, other_network, stronger_file))
    assert refused.denied == (_NETWORK, other_network, stronger_file)
    assert refused.asks == ()
    granted = closed.model_copy(
        update={
            "always_allow": (
                AlwaysAllowEntry(
                    kind=EscalationKind.NETWORK, target="api.example.com:443"
                ),
            )
        }
    )
    exact = _decide(granted, (_NETWORK, other_network))
    assert exact.allowed == (_NETWORK,)
    assert exact.denied == (other_network,)


async def test_decline_records_its_answer_without_creating_a_rule(tmp_path):
    result = await resolve_approval(
        tmp_path / str(next(_folders)), ApprovalDecision.DENY, (_REQUEST,)
    )
    assert result.record == result.before
    (response,) = (
        message for message in result.messages if message.reply_to == "approval-request"
    )
    assert isinstance(response.content, InteractionResponseContent)
    assert isinstance(response.content.response, ApprovalResponse)
    assert response.content.response.decision is ApprovalDecision.DENY
    decision = _decide(ContextLineage(nodes=(result.record,)))
    assert decision.allowed == (_FILE, _NETWORK)
    assert decision.missing == (_PLUGIN,)
    assert decision.denied == ()
    assert decision.asks[0].kind is EscalationKind.PLUGIN_CHANGE


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
async def test_positive_answers_cannot_authorize_a_later_goal(tmp_path, decision):
    asked = await ask_approval(tmp_path, decision, (_REQUEST,))
    store = asked.store
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"permission_goal_epoch": tx.context.permission_goal_epoch + 1}
            )
        )
    )
    await refuse(
        store,
        INTERACTION_COMMANDS,
        RESOLVE_INTERACTION,
        asked.answer,
        error=ContextCommandRefused,
        match="expired task goal",
    )
    await store.log.close()


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
@pytest.mark.parametrize("ancestor", (False, True))
@pytest.mark.parametrize(
    "extent", (FilesystemObjectExtent.EXACT, FilesystemObjectExtent.DIRECTORY)
)
async def test_a_home_wide_approval_is_refused_for_each_lifetime(
    tmp_path, monkeypatch, decision, ancestor, extent
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    requested_path = tmp_path if ancestor else home
    permission = PermissionRequest(
        requirements=(
            PermissionRequirement(
                object=FilesystemPermissionObject(
                    instance_id=InstanceId("local"),
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=str(requested_path),
                    extent=extent,
                ),
                level=PermissionLevel.READ,
            ),
        ),
        reason="Read a directory",
    )
    result = await resolve_approval(
        tmp_path / str(next(_folders)), decision, (permission,)
    )
    assert (
        result.record.declarations.permissions == result.before.declarations.permissions
    )
    assert result.record.revision == result.before.revision
    selected = permission.requirements[0]
    protected = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(home / ".ssh" / "id_rsa"),
            extent=FilesystemObjectExtent.EXACT,
        ),
        level=PermissionLevel.READ,
    )
    record = result.record
    asked = resolve_context_permissions(
        ContextLineage(nodes=(record,)),
        (selected, protected),
        goal_epoch=record.permission_goal_epoch,
        home=home,
    )
    assert asked.allowed == (selected,)
    assert asked.missing == (protected,)
    assert asked.asks[0].kind is EscalationKind.READ_PROTECTED
    refused = resolve_context_permissions(
        ContextLineage(nodes=(record,), approval=ApprovalPolicy.NEVER),
        (selected, protected),
        goal_epoch=record.permission_goal_epoch,
        home=home,
    )
    assert refused.allowed == (selected,)
    assert refused.denied == (protected,)
    assert refused.asks == ()


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
async def test_an_explicit_documents_directory_can_still_be_approved(
    tmp_path, monkeypatch, decision
):
    home = tmp_path / "home"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(documents),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ,
    )
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        decision,
        (PermissionRequest(requirements=(requirement,), reason="Read documents"),),
    )
    assert (
        result.record.declarations.permissions == result.before.declarations.permissions
    )
    before = resolve_context_permissions(
        ContextLineage(nodes=(result.before,)),
        (requirement,),
        goal_epoch=result.before.permission_goal_epoch,
        home=home,
    )
    after = resolve_context_permissions(
        ContextLineage(nodes=(result.record,)),
        (requirement,),
        goal_epoch=result.record.permission_goal_epoch,
        home=home,
    )
    assert before.permits_effect
    assert after.permits_effect


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
async def test_a_task_path_spelled_like_host_home_is_not_a_host_home_approval(
    tmp_path, monkeypatch, decision
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.TASK,
            owner_context_id=CONTEXT,
            path=str(home),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ,
    )
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        decision,
        (PermissionRequest(requirements=(requirement,), reason="Read private files"),),
    )
    assert (
        result.record.declarations.permissions == result.before.declarations.permissions
    )
    before = resolve_context_permissions(
        ContextLineage(nodes=(result.before,)),
        (requirement,),
        goal_epoch=result.before.permission_goal_epoch,
        home=home,
    )
    after = resolve_context_permissions(
        ContextLineage(nodes=(result.record,)),
        (requirement,),
        goal_epoch=result.record.permission_goal_epoch,
        home=home,
    )
    assert before.permits_effect
    assert after.permits_effect


def _account(level: PermissionLevel = PermissionLevel.READ) -> PermissionRequirement:
    return PermissionRequirement(
        object=MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=IMProfileOwner.context(CONTEXT),
            platform="example",
            profile_name="main",
            account_identity="account-one",
            service_identity="https://example.test/send",
        ),
        level=level,
    )


def _account_request(*requirements: PermissionRequirement) -> PermissionRequest:
    return PermissionRequest(
        requirements=requirements or (_account(),),
        reason="Use the named account",
    )


def _revocation(
    requirement: PermissionRequirement, rule_id: str
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=requirement.object,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _shown_block(
    rule: ObjectPermissionRule, *, revision: int, broader: bool
) -> AuthorizationBlock:
    return AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=CONTEXT,
        writer_revision=revision,
        object=rule.object,
        level=rule.level,
        lifetime=rule.lifetime,
        goal_epoch=rule.goal_epoch,
        broader=broader,
        requesting_context_id=CONTEXT,
    )


def _rule_change(
    rule: ObjectPermissionRule,
    *,
    revision: int,
    level: PermissionLevel,
    lifetime: PermissionRuleLifetime,
    acknowledged_broader: bool = False,
) -> ApprovalRuleChange:
    return ApprovalRuleChange(
        rule_id=rule.id,
        writer_context_id=CONTEXT,
        expected_revision=revision,
        level=level,
        lifetime=lifetime,
        acknowledged_broader=acknowledged_broader,
    )


async def test_an_account_approval_stores_a_task_rule_on_the_requesting_context(
    tmp_path,
):
    account = _account()
    stronger = _account(PermissionLevel.READ_WRITE)
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.TASK,
        (_account_request(account, _FILE),),
    )
    rules = result.record.declarations.permissions.rules
    assert len(rules) == 1
    rule = rules[0]
    assert rule.object == account.object
    assert rule.level is PermissionLevel.READ
    assert rule.lifetime is PermissionRuleLifetime.TASK
    assert rule.owner_context_id == CONTEXT
    assert rule.goal_epoch == result.record.permission_goal_epoch
    assert rule.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    assert rule.approval_message_id == MessageId("approval-request")
    assert result.record.revision == result.before.revision + 1
    owner = result.record
    decision = _decide(ContextLineage(nodes=(owner,)), (account, stronger, _FILE))
    assert decision.allowed == (account, _FILE)
    assert decision.missing == (stronger,)
    assert decision.denied == ()
    assert decision.blocks == ()
    child = _child_of(owner)
    inherited = _decide(ContextLineage(nodes=(owner, child)), (account, _FILE))
    assert inherited.allowed == (_FILE,)
    assert inherited.missing == (account,)
    assert child.declarations.permissions.rules == ()
    later = owner.model_copy(
        update={"permission_goal_epoch": owner.permission_goal_epoch + 1}
    )
    expired = _decide(ContextLineage(nodes=(later,)), (account,))
    assert expired.missing == (account,)
    assert expired.allowed == ()


async def test_an_account_approved_once_leaves_no_rule(tmp_path):
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.APPROVE,
        (_account_request(_account()),),
    )
    assert result.record.declarations == result.before.declarations


async def test_an_always_account_approval_is_a_continuing_rule(tmp_path):
    account = _account()
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.ALWAYS,
        (_account_request(account),),
    )
    rule = result.record.declarations.permissions.rules[0]
    assert rule.lifetime is PermissionRuleLifetime.CONTINUING
    assert rule.goal_epoch is None
    assert rule.owner_context_id == CONTEXT
    assert rule.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    owner = result.record
    child = _child_of(owner)
    inherited = _decide(ContextLineage(nodes=(owner, child)), (account,))
    assert inherited.allowed == (account,)
    assert child.declarations.permissions.rules == ()
    unrelated = ContextRecord(
        context_id=ContextId("another-root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Other work",
    )
    other = _decide(ContextLineage(nodes=(unrelated,)), (account,))
    assert other.missing == (account,)
    assert other.allowed == ()


async def test_denying_an_account_stores_no_rule(tmp_path):
    account = _account()
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.DENY,
        (_account_request(account),),
    )
    assert result.record.declarations.permissions.rules == ()
    assert result.record.revision == result.before.revision
    decision = _decide(ContextLineage(nodes=(result.record,)), (account,))
    assert decision.missing == (account,)
    assert decision.denied == ()
    assert decision.blocks == ()


async def test_a_grant_cannot_override_an_explicit_revocation(tmp_path):
    account = _account()
    rule = _revocation(account, "account-none")
    seeded = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.DENY,
        (_account_request(account),),
        rules=(rule,),
    )
    revision = seeded.before.revision
    with pytest.raises(ContextCommandRefused):
        await resolve_approval(
            tmp_path / str(next(_folders)),
            ApprovalDecision.APPROVE,
            (_account_request(account),),
            blocks=(_shown_block(rule, revision=revision, broader=False),),
            rules=(rule,),
        )
    with pytest.raises(ContextCommandRefused):
        await resolve_approval(
            tmp_path / str(next(_folders)),
            ApprovalDecision.ALWAYS,
            (_account_request(account),),
            blocks=(_shown_block(rule, revision=revision, broader=False),),
            rule_changes=(
                _rule_change(
                    rule,
                    revision=revision + 1,
                    level=PermissionLevel.READ,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            ),
            rules=(rule,),
        )


async def test_an_explicit_revision_checked_change_replaces_the_revocation(tmp_path):
    account = _account()
    stronger = _account(PermissionLevel.READ_WRITE)
    rule = _revocation(account, "account-none")
    seeded = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.DENY,
        (_account_request(account),),
        rules=(rule,),
    )
    revision = seeded.before.revision
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.ALWAYS,
        (_account_request(account),),
        blocks=(_shown_block(rule, revision=revision, broader=False),),
        rule_changes=(
            _rule_change(
                rule,
                revision=revision,
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        ),
        rules=(rule,),
    )
    rules = result.record.declarations.permissions.rules
    assert len(rules) == 1
    replaced = rules[0]
    assert replaced.id == rule.id
    assert replaced.level is PermissionLevel.READ
    assert replaced.lifetime is PermissionRuleLifetime.CONTINUING
    assert replaced.provenance is PermissionRuleProvenance.OPERATOR_EDIT
    assert replaced.approval_message_id is None
    assert replaced.owner_context_id == CONTEXT
    decision = _decide(ContextLineage(nodes=(result.record,)), (account, stronger))
    assert decision.allowed == (account,)
    assert decision.missing == (stronger,)
    assert decision.denied == ()
    child = _child_of(result.record)
    inherited = _decide(ContextLineage(nodes=(result.record, child)), (account,))
    assert inherited.allowed == (account,)


async def test_replacing_a_blanket_denial_does_not_authorize_every_account(tmp_path):
    account = _account()
    blanket = ObjectPermissionRule(
        id="everything-none",
        object=AllPermissionObjects(instance_id=InstanceId("local")),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    seeded = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.DENY,
        (_account_request(account),),
        rules=(blanket,),
    )
    revision = seeded.before.revision
    block = _shown_block(blanket, revision=revision, broader=True)
    with pytest.raises(ContextCommandRefused):
        await resolve_approval(
            tmp_path / str(next(_folders)),
            ApprovalDecision.ALWAYS,
            (_account_request(account),),
            blocks=(block,),
            rule_changes=(
                _rule_change(
                    blanket,
                    revision=revision,
                    level=PermissionLevel.READ_WRITE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            ),
            rules=(blanket,),
        )
    result = await resolve_approval(
        tmp_path / str(next(_folders)),
        ApprovalDecision.ALWAYS,
        (_account_request(account),),
        blocks=(block,),
        rule_changes=(
            _rule_change(
                blanket,
                revision=revision,
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                acknowledged_broader=True,
            ),
        ),
        rules=(blanket,),
    )
    stored = result.record.declarations.permissions.rules
    exact = next(rule for rule in stored if rule.object == account.object)
    blanket_after = next(rule for rule in stored if rule.id == "everything-none")
    assert exact.lifetime is PermissionRuleLifetime.CONTINUING
    assert exact.level is PermissionLevel.READ
    assert exact.owner_context_id == CONTEXT
    assert exact.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    assert blanket_after.level is PermissionLevel.READ_WRITE
    assert blanket_after.provenance is PermissionRuleProvenance.OPERATOR_EDIT
    owner = result.record
    assert _decide(ContextLineage(nodes=(owner,)), (account,)).allowed == (account,)
    child = _child_of(owner)
    inherited = _decide(ContextLineage(nodes=(owner, child)), (account,))
    assert inherited.missing == ()
    assert inherited.allowed == (account,)
    other = account.model_copy(
        update={
            "object": account.object.model_copy(
                update={
                    "profile_name": "unapproved",
                    "account_identity": "unapproved@example.test",
                }
            )
        }
    )
    excluded = _decide(ContextLineage(nodes=(owner, child)), (other,))
    assert excluded.missing == (other,)
    assert excluded.allowed == ()

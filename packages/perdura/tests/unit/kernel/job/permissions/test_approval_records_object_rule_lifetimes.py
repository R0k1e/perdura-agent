"""Canonical approval answers authorize frozen objects for their exact lifetime."""

import pytest
from helpers.context_definitions import context_commands
from helpers.native_approval_contracts import resolve_native_approval
from helpers.native_work import CONTEXT_ID
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    ApprovalRuleChange,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    AuthorizationBlock,
    FilesystemObjectExtent,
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
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, MessageId, OccurredAt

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
        context_id=CONTEXT_ID,
        package_name="supplier-mail",
    ),
    level=PermissionLevel.READ_WRITE,
)
_REQUIREMENTS = (_FILE, _NETWORK, _PLUGIN)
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


def test_task_approval_does_not_grant_file_network_or_plugin_authority():
    result = resolve_native_approval(ApprovalDecision.APPROVE, (_REQUEST,))
    owner = result.after.record
    assert (
        owner.declarations.permissions == result.before.record.declarations.permissions
    )
    assert owner.revision == result.before.record.revision
    decision = _decide(ContextLineage(nodes=(owner,)))
    assert decision.allowed == (_FILE, _NETWORK)
    assert decision.missing == (_PLUGIN,)
    assert decision.asks[0].kind is EscalationKind.PLUGIN_CHANGE
    assert decision.denied == ()
    assert result.after.code_runs == result.before.code_runs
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


def test_continuing_approval_does_not_change_a_descendant_or_another_context():
    result = resolve_native_approval(ApprovalDecision.ALWAYS, (_REQUEST,))
    owner = result.after.record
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


def test_approval_cannot_authorize_a_different_target_or_increase_its_level():
    result = resolve_native_approval(ApprovalDecision.APPROVE, (_REQUEST,))
    owner = result.after.record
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


def test_decline_records_its_answer_without_creating_a_rule():
    result = resolve_native_approval(ApprovalDecision.DENY, (_REQUEST,))
    assert result.after.record == result.before.record
    response = interaction_response_for(
        result.after.communication, MessageId("approval-request")
    )
    assert response is not None
    assert isinstance(response.content, InteractionResponseContent)
    assert isinstance(response.content.response, ApprovalResponse)
    assert response.content.response.decision is ApprovalDecision.DENY
    decision = _decide(ContextLineage(nodes=(result.after.record,)))
    assert decision.allowed == (_FILE, _NETWORK)
    assert decision.missing == (_PLUGIN,)
    assert decision.denied == ()
    assert decision.asks[0].kind is EscalationKind.PLUGIN_CHANGE


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
def test_positive_answers_cannot_authorize_a_later_goal(decision):
    requested = resolve_native_approval(ApprovalDecision.DENY, (_REQUEST,)).before
    advanced = requested.model_copy(
        update={
            "record": requested.record.model_copy(
                update={
                    "permission_goal_epoch": requested.record.permission_goal_epoch + 1
                }
            )
        }
    )
    answer = ResolveInteraction(
        context_id=CONTEXT_ID,
        run_id=None,
        channel_id=operator_channel_id(CONTEXT_ID),
        sender_endpoint_id=dashboard_endpoint_id(CONTEXT_ID),
        request_message_id=MessageId("approval-request"),
        response_message_id=MessageId("late-response"),
        response=ApprovalResponse(intent=InteractionIntent.APPROVAL, decision=decision),
        policy_message_ids=(MessageId("late-policy"),),
        secret_bindings=(),
        occurred_at=OccurredAt(10),
    )
    definition = next(
        definition
        for definition in context_commands()
        if definition.name == RESOLVE_INTERACTION
    )
    with pytest.raises(ContextCommandRefused):
        definition.decision(answer, advanced)


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
@pytest.mark.parametrize("ancestor", (False, True))
@pytest.mark.parametrize(
    "extent", (FilesystemObjectExtent.EXACT, FilesystemObjectExtent.DIRECTORY)
)
def test_a_home_wide_approval_is_refused_for_each_lifetime(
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
    result = resolve_native_approval(decision, (permission,))
    assert (
        result.after.record.declarations.permissions
        == result.before.record.declarations.permissions
    )
    assert result.after.record.revision == result.before.record.revision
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
    record = result.after.record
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
def test_an_explicit_documents_directory_can_still_be_approved(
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
    result = resolve_native_approval(
        decision,
        (PermissionRequest(requirements=(requirement,), reason="Read documents"),),
    )
    assert (
        result.after.record.declarations.permissions
        == result.before.record.declarations.permissions
    )
    before = resolve_context_permissions(
        ContextLineage(nodes=(result.before.record,)),
        (requirement,),
        goal_epoch=result.before.record.permission_goal_epoch,
        home=home,
    )
    after = resolve_context_permissions(
        ContextLineage(nodes=(result.after.record,)),
        (requirement,),
        goal_epoch=result.after.record.permission_goal_epoch,
        home=home,
    )
    assert before.permits_effect
    assert after.permits_effect


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
def test_a_task_path_spelled_like_host_home_is_not_a_host_home_approval(
    tmp_path, monkeypatch, decision
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.TASK,
            owner_context_id=CONTEXT_ID,
            path=str(home),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ,
    )
    result = resolve_native_approval(
        decision,
        (PermissionRequest(requirements=(requirement,), reason="Read private files"),),
    )
    assert (
        result.after.record.declarations.permissions
        == result.before.record.declarations.permissions
    )
    before = resolve_context_permissions(
        ContextLineage(nodes=(result.before.record,)),
        (requirement,),
        goal_epoch=result.before.record.permission_goal_epoch,
        home=home,
    )
    after = resolve_context_permissions(
        ContextLineage(nodes=(result.after.record,)),
        (requirement,),
        goal_epoch=result.after.record.permission_goal_epoch,
        home=home,
    )
    assert before.permits_effect
    assert after.permits_effect


def _account(level: PermissionLevel = PermissionLevel.READ) -> PermissionRequirement:
    return PermissionRequirement(
        object=MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=IMProfileOwner.context(CONTEXT_ID),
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
        owner_context_id=CONTEXT_ID,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _shown_block(
    rule: ObjectPermissionRule, *, revision: int, broader: bool
) -> AuthorizationBlock:
    return AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=CONTEXT_ID,
        writer_revision=revision,
        object=rule.object,
        level=rule.level,
        lifetime=rule.lifetime,
        goal_epoch=rule.goal_epoch,
        broader=broader,
        requesting_context_id=CONTEXT_ID,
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
        writer_context_id=CONTEXT_ID,
        expected_revision=revision,
        level=level,
        lifetime=lifetime,
        acknowledged_broader=acknowledged_broader,
    )


def test_an_account_approval_stores_a_task_rule_on_the_requesting_context():
    account = _account()
    stronger = _account(PermissionLevel.READ_WRITE)
    result = resolve_native_approval(
        ApprovalDecision.TASK, (_account_request(account, _FILE),)
    )
    rules = result.after.record.declarations.permissions.rules
    assert len(rules) == 1
    rule = rules[0]
    assert rule.object == account.object
    assert rule.level is PermissionLevel.READ
    assert rule.lifetime is PermissionRuleLifetime.TASK
    assert rule.owner_context_id == CONTEXT_ID
    assert rule.goal_epoch == result.after.record.permission_goal_epoch
    assert rule.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    assert rule.approval_message_id == MessageId("approval-request")
    assert result.after.record.revision == result.before.record.revision + 1
    owner = result.after.record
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


def test_an_account_approved_once_leaves_no_rule():
    result = resolve_native_approval(
        ApprovalDecision.APPROVE, (_account_request(_account()),)
    )
    assert result.after.record.declarations == result.before.record.declarations


def test_an_always_account_approval_is_a_continuing_rule():
    account = _account()
    result = resolve_native_approval(
        ApprovalDecision.ALWAYS, (_account_request(account),)
    )
    rule = result.after.record.declarations.permissions.rules[0]
    assert rule.lifetime is PermissionRuleLifetime.CONTINUING
    assert rule.goal_epoch is None
    assert rule.owner_context_id == CONTEXT_ID
    assert rule.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    owner = result.after.record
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


def test_denying_an_account_stores_no_rule():
    account = _account()
    result = resolve_native_approval(
        ApprovalDecision.DENY, (_account_request(account),)
    )
    assert result.after.record.declarations.permissions.rules == ()
    assert result.after.record.revision == result.before.record.revision
    decision = _decide(ContextLineage(nodes=(result.after.record,)), (account,))
    assert decision.missing == (account,)
    assert decision.denied == ()
    assert decision.blocks == ()


def test_a_grant_cannot_override_an_explicit_revocation():
    account = _account()
    rule = _revocation(account, "account-none")
    seeded = resolve_native_approval(
        ApprovalDecision.DENY, (_account_request(account),), rules=(rule,)
    )
    revision = seeded.before.record.revision
    with pytest.raises(ContextCommandRefused):
        resolve_native_approval(
            ApprovalDecision.APPROVE,
            (_account_request(account),),
            blocks=(_shown_block(rule, revision=revision, broader=False),),
            rules=(rule,),
        )
    with pytest.raises(ContextCommandRefused):
        resolve_native_approval(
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


def test_an_explicit_revision_checked_change_replaces_the_revocation():
    account = _account()
    stronger = _account(PermissionLevel.READ_WRITE)
    rule = _revocation(account, "account-none")
    seeded = resolve_native_approval(
        ApprovalDecision.DENY, (_account_request(account),), rules=(rule,)
    )
    revision = seeded.before.record.revision
    result = resolve_native_approval(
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
    rules = result.after.record.declarations.permissions.rules
    assert len(rules) == 1
    replaced = rules[0]
    assert replaced.id == rule.id
    assert replaced.level is PermissionLevel.READ
    assert replaced.lifetime is PermissionRuleLifetime.CONTINUING
    assert replaced.provenance is PermissionRuleProvenance.OPERATOR_EDIT
    assert replaced.approval_message_id is None
    assert replaced.owner_context_id == CONTEXT_ID
    decision = _decide(
        ContextLineage(nodes=(result.after.record,)), (account, stronger)
    )
    assert decision.allowed == (account,)
    assert decision.missing == (stronger,)
    assert decision.denied == ()
    child = _child_of(result.after.record)
    inherited = _decide(ContextLineage(nodes=(result.after.record, child)), (account,))
    assert inherited.allowed == (account,)


def test_replacing_a_blanket_denial_does_not_authorize_every_account():
    account = _account()
    blanket = ObjectPermissionRule(
        id="everything-none",
        object=AllPermissionObjects(instance_id=InstanceId("local")),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT_ID,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    seeded = resolve_native_approval(
        ApprovalDecision.DENY, (_account_request(account),), rules=(blanket,)
    )
    revision = seeded.before.record.revision
    block = _shown_block(blanket, revision=revision, broader=True)
    with pytest.raises(ContextCommandRefused):
        resolve_native_approval(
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
    result = resolve_native_approval(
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
    stored = result.after.record.declarations.permissions.rules
    exact = next(rule for rule in stored if rule.object == account.object)
    blanket_after = next(rule for rule in stored if rule.id == "everything-none")
    assert exact.lifetime is PermissionRuleLifetime.CONTINUING
    assert exact.level is PermissionLevel.READ
    assert exact.owner_context_id == CONTEXT_ID
    assert exact.provenance is PermissionRuleProvenance.APPROVED_REQUEST
    assert blanket_after.level is PermissionLevel.READ_WRITE
    assert blanket_after.provenance is PermissionRuleProvenance.OPERATOR_EDIT
    owner = result.after.record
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

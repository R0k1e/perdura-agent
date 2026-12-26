"""Sandbox leavings and account ownership over one lineage."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, EscalationKind
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    MessagingCredentialAdmissionOrigin,
    MessagingCredentialFieldBinding,
    VerifiedMessagingCredentialRevision,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    WebhookEndpointPermissionObject,
)
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.authorization import STALE_SETUP_REFUSAL
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    FinalizeContextClose,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import context_record
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    PluginContentDigest,
    PluginName,
    SecretBindingId,
    SecretName,
    SecretRevision,
)

_INSTANCE = InstanceId("instance")
_HOME = Path("/Users/someone")
_ACCOUNT = MessagingAccountPermissionObject(
    instance_id=_INSTANCE,
    owner=IMProfileOwner.context(ContextId("child")),
    platform="example",
    profile_name="main",
    account_identity="acct",
    service_identity="https://example.test",
)
_READ = PermissionRequirement(object=_ACCOUNT, level=PermissionLevel.READ)
_WRITE = PermissionRequirement(object=_ACCOUNT, level=PermissionLevel.READ_WRITE)
_FILE = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=_INSTANCE,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/home/person/note.txt",
    ),
    level=PermissionLevel.READ,
)


def _rule(
    owner: str,
    level: PermissionLevel,
    *,
    lifetime: PermissionRuleLifetime = PermissionRuleLifetime.CONTINUING,
    epoch: int | None = None,
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"{owner}-{level.value}-{lifetime.value}",
        object=_ACCOUNT,
        level=level,
        lifetime=lifetime,
        owner_context_id=ContextId(owner),
        goal_epoch=epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _lineage(*rules: ObjectPermissionRule) -> ContextLineage:
    records = []
    for name, parent in (("root", None), ("child", ContextId("root"))):
        records.append(
            ContextRecord(
                context_id=ContextId(name),
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                title=name,
                instructions="",
                permission_goal_epoch=3,
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(
                        rules=tuple(
                            rule for rule in rules if rule.owner_context_id == name
                        )
                    )
                ),
            )
        )
    return ContextLineage(nodes=tuple(records))


def _decide(lineage: ContextLineage, requirements: tuple[PermissionRequirement, ...]):
    return resolve_context_permissions(lineage, requirements, goal_epoch=99, home=_HOME)


@pytest.mark.parametrize("level", (PermissionLevel.READ, PermissionLevel.NONE))
def test_only_a_none_rule_decides_for_the_webhook_it_names(
    level: PermissionLevel,
) -> None:
    instance = WebhookEndpointPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.instance(),
        endpoint_identity="same-endpoint",
    )
    context = instance.model_copy(
        update={"owner": IMProfileOwner.context(ContextId("child"))}
    )
    sibling = instance.model_copy(
        update={"owner": IMProfileOwner.context(ContextId("sibling"))}
    )
    requirements = tuple(
        PermissionRequirement(object=target, level=PermissionLevel.READ)
        for target in (instance, context, sibling)
    )
    rule = ObjectPermissionRule(
        id="actual-webhook-owner",
        object=context,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=ContextId("child"),
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    decision = _decide(_lineage(rule), requirements)
    refused = (requirements[1],) if level is PermissionLevel.NONE else ()
    assert decision.denied == refused
    assert decision.allowed == tuple(
        item for item in requirements if item not in refused
    )
    assert decision.missing == decision.asks == ()


@pytest.mark.parametrize("prohibition_owner", ("root", "child"))
def test_explicit_none_denies_an_owned_account_without_asking(
    prohibition_owner: str,
) -> None:
    decision = _decide(
        _lineage(
            _rule("root", PermissionLevel.READ_WRITE),
            _rule(prohibition_owner, PermissionLevel.NONE),
        ),
        (_READ, _WRITE),
    )
    owned = resolve_context_permissions(
        _lineage(
            _rule("root", PermissionLevel.READ_WRITE),
            _rule(prohibition_owner, PermissionLevel.NONE),
        ),
        (_READ, _WRITE),
        goal_epoch=99,
        ownership=(_WRITE,),
        home=_HOME,
    )
    assert decision.denied == owned.denied == (_READ, _WRITE)
    assert decision.allowed == owned.allowed == ()
    assert decision.missing == owned.missing == decision.asks == ()


def test_a_narrower_child_rule_does_not_reduce_a_covering_parent_grant() -> None:
    covered = _decide(
        _lineage(
            _rule("root", PermissionLevel.READ_WRITE),
            _rule("child", PermissionLevel.READ),
        ),
        (_WRITE,),
    )
    assert covered.allowed == (_WRITE,)
    assert covered.missing == covered.denied == ()
    narrow = _decide(_lineage(_rule("child", PermissionLevel.READ)), (_WRITE,))
    assert narrow.missing == (_WRITE,)
    assert narrow.denied == narrow.asks == ()
    absent = _decide(_lineage(), (_WRITE,))
    assert absent.missing == (_WRITE,)
    assert absent.denied == ()
    present = resolve_context_permissions(
        _lineage(), (_WRITE,), goal_epoch=99, ownership=(_WRITE,), home=_HOME
    )
    assert present.allowed == (_WRITE,)
    assert present.denied == present.missing == ()


@pytest.mark.parametrize(
    ("owner", "rule_epoch", "leaf_epoch", "allowed"),
    (("root", 3, 3, False), ("child", 2, 3, False), ("child", 3, 3, True)),
)
def test_task_authority_follows_the_leaf_epoch_not_the_call_argument(
    owner: str,
    rule_epoch: int,
    leaf_epoch: int,
    allowed: bool,
) -> None:
    lineage = _lineage(
        _rule(
            owner,
            PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.TASK,
            epoch=rule_epoch,
        )
    )
    if leaf_epoch != 3:
        lineage = ContextLineage(
            nodes=(
                lineage.nodes[0],
                lineage.nodes[1].model_copy(
                    update={"permission_goal_epoch": leaf_epoch}
                ),
            )
        )
    decision = _decide(lineage, (_WRITE,))
    assert decision.asks == ()
    if allowed:
        assert decision.allowed == (_WRITE,)
        assert decision.missing == decision.denied == ()
        return
    # A task grant for another goal is absent. Absence asks; it is not a revocation.
    assert decision.missing == (_WRITE,)
    assert decision.allowed == decision.denied == ()


@pytest.mark.anyio
async def test_goal_expiry_drops_task_rules_and_leaves_a_non_protected_read(
    tmp_path: Path,
) -> None:
    lineage = _lineage(
        _rule(
            "child",
            PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.TASK,
            epoch=3,
        ),
        _rule("child", PermissionLevel.READ),
    )
    child = lineage.nodes[-1]
    assert _decide(lineage, (_WRITE, _FILE)).allowed == (_WRITE, _FILE)
    context = await open_lived_context(tmp_path / "context.db")
    held = tuple(
        rule.model_copy(update={"owner_context_id": CONTEXT})
        for rule in child.declarations.permissions.rules
    )
    await context.store.step(lambda tx: tx.put(*held))
    await context.asked_to_close()
    await context.happens(
        FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
    )
    closed = await context.read(context_record)
    await context.close()
    kept = {rule.id for rule in closed.declarations.permissions.rules}
    current = ContextLineage(
        nodes=(
            *lineage.nodes[:-1],
            child.model_copy(
                update={
                    "permission_goal_epoch": child.permission_goal_epoch
                    + closed.permission_goal_epoch,
                    "declarations": ContextDeclarations(
                        permissions=PermissionConfiguration(
                            rules=tuple(
                                rule
                                for rule in child.declarations.permissions.rules
                                if rule.id in kept
                            )
                        )
                    ),
                }
            ),
        )
    )
    decision = _decide(current, (_READ, _WRITE, _FILE))
    assert decision.allowed == (_READ, _FILE)
    # The continuing read does not cover a write, and the expired task grant
    # is gone. The write is missing, not an explicit revocation.
    assert decision.missing == (_WRITE,)
    assert decision.denied == decision.asks == ()
    # The close and its end each advance the revision, so an earlier edit is stale.
    assert closed.permission_goal_epoch == 1
    assert closed.revision == 2
    assert all(
        rule.lifetime is PermissionRuleLifetime.CONTINUING
        for rule in closed.declarations.permissions.rules
    )


@pytest.mark.parametrize("level", (PermissionLevel.NONE, PermissionLevel.READ_WRITE))
def test_a_directory_rule_does_not_decide_a_file_or_cross_namespace(
    level: PermissionLevel,
) -> None:
    host = FilesystemPermissionObject(
        instance_id=_INSTANCE,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/home/person",
        extent=FilesystemObjectExtent.DIRECTORY,
    )
    task = host.model_copy(
        update={
            "namespace": FilesystemNamespace.TASK,
            "owner_context_id": ContextId("child"),
        }
    )
    targets = tuple(
        PermissionRequirement(
            object=source.model_copy(
                update={
                    "path": "/home/person/note.txt",
                    "extent": FilesystemObjectExtent.EXACT,
                }
            ),
            level=PermissionLevel.READ,
        )
        for source in (
            host,
            task,
            task.model_copy(update={"owner_context_id": ContextId("sibling")}),
        )
    )
    write = targets[0].model_copy(update={"level": PermissionLevel.READ_WRITE})
    protected = PermissionRequirement(
        object=task.model_copy(
            update={
                "path": str(_HOME / ".ssh" / "id_rsa"),
                "extent": FilesystemObjectExtent.EXACT,
            }
        ),
        level=PermissionLevel.READ,
    )
    rule = ObjectPermissionRule(
        id="actual-filesystem",
        object=task,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=ContextId("child"),
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    lineage = _lineage(rule)
    decision = _decide(lineage, (*targets, write, protected))
    assert decision.allowed == targets
    assert decision.missing == (write, protected)
    assert decision.denied == ()
    assert {item.kind for item in decision.asks} == {
        EscalationKind.WRITE_OUTSIDE,
        EscalationKind.READ_PROTECTED,
    }
    refused = _decide(
        lineage.model_copy(update={"approval": ApprovalPolicy.NEVER}),
        (write, protected, targets[1]),
    )
    assert refused.allowed == (targets[1],)
    assert refused.denied == (write, protected)
    assert refused.asks == ()
    opened = _decide(
        lineage.model_copy(
            update={
                "sandbox": SandboxMode.FULL_ACCESS,
                "approval": ApprovalPolicy.NEVER,
            }
        ),
        (write, protected),
    )
    assert opened.allowed == (write, protected)


_SECRET = SecretName("setup-token")
_REVISION = SecretRevision("rev-1")
_DIGEST = PluginContentDigest("a" * 64)


def _proof_account(**updates: object) -> MessagingAccountPermissionObject:
    account = MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.context(ContextId("child")),
        platform="example",
        profile_name="main",
        account_identity="acct",
        service_identity="https://example.test",
    )
    return account.model_copy(update=updates) if updates else account


def _profile(
    account: MessagingAccountPermissionObject,
    *,
    enabled: bool = True,
    principal: str = "person-1",
) -> IMPluginProfileConfig:
    return IMPluginProfileConfig(
        enabled=enabled,
        name=account.profile_name,
        secret_refs={"token": OpaqueSecretRef(name=str(_SECRET))},
        setup_principal=principal,
        account_identity=IMAccountPermissionIdentity(
            principal=account.account_identity,
            service=account.service_identity,
        ),
    )


def _admission(
    account: MessagingAccountPermissionObject,
    *,
    origin: MessagingCredentialAdmissionOrigin = (
        MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
    ),
    revision: SecretRevision = _REVISION,
) -> MessagingCredentialAdmission:
    binding = SecretBindingMetadata(
        name=_SECRET,
        owner=account.owner,
        binding_identity=SecretBindingId("setup-binding"),
    )
    authenticated = (
        ("token",)
        if origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
        else ()
    )
    verified = (
        (VerifiedMessagingCredentialRevision(field_name="token", revision=revision),)
        if origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
        else None
    )
    return MessagingCredentialAdmission(
        account=account,
        origin=origin,
        credentials=(
            MessagingCredentialFieldBinding(field_name="token", binding=binding),
        ),
        authenticated_credential_fields=authenticated,
        verified_revisions=verified,
    )


def _proof_lineage(
    account: MessagingAccountPermissionObject,
    *,
    profile: IMPluginProfileConfig | None,
    admission: MessagingCredentialAdmission | None,
    current_revision: SecretRevision = _REVISION,
    on_parent: bool = False,
    rules: tuple[ObjectPermissionRule, ...] = (),
) -> ContextLineage:
    configuration = ContextPluginConfiguration(
        name=PluginName(account.platform),
        config=ValidatedPluginConfig(
            content_digest=_DIGEST,
            values=IMPluginConfig(
                profiles=() if profile is None else (profile,)
            ).model_dump(mode="json"),
        ),
        credential_admissions=() if admission is None else (admission,),
        configuration_message_id=MessageId("setup-config"),
    )
    binding = InstanceSecretBinding(
        name=_SECRET,
        binding_identity=SecretBindingId("setup-binding"),
        revision=current_revision,
    )
    records = []
    for name, parent in (("root", None), ("child", ContextId("root"))):
        holds_proof = (name == "root") if on_parent else (name == "child")
        records.append(
            ContextRecord(
                context_id=ContextId(name),
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                title=name,
                instructions="",
                permission_goal_epoch=3,
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(
                        rules=tuple(
                            rule for rule in rules if rule.owner_context_id == name
                        )
                    ),
                    plugin_configurations=(configuration,) if holds_proof else (),
                    secret_bindings=(binding,) if holds_proof else (),
                ),
            )
        )
    return ContextLineage(nodes=tuple(records))


def test_current_authenticated_setup_owns_the_exact_account_and_conversation() -> None:
    account = _proof_account()
    read = PermissionRequirement(object=account, level=PermissionLevel.READ)
    write = PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE)
    conversation = PermissionRequirement(
        object=MessagingCounterpartPermissionObject(
            instance_id=_INSTANCE,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="person-1",
        ),
        level=PermissionLevel.READ,
    )
    decision = _decide(
        _proof_lineage(
            account, profile=_profile(account), admission=_admission(account)
        ),
        (read, write, conversation),
    )
    assert decision.allowed == (read, write, conversation)
    assert decision.missing == decision.denied == ()
    assert decision.structural is False


def test_stale_or_unrelated_setup_proof_never_owns_the_account() -> None:
    account = _proof_account()
    requirement = PermissionRequirement(object=account, level=PermissionLevel.READ)
    stale_lineages = (
        _proof_lineage(
            account,
            profile=_profile(account),
            admission=_admission(account),
            current_revision=SecretRevision("rev-2"),
        ),
        _proof_lineage(
            account,
            profile=_profile(account, enabled=False),
            admission=_admission(account),
        ),
        _proof_lineage(account, profile=None, admission=_admission(account)),
    )
    for lineage in stale_lineages:
        decision = _decide(lineage, (requirement,))
        assert decision.denied == (requirement,)
        assert decision.structural is True
        assert decision.missing == decision.allowed == ()
        assert decision.refusal == STALE_SETUP_REFUSAL

    unrelated = (
        (
            _proof_lineage(
                account,
                profile=_profile(account),
                admission=_admission(
                    account,
                    origin=MessagingCredentialAdmissionOrigin.OPERATOR_WRITER,
                ),
            ),
            requirement,
        ),
        (
            _proof_lineage(
                account,
                profile=_profile(account),
                admission=_admission(account),
                on_parent=True,
            ),
            requirement,
        ),
        (
            _proof_lineage(
                _proof_account(owner=IMProfileOwner.instance()),
                profile=_profile(_proof_account(owner=IMProfileOwner.instance())),
                admission=_admission(_proof_account(owner=IMProfileOwner.instance())),
            ),
            PermissionRequirement(
                object=_proof_account(owner=IMProfileOwner.instance()),
                level=PermissionLevel.READ,
            ),
        ),
        (
            _proof_lineage(
                _proof_account(platform="email"),
                profile=_profile(_proof_account(platform="email")),
                admission=_admission(_proof_account(platform="email")),
            ),
            PermissionRequirement(
                object=_proof_account(platform="email"),
                level=PermissionLevel.READ,
            ),
        ),
    )
    for lineage, item in unrelated:
        decision = _decide(lineage, (item,))
        assert decision.allowed == ()
        assert decision.missing == (item,)
        assert decision.denied == ()
        assert decision.structural is False


def test_a_wrong_counterpart_is_not_owned_and_none_still_wins() -> None:
    account = _proof_account()
    read = PermissionRequirement(object=account, level=PermissionLevel.READ)
    other = PermissionRequirement(
        object=MessagingCounterpartPermissionObject(
            instance_id=_INSTANCE,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="someone-else",
        ),
        level=PermissionLevel.READ,
    )
    lineage = _proof_lineage(
        account, profile=_profile(account), admission=_admission(account)
    )
    decision = _decide(lineage, (read, other))
    assert decision.allowed == (read,)
    assert decision.missing == (other,)
    assert decision.denied == ()

    blocked = _decide(
        _proof_lineage(
            account,
            profile=_profile(account),
            admission=_admission(account),
            rules=(_rule("child", PermissionLevel.NONE),),
        ),
        (read,),
    )
    assert blocked.allowed == blocked.missing == ()
    assert blocked.denied == (read,)
    assert blocked.structural is False
    assert blocked.blocks

"""Current file policy follows the sandbox, not stored route rules."""

from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId

_INSTANCE = InstanceId("fixture-instance")
_OWNER = ContextId("workspace")
_HOME = Path("/Users/someone")
_AGENT = Path("/Users/someone/agentdir")
_WORKSPACE = Path("/Users/someone/work")
_OUTSIDE = "/srv/perdura-outside/notes.txt"
_SSH = _HOME / ".ssh"
_SSH_KEY = _SSH / "id_rsa"
_PRIVATE = Path("/Users/someone/instance/_instance")


def _file(
    path: str | Path,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    *,
    namespace: FilesystemNamespace = FilesystemNamespace.HOST,
    owner: ContextId | None = None,
    instance: InstanceId = _INSTANCE,
) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=instance,
        namespace=namespace,
        owner_context_id=owner,
        path=str(path),
        extent=extent,
    )


def _requirement(
    path: str | Path,
    level: PermissionLevel = PermissionLevel.READ,
    *,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    namespace: FilesystemNamespace = FilesystemNamespace.HOST,
    owner: ContextId | None = None,
    instance: InstanceId = _INSTANCE,
) -> PermissionRequirement:
    return PermissionRequirement(
        object=_file(path, extent, namespace=namespace, owner=owner, instance=instance),
        level=level,
    )


def _rule(
    target: FilesystemPermissionObject, level: PermissionLevel, rule_id: str
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_OWNER,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _policy(
    *rules: ObjectPermissionRule,
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    always_allow: tuple[AlwaysAllowEntry, ...] = (),
    home: Path | None = _HOME,
    agent_root: Path | None = _AGENT,
    workspace_root: Path | None = _WORKSPACE,
    private: str | None = str(_PRIVATE),
) -> CurrentFilePolicy:
    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Workspace",
        instructions="",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=rules)
        ),
    )
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=_OWNER,
        goal_epoch=record.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(record,),
            sandbox=sandbox,
            approval=approval,
            always_allow=always_allow,
            instance_private_root=private,
        ),
        home=home,
        agent_root=agent_root,
        workspace_root=workspace_root,
    )


def test_a_stored_none_on_an_alias_does_not_deny_a_non_protected_read() -> None:
    target, alias = _file("/data/actual"), _file("/data/link")
    requirement = _requirement("/data/actual")
    prohibition = _rule(alias, PermissionLevel.NONE, "route-none")
    decision = _policy(
        _rule(target, PermissionLevel.READ, "target-allow"), prohibition
    ).resolve(
        (requirement,),
        ownership=(requirement,),
        refusal_aliases=((requirement, (alias,)),),
    )
    assert decision.allowed == (requirement,)
    assert decision.missing == decision.denied == decision.asks == ()
    assert decision.origins == ()
    assert decision.permits_effect


def test_a_positive_alias_rule_does_not_grant_a_protected_read() -> None:
    alias = _file(_SSH_KEY)
    requirement = _requirement(_SSH_KEY)
    decision = _policy(_rule(alias, PermissionLevel.READ_WRITE, "alias-allow")).resolve(
        (requirement,),
        refusal_aliases=((requirement, (alias,)),),
    )
    assert decision.missing == (requirement,)
    assert decision.denied == ()
    assert decision.asks[0].kind is EscalationKind.READ_PROTECTED
    assert decision.asks[0].target == str(_SSH_KEY)
    assert not decision.permits_effect


@pytest.mark.parametrize("approval", (ApprovalPolicy.ON_REQUEST, ApprovalPolicy.NEVER))
def test_a_protected_read_follows_the_approval_policy(approval: ApprovalPolicy) -> None:
    requirement = _requirement(_SSH_KEY)
    ordinary = _requirement(_HOME / "Documents" / "notes.txt")
    decision = _policy(approval=approval).resolve((requirement, ordinary))
    assert decision.allowed == (ordinary,)
    if approval is ApprovalPolicy.ON_REQUEST:
        assert decision.missing == (requirement,)
        assert decision.denied == ()
        assert decision.asks[0].kind is EscalationKind.READ_PROTECTED
        return
    assert decision.denied == (requirement,)
    assert decision.missing == decision.asks == ()


def test_exact_and_child_rules_do_not_split_a_non_protected_directory() -> None:
    directory = _file("/data/directory", FilesystemObjectExtent.DIRECTORY)
    requirement = _requirement(directory.path, extent=FilesystemObjectExtent.DIRECTORY)
    child = _requirement("/data/directory/child")
    sibling = _requirement("/store/visible")
    whole = _requirement("/store", extent=FilesystemObjectExtent.DIRECTORY)
    point = _requirement("/store")
    decision = _policy(
        _rule(directory, PermissionLevel.READ_WRITE, "directory-allow"),
        _rule(_file(directory.path), PermissionLevel.NONE, "exact-none"),
        _rule(
            _file("/store/private", FilesystemObjectExtent.DIRECTORY),
            PermissionLevel.NONE,
            "child-none",
        ),
    ).resolve((requirement, child, whole, point, sibling))
    assert decision.allowed == (requirement, child, whole, point, sibling)
    assert decision.missing == decision.denied == ()


def test_a_protected_child_is_a_leaving_and_its_sibling_is_readable() -> None:
    protected = _requirement(_SSH_KEY)
    parent = _requirement(_SSH, extent=FilesystemObjectExtent.DIRECTORY)
    sibling = _requirement(_HOME / ".aws-backup" / "notes.txt")
    decision = _policy(
        _rule(_file(_SSH_KEY), PermissionLevel.READ_WRITE, "child-allow")
    ).resolve((parent, protected, sibling))
    assert decision.allowed == (sibling,)
    assert decision.missing == (parent, protected)
    assert {item.kind for item in decision.asks} == {EscalationKind.READ_PROTECTED}


def test_an_outside_write_follows_approval_and_full_access_has_no_boundary() -> None:
    write = _requirement(_OUTSIDE, PermissionLevel.READ_WRITE)
    asked = _policy().resolve((write,))
    assert asked.missing == (write,)
    assert asked.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    refused = _policy(approval=ApprovalPolicy.NEVER).resolve((write,))
    assert refused.denied == (write,)
    assert refused.asks == ()
    assert refused.writable_roots_only
    opened = _policy(sandbox=SandboxMode.FULL_ACCESS, approval=ApprovalPolicy.NEVER)
    assert opened.resolve((write, _requirement(_SSH_KEY))).permits_effect


def test_temporary_and_agentdir_writes_stay_inside_including_read_only() -> None:
    temporary = _requirement(
        "/tmp/perdura-sandbox-notes.txt", PermissionLevel.READ_WRITE
    )
    private_temporary = _requirement(
        "/private/tmp/perdura-sandbox-notes.txt", PermissionLevel.READ_WRITE
    )
    agent = _requirement(_AGENT / "scratch.txt", PermissionLevel.READ_WRITE)
    workspace = _requirement(_WORKSPACE / "notes.txt", PermissionLevel.READ_WRITE)
    read_only = _policy(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)
    decision = read_only.resolve((temporary, private_temporary, agent, workspace))
    assert decision.allowed == (temporary, private_temporary, agent)
    assert decision.denied == (workspace,)
    assert decision.asks == ()
    writable = _policy(approval=ApprovalPolicy.NEVER)
    assert writable.resolve((workspace,)).allowed == (workspace,)


def test_always_allow_of_a_protected_directory_covers_a_child_not_a_sibling() -> None:
    child = _requirement(_SSH_KEY)
    sibling = _requirement(_HOME / ".aws" / "credentials")
    parent = _requirement(_SSH, extent=FilesystemObjectExtent.DIRECTORY)
    entry = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED,
        target=str(_SSH),
        extent=GrantExtent.CONTAINING,
    )
    granted = _policy(approval=ApprovalPolicy.NEVER, always_allow=(entry,)).resolve(
        (parent, child, sibling)
    )
    assert granted.allowed == (parent, child)
    assert granted.denied == (sibling,)
    child_only = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED, target=str(_SSH_KEY)
    )
    narrow = _policy(approval=ApprovalPolicy.NEVER, always_allow=(child_only,)).resolve(
        (parent, child)
    )
    assert narrow.allowed == (child,)
    assert narrow.denied == (parent,)


def test_an_ownership_root_is_writable_only_outside_read_only() -> None:
    root = _file("/mnt/owned", FilesystemObjectExtent.DIRECTORY)
    write = _requirement("/mnt/owned/notes.txt", PermissionLevel.READ_WRITE)
    ownership = (PermissionRequirement(object=root, level=PermissionLevel.READ_WRITE),)
    asked = _policy().resolve((write,), ownership=ownership)
    assert asked.allowed == (write,)
    refused = _policy(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)
    decision = refused.resolve((write,), ownership=ownership)
    assert decision.denied == (write,)
    assert decision.asks == ()


def test_a_private_instance_path_is_protected_and_rules_do_not_open_it() -> None:
    secret = _requirement(_PRIVATE / "api-token")
    decision = _policy(
        _rule(_file(secret.object.path), PermissionLevel.READ_WRITE, "open-private")
    ).resolve((secret,))
    assert decision.missing == (secret,)
    assert decision.asks[0].kind is EscalationKind.READ_PROTECTED
    closed = _policy(private=None, approval=ApprovalPolicy.NEVER).resolve((secret,))
    assert closed.allowed == (secret,)


@pytest.mark.parametrize(
    "invalid_mapping", ("foreign-instance", "different-requirement", "duplicate")
)
def test_refusal_aliases_do_not_decide_and_a_foreign_requirement_is_refused(
    invalid_mapping: str,
) -> None:
    requirement = _requirement("/data/actual")
    alias = _file("/data/link")
    mapped = requirement
    if invalid_mapping == "foreign-instance":
        foreign = _requirement("/data/actual", instance=InstanceId("another-instance"))
        with pytest.raises(ValueError):
            _policy().resolve((foreign,))
        return
    if invalid_mapping == "different-requirement":
        mapped = _requirement("/data/another")
    evidence = ((mapped, (alias,)),)
    if invalid_mapping == "duplicate":
        evidence = (*evidence, *evidence)
    bare = _policy().resolve((requirement,))
    aliased = _policy().resolve((requirement,), refusal_aliases=evidence)
    assert aliased == bare
    assert aliased.permits_effect

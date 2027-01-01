"""Live file admission follows the sandbox, not stored object rules."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
    GrantExtent,
    RequestFlags,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId

_OWNER = ContextId("workspace")
_PARENT = ContextId("parent")
_INSTANCE = InstanceId("fixture-instance")
_HOME = Path("/Users/someone")
_OUTSIDE = "/srv/perdura-outside/notes.txt"


def _file(path: Path | str) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=_INSTANCE,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path=str(path),
    )


def _requirement(
    path: Path | str, level: PermissionLevel = PermissionLevel.READ
) -> PermissionRequirement:
    return PermissionRequirement(object=_file(path), level=level)


def _rule(
    target: FilesystemPermissionObject | AllPermissionObjects,
    level: PermissionLevel,
    *,
    task: bool = True,
    rule_id: str = "grant",
    owner: ContextId = _OWNER,
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.TASK
        if task
        else PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        goal_epoch=0 if task else None,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


@dataclass
class _Source:
    current: ContextLineage

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if context_id != self.current.nodes[-1].context_id:
            raise ValueError("Unknown Context")
        return self.current


def _source(*rules: ObjectPermissionRule) -> _Source:
    return _Source(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=_OWNER,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Workspace",
                    instructions="",
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(rules=rules)
                    ),
                ),
            )
        )
    )


@pytest.mark.anyio
async def test_a_non_protected_read_stays_allowed_without_a_grant(
    tmp_path: Path,
) -> None:
    requirement = _requirement(tmp_path / "notes.txt")
    live = ContextLivePermissions(_OWNER, _source())
    for _ in range(2):
        decision = await live.resolve((requirement,))
        assert decision.allowed == (requirement,)
        assert decision.missing == decision.denied == ()


@pytest.mark.anyio
async def test_an_outside_write_follows_approval_and_not_a_read_rule(
    tmp_path: Path,
) -> None:
    live = ContextLivePermissions(
        _OWNER, _source(_rule(_file(tmp_path / "notes.txt"), PermissionLevel.READ))
    )
    outside = _requirement(_OUTSIDE, PermissionLevel.READ_WRITE)
    asked = await live.resolve((outside,))
    assert asked.missing == (outside,)
    assert asked.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    refused = await live.resolve(
        (outside,), flags=RequestFlags(approval=ApprovalPolicy.NEVER)
    )
    assert refused.denied == (outside,)
    assert refused.asks == ()
    workspace = _HOME / "work"
    inside = _requirement(workspace / "notes.txt", PermissionLevel.READ_WRITE)
    admitted = await live.resolve(
        (inside,),
        workspace_root=workspace,
        flags=RequestFlags(
            sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER
        ),
    )
    assert admitted.denied == (inside,)
    assert admitted.asks == ()
    writable = await live.resolve((inside,), workspace_root=workspace)
    assert writable.allowed == (inside,)


@pytest.mark.anyio
async def test_a_workspace_write_runs_with_no_rule_and_with_none(
    tmp_path: Path,
) -> None:
    target = _file(tmp_path / "notes.txt")
    inside = _requirement(target.path, PermissionLevel.READ_WRITE)
    live = ContextLivePermissions(_OWNER, _source())
    assert (await live.resolve((inside,), workspace_root=tmp_path)).allowed == (inside,)
    source = _source(_rule(target, PermissionLevel.NONE, task=False, rule_id="none"))
    refused = ContextLivePermissions(_OWNER, source)
    assert (await refused.resolve((inside,), workspace_root=tmp_path)).allowed == (
        inside,
    )


@pytest.mark.anyio
async def test_a_protected_read_is_a_leaving_for_every_non_protected_sibling(
    tmp_path: Path,
) -> None:
    live = ContextLivePermissions(
        _OWNER, _source(_rule(_file(tmp_path / "notes.txt"), PermissionLevel.READ))
    )
    ordinary = _requirement(tmp_path / "other.txt")
    protected = _requirement(_HOME / ".ssh" / "id_rsa")
    decision = await live.resolve((ordinary, protected), home=_HOME)
    assert decision.allowed == (ordinary,)
    assert decision.missing == (protected,)
    assert decision.asks[0].kind is EscalationKind.READ_PROTECTED


@pytest.mark.anyio
async def test_a_goal_epoch_change_does_not_revoke_a_non_protected_read(
    tmp_path: Path,
) -> None:
    target = _file(tmp_path / "notes.txt")
    source = _source(_rule(target, PermissionLevel.READ))
    live = ContextLivePermissions(_OWNER, source)
    requirement = _requirement(target.path)
    assert (await live.resolve((requirement,))).allowed == (requirement,)
    leaf = source.current.nodes[-1]
    source.current = ContextLineage(
        nodes=(leaf.model_copy(update={"permission_goal_epoch": 1}),)
    )
    assert (await live.resolve((requirement,))).allowed == (requirement,)
    assert (await live.resolve((requirement,))).missing == ()


@pytest.mark.anyio
async def test_an_all_object_rule_does_not_permit_an_outside_write() -> None:
    live = ContextLivePermissions(
        _OWNER,
        _source(
            _rule(
                AllPermissionObjects(instance_id=_INSTANCE),
                PermissionLevel.READ_WRITE,
                rule_id="all",
            )
        ),
    )
    outside = _requirement(_OUTSIDE, PermissionLevel.READ_WRITE)
    asked = await live.resolve((outside,))
    assert asked.missing == (outside,)
    assert asked.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    opened = await live.resolve(
        (outside,),
        flags=RequestFlags(
            sandbox=SandboxMode.FULL_ACCESS, approval=ApprovalPolicy.NEVER
        ),
    )
    assert opened.allowed == (outside,)


@pytest.mark.anyio
async def test_a_parent_none_does_not_deny_a_read_and_always_allow_is_exact(
    tmp_path: Path,
) -> None:
    target = _file(tmp_path / "notes.md")
    source = _source(_rule(target, PermissionLevel.READ))
    parent = ContextRecord(
        context_id=_PARENT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
    )
    child = source.current.nodes[-1].model_copy(
        update={"parent_context_id": parent.context_id}
    )
    source.current = ContextLineage(nodes=(parent, child))
    live = ContextLivePermissions(_OWNER, source)
    requirement = _requirement(target.path)
    assert (await live.resolve((requirement,))).allowed == (requirement,)
    prohibition = _rule(
        target,
        PermissionLevel.NONE,
        task=False,
        owner=parent.context_id,
        rule_id="parent-none",
    )
    denied_parent = parent.model_copy(
        update={
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(rules=(prohibition,))
            )
        }
    )
    ssh = _HOME / ".ssh"
    child_key = _requirement(ssh / "id_rsa")
    sibling = _requirement(_HOME / ".aws" / "credentials")
    source.current = ContextLineage(
        nodes=(denied_parent, child),
        approval=ApprovalPolicy.NEVER,
        always_allow=(
            AlwaysAllowEntry(
                kind=EscalationKind.READ_PROTECTED,
                target=str(ssh),
                extent=GrantExtent.CONTAINING,
            ),
        ),
    )
    granted = await live.resolve((requirement, child_key, sibling), home=_HOME)
    assert granted.allowed == (requirement, child_key)
    assert granted.denied == (sibling,)
    assert granted.asks == ()
    source.current = ContextLineage(nodes=(parent, child))
    assert (await live.resolve((requirement,))).allowed == (requirement,)

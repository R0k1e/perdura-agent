"""One decision for a directory lets no document through that the policy refuses."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId

_PARENT = ContextId("parent")
_READER = ContextId("reader")
_DOCUMENTS = ("top.md", "area/one.md", "area/two.md", "area/deep/three.md")


@dataclass
class _PolicyAuthority:
    """The real policy, asked for each document or once for a directory."""

    policy: CurrentFilePolicy
    shares: bool

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        decision = self.policy.resolve(
            (requirement,), refusal_aliases=((requirement, aliases),)
        )
        if not decision.permits_effect:
            assert isinstance(requirement.object, FilesystemPermissionObject)
            raise PermissionError(f"refused {requirement.object.path}")

    def answers_for_entries(self, directory: FilesystemPermissionObject) -> bool:
        return self.shares and self.policy.reads_every_entry_of(Path(directory.path))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A store whose folder is reached through a link."""

    real = tmp_path.resolve() / "real"
    for name in _DOCUMENTS:
        path = real / "memory" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    alias = tmp_path.resolve() / "alias"
    alias.symlink_to(real)
    return alias / "memory"


def _none(path: Path, owner: ContextId, extent: str) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"none-{path.name}",
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(path),
            extent=FilesystemObjectExtent(extent),
        ),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _policy(
    *rules: ObjectPermissionRule,
    protected: tuple[Path, ...] = (),
    grants: tuple[tuple[Path, GrantExtent], ...] = (),
) -> CurrentFilePolicy:
    parent, reader = (
        ContextRecord(
            context_id=context,
            parent_context_id=above,
            layer=layer,
            instructions="Read memory",
            declarations=ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=tuple(r for r in rules if r.owner_context_id == context)
                )
            ),
        )
        for context, above, layer in (
            (_PARENT, None, AgentRole.PERSONAL),
            (_READER, _PARENT, AgentRole.WORKSPACE),
        )
    )
    return CurrentFilePolicy(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=_READER,
        goal_epoch=reader.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(parent, reader),
            protected_read_roots=tuple(map(str, protected)),
            always_allow=tuple(
                AlwaysAllowEntry(
                    kind=EscalationKind.READ_PROTECTED, target=str(path), extent=extent
                )
                for path, extent in grants
            ),
        ),
        home=Path("/nobody"),
    )


def _outcome(root: Path, policy: CurrentFilePolicy, *, shares: bool) -> str:
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    with store._resource(FileAccess.READ_ONLY) as (resource, _authority):
        try:
            filesystem = resource.filesystem(_PolicyAuthority(policy, shares))
        except PermissionError as error:
            return str(error)
        try:
            for name in _DOCUMENTS:
                assert filesystem.read_text(root / name) == name
        finally:
            filesystem.close()
    return "read"


@pytest.mark.parametrize("shares", (False, True))
@pytest.mark.parametrize("owner", (_READER, _PARENT))
@pytest.mark.parametrize("spelling", ("real", "alias"))
@pytest.mark.parametrize(
    ("name", "extent"),
    (("area/one.md", "exact"), ("area", "directory"), ("area/deep", "directory")),
)
def test_a_none_rule_on_a_file_refuses_no_read(
    root: Path, name: str, extent: str, spelling: str, owner: ContextId, shares: bool
) -> None:
    path = root.parent.parent / spelling / "memory" / name

    assert _outcome(root, _policy(_none(path, owner, extent)), shares=shares) == "read"


@pytest.mark.parametrize("shares", (False, True))
@pytest.mark.parametrize("spelling", ("real", "alias"))
@pytest.mark.parametrize("name", ("area/one.md", "area/deep"))
def test_a_protected_entry_is_refused_under_either_spelling(
    root: Path, name: str, spelling: str, shares: bool
) -> None:
    protected = root.parent.parent / spelling / "memory" / name

    outcome = _outcome(root, _policy(protected=(protected,)), shares=shares)

    assert outcome == f"refused {root.resolve() / name}"


@pytest.mark.parametrize("shares", (False, True))
def test_a_grant_of_a_folder_alone_opens_no_document_in_it(
    root: Path, shares: bool
) -> None:
    real = root.resolve()
    unnamed = real / "area/deep/three.md"
    named = (real, *(path for path in real.rglob("*") if path != unnamed))
    exact = _policy(
        protected=(real,), grants=tuple((path, GrantExtent.EXACT) for path in named)
    )
    containing = _policy(protected=(real,), grants=((real, GrantExtent.CONTAINING),))

    assert _outcome(root, exact, shares=shares) == f"refused {unnamed}"
    assert _outcome(root, containing, shares=shares) == "read"

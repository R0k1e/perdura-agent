"""One decision for a directory reads the same documents as one for each."""

from __future__ import annotations

from pathlib import Path, PurePath

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
)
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
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId

_INSTANCE = InstanceId("instance")
_CONTEXTS = (ContextId("parent"), ContextId("reader"))
_REAL, _ALIAS = PurePath("/srv/real/memory"), PurePath("/srv/alias/memory")
_FOLDERS = ("", "a", "b", "a/a", "a/b")
_NAMES = ("one.md", "two.md")
_PLACES = st.sampled_from(
    [
        PurePath("/srv"),
        *(base.parent for base in (_REAL, _ALIAS)),
        *(
            base / folder / name
            for base in (_REAL, _ALIAS)
            for folder in _FOLDERS
            for name in ("", *_NAMES)
        ),
    ]
)


def _object(
    path: PurePath, extent: FilesystemObjectExtent
) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=_INSTANCE,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path=str(path),
        extent=extent,
    )


_GRANTS = st.lists(
    st.builds(
        lambda path, extent: AlwaysAllowEntry(
            kind=EscalationKind.READ_PROTECTED, target=str(path), extent=extent
        ),
        _PLACES,
        st.sampled_from(GrantExtent),
    ),
    max_size=5,
).map(tuple)


def _rules(owner: ContextId) -> st.SearchStrategy[PermissionConfiguration]:
    rule = st.builds(
        lambda path, extent, level: (_object(path, extent), level),
        _PLACES,
        st.sampled_from(FilesystemObjectExtent),
        st.sampled_from(PermissionLevel),
    )
    return st.lists(rule, max_size=4).map(
        lambda chosen: PermissionConfiguration(
            rules=tuple(
                ObjectPermissionRule(
                    id=f"{owner}-{number}",
                    object=target,
                    level=level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                    owner_context_id=owner,
                    provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                )
                for number, (target, level) in enumerate(chosen)
            )
        )
    )


def _policy(
    parent_rules: PermissionConfiguration,
    reader_rules: PermissionConfiguration,
    protected: list[PurePath],
    always_allow: tuple[AlwaysAllowEntry, ...],
    granted: tuple[AlwaysAllowEntry, ...],
    sandbox: SandboxMode,
) -> CurrentFilePolicy:
    parent, reader = _CONTEXTS
    nodes = tuple(
        ContextRecord(
            context_id=context,
            parent_context_id=above,
            layer=layer,
            instructions="Read memory",
            declarations=ContextDeclarations(permissions=rules),
        )
        for context, above, layer, rules in (
            (parent, None, AgentRole.PERSONAL, parent_rules),
            (reader, parent, AgentRole.WORKSPACE, reader_rules),
        )
    )
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=reader,
        goal_epoch=nodes[-1].permission_goal_epoch,
        lineage=ContextLineage(
            nodes=nodes,
            sandbox=sandbox,
            protected_read_roots=tuple(map(str, protected)),
            always_allow=always_allow,
        ),
        granted=granted,
        home=Path("/nobody"),
    )


def _readable(policy: CurrentFilePolicy, name: PurePath) -> bool:
    requirement = PermissionRequirement(
        object=_object(_REAL / name, FilesystemObjectExtent.EXACT),
        level=PermissionLevel.READ,
    )
    spelled = _object(_ALIAS / name, FilesystemObjectExtent.EXACT)
    return policy.resolve(
        (requirement,), refusal_aliases=((requirement, (spelled,)),)
    ).permits_effect


@given(
    st.builds(
        _policy,
        _rules(_CONTEXTS[0]),
        _rules(_CONTEXTS[1]),
        st.lists(_PLACES, max_size=2),
        _GRANTS,
        _GRANTS,
        st.sampled_from(SandboxMode),
    )
)
def test_a_shared_decision_reads_the_same_documents(policy: CurrentFilePolicy) -> None:
    alone, shared = set(), set()
    for folder in map(PurePath, _FOLDERS):
        together = all(
            policy.reads_every_entry_of(base / folder) for base in (_REAL, _ALIAS)
        )
        for name in _NAMES:
            document = folder / name
            if _readable(policy, document):
                alone.add(document)
            if _readable(policy, folder if together else document):
                shared.add(document)

    assert shared == alone

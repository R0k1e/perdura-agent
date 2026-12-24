"""One decision for a directory reads the same documents as one for each."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

_FOLDERS = ("memory", "memory/a", "memory/b", "memory/a/a", "outside")
_DOCUMENTS = tuple(
    f"{folder}/{name}" for folder in _FOLDERS for name in ("one.md", "two.md")
)
_PLACES = st.tuples(
    st.sampled_from(("real", "alias")),
    st.sampled_from((".", *_FOLDERS, *_DOCUMENTS, "memory/a/link.md")),
).map("/".join)
_LINKS = st.dictionaries(
    st.sampled_from(("memory/link.md", "memory/a/link.md", "memory/b/link")),
    st.sampled_from((*_FOLDERS, *_DOCUMENTS)),
)
_GRANTS = st.lists(st.tuples(_PLACES, st.sampled_from(GrantExtent)), max_size=3)


@dataclass
class _EveryRefusal:
    """Asks the real policy and records each refusal instead of stopping."""

    policy: CurrentFilePolicy
    shares: bool
    refused: set[str] = field(default_factory=set)

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        if not self.policy.resolve(
            (requirement,), refusal_aliases=((requirement, aliases),)
        ).permits_effect:
            assert isinstance(requirement.object, FilesystemPermissionObject)
            self.refused.update(item.path for item in (requirement.object, *aliases))

    def answers_for_entries(self, directory: FilesystemPermissionObject) -> bool:
        return self.shares and self.policy.protects_nothing_in(Path(directory.path))


def _readable(root: Path, policy: CurrentFilePolicy, *, shares: bool) -> set[Path]:
    authority = _EveryRefusal(policy, shares)
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    with store._resource(FileAccess.READ_ONLY) as (resource, _authority):
        resource.filesystem(authority).close()
    return {path for path in root.rglob("*.md") if str(path) not in authority.refused}


@given(
    protected=st.lists(_PLACES, max_size=2),
    links=_LINKS,
    grants=_GRANTS,
    sandbox=st.sampled_from(SandboxMode),
)
def test_a_shared_decision_reads_the_same_documents(
    protected: list[str],
    links: dict[str, str],
    grants: list[tuple[str, GrantExtent]],
    sandbox: SandboxMode,
) -> None:
    with TemporaryDirectory() as temporary:
        base = Path(temporary).resolve()
        for document in _DOCUMENTS:
            path = base / "real" / document
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(document, encoding="utf-8")
        for link, target in links.items():
            (base / "real" / link).symlink_to(base / "real" / target)
        (base / "alias").symlink_to(base / "real")
        reader = ContextRecord(
            context_id=ContextId("reader"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Read memory",
        )
        policy = CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=reader.context_id,
            goal_epoch=reader.permission_goal_epoch,
            lineage=ContextLineage(
                nodes=(reader,),
                sandbox=sandbox,
                protected_read_roots=tuple(str(base / place) for place in protected),
                always_allow=tuple(
                    AlwaysAllowEntry(
                        kind=EscalationKind.READ_PROTECTED,
                        target=str(base / place),
                        extent=extent,
                    )
                    for place, extent in grants
                ),
            ),
            home=base / "home",
        )
        root = base / "alias/memory"

        assert _readable(root, policy, shares=True) == _readable(
            root, policy, shares=False
        )

"""Search groups what the person can open ."""

import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.conversation_rows import post
from helpers.histories_on_rows import (
    DashboardReads,
    WorkedContext,
    open_worked_context,
)
from helpers.long_context_reads import call_context
from helpers.search_scenario import (
    CHILD,
    DELIVERED,
    PERSONAL,
    QUERY,
    WORKSPACE,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.resource_attachment import (
    ResourceLocation,
    ResourceLocationRoot,
    SubmittedResource,
)
from perdura.abi.result_reference import PublicationFile, ResultVersionRef
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.dashboard_search import DashboardSearchUseCases
from perdura.app.dashboard_search_sources import DashboardSearchSources
from perdura.app.file_use_cases import FileRuntime, FileUseCases
from perdura.contracts.dashboard.search import (
    DashboardSearchSender,
    DashboardSearchUnavailableContext,
)
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import context_of, context_record
from perdura.kernel.context.work.publications import (
    PublishedResult,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import WorkClock, WorkItemRecord, WorkPhase
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)


def test_file_search_uses_confined_paths_without_following_symlinks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "context"
    root.mkdir()
    (root / "notes").mkdir()
    (root / "notes" / "research.md").write_text("Research", encoding="utf-8")
    (root / "notes" / "research-2.md").write_text("Research", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "research-secret.md").write_text("Private", encoding="utf-8")
    (root / "external").symlink_to(outside, target_is_directory=True)
    (root / "notes" / "cycle").symlink_to(root, target_is_directory=True)
    (root / "research-link.md").symlink_to(outside / "research-secret.md")
    files = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    matches = files.search_files(
        root, "research", limit=10, candidate_limit=100
    ).unwrap()
    assert {node.path for node in matches.nodes} == {
        "notes/research-2.md",
        "notes/research.md",
    }
    assert matches.incomplete is False
    limited = files.search_files(
        root, "research", limit=1, candidate_limit=100
    ).unwrap()
    assert len(limited.nodes) == 1
    assert set(limited.nodes) <= set(matches.nodes)
    miss = files.search_files(
        root, "not-recorded", limit=10, candidate_limit=100
    ).unwrap()
    assert miss.nodes == ()
    assert miss.incomplete is False
    assert (
        files.search_files(
            tmp_path / "missing", "research", limit=10, candidate_limit=100
        )
        .failure()
        .kind.value
        == "not_found"
    )
    with pytest.raises(ValueError, match="positive limit"):
        files.search_files(root, "research", limit=0, candidate_limit=100)


def test_directory_candidates_consume_the_file_search_budget(tmp_path: Path) -> None:
    root = tmp_path / "context"
    root.mkdir()
    for index in range(20):
        (root / f"directory-{index}").mkdir()
    result = (
        LocalBackendFileAccess(instance_dir=tmp_path / "instance")
        .search_files(root, "not-recorded", limit=10, candidate_limit=5)
        .unwrap()
    )
    assert result.nodes == ()
    assert result.examined == 5
    assert result.incomplete is True


def test_file_search_rechecks_a_queued_directory_before_descent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    child = root / "queued"
    child.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "research-secret.txt").write_text("Private", encoding="utf-8")
    original = os.scandir

    @contextmanager
    def replace_queued_directory(path: int) -> Iterator[Iterator[os.DirEntry[str]]]:
        with original(path) as entries:
            yield entries
        if os.fstat(path).st_ino == root.stat().st_ino:
            child.rmdir()
            child.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(os, "scandir", replace_queued_directory)
    page = (
        LocalBackendFileAccess(instance_dir=tmp_path / "instance")
        .search_files(root, "research", limit=10, candidate_limit=100)
        .unwrap()
    )
    assert page.nodes == ()


def test_file_search_skips_a_file_removed_before_its_metadata_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "research-removed.txt").touch()
    original = os.scandir

    class VanishingEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_symlink(self) -> bool:
            return self._entry.is_symlink()

        def is_dir(self, *, follow_symlinks: bool) -> bool:
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

        def is_file(self, *, follow_symlinks: bool) -> bool:
            return self._entry.is_file(follow_symlinks=follow_symlinks)

        def stat(self, *, follow_symlinks: bool) -> os.stat_result:
            (root / self.name).unlink()
            return self._entry.stat(follow_symlinks=follow_symlinks)

    @contextmanager
    def remove_on_stat(path: int) -> Iterator[Iterator[VanishingEntry]]:
        with original(path) as entries:
            yield (VanishingEntry(entry) for entry in entries)

    monkeypatch.setattr(os, "scandir", remove_on_stat)
    page = (
        LocalBackendFileAccess(instance_dir=tmp_path / "instance")
        .search_files(root, "research", limit=10, candidate_limit=100)
        .unwrap()
    )
    assert page.nodes == ()
    assert page.incomplete is False


_PARENTS = {PERSONAL: None, WORKSPACE: PERSONAL, CHILD: WORKSPACE}
_LAYERS = {
    PERSONAL: AgentRole.PERSONAL,
    WORKSPACE: AgentRole.WORKSPACE,
    CHILD: AgentRole.CHILD,
}


@dataclass
class SearchScenario(DashboardReads):
    """Personal, a Hacker News workspace and its child Agent, and their files.

    The workspace and its child share one workspace directory.
    """

    contexts: dict[ContextId, WorkedContext]
    roots: dict[ContextId, ContextFilesystemRoots]
    instance_dir: Path
    # Contexts whose owner cannot serve, each with the refusal a read meets.
    unavailable: dict[ContextId, ContextRuntimeUnavailableError] = field(
        default_factory=dict
    )

    def __post_init__(self) -> None:
        super().__init__(*(context.store for context in self.contexts.values()))

    async def read[AnswerT](
        self, call: object, context_id: ContextId, question: Callable[..., AnswerT]
    ) -> AnswerT:
        refusal = self.unavailable.get(context_id)
        if refusal is not None:
            raise refusal
        return await super().read(call, context_id, question)

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return ContextDirectory(
            personal_context_id=PERSONAL,
            entries=tuple(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=parent,
                        layer=_LAYERS[owner],
                        operation_id=OperationId(owner),
                        instructions="",
                        initial_responsible=responsible_descriptor(owner),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=None
                        if parent is None
                        else responsible_descriptor(parent),
                    ),
                    phase=ContextProvisioningPhase.READY,
                    provisioning_message_id=MessageId(f"provision-{owner}"),
                    opened_message_id=MessageId(f"open-{owner}"),
                )
                for owner, parent in _PARENTS.items()
            ),
        )

    async def stored_title(self, call: object, context_id: ContextId) -> str | None:
        return (await self.stores[context_id].read(context_record)).title

    async def now(self, call: object, context_id: ContextId) -> ContextNow:
        return await self.read(call, context_id, context_now)

    async def configuration_for(
        self, state: ContextNow, run_id: object = None
    ) -> ResolvedContext:
        nodes = [await self.stores[state.record.context_id].read(context_record)]
        while (parent := nodes[0].parent_context_id) is not None:
            nodes.insert(0, await self.stores[parent].read(context_record))
        return resolve_context(ContextLineage(nodes=tuple(nodes)))

    def filesystem_roots(
        self, context_id: ContextId, run_id: object = None
    ) -> ContextFilesystemRoots:
        return self.roots[context_id]

    def search(self) -> DashboardSearchUseCases:
        files = FileUseCases(
            runtime=cast("FileRuntime", self),
            clock=lambda: OccurredAt(10_000),
            backend_files=LocalBackendFileAccess(instance_dir=self.instance_dir),
        )
        return DashboardSearchUseCases(DashboardSearchSources(self, files=files))

    async def named(
        self, context_id: ContextId, *, title: str | None, instructions: str
    ) -> None:
        await self.stores[context_id].step(
            lambda tx: tx.put(
                context_of(tx).model_copy(
                    update={"title": title, "instructions": instructions}
                )
            )
        )


async def _writes(
    context: WorkedContext,
    message_id: str,
    text: str,
    at: float,
    *,
    sender: ContextId | None = None,
    channel: ContextId | None = None,
) -> None:
    """A person writes, unless the Agent of `sender` does."""

    owner = context.store.context_id
    context.time = at
    await context.happens(
        POST_MESSAGE,
        post(
            text,
            sender=dashboard_endpoint_id(owner)
            if sender is None
            else context_endpoint_id(sender),
            at=at,
            message_id=MessageId(message_id),
            channel_id=operator_channel_id(owner)
            if channel is None
            else parent_context_channel_id(owner, channel),
        ),
    )


def _item(
    context_id: ContextId,
    item_id: str,
    goal: str,
    phase: WorkPhase,
    updated_at: float | None = None,
) -> WorkItemRecord:
    return WorkItemRecord(
        work_item_id=WorkItemId(item_id),
        context_id=context_id,
        goal=goal,
        phase=phase,
        clock=WorkClock(
            updated_at=None if updated_at is None else OccurredAt(updated_at)
        ),
    )


async def _search_scenario(root: Path) -> SearchScenario:
    personal_dir, workspace_dir = root / "personal", root / "workspace"
    for directory in (
        personal_dir,
        workspace_dir / "app",
        *(root / f"agent-{name}" for name in ("personal", "workspace", "child")),
    ):
        directory.mkdir(parents=True)
    (workspace_dir / "app" / "Hacker News page.py").write_text("page")
    (workspace_dir / "Hacker News app.zip").write_text("zip")
    (root / "agent-child" / "Hacker News notes.md").write_text("notes")
    (personal_dir / "unrelated.txt").write_text("other")

    contexts = {
        owner: await open_worked_context(
            root / f"{owner}.db",
            context_id=owner,
            parent=parent,
            layer=_LAYERS[owner],
        )
        for owner, parent in _PARENTS.items()
    }
    workspace = contexts[WORKSPACE]
    await _writes(
        workspace,
        "person-asks",
        "Make a **Hacker News** app with a refresh button.",
        1_000,
    )
    await _writes(
        workspace,
        "personal-delegates",
        "Build the Hacker News app in a new workspace.",
        2_000,
        sender=PERSONAL,
        channel=PERSONAL,
    )
    await _writes(workspace, "unrelated", "The weather is fine.", 2_500)
    await _writes(
        workspace,
        "agent-delivers",
        "Live: [open Hacker News](/bridge/v1/contexts/app) from Apps.",
        3_000,
        sender=WORKSPACE,
    )
    await _writes(
        contexts[PERSONAL],
        "personal-asks",
        "Summarise the *Hacker News* threads about agents.",
        500,
    )
    archive = workspace_dir / "Hacker News app.zip"
    delivered = PublishedResult(
        ref=ResultVersionRef(
            context_id=WORKSPACE,
            result_id=DELIVERED,
            version_id=MessageId("delivered-app-1"),
            version=1,
            name="Hacker News app.zip",
        ),
        file=PublicationFile(
            path=str(archive.resolve()),
            resource=SubmittedResource(
                resource_id=ResourceId("app-archive"),
                name="Hacker News app.zip",
                location=ResourceLocation(
                    context_id=WORKSPACE,
                    root=ResourceLocationRoot.WORKSPACE,
                    path="Hacker News app.zip",
                ),
            ),
        ),
        occurred_at=OccurredAt(2_900),
        run_id=None,
        work_item_id=WorkItemId("build"),
    )
    await workspace.store.step(
        lambda tx: tx.put(
            _item(
                WORKSPACE,
                "build",
                "Build the Hacker News app",
                WorkPhase.COMPLETED,
                2_900,
            ),
            _item(
                WORKSPACE,
                "refresh",
                "Refresh Hacker News each morning",
                WorkPhase.ACTIVE,
                3_100,
            ),
            _item(WORKSPACE, "other", "Tidy the notes", WorkPhase.ACTIVE),
            StoredResultVersion(seq=0, version=delivered),
        )
    )
    await contexts[CHILD].store.step(
        lambda tx: tx.put(
            _item(
                CHILD,
                "child-test",
                "Test the Hacker News page",
                WorkPhase.ACTIVE,
                1_500,
            )
        )
    )

    def roots(workspace_root: Path, agent: str) -> ContextFilesystemRoots:
        return ContextFilesystemRoots(
            workspace=workspace_root,
            shared=root / f"agent-{agent}",
            workspace_namespace=FilesystemNamespace.HOST,
        )

    scenario = SearchScenario(
        contexts=contexts,
        roots={
            PERSONAL: roots(personal_dir, "personal"),
            WORKSPACE: roots(workspace_dir, "workspace"),
            CHILD: roots(workspace_dir, "child"),
        },
        instance_dir=root / "instance",
    )
    await scenario.named(
        WORKSPACE,
        title="Hacker News front page",
        instructions="Keep the **Hacker News** front page and refresh it daily.",
    )
    await scenario.named(CHILD, title=None, instructions="Test the page")
    return scenario


@pytest.fixture
async def scenario(tmp_path: Path) -> AsyncIterator[SearchScenario]:
    built = await _search_scenario(tmp_path)
    yield built
    for context in built.contexts.values():
        await context.close()


@pytest.mark.anyio
async def test_search_groups_what_the_person_sees_newest_first(
    scenario: SearchScenario,
) -> None:
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()

    assert [(hit.context_id, hit.title) for hit in view.workspaces] == [
        (WORKSPACE, "Hacker News front page")
    ]
    assert view.workspaces[0].work_item_count == 4
    # Each Work item matches by its own title, not its workspace's goal.
    assert [(hit.context_id, hit.work_item_id) for hit in view.work_items] == [
        (WORKSPACE, WorkItemId("refresh")),
        (WORKSPACE, WorkItemId("build")),
        (CHILD, WorkItemId("child-test")),
    ]
    assert {hit.workspace_title for hit in view.work_items} == {
        "Hacker News front page"
    }
    assert [hit.phase.value for hit in view.work_items] == [
        "active",
        "completed",
        "active",
    ]
    # The delegation from Personal on the Agent-to-Agent Channel is absent.
    assert [hit.message_id for hit in view.messages] == [
        MessageId("agent-delivers"),
        MessageId("person-asks"),
        MessageId("personal-asks"),
    ]
    delivered, asked, personal = view.messages
    assert "Hacker News" in delivered.excerpt
    assert "](" not in delivered.excerpt and "/bridge/" not in delivered.excerpt
    assert "**" not in asked.excerpt and "*" not in personal.excerpt
    assert (delivered.sender, asked.sender) == (
        DashboardSearchSender.AGENT,
        DashboardSearchSender.PERSON,
    )
    assert (asked.conversation_title, personal.conversation_title) == (
        "Hacker News front page",
        None,
    )
    assert personal.context_id == PERSONAL


@pytest.mark.anyio
async def test_a_file_is_found_once_and_a_delivered_file_is_marked(
    scenario: SearchScenario,
) -> None:
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()

    # The workspace has four Runs and shares its directory with its child;
    # each file is still one result, under the Context that owns its root.
    found = sorted((hit.context_id, hit.root, hit.path) for hit in view.files)
    assert found == sorted(
        [
            (WORKSPACE, FilesystemRoot.WORKSPACE, "app/Hacker News page.py"),
            (WORKSPACE, FilesystemRoot.WORKSPACE, "Hacker News app.zip"),
            (CHILD, FilesystemRoot.AGENT, "Hacker News notes.md"),
        ]
    )
    delivered = {hit.path: hit.delivered_result_id for hit in view.files}
    assert delivered == {
        "app/Hacker News page.py": None,
        "Hacker News app.zip": DELIVERED,
        "Hacker News notes.md": None,
    }
    times = [hit.at for hit in view.files]
    assert times == sorted(times, key=lambda at: at or 0, reverse=True)


@pytest.mark.anyio
async def test_each_group_keeps_its_newest_results_up_to_the_limit(
    scenario: SearchScenario,
) -> None:
    view = (await scenario.search().search(call_context(), QUERY, limit=2)).unwrap()
    assert [hit.work_item_id for hit in view.work_items] == [
        WorkItemId("refresh"),
        WorkItemId("build"),
    ]
    assert len(view.messages) == 2
    assert view.truncated is True


@pytest.mark.anyio
async def test_a_workspace_named_by_its_goal_does_not_repeat_it(
    scenario: SearchScenario,
) -> None:
    named = (await scenario.search().search(call_context(), "refresh it")).unwrap()
    assert named.workspaces[0].instructions is not None
    assert "refresh it" in named.workspaces[0].instructions
    await scenario.named(
        WORKSPACE,
        title=None,
        instructions="Keep the **Hacker News** front page and refresh it daily.",
    )
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()
    assert view.workspaces[0].title.startswith("Keep the **Hacker News**")
    assert view.workspaces[0].instructions is None


@pytest.mark.anyio
async def test_an_unsearchable_context_states_its_cause(
    scenario: SearchScenario,
) -> None:
    scenario.unavailable[WORKSPACE] = ContextRuntimeUnavailableError(
        WORKSPACE,
        cause=ContextUnavailableCause.OWNER_FAILED,
        failure=ContextOwnerFailure.RECORDS_INVALID,
    )
    # The child cannot be read because the workspace above it cannot open.
    scenario.unavailable[CHILD] = ContextRuntimeUnavailableError(
        WORKSPACE,
        cause=ContextUnavailableCause.OWNER_FAILED,
        failure=ContextOwnerFailure.RECORDS_INVALID,
    )
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()

    assert view.incomplete is True
    assert {item.context_id: item for item in view.unavailable} == {
        WORKSPACE: DashboardSearchUnavailableContext(
            context_id=WORKSPACE,
            title="Hacker News front page",
            opening=False,
            unavailable_context_id=WORKSPACE,
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=ContextOwnerFailure.RECORDS_INVALID,
            plugins=(),
        ),
        CHILD: DashboardSearchUnavailableContext(
            context_id=CHILD,
            title=None,
            opening=False,
            unavailable_context_id=WORKSPACE,
            cause=ContextUnavailableCause.PARENT_UNAVAILABLE,
            failure=None,
            plugins=(),
        ),
    }

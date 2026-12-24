"""Search groups what the person can open and reads only current state."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.long_context_reads import call_context
from helpers.search_scenario import (
    CHILD,
    DELIVERED,
    PERSONAL,
    QUERY,
    WORKSPACE,
    search_scenario,
)
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.contracts.dashboard.search import (
    DashboardSearchSender,
    DashboardSearchUnavailableContext,
)
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.primitive.identities import MessageId, WorkItemId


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


@pytest.mark.anyio
async def test_search_groups_what_the_person_sees_newest_first(
    tmp_path: Path,
) -> None:
    scenario = search_scenario(tmp_path)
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
    tmp_path: Path,
) -> None:
    scenario = search_scenario(tmp_path)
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
    tmp_path: Path,
) -> None:
    scenario = search_scenario(tmp_path)
    view = (await scenario.search().search(call_context(), QUERY, limit=2)).unwrap()
    assert [hit.work_item_id for hit in view.work_items] == [
        WorkItemId("refresh"),
        WorkItemId("build"),
    ]
    assert len(view.messages) == 2
    assert view.truncated is True


@pytest.mark.anyio
async def test_search_reads_no_history(tmp_path: Path) -> None:
    scenario = search_scenario(tmp_path)
    # Current views refuse every history read, so a search that needed one
    # would fail rather than return groups.
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()
    assert view.work_items and view.messages and view.files
    assert scenario.snapshot_reads == 0


@pytest.mark.anyio
async def test_a_workspace_named_by_its_goal_does_not_repeat_it(
    tmp_path: Path,
) -> None:
    scenario = search_scenario(tmp_path)
    named = (await scenario.search().search(call_context(), "refresh it")).unwrap()
    assert named.workspaces[0].instructions is not None
    assert "refresh it" in named.workspaces[0].instructions
    workspace = scenario.states[WORKSPACE]
    scenario.states[WORKSPACE] = workspace.model_copy(
        update={"record": workspace.record.model_copy(update={"title": None})}
    )
    view = (await scenario.search().search(call_context(), QUERY)).unwrap()
    assert view.workspaces[0].title.startswith("Keep the **Hacker News**")
    assert view.workspaces[0].instructions is None


@pytest.mark.anyio
async def test_an_unsearchable_context_states_its_cause(tmp_path: Path) -> None:
    scenario = search_scenario(tmp_path)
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
            title=scenario.states[WORKSPACE].record.title,
            opening=False,
            unavailable_context_id=WORKSPACE,
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=ContextOwnerFailure.RECORDS_INVALID,
            plugins=(),
        ),
        CHILD: DashboardSearchUnavailableContext(
            context_id=CHILD,
            title=scenario.states[CHILD].record.title,
            opening=False,
            unavailable_context_id=WORKSPACE,
            cause=ContextUnavailableCause.PARENT_UNAVAILABLE,
            failure=None,
            plugins=(),
        ),
    }

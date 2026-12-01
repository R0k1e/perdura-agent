"""The receipt's second source: one bounded pass, and what it refuses to see.

`the_traversal_declares_its_own_bounds`. The skipped names are contract, not
tuning -- `.perdura` most of all, because it is the Task's `me.taskdir` root
and holds runtime-owned Plugin, Plugin-data and memory trees, so walking it
would report the runtime's own churn as the Agent's own effect.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from perdura.abi.execution.workdir import PERDURA_ROOT_RELATIVE
from perdura.abi.execution.workdir_snapshot import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
    workdir_relative_path,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.workdir_traversal import (
    walk_workdir,
    workdir_snapshot_delta,
)
from perdura.primitive.identities import ContextId, RunId

from packages.perdura.tests.unit.infra.runtime.sandbox.test_exec_flow_handle_not_ready import (
    run_step,
)


def _delta(root: Path, previous, current):
    return workdir_snapshot_delta(root=str(root), previous=previous, current=current)


def _kinds(delta) -> dict[str, WorkdirChangeKind]:
    return {change.relative_path: change.kind for change in delta.changes}


def test_a_file_written_between_two_passes_is_added_with_its_size(
    tmp_path: Path,
) -> None:
    before = walk_workdir(str(tmp_path))
    (tmp_path / "made.txt").write_text("shell wrote this\n", encoding="utf-8")

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert _kinds(delta) == {"made.txt": WorkdirChangeKind.FILE_ADDED}
    (change,) = delta.changes
    assert change.size_bytes == len("shell wrote this\n")
    assert delta.available is True


def test_a_rewritten_file_of_a_different_size_is_modified(tmp_path: Path) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("one\n", encoding="utf-8")
    before = walk_workdir(str(tmp_path))
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert _kinds(delta) == {"notes.txt": WorkdirChangeKind.FILE_MODIFIED}


def test_a_deleted_file_is_removed_and_carries_no_size(tmp_path: Path) -> None:
    target = tmp_path / "gone.txt"
    target.write_text("here\n", encoding="utf-8")
    before = walk_workdir(str(tmp_path))
    target.unlink()

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    (change,) = delta.changes
    assert change.kind is WorkdirChangeKind.FILE_REMOVED
    assert change.size_bytes is None


def test_a_new_directory_appears_and_its_own_mtime_never_reports_a_change(
    tmp_path: Path,
) -> None:
    """A directory carries appearance, not mtime.

    A directory's mtime moves whenever a child is added or removed, so
    comparing it would report every parent of every written file as changed
    on top of the children that are already reported in their own right.
    """

    (tmp_path / "out").mkdir()
    before = walk_workdir(str(tmp_path))
    (tmp_path / "out" / "child.txt").write_text("x\n", encoding="utf-8")

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert _kinds(delta) == {"out/child.txt": WorkdirChangeKind.FILE_ADDED}


def test_a_directory_created_between_passes_is_reported(tmp_path: Path) -> None:
    before = walk_workdir(str(tmp_path))
    (tmp_path / "built").mkdir()

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert _kinds(delta) == {"built": WorkdirChangeKind.DIRECTORY_ADDED}


def test_the_skipped_trees_are_never_walked(tmp_path: Path) -> None:
    """No runtime-owned or build-noise write is ever the Step's own effect."""

    before = walk_workdir(str(tmp_path))
    for name in WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES:
        skipped = tmp_path / name / "nested"
        skipped.mkdir(parents=True)
        (skipped / "churn.txt").write_text("runtime wrote this\n", encoding="utf-8")
    (tmp_path / "visible.txt").write_text("agent wrote this\n", encoding="utf-8")

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert _kinds(delta) == {"visible.txt": WorkdirChangeKind.FILE_ADDED}
    assert PERDURA_ROOT_RELATIVE in WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES


def test_the_walk_stops_at_its_ceiling_and_declares_it(
    tmp_path: Path, monkeypatch
) -> None:
    """The ceiling is a bound on the walk, distinct from the message cap.

    Patched down rather than met with twenty thousand real files: the
    behaviour under test is that reaching the bound sets the flag and stops,
    which does not depend on where the bound is.
    """

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.workdir_traversal."
        "WORKDIR_TRAVERSAL_ENTRY_CEILING",
        4,
    )
    for index in range(20):
        (tmp_path / f"file-{index:02d}.txt").write_text("x\n", encoding="utf-8")

    snapshot = walk_workdir(str(tmp_path))

    assert snapshot.truncated is True
    assert len(snapshot.files) < 20
    assert WORKDIR_TRAVERSAL_ENTRY_CEILING == 20_000


def test_a_symlink_is_recorded_without_being_followed(tmp_path: Path) -> None:
    """A link into a skipped tree cannot smuggle that tree back in."""

    hidden = tmp_path / PERDURA_ROOT_RELATIVE
    hidden.mkdir()
    (hidden / "secret.txt").write_text("runtime owned\n", encoding="utf-8")
    before = walk_workdir(str(tmp_path))
    os.symlink(hidden, tmp_path / "link")

    delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))

    assert set(_kinds(delta)) == {"link"}
    assert _kinds(delta)["link"] is WorkdirChangeKind.FILE_ADDED


def test_no_previous_snapshot_reports_unavailable_rather_than_a_whole_workdir(
    tmp_path: Path,
) -> None:
    """The first Step of a residency has nothing to compare against.

    Reporting every seeded path as newly written would be the one answer
    worse than saying nothing: the workdir a Task starts from is not the
    Step's own effect.
    """

    (tmp_path / "seeded.txt").write_text("was already here\n", encoding="utf-8")

    delta = _delta(tmp_path, None, walk_workdir(str(tmp_path)))

    assert delta.available is False
    assert delta.changes == ()


def test_the_walk_tolerates_a_directory_it_cannot_read(tmp_path: Path) -> None:
    before = walk_workdir(str(tmp_path))
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "inside.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "readable.txt").write_text("y\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        delta = _delta(tmp_path, before, walk_workdir(str(tmp_path)))
    finally:
        locked.chmod(0o700)

    assert "readable.txt" in _kinds(delta)


def test_a_workdir_that_does_not_exist_walks_to_nothing() -> None:
    snapshot = walk_workdir("")

    assert snapshot.files == {}
    assert snapshot.directories == frozenset()
    assert snapshot.truncated is False


@pytest.mark.anyio
async def test_the_delta_root_is_resolved_so_a_captured_path_can_match_it(
    tmp_path: Path,
) -> None:
    """A symlinked workdir still matches the paths the capture layer records.

    Every path the interception layer records has been through
    `os.path.realpath`. On a host whose temporary root is a symlink -- macOS
    `/tmp` -> `/private/tmp` is the everyday case -- an unresolved root would
    match none of them and the receipt's consumer would find the entire
    capture side outside the workspace.
    """

    real_workdir = tmp_path / "real"
    real_workdir.mkdir()
    linked_workdir = tmp_path / "linked"
    os.symlink(real_workdir, linked_workdir)
    context = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir=str(linked_workdir),
    )
    await run_step(real_workdir, "pass", {}, context=context)
    (real_workdir / "written.txt").write_text("x\n", encoding="utf-8")
    result, _ = await run_step(real_workdir, "pass", {}, context=context)
    delta = WorkdirSnapshotDelta.model_validate(result["workdir_delta"])

    assert delta.root == os.path.realpath(str(linked_workdir))
    assert delta.available is True
    assert _kinds(delta) == {"written.txt": WorkdirChangeKind.FILE_ADDED}
    assert (
        workdir_relative_path(delta.root, str(real_workdir / "written.txt"))
        == "written.txt"
    )


def test_a_path_outside_the_workspace_is_refused_rather_than_reported() -> None:
    """The scope decision has one home, and it refuses rather than rewrites."""

    root = "/jobs/job-1/tasks/task-1/workdir"

    assert workdir_relative_path(root, f"{root}/out/report.md") == "out/report.md"
    assert workdir_relative_path(root, f"{root}/{PERDURA_ROOT_RELATIVE}/x") is None
    assert workdir_relative_path(root, "/jobs/job-1/tasks/task-1/runtime/m/x") is None
    assert workdir_relative_path("", f"{root}/out/report.md") is None
    assert workdir_relative_path(root, root) is None

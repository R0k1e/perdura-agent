"""A folder of the workspace that cannot be read is told, not taken as empty."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from perdura.infra.runtime.sandbox.workdir_traversal import (
    list_workdir,
    walk_workdir,
    workdir_snapshot_delta,
)
from perdura.kernel.execution.workspace_changes import (
    build_workspace_changes,
    render_workspace_changes,
)

pytestmark = pytest.mark.skipif(
    os.geteuid() == 0, reason="permissions do not bind a superuser"
)


def _workspace(root: Path) -> Path:
    closed = root / "work" / "closed"
    closed.mkdir(parents=True)
    (closed / "kept.txt").write_text("kept")
    (root / "work" / "open.txt").write_text("one")
    return closed


def test_a_folder_that_cannot_be_read_again_loses_no_file(tmp_path: Path) -> None:
    closed = _workspace(tmp_path)
    root = str(tmp_path / "work")
    before = walk_workdir(root)
    (tmp_path / "work" / "new.txt").write_text("new")
    closed.chmod(0)
    try:
        after = walk_workdir(root)
    finally:
        closed.chmod(0o700)

    for earlier, later, told in (
        (before, after, "1 added (new.txt added 3B)"),
        (after, walk_workdir(root), ""),
    ):
        changes = build_workspace_changes(
            (), workdir_snapshot_delta(root=root, previous=earlier, current=later)
        )
        assert changes is not None
        rendered = render_workspace_changes(changes)
        assert (
            rendered.removesuffix("workspace could not be compared fully").removesuffix(
                "; "
            )
            == told
        )
        assert changes.incomplete


def test_the_first_listing_says_that_a_folder_was_not_read(tmp_path: Path) -> None:
    closed = _workspace(tmp_path)
    assert not list_workdir(str(tmp_path / "work")).truncated
    closed.chmod(0)
    try:
        listing = list_workdir(str(tmp_path / "work"))
    finally:
        closed.chmod(0o700)
    assert [entry.path for entry in listing.entries] == ["closed/", "open.txt"]
    assert listing.truncated

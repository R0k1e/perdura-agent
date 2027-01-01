"""Bounded workspace listing walks only within its two-level ceiling."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest
from perdura.infra.runtime.sandbox.workdir_traversal import list_workdir
from perdura.kernel.execution.workdir_listing import (
    WORKDIR_LISTING_DIRECTORY_LIMIT,
    WORKDIR_LISTING_ENTRY_LIMIT,
    WORKDIR_LISTING_TOP_LEVEL_LIMIT,
)


class _CountingScandir:
    """Wrap os.scandir to count directories opened and entries yielded."""

    def __init__(
        self,
        real_scandir: Callable[
            [str], AbstractContextManager[Iterator[os.DirEntry[str]]]
        ],
        path: str,
        scanned_paths: list[str],
        counts: list[int],
    ) -> None:
        self._inner = real_scandir(path)
        self._counts = counts
        scanned_paths.append(os.path.realpath(path))

    def __enter__(self) -> _CountingScandir:
        self._entered = self._inner.__enter__()
        return self

    def __exit__(self, *args: object) -> None:
        self._inner.__exit__(None, None, None)

    def __iter__(self) -> Iterator[os.DirEntry[str]]:
        for entry in self._entered:
            self._counts[0] += 1
            yield entry


def test_list_workdir_never_walks_huge_folders_or_deep_subtrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for index in range(10):
        subdir = workspace / f"dir_{index:02d}"
        subdir.mkdir()
        if index in (0, 9):
            for file_index in range(500):
                (subdir / f"f_{file_index:04d}.txt").write_text("x", encoding="utf-8")
        else:
            (subdir / "only.txt").write_text("y", encoding="utf-8")
    deep = workspace / "dir_00" / "a_nested" / "deep"
    deep.mkdir(parents=True)
    (deep / "leaf.txt").write_text("z", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (workspace / "readme.md").write_text("hi", encoding="utf-8")

    scanned_paths: list[str] = []
    entry_count = [0]
    real_scandir = os.scandir

    def counting_scandir(path: str) -> object:
        return _CountingScandir(real_scandir, path, scanned_paths, entry_count)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    try:
        listing = list_workdir(str(workspace))
    finally:
        monkeypatch.setattr(os, "scandir", real_scandir)

    resolved_d09 = os.path.realpath(str(workspace / "dir_09"))
    resolved_nested = os.path.realpath(str(workspace / "dir_00" / "a_nested"))
    resolved_git = os.path.realpath(str(workspace / ".git"))

    assert resolved_d09 not in scanned_paths
    assert resolved_nested not in scanned_paths
    assert resolved_git not in scanned_paths
    assert len(scanned_paths) <= 1 + WORKDIR_LISTING_DIRECTORY_LIMIT
    # The workspace has 12 names, dir_00 has 501 and dir_01 to dir_07 one each.
    assert entry_count[0] == 12 + 501 + 7
    assert listing.truncated is False
    assert listing.entries_not_listed == 501 - WORKDIR_LISTING_ENTRY_LIMIT
    # dir_08, dir_09 and dir_00/a_nested.
    assert listing.folders_not_opened == 3

    paths = [entry.path for entry in listing.entries]
    assert "readme.md" in paths
    assert "dir_00/" in paths
    assert "dir_09/" in paths
    assert not any(path.startswith(".git") for path in paths)
    assert not any(path.startswith("dir_09/") and path != "dir_09/" for path in paths)
    d00_children = [
        path for path in paths if path.startswith("dir_00/") and path != "dir_00/"
    ]
    assert len(d00_children) == WORKDIR_LISTING_ENTRY_LIMIT


@pytest.mark.parametrize(
    ("folder", "shown"),
    [
        ("", WORKDIR_LISTING_TOP_LEVEL_LIMIT),
        ("data/", WORKDIR_LISTING_ENTRY_LIMIT),
    ],
    ids=["workspace", "folder-in-it"],
)
def test_a_large_folder_shows_its_first_names_by_the_alphabet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, shown: int
) -> None:
    (tmp_path / folder).mkdir(exist_ok=True)
    for index in range(1_000):
        (tmp_path / folder / f"f_{index:04d}.txt").touch()
    real_scandir = os.scandir

    @contextmanager
    def last_names_first(path: str) -> Iterator[Iterator[os.DirEntry[str]]]:
        with real_scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name, reverse=True))

    monkeypatch.setattr(os, "scandir", last_names_first)
    listing = list_workdir(str(tmp_path))
    monkeypatch.undo()

    files = [entry.path for entry in listing.entries if entry.path != folder]
    assert files == [f"{folder}f_{index:04d}.txt" for index in range(shown)]
    assert listing.entries_not_listed == 1_000 - shown
    assert listing.truncated is False

"""The first-admission workdir listing: what is listed and what is left out."""

from __future__ import annotations

from perdura.kernel.execution.workdir_listing import (
    WORKDIR_LISTING_DIRECTORY_LIMIT,
    WORKDIR_LISTING_ENTRY_LIMIT,
    WORKDIR_LISTING_TOP_LEVEL_LIMIT,
    bound_workdir_listing,
)


def test_the_listing_names_top_level_paths_and_one_extra_level() -> None:
    listing = bound_workdir_listing(
        files=("scene.png", "notes/brief.md", "skills/demo/SKILL.md"),
        directories=("notes", "skills", "skills/demo"),
        truncated=False,
    )

    paths = [entry.path for entry in listing.entries]
    assert paths == ["notes/", "scene.png", "skills/", "notes/brief.md", "skills/demo/"]
    assert listing.entries_not_listed == 1


def test_an_entry_is_a_path_and_nothing_else() -> None:
    """INPUT-DECL-001: no entry states where it came from, at any depth."""

    listing = bound_workdir_listing(
        files=("a.txt", "d/b.txt"),
        directories=("d",),
        truncated=False,
    )

    assert {entry.path for entry in listing.entries} == {"a.txt", "d/", "d/b.txt"}
    assert {
        field for entry in listing.entries for field in type(entry).model_fields
    } == {"path"}


def test_the_top_level_has_one_bound_for_files_and_directories() -> None:
    """INPUT-DECL-005: twenty-four files and eight directories are listed whole."""

    files = tuple(f"file-{index:02d}.txt" for index in range(24))
    directories = tuple(f"dir-{index:02d}" for index in range(8))

    listing = bound_workdir_listing(
        files=files,
        directories=directories,
        truncated=False,
    )

    assert WORKDIR_LISTING_TOP_LEVEL_LIMIT == len(files) + len(directories)
    assert {entry.path for entry in listing.entries} == {
        *files,
        *(f"{directory}/" for directory in directories),
    }
    assert listing.entries_not_listed == 0


def test_a_top_level_over_its_bound_states_how_many_it_left_out() -> None:
    """INPUT-DECL-005: a file and a directory over the bound are both counted."""

    files = tuple(
        f"file-{index:02d}.txt" for index in range(WORKDIR_LISTING_TOP_LEVEL_LIMIT)
    )

    one_more_file = bound_workdir_listing(
        files=(*files, "zzz.txt"),
        directories=(),
        truncated=False,
    )
    one_more_directory = bound_workdir_listing(
        files=files,
        directories=("zzz",),
        truncated=False,
    )

    for listing in (one_more_file, one_more_directory):
        assert [entry.path for entry in listing.entries] == list(files)
        assert listing.entries_not_listed == 1


def test_the_listing_states_its_own_budget() -> None:
    children = tuple(
        f"a-notes/file-{index:02d}.txt"
        for index in range(WORKDIR_LISTING_ENTRY_LIMIT + 3)
    )
    directories = (
        "a-notes",
        *(f"dir-{index:02d}" for index in range(WORKDIR_LISTING_DIRECTORY_LIMIT + 2)),
    )

    listing = bound_workdir_listing(
        files=children,
        directories=directories,
        truncated=True,
    )

    listed_children = [
        entry.path
        for entry in listing.entries
        if entry.path.startswith("a-notes/file-")
    ]
    assert listed_children == list(children[:WORKDIR_LISTING_ENTRY_LIMIT])
    assert listing.entries_not_listed == 3
    assert listing.truncated is True

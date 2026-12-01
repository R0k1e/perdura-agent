"""Caller-resolved listing of the paths already in me.workspace at first admission.

The host walks; `StartTask` carries this shape so the kernel decision that
mints `run.opening_brief` performs no I/O. The budget lives here,
named by this observation rather than borrowed from the write-receipt table.

A path is listed as a path, and a directory carries a trailing slash. No type,
no size and no statement of where a path came from is recorded: a path that
was present is not thereby an input.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, Field

WORKDIR_LISTING_TOP_LEVEL_LIMIT = 32
WORKDIR_LISTING_ENTRY_LIMIT = 8
WORKDIR_LISTING_DIRECTORY_LIMIT = 8
WORKDIR_LISTING_PATH_BYTE_LIMIT = 160


class WorkdirListingEntry(BaseModel):
    """One workdir-relative path the first-admission walk listed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)


class WorkdirListing(BaseModel):
    """What me.workspace already held, bounded, for one first admission."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[WorkdirListingEntry, ...] = ()
    entries_not_listed: int = Field(default=0, ge=0)
    truncated: bool = False


def _path_fits(path: str) -> bool:
    return len(path.encode("utf-8")) <= WORKDIR_LISTING_PATH_BYTE_LIMIT


def bound_workdir_listing(
    *,
    files: Iterable[str],
    directories: Iterable[str],
    truncated: bool,
) -> WorkdirListing:
    """Project one walk onto the two-level listing the Agent reads.

    Eligible rows are depth 0 (top-level) and depth 1 (one extra level under a
    top-level directory). Deeper paths are not listed; they count as not
    listed so a cut and a short tree never read the same. The top level has
    one bound for files and directories alike, and each listed directory has
    its own.
    """

    file_set = frozenset(files)
    directory_set = frozenset(directories)
    top_files = tuple(path for path in file_set if "/" not in path)
    top_dirs = tuple(path for path in directory_set if "/" not in path)
    not_listed = sum(1 for path in top_files if not _path_fits(path)) + sum(
        1 for path in top_dirs if not _path_fits(f"{path}/")
    )
    top_level = _sorted_level(
        files=tuple(path for path in top_files if _path_fits(path)),
        directories=tuple(path for path in top_dirs if _path_fits(f"{path}/")),
    )
    listed_top = top_level[:WORKDIR_LISTING_TOP_LEVEL_LIMIT]
    not_listed += len(top_level) - len(listed_top)
    listed_directories = tuple(
        entry.path.removesuffix("/") for entry in listed_top if entry.path.endswith("/")
    )[:WORKDIR_LISTING_DIRECTORY_LIMIT]
    listed_directory_set = frozenset(listed_directories)
    entries = list(listed_top)
    for directory in listed_directories:
        prefix = f"{directory}/"
        child_files = tuple(
            path
            for path in file_set
            if path.startswith(prefix) and path.count("/") == 1
        )
        child_dirs = tuple(
            path
            for path in directory_set
            if path.startswith(prefix) and path.count("/") == 1
        )
        not_listed += sum(1 for path in child_files if not _path_fits(path)) + sum(
            1 for path in child_dirs if not _path_fits(f"{path}/")
        )
        children = _sorted_level(
            files=tuple(path for path in child_files if _path_fits(path)),
            directories=tuple(path for path in child_dirs if _path_fits(f"{path}/")),
        )
        kept = children[:WORKDIR_LISTING_ENTRY_LIMIT]
        not_listed += len(children) - len(kept)
        entries.extend(kept)
    for directory in directory_set:
        if "/" in directory or directory in listed_directory_set:
            continue
        prefix = f"{directory}/"
        not_listed += sum(
            1 for path in file_set if path.startswith(prefix) and path.count("/") == 1
        )
        not_listed += sum(
            1
            for path in directory_set
            if path.startswith(prefix) and path.count("/") == 1
        )
    deeper = sum(1 for path in file_set if path.count("/") >= 2) + sum(
        1 for path in directory_set if path.count("/") >= 2
    )
    return WorkdirListing(
        entries=tuple(entries),
        entries_not_listed=not_listed + deeper,
        truncated=truncated,
    )


def _sorted_level(
    *,
    files: Iterable[str],
    directories: Iterable[str],
) -> tuple[WorkdirListingEntry, ...]:
    entries = (
        *(WorkdirListingEntry(path=path) for path in files),
        *(WorkdirListingEntry(path=f"{path}/") for path in directories),
    )
    return tuple(sorted(entries, key=lambda entry: entry.path))


__all__ = [
    "WORKDIR_LISTING_DIRECTORY_LIMIT",
    "WORKDIR_LISTING_ENTRY_LIMIT",
    "WORKDIR_LISTING_PATH_BYTE_LIMIT",
    "WORKDIR_LISTING_TOP_LEVEL_LIMIT",
    "WorkdirListing",
    "WorkdirListingEntry",
    "bound_workdir_listing",
]

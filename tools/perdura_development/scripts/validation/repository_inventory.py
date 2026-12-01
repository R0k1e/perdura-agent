"""Read the repository's tracked and non-ignored working-tree paths."""

from __future__ import annotations

import argparse
import json
from enum import StrEnum
from pathlib import Path

if __package__:
    from .git_command import git_output_bytes, run_git
else:
    from git_command import git_output_bytes, run_git


class RepositoryInventoryError(RuntimeError):
    """The repository path inventory could not be read from Git."""


class RepositoryInventoryView(StrEnum):
    WORKTREE = "worktree"
    INDEX = "index"
    HEAD = "head"


def repository_inventory(
    repository: Path,
    *,
    view: RepositoryInventoryView = RepositoryInventoryView.WORKTREE,
) -> tuple[str, ...]:
    """Return repository-relative tracked and non-ignored untracked paths.

    Git owns this inventory. Consumers may filter the returned relative paths,
    but they must not rediscover repository content through filesystem walks.
    """

    resolved_repository = repository.resolve()
    arguments = (
        ("ls-tree", "-rz", "--name-only", "HEAD")
        if view is RepositoryInventoryView.HEAD
        else (
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        )
    )
    completed = run_git(resolved_repository, *arguments)
    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        raise RepositoryInventoryError(
            f"location=repository_inventory.repository_inventory "
            f"cause=Git inventory failed context=repository={resolved_repository} "
            f"stderr={stderr!r} expected=a readable Git worktree"
        )
    candidates = tuple(
        item.decode("utf-8") for item in completed.stdout_bytes.split(b"\0") if item
    )
    if view in {RepositoryInventoryView.INDEX, RepositoryInventoryView.HEAD}:
        return tuple(sorted(candidates))
    return tuple(
        sorted(
            relative
            for relative in candidates
            if (resolved_repository / relative).exists()
        )
    )


def repository_head_regular_files(repository: Path) -> tuple[str, ...]:
    """Return committed regular-file paths, excluding symlinks and submodules."""
    output = git_output_bytes(repository, "ls-tree", "-rz", "HEAD")
    paths: list[str] = []
    for entry in output.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, _, _ = metadata.split(b" ", 2)
        if mode in {b"100644", b"100755"}:
            paths.append(path.decode("utf-8"))
    return tuple(sorted(paths))


def repository_head_blobs(repository: Path, paths: tuple[str, ...]) -> dict[str, bytes]:
    """Read named committed blobs without importing or executing their content."""
    output = git_output_bytes(
        repository,
        "cat-file",
        "--batch",
        input_bytes="".join(f"HEAD:{path}\n" for path in paths).encode(),
    )
    blobs: dict[str, bytes] = {}
    offset = 0
    for path in paths:
        end = output.index(b"\n", offset)
        size = int(output[offset:end].split()[-1])
        offset = end + 1
        blobs[path] = output[offset : offset + size]
        offset += size + 1
    return blobs


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument(
        "--view",
        type=RepositoryInventoryView,
        choices=tuple(RepositoryInventoryView),
        default=RepositoryInventoryView.WORKTREE,
    )
    arguments = parser.parse_args()
    print(json.dumps(repository_inventory(arguments.repository, view=arguments.view)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

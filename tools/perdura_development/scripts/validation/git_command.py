"""The one runner of git for the delivery and validation scripts.

A leaf: it imports only the standard library and anyio and never a script, so
a script reaches it as `git_command` or as `validation.git_command` and either
spelling runs the same code. A caller renders `GitCommandError` in its own
failure shape at its own boundary.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import anyio


@dataclass(frozen=True)
class GitResult:
    """One finished git process."""

    returncode: int
    stdout_bytes: bytes
    stderr: str

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode("utf-8", errors="replace")


class GitCommandError(RuntimeError):
    """A git process that exited non-zero, with what it said."""

    def __init__(
        self, repository: Path | None, arguments: Sequence[str], result: GitResult
    ) -> None:
        self.repository = repository
        self.arguments = tuple(arguments)
        self.returncode = result.returncode
        self.stderr = result.stderr
        super().__init__(
            f"git {' '.join(self.arguments)} failed: repository={repository} "
            f"exit={result.returncode} stderr={result.stderr.strip()!r}"
        )


def run_git(
    repository: Path | None,
    *arguments: str,
    input_bytes: bytes | None = None,
    environment: Mapping[str, str] | None = None,
) -> GitResult:
    """Run git in `repository` (or the current directory) and return its result."""
    location = () if repository is None else ("-C", os.fspath(repository))
    completed = anyio.run(
        partial(
            anyio.run_process,
            ("git", *location, *arguments),
            check=False,
            input=input_bytes,
            env=None if environment is None else dict(environment),
        )
    )
    return GitResult(
        returncode=completed.returncode,
        stdout_bytes=completed.stdout,
        stderr=completed.stderr.decode("utf-8", errors="replace"),
    )


def git_output_bytes(
    repository: Path | None,
    *arguments: str,
    input_bytes: bytes | None = None,
    environment: Mapping[str, str] | None = None,
) -> bytes:
    """The raw stdout of a git command that must succeed."""
    result = run_git(
        repository, *arguments, input_bytes=input_bytes, environment=environment
    )
    if result.returncode != 0:
        raise GitCommandError(repository, arguments, result)
    return result.stdout_bytes


def git_output(
    repository: Path | None,
    *arguments: str,
    input_bytes: bytes | None = None,
    environment: Mapping[str, str] | None = None,
) -> str:
    """The stdout of a git command that must succeed."""
    return git_output_bytes(
        repository, *arguments, input_bytes=input_bytes, environment=environment
    ).decode("utf-8", errors="replace")


def changed_paths(
    repository: Path | None,
    *revisions: str,
    no_renames: bool = False,
    diff_filter: str | None = None,
    pathspec: Sequence[str] = (),
) -> tuple[str, ...]:
    """The paths `git diff --name-only <revisions>` reports, in its order."""
    arguments = ["diff", "--name-only"]
    if no_renames:
        arguments.append("--no-renames")
    if diff_filter is not None:
        arguments.append(f"--diff-filter={diff_filter}")
    arguments.extend(revisions)
    if pathspec:
        arguments.extend(("--", *pathspec))
    return tuple(git_output(repository, *arguments).splitlines())

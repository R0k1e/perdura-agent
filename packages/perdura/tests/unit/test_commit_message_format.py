"""Exercise the commit message checker against Git's staged and committed trees."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_CHECKER = (
    Path(__file__).resolve().parents[4]
    / ".github/ci/checks/check_commit_message_format.py"
)
_MESSAGE = (
    "chore(ci): integrate the branch\n\nChanges:\n- Retire the obsolete fixture file.\n"
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Build staged changes and merge history in the test's disposable Git repository.",
)
def _git(repo: Path, *arguments: str, **environment: str) -> None:
    subprocess.run(  # noqa: S603  # nosec B603 - fixed test commands
        ["git", *arguments],  # noqa: S607  # nosec B607 - Git from the test toolchain
        cwd=repo,
        env=subprocess_environment(**environment),
        check=True,
        capture_output=True,
        text=True,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Run the local commit message checker against a disposable Git repository.",
)
@pytest.mark.parametrize(
    ("context", "expected"),
    [
        ("ordinary", 1),
        ("alternate-index", 1),
        ("pending-merge", 0),
        ("signetum-preflight", 0),
        ("committed-merge", 0),
        ("committed-deletion", 1),
    ],
)
def test_removes_requirement(tmp_path: Path, context: str, expected: int) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", str(tmp_path / "empty-hooks"))
    (repo / "obsolete").touch()
    _git(repo, "add", "obsolete")
    _git(repo, "commit", "-m", "base")
    _git(repo, "switch", "-c", "source")
    _git(repo, "rm", "obsolete")
    _git(repo, "commit", "-m", "remove obsolete file")
    _git(repo, "switch", "main")

    message_path = tmp_path / "message"
    ref_args: list[str] = []
    environment: dict[str, str] = {}
    if context == "ordinary":
        _git(repo, "rm", "obsolete")
    elif context in {"alternate-index", "signetum-preflight"}:
        state_root = repo / ".git" / "signetum"
        operations = state_root / "operations"
        operations.mkdir(parents=True)
        environment["GIT_INDEX_FILE"] = str(state_root / ".index-test")
        _git(repo, "read-tree", "source", **environment)
        if context == "signetum-preflight":
            message_path = operations / ".message-test"
    elif context == "committed-deletion":
        ref_args = ["--ref=source"]
    else:
        _git(repo, "merge", "--no-ff", "--no-commit", "source")
        if context == "committed-merge":
            _git(repo, "commit", "-m", "merge source")
            ref_args = ["--ref=HEAD"]

    message_path.write_text(_MESSAGE, encoding="utf-8")
    completed = subprocess.run(  # noqa: S603  # nosec B603 - repository checker
        [sys.executable, str(_CHECKER), str(message_path), *ref_args],
        cwd=repo,
        env=subprocess_environment(**environment),
        check=False,
        capture_output=True,
    )
    assert completed.returncode == expected, completed.stderr

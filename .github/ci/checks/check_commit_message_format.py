#!/usr/bin/env python3
"""Enforce Conventional Commits subject format (commit-msg gate).

Runs from the automatically prepared shared ``commit-msg`` hook, the Agent
commit wrapper, optional pre-commit stages and static validation. It rejects
commits whose subject line does not match:

    <type>(<scope>)?: <subject>

with ``type`` drawn from the fixed Conventional Commits vocabulary used across
this repo's history (feat/fix/refactor/docs/test/chore/perf/build/ci/style/
revert/plan/prompt), and rejects known low-information subjects ("1", "WIP", "fix bugs",
"update", ...) even if they happen to carry a valid type prefix (e.g.
``chore: wip``). Merge commits (``Merge ...``) and ``git revert``-generated
commits (subject starting with ``Revert "``) are exempt, since their subject
format is dictated by git itself, not by the author.

Usage:
    check_commit_message_format.py <commit-msg-file>
        Invoked by the shared hook or pre-commit at the ``commit-msg`` stage.
        Outside a merge, staged deletions require a ``Removes:`` section.
        Git marks pending merges with ``MERGE_HEAD``. Signetum 0.9.5
        merge preflight is recognized by its paired temporary message and
        index paths under the repository's Signetum state directory.

    check_commit_message_format.py --range=<base>..<tip>
        Invoked by `quality_gate.sh` to judge non-merge commits beyond the
        member's recorded base or the published delivery branch, each by its own
        message and diff. Only commits whose committer date is at or after
        the declared rule effective datetime are judged; earlier commits
        are reported as not judged.

    check_commit_message_format.py --range=<base>..<tip> --first-parent
        Member scope: judge its own first-parent non-merge commits, excluding
        history imported through synchronization merges.

    check_commit_message_format.py --range=<base>..<tip> --require-signoff
        Invoked by hosted CI for pull request commits only. Every non-merge
        commit must also carry a Developer Certificate of Origin trailer,
        ``Signed-off-by: <author name> <author email>``, naming its author.
        Local hooks and maintainer gates never pass this option.

    check_commit_message_format.py <commit-msg-file> --ref=<commit>
        Invoked by ``quality_gate.sh`` (``authorities.commit_message``) to
        judge an already-committed message on the frozen tree the gate
        checks, where the staged index is empty regardless of what the
        commit did. Whether a ``Removes:`` section is required is read from
        ``<commit>``'s own diff against its parent instead. Commits with
        multiple parents are exempt from the deletion-driven requirement.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

RANGE_RULE_EFFECTIVE_AT = datetime.fromisoformat("2026-10-26T19:36:00+08:00")

_TYPES = (
    "feat",
    "fix",
    "refactor",
    "docs",
    "test",
    "chore",
    "perf",
    "build",
    "ci",
    "style",
    "revert",
    "plan",
    "prompt",
)

# type(optional-scope): subject -- scope has no spaces/colons; subject non-empty.
_CONVENTIONAL_COMMIT = re.compile(
    r"^(?P<type>" + "|".join(_TYPES) + r")(\((?P<scope>[^()\s]+)\))?: (?P<subject>.+)$"
)

_MERGE_COMMIT = re.compile(r"^Merge\b")
_REVERT_COMMIT = re.compile(r'^Revert "')

# Low-information subjects banned outright by the repository's
# change-management rule, regardless of whether a valid type prefix is
# present. Matched against the text after "type(scope): " (or the whole
# subject if no prefix matches).
_BANNED_SUBJECTS = frozenset(
    {
        "1",
        "wip",
        "fix bugs",
        "fix bug",
        "update",
        "updates",
        "changes",
        "misc",
        "stuff",
        "asdf",
        "test",
        "tmp",
        "temp",
        ".",
    }
)

_EXPECTED_FORMAT = "<type>(<scope>): <subject>, type in {" + ", ".join(_TYPES) + "}"
_SECTION = re.compile(r"^(?P<name>Changes|Removes):\s*$")
_BULLET = re.compile(r"^-\s+(?P<text>\S.*)$")
_PLAN_PATH = re.compile(
    r"(?:^|[\s`(])(?:plans/[A-Za-z0-9._/-]+|changes/[A-Za-z0-9._-]+/plans/[A-Za-z0-9._/-]+)\.md\b"
)
_VAGUE_BULLETS = frozenset({"update files", "fix issues", "make changes"})


def _banned_reason(subject_text: str) -> str | None:
    normalized = subject_text.strip().lower().rstrip(".!")
    if normalized in _BANNED_SUBJECTS:
        return f"subject text {subject_text!r} is a banned low-information placeholder"
    return None


def check_subject(subject: str) -> str | None:
    """Return an error message if `subject` is rejected, else None."""
    if _MERGE_COMMIT.match(subject) or _REVERT_COMMIT.match(subject):
        return None

    match = _CONVENTIONAL_COMMIT.match(subject)
    if match is None:
        return (
            f"check_commit_message_format: subject {subject!r} does not match "
            f"Conventional Commits format -- expected {_EXPECTED_FORMAT} "
            f"(context: first non-empty line of the commit message)"
        )

    reason = _banned_reason(match.group("subject"))
    if reason is not None:
        return (
            f"check_commit_message_format: subject {subject!r} rejected -- {reason} "
            f"(context: git history is first-class agent-development context; "
            f"describe what changed and why, e.g. "
            f"'fix(kernel): stop dropping cancelled-task status')"
        )

    return None


def _sections(lines: list[str]) -> dict[str, tuple[str, ...]]:
    collected: dict[str, list[str]] = {}
    active: str | None = None
    for line in lines:
        section = _SECTION.match(line.strip())
        if section is not None:
            active = section.group("name")
            collected.setdefault(active, [])
            continue
        bullet = _BULLET.match(line.strip())
        if bullet is not None and active is not None:
            collected[active].append(bullet.group("text").strip())
            continue
        if line.strip() and not re.match(r"^[A-Za-z][A-Za-z-]*:\s+\S", line):
            active = None
    return {name: tuple(items) for name, items in collected.items()}


def _specific_bullet_error(section: str, bullets: tuple[str, ...]) -> str | None:
    if not 1 <= len(bullets) <= 5:
        return (
            f"check_commit_message_format: {section}: requires one to five "
            f"specific bullets; actual={len(bullets)}"
        )
    for bullet in bullets:
        normalized = bullet.lower().rstrip(".!")
        if normalized in _VAGUE_BULLETS or len(normalized.split()) < 4:
            return (
                f"check_commit_message_format: {section}: bullet {bullet!r} is "
                "too vague; name the concrete behavior, authority, or path changed"
            )
    return None


def check_message(message: str, staged_removals: bool) -> str | None:
    non_comment_lines = [
        line for line in message.splitlines() if not line.startswith("#")
    ]
    subject = next((line for line in non_comment_lines if line.strip()), "")
    if not subject:
        return (
            "check_commit_message_format: commit message has no non-empty subject "
            f"line (expected {_EXPECTED_FORMAT})"
        )
    subject_error = check_subject(subject)
    if subject_error is not None:
        return subject_error
    if _MERGE_COMMIT.match(subject) or _REVERT_COMMIT.match(subject):
        return None
    for line in non_comment_lines:
        if line.startswith("Delivers:"):
            continue
        if _PLAN_PATH.search(line):
            return (
                "check_commit_message_format: ordinary narrative cites a temporary "
                f"plan path; line={line!r}; use the Delivers: trailer only"
            )
    sections = _sections(non_comment_lines[1:])
    changes = sections.get("Changes", ())
    changes_error = _specific_bullet_error("Changes", changes)
    if changes_error is not None:
        return changes_error
    removes = sections.get("Removes", ())
    if staged_removals:
        removes_error = _specific_bullet_error("Removes", removes)
        if removes_error is not None:
            return removes_error
    return None


def _is_pending_merge(message_path: Path) -> bool:
    git_paths = subprocess.run(
        ["git", "rev-parse", "--git-path", "MERGE_HEAD", "--git-common-dir"],
        check=False,
        capture_output=True,
        text=True,
    )
    if git_paths.returncode != 0:
        return False
    merge_head, common_dir = git_paths.stdout.splitlines()
    if Path(merge_head).is_file():
        return True

    index_name = os.environ.get("GIT_INDEX_FILE")
    if not index_name:
        return False
    # Signetum 0.9.5 runs preflight before starting the merge and supplies
    # no parent metadata. Match both paths so ordinary alternate indexes
    # still receive the deletion check.
    state_root = Path(common_dir).resolve() / "signetum"
    index_path = Path(index_name).resolve()
    message_path = message_path.resolve()
    return (
        index_path.parent == state_root
        and index_path.name.startswith(".index-")
        and index_path.is_file()
        and message_path.parent == state_root / "operations"
        and message_path.name.startswith(".message-")
    )


def _has_staged_removals() -> bool:
    completed = subprocess.run(
        ["git", "diff", "--cached", "--quiet", "--diff-filter=D"],
        check=False,
        capture_output=True,
    )
    return completed.returncode == 1


def _has_committed_removals(
    ref: str,
) -> Annotated[
    bool,
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only git diff --quiet inspects the named commit deletion metadata; references are separate argv data.",
    ),
]:
    """Return True when `ref`'s own diff against its parent deletes a path.

    Mirrors `_has_staged_removals` for a gate run over an already-committed
    tree, where the staged index is empty independent of what `ref` did. A
    ref with no resolvable parent (a repository's root commit) cannot have
    deleted a tracked path, so an unresolved parent reports False rather than
    surfacing a diff error.
    """
    completed = subprocess.run(
        ["git", "diff", "--quiet", "--diff-filter=D", f"{ref}~1..{ref}"],
        check=False,
        capture_output=True,
    )
    return completed.returncode == 1


def _git_format(
    commit: str, format_string: str
) -> Annotated[
    str,
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only git log reads the named commit with an explicit format argument; no shell or installer is invoked.",
    ),
]:
    return subprocess.run(
        ["git", "log", "-1", f"--format={format_string}", commit],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def signoff_error(commit: str) -> str | None:
    """Return an error unless `commit` is signed off by its own author."""
    author = _git_format(commit, "%an <%ae>").strip()
    signers = {
        line.strip()
        for line in _git_format(
            commit, "%(trailers:key=Signed-off-by,valueonly,unfold)"
        ).splitlines()
        if line.strip()
    }
    if author in signers:
        return None
    return (
        f"check_commit_message_format: commit is not signed off by its author; "
        f"author={author!r} signed_off_by={sorted(signers)!r} "
        "expected='Signed-off-by: <author name> <author email>' trailer "
        "(git commit --signoff); see CONTRIBUTING.md"
    )


def check_range(
    revision_range: str, *, first_parent: bool = False, require_signoff: bool = False
) -> Annotated[
    tuple[str, ...],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The range check executes only git rev-list and git log metadata queries for its exact commit range.",
    ),
]:
    """Judge eligible non-merge commits by their own message and diff."""
    effective_timestamp = int(RANGE_RULE_EFFECTIVE_AT.timestamp())
    listed = subprocess.run(
        [
            "git",
            "rev-list",
            "--no-merges",
            "--reverse",
            "--timestamp",
            *(("--first-parent",) if first_parent else ()),
            revision_range,
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    errors: list[str] = []
    for entry in listed.stdout.splitlines():
        timestamp, commit = entry.split()
        if require_signoff:
            unsigned = signoff_error(commit)
            if unsigned is not None:
                errors.append(f"commit={commit[:12]} {unsigned}")
        if int(timestamp) < effective_timestamp:
            print(
                f"commit={commit[:12]} not judged: committer date precedes "
                f"rule effective datetime {RANGE_RULE_EFFECTIVE_AT.isoformat()}",
                file=sys.stderr,
            )
            continue
        message = subprocess.run(
            ["git", "log", "-1", "--format=%B", commit],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        error = check_message(message, _has_committed_removals(commit))
        if error is not None:
            errors.append(f"commit={commit[:12]} {error}")
    return tuple(errors)


def main(argv: list[str]) -> int:
    ref: str | None = None
    revision_range: str | None = None
    first_parent = False
    require_signoff = False
    positional: list[str] = []
    for argument in argv[1:]:
        if argument == "--first-parent":
            first_parent = True
            continue
        if argument == "--require-signoff":
            require_signoff = True
            continue
        if argument.startswith("--ref="):
            ref = argument.removeprefix("--ref=")
            continue
        if argument.startswith("--range="):
            revision_range = argument.removeprefix("--range=")
            continue
        positional.append(argument)

    if revision_range is not None and not positional and ref is None:
        errors = check_range(
            revision_range,
            first_parent=first_parent,
            require_signoff=require_signoff,
        )
        for error in errors:
            print(error, file=sys.stderr)
        return 1 if errors else 0

    if first_parent or require_signoff:
        print(
            "--first-parent and --require-signoff require --range=<base>..<tip>",
            file=sys.stderr,
        )
        return 2

    if len(positional) != 1:
        program = Path(argv[0]).name if argv else "check_commit_message_format.py"
        print(
            f"{program}: expected exactly 1 positional argument (commit-msg "
            f"file path) and an optional --ref=<commit>, got "
            f"{len(positional)} positional argument(s)",
            file=sys.stderr,
        )
        return 2

    msg_path = Path(positional[0])
    if not msg_path.is_file():
        print(
            f"check_commit_message_format: commit-msg file not found: {msg_path}",
            file=sys.stderr,
        )
        return 2

    message = msg_path.read_text(encoding="utf-8")
    if ref is None:
        requires_removes = not _is_pending_merge(msg_path) and _has_staged_removals()
    else:
        is_merge = len(_git_format(ref, "%P").split()) > 1
        requires_removes = not is_merge and _has_committed_removals(ref)
    error = check_message(message, requires_removes)
    if error is not None:
        print(error, file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

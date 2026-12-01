#!/usr/bin/env python3
"""Reject commits that resurrect a stale working tree or remove paths silently.

A worktree whose working directory lags its own branch pointer records, when
committed wholesale, a reversal of every file trunk advanced in the meantime and
a deletion of every file trunk added. The tree that results is internally
consistent -- contract, test, and implementation regress together -- so every
downstream gate passes it and every downstream merge faithfully transmits it.
CI verifies that a tree is self-consistent; nothing verified that it is
monotonic with respect to history. This gate does.

Two checks, both evaluated against the commit's parent and that parent's
ancestry:

1. Working-tree freshness. A commit must not reinstate a superseded working
   tree. For every strict ancestor ``A`` of the parent ``P`` the gate measures
   the work trunk did between ``A`` and ``P`` -- the paths on which ``A`` and
   ``P`` disagree -- and how much of that work the commit hands back to ``A``.
   Reinstating a majority of it is not something editing produces; it is the
   signature of a directory that was still sitting at ``A``. A deliberate
   restore touches a sliver of that surface and passes.

2. Removal declaration. Every path a commit deletes must be named by a
   ``Removes-Path:`` trailer in its message. A stale tree deletes silently,
   because the author never saw the file; a deliberate removal is named. The
   symmetric ``Restores-Path:`` trailer declares content deliberately taken
   from an older revision, which is what a genuine recovery commit does.

The declaration lives in the commit message rather than in a checked-in
allowlist so that it is per-commit, self-retiring, and auditable from
``git log`` forever. Declarations are exact repository-relative paths: a
wholesale escape hatch would reintroduce the wholesale habit that causes this
defect in the first place.

Usage:
    check_no_silent_rewind.py --commit-msg <file>   # commit-msg hook: index vs HEAD
    check_no_silent_rewind.py --base <rev>          # audit <rev>..HEAD
    check_no_silent_rewind.py --commit <rev>        # audit one existing commit

Exit 0 = clean. Exit 1 = findings. Exit 2 = usage or repository error.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]

# How far back a stale working directory is searched for. A tree that lags its
# branch by more than this is no longer the failure mode guarded here (its
# merge base, not its content, is the anomaly), and the bound keeps the scan
# proportional to the size of the commit under inspection.
BASELINE_SEARCH_DEPTH = 500

# A resurrected tree hands back many paths at once. Below this count a rewind is
# ordinary editing -- a one- or two-file restore that review can see -- and the
# ratio below has too small a denominator to mean anything.
MIN_SNAPSHOT_PATHS = 10

# Share of the trunk work done since the baseline that the commit hands back.
# Measured separation on the incident this gate was built from: the stale
# snapshot reinstated 102 of 125 paths (81.6%); the deliberate API withdrawal on
# the same trunk reinstated 9 of 1122 (0.8%).
SNAPSHOT_MAJORITY = 0.5

# Ancestors that clear MIN_SNAPSHOT_PATHS are adjacent snapshots of the same
# incident; the strongest is reported. Ranking by hit count first keeps the
# reported baseline stable while bounding the second-phase diff cost.
MAX_BASELINE_CANDIDATES = 32

REMOVES_TRAILER = "Removes-Path:"
RESTORES_TRAILER = "Restores-Path:"

# Marks a commit header inside a `git log --name-only` stream. It must be a
# character `str.splitlines` does not treat as a line boundary, which rules out
# the ASCII separators \x1c-\x1e that would otherwise be the obvious choice.
_LOG_RECORD_MARKER = "\x01"

# Every commit named in a finding is abbreviated here rather than by git's own
# `%h`, whose width adapts to repository size: a diagnostic that is grepped and
# pasted between machines must not change shape with the object count.
SHORT_SHA_LENGTH = 9


def _short(sha: str) -> str:
    return sha[:SHORT_SHA_LENGTH]


class CheckName(StrEnum):
    FRESHNESS = "working-tree-freshness"
    REMOVAL_DECLARATION = "removal-declaration"


class GitInvocationError(RuntimeError):
    """A git command the gate depends on failed or is unusable."""


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    check: CheckName
    location: str
    cause: str
    context: str

    def render(self) -> str:
        return (
            f"check_no_silent_rewind[{self.check.value}]: "
            f"location={self.location} cause={self.cause} context={self.context}"
        )


class Options(BaseModel):
    model_config = ConfigDict(frozen=True)

    repo_root: Path
    commit_msg: Path | None
    amend_msg: Path | None
    commit: str | None
    base: str | None


class Baseline(BaseModel):
    """An ancestor whose working tree the candidate commit reinstates."""

    model_config = ConfigDict(frozen=True)

    commit: str
    trunk_work_paths: int
    rewound_content: tuple[str, ...]
    rewound_absence: tuple[str, ...]

    @property
    def rewound_total(self) -> int:
        return len(self.rewound_content) + len(self.rewound_absence)

    @property
    def share(self) -> float:
        if self.trunk_work_paths == 0:
            return 0.0
        return self.rewound_total / self.trunk_work_paths


class Candidate(BaseModel):
    """The tree under inspection, expressed against its parent."""

    model_config = ConfigDict(frozen=True)

    label: str
    parent: str
    message: str


class Git:
    """Read-only git access. Every method observes; none mutates."""

    def __init__(self, repo_root: Path) -> None:
        executable = shutil.which("git")
        if executable is None:
            raise GitInvocationError(
                "check_no_silent_rewind: git executable not found on PATH "
                f"(context: repo_root={repo_root})"
            )
        self._executable = executable
        self._repo_root = repo_root

    def run(self, arguments: Sequence[str], stdin: str | None = None) -> str:
        command = [self._executable, "-C", str(self._repo_root), *arguments]
        completed = subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise GitInvocationError(
                f"check_no_silent_rewind: git {' '.join(arguments)} failed with "
                f"exit {completed.returncode} (context: repo_root={self._repo_root}, "
                f"stderr={completed.stderr.strip()!r})"
            )
        return completed.stdout

    def rev_parse(self, revision: str) -> str:
        return self.run(["rev-parse", "--verify", f"{revision}^{{commit}}"]).strip()

    def parents(self, commit: str) -> tuple[str, ...]:
        line = self.run(["rev-list", "--parents", "-n", "1", commit]).strip()
        return tuple(line.split()[1:])

    def message(self, commit: str) -> str:
        return self.run(["log", "-1", "--format=%B", commit])

    def subject(self, commit: str) -> str:
        return self.run(["log", "-1", "--format=%s", commit]).strip()

    def describe(self, commit: str) -> str:
        return f"{_short(commit)} {self.subject(commit)}"

    def ancestors(self, commit: str, depth: int) -> tuple[str, ...]:
        listed = self.run(["rev-list", f"-n{depth}", commit]).split()
        return tuple(listed[1:])

    def merge_in_progress(self) -> bool:
        """Whether `git commit` would produce a merge commit right now.

        `MERGE_HEAD` existing is git's own signal that `git merge` already
        resolved a three-way tree into the index; a missing ref is not an
        error here (unlike every other `run()` call), so this bypasses `run`
        rather than making `run` tolerate a non-zero exit everywhere else.
        """
        completed = subprocess.run(
            [
                self._executable,
                "-C",
                str(self._repo_root),
                "rev-parse",
                "-q",
                "--verify",
                "MERGE_HEAD",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.returncode == 0

    def tree(self, treeish: str) -> dict[str, str]:
        """path -> object name for every entry of a commit's tree."""
        output = self.run(["ls-tree", "-r", "-z", treeish])
        entries: dict[str, str] = {}
        for record in output.split("\0"):
            if not record:
                continue
            metadata, _, path = record.partition("\t")
            fields = metadata.split()
            if len(fields) < 3:
                raise GitInvocationError(
                    "check_no_silent_rewind: unparsable ls-tree record "
                    f"{record!r} (context: treeish={treeish})"
                )
            entries[path] = fields[2]
        return entries

    def index_tree(self) -> dict[str, str]:
        """path -> object name for every staged entry, without writing a tree."""
        output = self.run(["ls-files", "-s", "-z"])
        entries: dict[str, str] = {}
        for record in output.split("\0"):
            if not record:
                continue
            metadata, _, path = record.partition("\t")
            fields = metadata.split()
            if len(fields) < 3:
                raise GitInvocationError(
                    "check_no_silent_rewind: unparsable ls-files record "
                    f"{record!r} (context: staged index)"
                )
            if fields[2] != "0":
                raise GitInvocationError(
                    "check_no_silent_rewind: index holds unmerged path "
                    f"{path!r} at stage {fields[2]} -- resolve the conflict "
                    "before committing (context: staged index)"
                )
            entries[path] = fields[1]
        return entries

    def deleted_paths(self, arguments: Sequence[str]) -> tuple[str, ...]:
        """Rename-aware deletions: a renamed path is not a removal."""
        output = self.run(
            ["diff", "--diff-filter=D", "--name-only", "-M", "-z", *arguments]
        )
        return tuple(path for path in output.split("\0") if path)

    def divergent_paths(self, left: str, right: str) -> tuple[str, ...]:
        output = self.run(["diff", "--name-only", "--no-renames", "-z", left, right])
        return tuple(path for path in output.split("\0") if path)

    def object_names(self, specs: Sequence[str]) -> list[str | None]:
        """Resolve ``<commit>:<path>`` specs; None where the path is absent."""
        if not specs:
            return []
        output = self.run(
            ["cat-file", "--batch-check=%(objectname)"], stdin="\n".join(specs) + "\n"
        )
        lines = output.splitlines()
        if len(lines) != len(specs):
            raise GitInvocationError(
                "check_no_silent_rewind: cat-file returned "
                f"{len(lines)} results for {len(specs)} specs "
                "(context: batch object resolution)"
            )
        return [None if line.endswith("missing") else line.strip() for line in lines]

    def authoring_commits(
        self, baseline: str, parent: str, paths: Sequence[str]
    ) -> dict[str, str]:
        """path -> the newest commit in baseline..parent that touched it."""
        if not paths:
            return {}
        output = self.run(
            [
                "log",
                "--no-merges",
                f"--format={_LOG_RECORD_MARKER}%H %s",
                "--name-only",
                f"{baseline}..{parent}",
                "--",
                *paths,
            ]
        )
        newest: dict[str, str] = {}
        current = ""
        for line in output.splitlines():
            if line.startswith(_LOG_RECORD_MARKER):
                sha, _, subject = line[1:].strip().partition(" ")
                current = f"{_short(sha)} {subject}"
                continue
            path = line.strip()
            if path and current and path not in newest:
                newest[path] = current
        return newest

    def last_touching_commit(self, commit: str, path: str) -> str:
        output = self.run(["log", "-1", "--format=%H %s", commit, "--", path]).strip()
        if not output:
            return ""
        sha, _, subject = output.partition(" ")
        return f"{_short(sha)} {subject}"


def _reject_unbatchable_paths(paths: Iterable[str]) -> None:
    offenders = sorted(path for path in paths if "\n" in path or "\0" in path)
    if offenders:
        raise GitInvocationError(
            "check_no_silent_rewind: path contains a newline and cannot be "
            f"resolved through git cat-file batching: {offenders[0]!r} "
            f"(context: {len(offenders)} such path(s) in the commit)"
        )


def _declared_paths(message: str, trailer: str) -> frozenset[str]:
    declared: set[str] = set()
    for line in message.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if not stripped.startswith(trailer):
            continue
        path = stripped[len(trailer) :].strip()
        if path:
            declared.add(path)
    return frozenset(declared)


def _find_baseline(
    git: Git,
    parent: str,
    candidate_tree: Mapping[str, str],
    changed: Mapping[str, str],
    exempt: frozenset[str],
) -> Baseline | None:
    """The strongest ancestor whose tree this candidate reinstates, if any."""
    considered = {path: blob for path, blob in changed.items() if path not in exempt}
    if len(considered) < MIN_SNAPSHOT_PATHS:
        return None

    ancestors = git.ancestors(parent, BASELINE_SEARCH_DEPTH)
    if not ancestors:
        return None

    paths = sorted(considered)
    _reject_unbatchable_paths(paths)
    specs = [f"{ancestor}:{path}" for ancestor in ancestors for path in paths]
    resolved = git.object_names(specs)

    hits: list[tuple[int, str]] = []
    for index, ancestor in enumerate(ancestors):
        window = resolved[index * len(paths) : (index + 1) * len(paths)]
        matched = sum(
            1
            for path, name in zip(paths, window, strict=True)
            if name == considered[path]
        )
        if matched >= MIN_SNAPSHOT_PATHS:
            hits.append((matched, ancestor))
    if not hits:
        return None

    hits.sort(key=lambda entry: entry[0], reverse=True)
    shortlist = [ancestor for _, ancestor in hits[:MAX_BASELINE_CANDIDATES]]

    divergent_by_ancestor = {
        ancestor: git.divergent_paths(ancestor, parent) for ancestor in shortlist
    }
    for divergent in divergent_by_ancestor.values():
        _reject_unbatchable_paths(divergent)
    baseline_specs = [
        f"{ancestor}:{path}"
        for ancestor in shortlist
        for path in divergent_by_ancestor[ancestor]
    ]
    baseline_names = git.object_names(baseline_specs)

    best: Baseline | None = None
    cursor = 0
    for ancestor in shortlist:
        divergent = divergent_by_ancestor[ancestor]
        window = baseline_names[cursor : cursor + len(divergent)]
        cursor += len(divergent)
        rewound_content: list[str] = []
        rewound_absence: list[str] = []
        for path, name in zip(divergent, window, strict=True):
            if path in exempt:
                continue
            if candidate_tree.get(path) != name:
                continue
            if name is None:
                rewound_absence.append(path)
                continue
            rewound_content.append(path)
        found = Baseline(
            commit=ancestor,
            trunk_work_paths=len(divergent),
            rewound_content=tuple(sorted(rewound_content)),
            rewound_absence=tuple(sorted(rewound_absence)),
        )
        if found.rewound_total < MIN_SNAPSHOT_PATHS:
            continue
        if found.share < SNAPSHOT_MAJORITY:
            continue
        if best is None or (found.rewound_total, found.share) > (
            best.rewound_total,
            best.share,
        ):
            best = found
    return best


def _freshness_findings(
    git: Git,
    candidate: Candidate,
    candidate_tree: Mapping[str, str],
    parent_tree: Mapping[str, str],
    baseline: Baseline,
) -> list[Finding]:
    parent_short = _short(candidate.parent)
    baseline_short = _short(baseline.commit)
    rewound = (*baseline.rewound_content, *baseline.rewound_absence)
    authors = git.authoring_commits(baseline.commit, candidate.parent, list(rewound))
    fallback = f"work committed between {baseline_short} and {parent_short}"

    findings: list[Finding] = []
    for path in sorted(rewound):
        location = (
            f"{path} candidate={candidate.label} parent={parent_short} "
            f"baseline={baseline_short}"
        )
        parent_blob = parent_tree.get(path)
        candidate_blob = candidate_tree.get(path)
        if candidate_blob is None:
            cause = (
                f"path is absent, exactly as at baseline {baseline_short} where it "
                f"had not been created; parent {parent_short} carries blob "
                f"{parent_blob}"
            )
        else:
            cause = (
                f"content is blob {candidate_blob}, the version recorded at "
                f"baseline {baseline_short}; parent {parent_short} carries blob "
                f"{parent_blob}"
            )
        context = f"discards {authors.get(path, fallback)}"
        findings.append(
            Finding(
                check=CheckName.FRESHNESS,
                location=location,
                cause=cause,
                context=context,
            )
        )
    return findings


def _removal_findings(
    git: Git,
    candidate: Candidate,
    parent_tree: Mapping[str, str],
    deleted: Sequence[str],
    declared_removals: frozenset[str],
) -> list[Finding]:
    parent_short = _short(candidate.parent)
    findings: list[Finding] = []
    for path in sorted(deleted):
        if path in declared_removals:
            continue
        origin = git.last_touching_commit(candidate.parent, path) or "unknown commit"
        findings.append(
            Finding(
                check=CheckName.REMOVAL_DECLARATION,
                location=(f"{path} candidate={candidate.label} parent={parent_short}"),
                cause=(
                    f"path is removed with no '{REMOVES_TRAILER} {path}' trailer in "
                    f"the commit message; parent {parent_short} carries blob "
                    f"{parent_tree.get(path)}, the commit carries none"
                ),
                context=(
                    f"last authored by {origin} -- name the removal to keep it, or "
                    "restore the path if the working tree simply never held it"
                ),
            )
        )
    return findings


def _stale_declaration_findings(
    candidate: Candidate,
    declared_removals: frozenset[str],
    declared_restores: frozenset[str],
    deleted: Sequence[str],
    changed: Mapping[str, str],
) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted(declared_removals - set(deleted)):
        findings.append(
            Finding(
                check=CheckName.REMOVAL_DECLARATION,
                location=f"{path} candidate={candidate.label}",
                cause=(
                    f"'{REMOVES_TRAILER} {path}' is declared but the commit does "
                    "not remove that path"
                ),
                context=(
                    "declarations are per-commit and must describe this commit; "
                    "drop the stale trailer"
                ),
            )
        )
    for path in sorted(declared_restores - set(changed)):
        findings.append(
            Finding(
                check=CheckName.FRESHNESS,
                location=f"{path} candidate={candidate.label}",
                cause=(
                    f"'{RESTORES_TRAILER} {path}' is declared but the commit does "
                    "not write that path"
                ),
                context=(
                    "declarations are per-commit and must describe this commit; "
                    "drop the stale trailer"
                ),
            )
        )
    return findings


def inspect(
    git: Git,
    candidate: Candidate,
    candidate_tree: Mapping[str, str],
    deleted: Sequence[str],
) -> list[Finding]:
    parent_tree = git.tree(candidate.parent)
    changed = {
        path: blob
        for path, blob in candidate_tree.items()
        if parent_tree.get(path) != blob
    }
    declared_removals = _declared_paths(candidate.message, REMOVES_TRAILER)
    declared_restores = _declared_paths(candidate.message, RESTORES_TRAILER)
    exempt = declared_removals | declared_restores

    findings = _stale_declaration_findings(
        candidate, declared_removals, declared_restores, deleted, changed
    )
    baseline = _find_baseline(git, candidate.parent, candidate_tree, changed, exempt)
    if baseline is not None:
        findings.extend(
            _freshness_findings(git, candidate, candidate_tree, parent_tree, baseline)
        )
        share = 100.0 * baseline.share
        print(
            f"check_no_silent_rewind: candidate={candidate.label} reinstates the "
            f"working tree of {git.describe(baseline.commit)} -- "
            f"{baseline.rewound_total} of {baseline.trunk_work_paths} paths that "
            f"trunk advanced since then ({share:.1f}%), "
            f"{len(baseline.rewound_content)} rewound in content and "
            f"{len(baseline.rewound_absence)} deleted because that tree never "
            "held them",
            file=sys.stderr,
        )
    findings.extend(
        _removal_findings(git, candidate, parent_tree, deleted, declared_removals)
    )
    return findings


def _inspect_commit(git: Git, revision: str) -> list[Finding]:
    commit = git.rev_parse(revision)
    parents = git.parents(commit)
    if len(parents) != 1:
        return []
    candidate = Candidate(
        label=_short(commit), parent=parents[0], message=git.message(commit)
    )
    return inspect(
        git,
        candidate,
        git.tree(commit),
        git.deleted_paths([parents[0], commit]),
    )


def _inspect_index(
    git: Git, message_file: Path, *, parent_revision: str = "HEAD"
) -> list[Finding]:
    if not message_file.is_file():
        raise GitInvocationError(
            "check_no_silent_rewind: commit message file not found: "
            f"{message_file} (context: commit-msg stage)"
        )
    # `git merge` already resolved the three-way tree before commit-msg fires;
    # a path missing from HEAD's side of that resolution is not this commit's
    # doing. `_inspect_commit` grants the same exemption after the fact via
    # `len(parents) != 1`; this is that check before the merge commit exists.
    if git.merge_in_progress():
        return []
    parent = git.rev_parse(parent_revision)
    candidate = Candidate(
        label="staged index",
        parent=parent,
        message=message_file.read_text(encoding="utf-8"),
    )
    return inspect(
        git,
        candidate,
        git.index_tree(),
        git.deleted_paths(["--cached", parent_revision]),
    )


def _parse_arguments() -> Options:
    parser = argparse.ArgumentParser(
        description=(
            "Reject commits that reinstate a stale working tree or remove paths "
            "without declaring them."
        ),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository to inspect.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--commit-msg",
        type=Path,
        default=None,
        help="Commit-msg hook mode: inspect the staged index against HEAD.",
    )
    mode.add_argument(
        "--amend-msg",
        type=Path,
        default=None,
        help="Agent amend mode: inspect the staged index against HEAD's parent.",
    )
    mode.add_argument(
        "--commit",
        default=None,
        help="Inspect one existing commit against its parent.",
    )
    mode.add_argument(
        "--base",
        default=None,
        help="Inspect every non-merge commit in <base>..HEAD.",
    )
    return Options.model_validate(vars(parser.parse_args()))


def main() -> int:
    options = _parse_arguments()
    try:
        git = Git(options.repo_root)
        if options.commit_msg is not None:
            findings = _inspect_index(git, options.commit_msg)
            inspected = 1
        elif options.amend_msg is not None:
            findings = _inspect_index(git, options.amend_msg, parent_revision="HEAD^")
            inspected = 1
        elif options.commit is not None:
            findings = _inspect_commit(git, options.commit)
            inspected = 1
        else:
            base = options.base
            if base is None:
                raise GitInvocationError(
                    "check_no_silent_rewind: no inspection mode selected "
                    "(context: argument parsing)"
                )
            revisions = git.run(
                ["rev-list", "--reverse", "--no-merges", f"{base}..HEAD"]
            ).split()
            findings = []
            for revision in revisions:
                findings.extend(_inspect_commit(git, revision))
            inspected = len(revisions)
    except GitInvocationError as error:
        print(str(error), file=sys.stderr)
        return 2

    if findings:
        for finding in findings:
            print(finding.render(), file=sys.stderr)
        rewinds = sum(1 for f in findings if f.check is CheckName.FRESHNESS)
        removals = len(findings) - rewinds
        print(
            f"check_no_silent_rewind: {rewinds} stale-tree finding(s), "
            f"{removals} undeclared-removal finding(s)",
            file=sys.stderr,
        )
        return 1

    print(
        f"check_no_silent_rewind: {inspected} commit(s) inspected; no stale "
        "working tree reinstated, every removal declared."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

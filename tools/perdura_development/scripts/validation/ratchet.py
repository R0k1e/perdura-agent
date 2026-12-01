#!/usr/bin/env python3
"""Run one check against the member's ratchet baseline.

A check that judges a whole graph or corpus cannot be narrowed by diff: whether
a symbol is dead, whether a decision link dangles, and whether the import graph
is legal are all properties of the tree, not of a file. Running such a check
unnarrowed in the member gate makes a member answerable for findings it did not
create and, under the workspace-base decision, has no means of acquiring the
fix for.

The ratchet is the general answer. The check runs on the member tree yielding
findings ``M`` and on its baseline yielding ``B``; the member gate fails on the
multiset difference ``M \\ B`` alone. The baseline is the engine's
``{signetum.ratchet_baseline}``, which the caller passes as ``--base``: the source
of the latest verified ``maintenance workspace-sync``, otherwise the recorded
workspace base. Only Signetum judges synchronization, so a merge it did not
record never moves the baseline; a failed comparison names those merges.

This is the single implementation. A check joins the ratchet by being named on
a `ratchet` line in `quality_gate.sh`; it does not grow its own baseline file,
its own comparison, or its own excuse list. The committed
`abi-reachability-baseline.toml` was the pattern this replaces: a baseline
committed to the tree is itself an artifact every member must keep current.

A comparison needs two runs that actually executed the check. A run that
raised, or whose invocation the command itself refused, states nothing about
the tree it ran on, and diffing its error text as though it were findings
produces a count that reads as a measurement and is not one. Such a run on the
member tree refuses the ratchet outright; such a run on the base tree leaves no
baseline, so this tree is judged against an empty one and the verdict line says
so rather than reporting a number.

Baselines are computed on demand and cached under the Git common directory,
keyed by base commit and tool identity, so they are shared by every worktree of
one repository and are never committed. A member tree whose check passes outright
needs no baseline at all; one with findings measures the base once per base
commit and check. The base tree itself is materialised
with `git archive` into that same cache rather than as a Git worktree, so no
worktree is registered, mutated, or removed to compute a baseline.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404 -- fixed Git commands and the caller's own check
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import portalocker

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

from declared_paths import DeclaredPathError, declared_path_sets
from git_command import GitCommandError, git_output, run_git

REPO_ROOT = Path(__file__).resolve().parents[4]
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")
# A cached baseline is reused only when its version and command match; any
# other record is recomputed. A run that never executed the check is never
# written.
_BASELINE_SCHEMA_VERSION = 2
_DIAGNOSTIC_LOCATION = re.compile(r"^(.+?):\d+(?::\d+)?:\s*")
# A tool this slow on the base tree is hung rather than thorough; the member
# gate must not wait on it indefinitely while producing no output.
_BASELINE_WALL_CEILING_S = 1800.0


class RatchetError(RuntimeError):
    """The ratchet cannot produce a trustworthy comparison."""


# A run that executed the check reports findings about the tree it ran on. A
# run that never got that far reports its own failure instead, and normalising
# that text into "findings" and diffing it produces a number that reads as a
# measurement and is not one.
_RAISED_MARKER = "Traceback (most recent call last):"
# argparse refuses an unknown flag by printing `usage: <prog> ...`, then
# `<prog>: error: ...`, and exiting 2 with no traceback. A member that changes
# a tool's own command line produces exactly this on the base tree, which still
# carries the tool's previous command line: the check never ran there at all.
_USAGE_BANNER = re.compile(r"^usage: \S", re.MULTILINE)
_INVOCATION_ERROR = re.compile(r"^\S+: error: ", re.MULTILINE)
_INVOCATION_REFUSED_EXIT = 2


def did_not_run(exit_code: int, output: str) -> str | None:
    """Why this run never executed the check, or ``None`` if it executed it.

    Two failures are distinguished from a finding-reporting run: the check
    raised, and the command refused the invocation it was given. Both mean the
    same thing to the ratchet -- this side holds no statement about its tree --
    and neither may be compared with the other side.
    """
    if _RAISED_MARKER in output:
        return "the check raised"
    if (
        exit_code == _INVOCATION_REFUSED_EXIT
        and _USAGE_BANNER.search(output)
        and _INVOCATION_ERROR.search(output)
    ):
        return "the command refused this invocation"
    return None


@dataclass(frozen=True)
class Baseline:
    """What the check reported on the workspace's base, or why it could not."""

    findings: tuple[str, ...] = ()
    unavailable_reason: str | None = None
    unavailable_output: str = ""


def _git(repository: Path, *arguments: str) -> str:
    try:
        return git_output(repository, *arguments).strip()
    except GitCommandError as error:
        raise RatchetError(
            f"git {' '.join(arguments)} failed: {error.stderr.strip()}"
        ) from error


def _common_directory(repository: Path) -> Path:
    common = Path(
        _git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    return common.resolve()


def merges_after_baseline(repository: Path, baseline: str) -> tuple[str, ...]:
    """First-parent merges newer than the synchronization that set `baseline`.

    The engine hands the ratchet its baseline: the source of the latest
    verified `maintenance workspace-sync`, otherwise the recorded base. Any
    merge after that synchronization is therefore one no sync record covers,
    and it does not move the baseline. Listed newest first.
    """
    merges: list[str] = []
    for entry in _git(
        repository, "rev-list", "--first-parent", "--parents", f"{baseline}..HEAD"
    ).splitlines():
        commit, *parents = entry.split()
        if len(parents) < 2:
            continue
        if baseline in parents[1:]:
            break
        merges.append(commit)
    return tuple(merges)


def cache_root(repository: Path, base_commit: str) -> Path:
    """The cache directory holding every baseline taken on one base commit."""
    if _COMMIT_SHA.fullmatch(base_commit) is None:
        raise RatchetError(f"base is not a resolved commit sha: base={base_commit}")
    return (
        _common_directory(repository)
        / "perdura"
        / "validation"
        / "baselines"
        / base_commit
    )


def baseline_path(repository: Path, base_commit: str, tool: str) -> Path:
    """The cached findings for one tool identity on one base commit."""
    if not tool or "/" in tool or tool.startswith("."):
        raise RatchetError(f"tool identity is not a single safe name: tool={tool}")
    return cache_root(repository, base_commit) / f"{tool}.json"


def normalise_findings(
    output: str, run_root: Path, ignored: Sequence[re.Pattern[str]]
) -> tuple[str, ...]:
    """Turn one run's output into comparable finding occurrences.

    Absolute roots and diagnostic line/column positions do not identify a
    finding. Repeated equal findings retain their occurrence counts. Lines
    a caller declared as summary rather than finding -- counts, totals, the
    banner a check prints before its list -- are dropped, because they differ
    between any two trees and would otherwise make every ratchet report every
    finding as new.
    """
    roots = (str(run_root.resolve()), str(run_root))
    findings: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        for root in roots:
            line = line.replace(f"{root}/", "").replace(root, "")
        line = line.strip()
        if not line:
            continue
        if any(pattern.search(line) for pattern in ignored):
            continue
        findings.append(_DIAGNOSTIC_LOCATION.sub(r"\1: ", line))
    return tuple(findings)


def _tool_environment(run_root: Path) -> dict[str, str]:
    """Environment for one check run, rooted at ``run_root``.

    The gate's environment already selects the prepared interpreter. Its
    directory is placed first on `PATH` so a base-tree run reaches the same
    `python`, `ty`, `vulture` and `lint-imports` binaries as the member-tree
    run; otherwise the two halves of a comparison would be two different tools.
    The path is deliberately not resolved through its symlinks: `.venv/bin`
    holds the environment's console scripts and links to an interpreter that
    lives in the shared toolchain directory, so resolving would name a
    directory with neither the environment's packages nor its scripts.
    `PYTHONPATH` names the base tree's own sources ahead of the workspace's
    editable installation, so an import-graph check reads the tree it was
    pointed at rather than the tree the environment was installed from.
    """
    environment = dict(os.environ)
    interpreter_directory = str(Path(sys.executable).parent)
    environment["PATH"] = os.pathsep.join(
        (interpreter_directory, environment.get("PATH", ""))
    )
    source_roots = [
        str(run_root / candidate)
        for candidate in _declared_source_roots(run_root)
        if (run_root / candidate).is_dir()
    ]
    if source_roots:
        existing = environment.get("PYTHONPATH", "")
        environment["PYTHONPATH"] = os.pathsep.join(
            [*source_roots, existing] if existing else source_roots
        )
    return environment


def _declared_source_roots(run_root: Path) -> tuple[str, ...]:
    try:
        return declared_path_sets(run_root)["source"]
    except DeclaredPathError:
        return ()


_PATH_SET_TOKENS = {"@source": "source", "@test": "test", "@tooling": "tooling"}


def expand_path_tokens(command: Sequence[str], run_root: Path) -> tuple[str, ...]:
    """Resolve declared path-set tokens against the tree the command will run in.

    The member tree and the base tree may declare different path sets -- that is
    the whole point of reading the authority from the tree under judgement -- so
    a command that names a path set must be resolved separately for each half of
    the comparison. Passing the member's resolved paths to the base run would
    make a rename fail on the base tree instead of being compared there.
    """
    try:
        declared = declared_path_sets(run_root)
    except DeclaredPathError:
        declared = {name: () for name in _PATH_SET_TOKENS.values()}
    expanded: list[str] = []
    for argument in command:
        set_name = _PATH_SET_TOKENS.get(argument)
        if set_name is None:
            expanded.append(argument)
            continue
        expanded.extend(
            entry for entry in declared.get(set_name, ()) if (run_root / entry).exists()
        )
    return tuple(expanded)


def _run(
    command: Sequence[str], run_root: Path
) -> Annotated[
    tuple[int, str],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The actual gate argv is independently audited before @source path expansion; this launcher runs that unchanged command against current or materialized prepared baseline inputs without environment bootstrap.",
    ),
]:
    completed = subprocess.run(
        list(expand_path_tokens(command, run_root)),
        cwd=run_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_tool_environment(run_root),
        timeout=_BASELINE_WALL_CEILING_S,
    )
    return completed.returncode, f"{completed.stdout}\n{completed.stderr}"


def _link_prepared_environment(tree: Path, repository: Path) -> None:
    """Point a cached base tree's `.venv` at this checkout's prepared environment.

    The cached tree outlives the checkout that first linked it: a ready runs in
    a temporary detached checkout that is removed afterwards, which would leave
    every later baseline run of that base with a dangling environment.
    """
    link = tree / ".venv"
    prepared_environment = repository / ".venv"
    if not prepared_environment.is_dir():
        return
    if link.is_symlink():
        # A live target belongs to whoever is already running against it.
        # Retarget only a dangling link, after that checkout has gone.
        try:
            current = link.resolve(strict=True)
        except OSError:
            current = None
        if current is not None and current.is_dir():
            return
    elif link.exists():
        return
    staged = tree / f".venv.{os.getpid()}"
    staged.unlink(missing_ok=True)
    staged.symlink_to(prepared_environment, target_is_directory=True)
    staged.replace(link)


def materialise_base_tree(repository: Path, base_commit: str) -> Path:
    """Extract the base tree into the baseline cache and return its root.

    `git archive` writes an ordinary directory. It registers no worktree, so
    no worktree has to be removed afterwards, and it cannot disturb the
    member's index, HEAD, or working tree.
    """
    destination = cache_root(repository, base_commit) / "tree"
    marker = destination / ".ratchet-complete"
    destination.parent.mkdir(parents=True, exist_ok=True)
    # One owner for this baseline. Callers that arrive while it is being
    # extracted join that attempt and then see the completed tree.
    try:
        baseline_lock = portalocker.Lock(
            destination.parent / "tree.lock", mode="a", timeout=900
        )
    except portalocker.LockException as error:
        raise RatchetError(
            f"cannot materialise the base tree: base={base_commit}, "
            "cause=baseline publication is locked"
        ) from error
    with baseline_lock:
        if marker.is_file():
            _link_prepared_environment(destination, repository)
            return destination
        with tempfile.TemporaryDirectory(
            prefix=".tree-", dir=destination.parent
        ) as staging:
            archive = Path(staging) / "base.tar"
            staged_tree = Path(staging) / "tree"
            staged_tree.mkdir()
            completed = run_git(repository, "archive", "--format=tar", base_commit)
            if completed.returncode != 0:
                raise RatchetError(
                    f"cannot materialise the base tree: base={base_commit}, "
                    f"stderr={completed.stderr.strip()}"
                )
            archive.write_bytes(completed.stdout_bytes)
            with tarfile.open(archive) as bundle:
                bundle.extractall(staged_tree, filter="data")
            environment_link = staged_tree / ".venv"
            prepared_environment = repository / ".venv"
            if prepared_environment.is_dir() and not environment_link.exists():
                environment_link.symlink_to(
                    prepared_environment, target_is_directory=True
                )
            (staged_tree / marker.name).write_text(base_commit, encoding="utf-8")
            try:
                staged_tree.rename(destination)
            except OSError:
                if not marker.is_file():
                    raise
        _link_prepared_environment(destination, repository)
        return destination


def baseline_findings(
    repository: Path,
    base_commit: str,
    tool: str,
    command: Sequence[str],
    ignored: Sequence[re.Pattern[str]],
) -> Baseline:
    """The findings this check reports on the workspace's base, cached.

    A run that never executed the check yields no baseline and is never
    cached: the reason is returned instead, so the caller judges this tree
    against an empty baseline and says which invocation the base refused.
    """
    cached = baseline_path(repository, base_commit, tool)
    if cached.is_file():
        record = json.loads(cached.read_text(encoding="utf-8"))
        if record.get("schema_version") == _BASELINE_SCHEMA_VERSION and record.get(
            "command"
        ) == list(command):
            return Baseline(findings=tuple(record["findings"]))
    base_tree = materialise_base_tree(repository, base_commit)
    exit_code, output = _run(command, base_tree)
    unavailable = did_not_run(exit_code, output)
    if unavailable is not None:
        return Baseline(unavailable_reason=unavailable, unavailable_output=output)
    findings = normalise_findings(output, base_tree, ignored)
    cached.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=cached.parent, delete=False
    ) as staging:
        staged_record = Path(staging.name)
    try:
        staged_record.write_text(
            json.dumps(
                {
                    "schema_version": _BASELINE_SCHEMA_VERSION,
                    "base_commit": base_commit,
                    "tool": tool,
                    "command": list(command),
                    "exit_code": exit_code,
                    "findings": list(findings),
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        staged_record.replace(cached)
    finally:
        staged_record.unlink(missing_ok=True)
    return Baseline(findings=findings)


def _compiled(patterns: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in patterns)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=REPO_ROOT)
    parser.add_argument("--base", required=True)
    parser.add_argument("--tool", required=True)
    parser.add_argument(
        "--summary-line",
        dest="summary_lines",
        action="append",
        default=[],
        help="regular expression for an output line that states a total or a "
        "banner rather than a finding, and so is not compared",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: list[str] | None = None) -> int:
    parsed = _parser().parse_args(argv)
    command = list(parsed.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("ratchet: no command was given to run", file=sys.stderr)
        return 2
    repository = parsed.repository.resolve()
    ignored = _compiled(parsed.summary_lines)
    try:
        base = parsed.base
        if _COMMIT_SHA.fullmatch(base) is None:
            raise RatchetError(f"baseline is not a resolved commit sha: base={base}")
        member_exit, member_output = _run(command, repository)
        if member_exit == 0:
            print(f"ratchet tool={parsed.tool} result=passed base={base}")
            return 0
        unavailable = did_not_run(member_exit, member_output)
        if unavailable is not None:
            # The tree side stays a hard refusal, while the base side below
            # falls back to an empty baseline. The asymmetry is not leniency
            # on one side: an empty baseline is a strictly stricter substitute
            # -- it excuses nothing this tree reports -- and the base side has
            # one available because the member tree's own findings are still a
            # real measurement. The tree side has no substitute at all: the
            # check never answered its question about the tree under
            # judgement, so passing the member here would report a check that
            # did not run as one that did.
            raise RatchetError(
                f"{unavailable} on the member tree, so it stated no findings "
                f"to judge: tool={parsed.tool}\n{member_output}"
            )
        member_findings = normalise_findings(member_output, repository, ignored)
        baseline = baseline_findings(repository, base, parsed.tool, command, ignored)
    except (RatchetError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"ratchet: {error}", file=sys.stderr)
        return 2
    if baseline.unavailable_reason is not None:
        # A member that changes a tool's command line always lands here: the
        # base tree still carries the previous command line. There is no
        # baseline to excuse anything, so this tree is judged for everything it
        # reports, and the verdict line names that instead of printing a count
        # of findings nothing measured.
        print(
            f"ratchet tool={parsed.tool}: {baseline.unavailable_reason} on the "
            f"base tree, so this tree is judged against an empty baseline; the "
            f"base run's own output follows.\n{baseline.unavailable_output}",
            file=sys.stderr,
        )
    reported_baseline = (
        "unavailable-base-could-not-run-this-invocation"
        if baseline.unavailable_reason is not None
        else str(len(baseline.findings))
    )
    introduced = tuple(
        (Counter(member_findings) - Counter(baseline.findings)).elements()
    )
    if not introduced:
        print(
            f"ratchet tool={parsed.tool} result=excused "
            f"member_findings={len(member_findings)} "
            f"baseline={reported_baseline} base={base}"
        )
        return 0
    print(member_output, file=sys.stderr)
    print(
        f"ratchet tool={parsed.tool} result=failed introduced={len(introduced)} "
        f"baseline={reported_baseline} base={base}",
        file=sys.stderr,
    )
    for finding in introduced:
        print(f"  + {finding}", file=sys.stderr)
    try:
        unsynchronized = merges_after_baseline(repository, base)
    except RatchetError as error:
        print(f"ratchet: {error}", file=sys.stderr)
        return 1
    if unsynchronized:
        print(
            f"ratchet tool={parsed.tool}: merges without a sync record: "
            f"{', '.join(unsynchronized)}. These merges do not move the ratchet "
            "baseline. Synchronize the delivery branch with `maintenance "
            "workspace-sync`; bring a fix already on the batch with `maintenance "
            "workspace-sync --batch <batch-worktree>`",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

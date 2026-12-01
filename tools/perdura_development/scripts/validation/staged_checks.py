"""Run ready's cheap member static checks on one commit's staged paths.

The prepared ``pre-commit`` hook runs this from its content-addressed
deployment, with only the standard library, in the worktree being committed.
It owns no rule of its own: it hands the staged paths, as a contribution paths
document, to the commands the member static shards run, so a static failure
no longer first appears in ready.

- ``quality_gate.sh member --group files`` for every commit with staged paths:
  ruff check, ruff format --check and every other per-file check;
- ``test_gate.py signetum-check declarations`` when a staged
  path is under ``packages/``: the current persistence declarations, structure
  digests included;
- ``check_doc_links.py`` when a staged Markdown file changes or a staged path
  is deleted or renamed, which is how a link loses its target;
- the dashboard's ``typecheck`` script and the fixture project's
  ``tsc --noEmit`` when a staged path is under ``apps/dashboard-web/``.

The checks run concurrently and judge the working copy of the staged paths. A
failure refuses the commit naming each failed check and how to fix it;
``git commit --no-verify`` bypasses the hook. It never stashes, checks out or
rewrites a file, and it is early feedback only: the member, batch and final
gates remain the authorities. While a merge is being concluded it judges
nothing; the batch gate judges merges.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_QUALITY_GATE = "tools/perdura_development/scripts/validation/quality_gate.sh"
_TEST_GATE = "tools/perdura_development/scripts/validation/test_gate.py"
_DOC_LINKS = ".github/ci/checks/check_doc_links.py"
_DASHBOARD = "apps/dashboard-web"
_PERSISTED_ROOT = "packages/"
_STRUCTURE_DIGESTS = (
    "packages/perdura/src/perdura/infra/persistence/structure_digests.py"
)
_FAILED_CHECK = re.compile(r"^check=(\S+) .*result=failed", re.MULTILINE)
# How to clear a failure whose fix is mechanical; any other check names its
# findings in the output printed above the refusal.
_FIXES = {
    "ruff-check": "uv run ruff check --fix <paths>, then fix what remains",
    "ruff-format": "uv run ruff format <paths>",
    "declarations": (
        f"review the payload shape and record its actual digest in "
        f"{_STRUCTURE_DIGESTS}; classify a new write site in contract_catalog.py"
    ),
    "doc-links": "repair the link, anchor or test path named above",
    "dashboard-tsc": "fix the dashboard or fixture type errors named above",
}


def _git(*arguments: str, check: bool = True) -> str:
    completed = subprocess.run(
        ("git", *arguments), check=check, capture_output=True, text=True
    )
    return completed.stdout


def _staged() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(present, removed)``: staged paths that exist in the index, and
    paths the commit deletes or renames away."""
    entries = _git(
        "diff",
        "--cached",
        "--name-status",
        "-z",
        "--no-renames",
        "--diff-filter=ACMRD",
    ).split("\0")
    present: list[str] = []
    removed: list[str] = []
    index = 0
    while index + 1 < len(entries):
        status, path = entries[index], entries[index + 1]
        index += 2
        (removed if status.startswith("D") else present).append(path)
    return tuple(present), tuple(removed)


def _uv_python(script: str, *arguments: str) -> list[str]:
    return ["uv", "run", "--no-sync", "python", script, *arguments]


def _run(
    label: str, commands: list[list[str]], cwd: str | None = None
) -> tuple[str, bool, str, float]:
    """Run commands in order until one fails; return the joined output."""
    started = time.monotonic()
    output: list[str] = []
    passed = True
    for command in commands:
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        output.append(completed.stdout)
        if completed.returncode != 0:
            passed = False
            break
    return label, passed, "".join(output), time.monotonic() - started


def _checks(
    present: tuple[str, ...], removed: tuple[str, ...], head: str | None, paths: str
) -> list[tuple[str, list[list[str]], str | None]]:
    checks: list[tuple[str, list[list[str]], str | None]] = []
    base = head or "HEAD"
    if present:
        checks.append(
            (
                "files",
                [
                    [
                        "bash",
                        _QUALITY_GATE,
                        "member",
                        "--group",
                        "files",
                        "--base",
                        base,
                        "--ratchet-baseline",
                        base,
                        "--changed-paths-file",
                        paths,
                    ]
                ],
                None,
            )
        )
    touched = (*present, *removed)
    if head and any(path.startswith(_PERSISTED_ROOT) for path in touched):
        checks.append(
            (
                "declarations",
                [
                    _uv_python(
                        _TEST_GATE,
                        "signetum-check",
                        "declarations",
                        "--contribution-paths",
                        paths,
                    )
                ],
                None,
            )
        )
    if removed or any(path.endswith(".md") for path in present):
        checks.append(("doc-links", [_uv_python(_DOC_LINKS)], None))
    if any(path.startswith(f"{_DASHBOARD}/") for path in touched):
        npm = ["mise", "exec", "--", "npm"]
        # `typecheck` first ensures the generated API client the fixture reads.
        checks.append(
            (
                "dashboard-tsc",
                [
                    [*npm, "run", "typecheck"],
                    [
                        *npm,
                        "exec",
                        "--",
                        "tsc",
                        "--noEmit",
                        "-p",
                        "fixtures/tsconfig.json",
                    ],
                ],
                _DASHBOARD,
            )
        )
    return checks


def _failed_names(label: str, output: str) -> list[str]:
    """The failed checks a group names, or the group itself."""
    if label == "files":
        return _FAILED_CHECK.findall(output) or [label]
    return [label]


def main() -> int:
    top = _git("rev-parse", "--show-toplevel").strip()
    os.chdir(top)
    os.environ.setdefault("MISE_AUTO_INSTALL", "0")
    merge_head = _git("rev-parse", "--git-path", "MERGE_HEAD").strip()
    if Path(merge_head).exists():
        print("staged-checks result=skipped reason=merge", file=sys.stderr)
        return 0
    present, removed = _staged()
    if not present and not removed:
        return 0
    head = _git("rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    unstaged = (
        [
            path
            for path in _git("diff", "--name-only", "--", *present).splitlines()
            if path
        ]
        if present
        else []
    )
    if unstaged:
        print(
            "staged-checks note=the working copy is judged; staged paths with "
            f"unstaged edits: {' '.join(unstaged)}",
            file=sys.stderr,
        )
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", prefix="staged-paths-", delete=False
    ) as document:
        json.dump({"schema_version": 1, "paths": list(present)}, document)
    try:
        checks = _checks(present, removed, head or None, document.name)
        with ThreadPoolExecutor(max_workers=max(1, len(checks))) as pool:
            results = list(
                pool.map(lambda check: _run(check[0], check[1], cwd=check[2]), checks)
            )
    finally:
        os.unlink(document.name)
    failed: list[str] = []
    for label, passed, output, seconds in results:
        if not passed:
            sys.stderr.write(output)
            failed.extend(_failed_names(label, output))
        print(
            f"staged-checks check={label} result={'passed' if passed else 'failed'} "
            f"seconds={seconds:.1f}",
            file=sys.stderr,
        )
    if failed:
        print(
            f"staged-checks result=refused failed={','.join(failed)}", file=sys.stderr
        )
        for name in failed:
            print(
                f"  {name}: {_FIXES.get(name, 'fix the findings printed above')}",
                file=sys.stderr,
            )
        print(
            "  then stage the fix and commit again; git commit --no-verify skips "
            "this hook, and ready still runs every check",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

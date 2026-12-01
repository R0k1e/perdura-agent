#!/usr/bin/env python3
"""Read the declared Python path authority from the tree under judgement.

`[tool.perdura.python-paths]` in `pyproject.toml` is the sole declaration of which
Python paths this repository judges. This module resolves it against the tree
that holds it, which is what lets a branch rename a package and still pass its
own gate: the gate reads the renamed path set from the branch's own
`pyproject.toml` instead of a copy taken from some other tree's shape.

Two questions are answered here and nowhere else:

* which declared roots exist in this tree (`roots`), and
* which of a member's changed files fall under them (`files`).

Both filter to what exists, so a deleted path never reaches a tool as an
argument it will refuse to open.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
PATH_SET_NAMES = ("source", "test", "tooling")


class DeclaredPathError(ValueError):
    """The declared Python path authority is missing or malformed."""


def declared_path_sets(repository: Path = REPO_ROOT) -> Mapping[str, tuple[str, ...]]:
    """Return every declared path set, exactly as the tree declares it."""
    manifest = repository / "pyproject.toml"
    try:
        document = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise DeclaredPathError(
            f"declared Python path authority is unreadable: path={manifest}, "
            f"error={error}"
        ) from error
    tool_section = document.get("tool")
    perdura_section = (
        tool_section.get("perdura") if isinstance(tool_section, dict) else None
    )
    declared = (
        perdura_section.get("python-paths")
        if isinstance(perdura_section, dict)
        else None
    )
    if not isinstance(declared, dict):
        raise DeclaredPathError(
            "declared Python path authority is absent: expected "
            f"[tool.perdura.python-paths] in {manifest}"
        )
    resolved: dict[str, tuple[str, ...]] = {}
    for name in PATH_SET_NAMES:
        value = declared.get(name)
        if not isinstance(value, list) or not all(
            isinstance(entry, str) for entry in value
        ):
            raise DeclaredPathError(
                f"declared Python path set is not a list of strings: name={name}, "
                f"path={manifest}"
            )
        resolved[name] = tuple(value)
    unknown = tuple(sorted(str(name) for name in set(declared) - set(PATH_SET_NAMES)))
    if unknown:
        raise DeclaredPathError(
            f"declared Python path authority has unknown sets: names={unknown}, "
            f"expected={PATH_SET_NAMES}"
        )
    return resolved


def existing_roots(
    names: Iterable[str], repository: Path = REPO_ROOT
) -> tuple[str, ...]:
    """Return the declared roots of the named sets that exist in this tree."""
    sets = declared_path_sets(repository)
    selected: list[str] = []
    for name in names:
        if name not in sets:
            raise DeclaredPathError(
                f"unknown declared path set: name={name}, expected={PATH_SET_NAMES}"
            )
        selected.extend(sets[name])
    return tuple(sorted({entry for entry in selected if (repository / entry).exists()}))


def _is_under(candidate: str, root: str) -> bool:
    if root == ".":
        return True
    return candidate == root or candidate.startswith(f"{root}/")


def changed_files_under(
    roots: Iterable[str],
    changed_paths: Iterable[str],
    suffix: str | None,
    repository: Path = REPO_ROOT,
) -> tuple[str, ...]:
    """Return the changed paths that still exist under one of ``roots``.

    A member's changed set names deletions and renames as well as edits. A
    path a tool is asked to judge must exist in the tree being judged, so a
    deleted file is dropped here rather than becoming an unreadable argument.
    """
    root_list = tuple(roots)
    selected: set[str] = set()
    for candidate in changed_paths:
        if suffix is not None and not candidate.endswith(suffix):
            continue
        if not any(_is_under(candidate, root) for root in root_list):
            continue
        if (repository / candidate).is_file():
            selected.add(candidate)
    return tuple(sorted(selected))


def _read_changed_paths(path: Path) -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise DeclaredPathError(
            f"changed path list is unreadable: path={path}, error={error}"
        ) from error
    if text.lstrip().startswith("{"):
        # The Signetum engine's contribution paths document.
        try:
            document = json.loads(text)
        except json.JSONDecodeError as error:
            raise DeclaredPathError(
                f"changed path document is not JSON: path={path}, error={error}"
            ) from error
        paths = document.get("paths") if isinstance(document, dict) else None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(paths, list)
            or not all(isinstance(entry, str) and entry for entry in paths)
        ):
            raise DeclaredPathError(
                "changed path document must be "
                f'{{"schema_version": 1, "paths": [...]}}: path={path}'
            )
        return tuple(paths)
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=REPO_ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    roots = commands.add_parser("roots", help="print existing declared roots")
    roots.add_argument("--set", dest="sets", action="append", required=True)
    files = commands.add_parser("files", help="print existing changed files")
    files.add_argument("--set", dest="sets", action="append", default=[])
    files.add_argument("--under", dest="under", action="append", default=[])
    files.add_argument("--changed-paths-file", type=Path, required=True)
    files.add_argument("--suffix", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parsed = _parser().parse_args(argv)
    repository = parsed.repository.resolve()
    try:
        if parsed.command == "roots":
            for entry in existing_roots(parsed.sets, repository):
                print(entry)
            return 0
        roots = list(existing_roots(parsed.sets, repository)) if parsed.sets else []
        roots.extend(parsed.under)
        if not roots:
            raise DeclaredPathError(
                "file selection needs at least one --set or --under"
            )
        for entry in changed_files_under(
            roots,
            _read_changed_paths(parsed.changed_paths_file),
            parsed.suffix,
            repository,
        ):
            print(entry)
    except DeclaredPathError as error:
        print(f"declared_paths: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
